from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from offer_parser import batch
from offer_parser.storage import Storage

KOL_ASK = "Looking for AI Twitter accounts for paid posts. Send your rates via DM."
GIG_ASK = "Ищем реплай-гаев в команду, оплата за каждый реплай, пишите в лс @hr_ct"


class FakeMessage:
    def __init__(self, chat_id: int, message_id: int, text: str, out: bool = False, age_min: int = 3):
        self.chat_id = chat_id
        self.id = message_id
        self.raw_text = text
        self.out = out
        self.date = datetime.now(timezone.utc) - timedelta(minutes=age_min)
        self.sender = SimpleNamespace(username="hirer")

    async def get_chat(self):
        return SimpleNamespace(username="kolgigs")

    async def get_sender(self):
        return self.sender


class FakeClient:
    def __init__(self, chats: dict[int, list[FakeMessage]]):
        self.chats = chats
        self.history_calls: list[tuple[int, int]] = []
        self.scanned = 0

    def dialog(self, chat_id: int):
        top = max(self.chats[chat_id], key=lambda m: m.id, default=None)
        return SimpleNamespace(
            id=chat_id, name=f"chat {chat_id}", is_group=True, is_channel=False, pinned=False,
            dialog=SimpleNamespace(top_message=top.id if top else 0), input_entity=chat_id,
            date=top.date if top else datetime(2020, 1, 1, tzinfo=timezone.utc),
        )

    archived: set[int] = set()

    async def iter_dialogs(self, archived=None, **_kwargs):
        # like Telegram: newest top message first; archived=True gives the archive folder only
        ids = [c for c in self.chats if (c in self.archived) == bool(archived)]
        for dialog in sorted((self.dialog(c) for c in ids), key=lambda d: d.date, reverse=True):
            self.scanned += 1
            yield dialog

    async def iter_messages(self, entity, min_id: int, limit: int):
        self.history_calls.append((entity, min_id))
        newer = sorted((m for m in self.chats[entity] if m.id > min_id), key=lambda m: -m.id)
        for message in newer[:limit]:
            yield message


class BatchReadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {
            "GIG_NOTIFY_TARGET": "bot:111,bot:222", "GIG_NOTIFY_LIMIT": "30", "KOL_NOTIFY_LIMIT": "40",
            "TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "0123456789abcdef0123",
        })
        self.env.start()
        self.storage = Storage(Path(self.tmp.name) / "parser.db")
        batch.ensure_tables(self.storage.connection)
        settings = SimpleNamespace(
            notify_target="me", min_score=5, rules_file=Path("rules.json"),
            knowledge_rules_file=Path("knowledge_rules.json"),
        )
        self.pipeline = batch.build_pipeline(settings, self.storage)

    def tearDown(self):
        self.storage.close()
        self.env.stop()
        self.tmp.cleanup()

    def run_once(self, client) -> batch.RunStats:
        stats = batch.RunStats()
        asyncio.run(batch.read_telegram(client, self.pipeline, self.storage.connection, stats))
        return stats

    def outbox(self) -> list[tuple[str, str]]:
        return [(row[0], row[1][:40]) for row in self.storage.connection.execute("SELECT target, body FROM outbox")]

    def test_first_run_only_remembers_the_newest_message(self):
        client = FakeClient({-1001: [FakeMessage(-1001, 5, KOL_ASK)]})
        stats = self.run_once(client)
        self.assertEqual((stats.chats, stats.new_chats, stats.messages), (1, 1, 0))
        self.assertEqual(client.history_calls, [])
        self.assertEqual(self.outbox(), [])
        self.assertEqual(batch.load_cursors(self.storage.connection), {-1001: 5})
        self.assertIn("bootstrap", stats.notes)

    def test_new_messages_go_to_saved_messages_and_the_friend(self):
        client = FakeClient({-1001: [FakeMessage(-1001, 5, "old")], -1002: []})
        self.run_once(client)
        client.chats[-1001] += [
            FakeMessage(-1001, 6, KOL_ASK), FakeMessage(-1001, 7, GIG_ASK),
            FakeMessage(-1001, 8, KOL_ASK + " mine", out=True), FakeMessage(-1001, 9, "gm"),
        ]
        stats = self.run_once(client)
        self.assertEqual((stats.active_chats, stats.messages, stats.kol, stats.gigs), (1, 3, 1, 1))
        self.assertEqual(client.history_calls, [(-1001, 5)])
        targets = sorted(target for target, _ in self.outbox())
        self.assertEqual(targets, ["bot:111", "bot:222", "me"])
        self.assertEqual(batch.load_cursors(self.storage.connection)[-1001], 9)
        self.assertNotIn("bootstrap", stats.notes)
        # nothing new: no history request at all
        client.history_calls.clear()
        self.run_once(client)
        self.assertEqual(client.history_calls, [])

    def patient_run(self, client, failures: list[Exception], authorized: bool = True):
        """One run where the first GetDialogs calls fail with the given errors; returns (stats, waits)."""
        waits: list[float] = []
        real = client.iter_dialogs

        async def iter_dialogs(**kwargs):
            if failures:
                raise failures.pop(0)
            async for dialog in real(**kwargs):
                yield dialog

        async def yes():
            return authorized

        async def sleep(seconds):
            waits.append(seconds)

        client.iter_dialogs, client.is_connected, client.is_user_authorized = iter_dialogs, lambda: True, yes
        stats = batch.RunStats()
        with patch.object(batch.asyncio, "sleep", sleep):
            asyncio.run(batch.read_telegram_patiently(client, self.pipeline, self.storage.connection, stats))
        return stats, waits

    def test_a_short_telegram_outage_is_waited_out(self):
        outage = [ValueError("Request was unsuccessful 6 time(s)"), ConnectionError("lost")]
        stats, waits = self.patient_run(FakeClient({-1001: [FakeMessage(-1001, 5, KOL_ASK)]}), outage)
        self.assertEqual((stats.chats, waits), (1, [20, 40]))
        self.assertIn("telegram_retry=ValueError", stats.notes)

    def test_a_long_outage_and_other_errors_still_fail_the_run(self):
        client = FakeClient({-1001: [FakeMessage(-1001, 5, KOL_ASK)]})
        with self.assertRaises(ValueError):
            self.patient_run(client, [ValueError("Request was unsuccessful 6 time(s)")] * 9)
        other = [ValueError("our own bug")]
        with self.assertRaises(ValueError):
            self.patient_run(FakeClient({-1001: []}), other)
        with self.assertRaisesRegex(RuntimeError, "сессия"):
            self.patient_run(FakeClient({-1001: []}), [], authorized=False)

    def test_a_kol_offer_that_is_also_a_gig_reaches_the_friend_too(self):
        both = "Looking for a ghostwriter for my X account. 3 threads a week, $400/month. DM me"
        client = FakeClient({-1001: [FakeMessage(-1001, 5, "old")]})
        self.run_once(client)
        client.chats[-1001] += [FakeMessage(-1001, 6, both)]
        stats = self.run_once(client)
        self.assertEqual((stats.kol, stats.gigs), (1, 1))
        self.assertEqual(sorted(target for target, _ in self.outbox()), ["bot:111", "bot:222", "me"])
        # the same ask reposted in another chat: the friend does not get it twice
        client.chats[-1002] = [FakeMessage(-1002, 1, "old", age_min=1), FakeMessage(-1002, 2, both)]
        self.run_once(client)
        self.assertEqual(sum(target.startswith("bot:") for target, _ in self.outbox()), 2)

    def test_a_chat_joined_later_starts_from_its_newest_message(self):
        client = FakeClient({-1001: [FakeMessage(-1001, 1, "x")]})
        self.run_once(client)
        # joined now, its newest message is older than the previous read: nothing to send
        client.chats[-1003] = [FakeMessage(-1003, 40, KOL_ASK, age_min=600)]
        stats = self.run_once(client)
        self.assertEqual((stats.new_chats, stats.messages), (0, 0))  # not even reached by the scan
        self.assertEqual(self.outbox(), [])

    def test_the_scan_stops_at_chats_without_news_since_the_last_read(self):
        client = FakeClient({-1001: [FakeMessage(-1001, 5, "old", age_min=600)],
                             -1002: [FakeMessage(-1002, 9, "old", age_min=900)],
                             -1003: [FakeMessage(-1003, 3, "recent")]})
        self.run_once(client)
        client.scanned = 0
        client.chats[-1003].append(FakeMessage(-1003, 4, KOL_ASK))
        stats = self.run_once(client)
        self.assertEqual(client.scanned, 2)  # -1003, then -1001 (older than the last read): stop
        self.assertEqual((stats.messages, stats.kol, stats.chats), (1, 1, 3))

    def test_a_chat_seen_later_gives_only_messages_since_the_last_read(self):
        client = FakeClient({-1001: [FakeMessage(-1001, 1, "x")]})
        self.run_once(client)
        client.chats[-1004] = [FakeMessage(-1004, 7, KOL_ASK + " old", age_min=600),
                               FakeMessage(-1004, 8, KOL_ASK)]
        stats = self.run_once(client)
        self.assertEqual((stats.new_chats, stats.messages, stats.kol), (1, 1, 1))
        self.assertEqual(batch.load_cursors(self.storage.connection)[-1004], 8)

    def test_archived_groups_found_by_the_kol_scan_are_read(self):
        from offer_parser import kol_scan

        client = FakeClient({-1001: [FakeMessage(-1001, 5, "old")], -1009: [FakeMessage(-1009, 3, "old", age_min=1)]})
        client.archived = {-1009}
        self.run_once(client)
        client.chats[-1009].append(FakeMessage(-1009, 4, KOL_ASK))
        self.assertEqual(self.run_once(client).messages, 0)  # archived and not on the list: not read
        kol_scan.save_extra_chats(self.storage.connection, {-1009: "archived kol group"})
        client.chats[-1009].append(FakeMessage(-1009, 5, KOL_ASK + " again with another budget of 500 USDT"))
        stats = self.run_once(client)
        self.assertEqual(stats.messages, 3)  # every message of the last minutes, history untouched

    def test_kol_scan_report(self):
        from offer_parser.kol_scan import build_report

        chats = {-1: {"title": "A", "offers": {"x": "d", "y": "d"}}, -2: {"title": "B", "offers": {"z": "d"}}}
        text = build_report(chats, read={-1}, archived={-2}, added={-2: "B"}, days=14, checked=50)
        self.assertIn("групп с офферами 2", text)
        self.assertIn("Добавлены в чтение (были в архиве): 1", text)
        self.assertIn("B (архив) — 1", text)

    def test_health_report_counts_runs_and_streams(self):
        client = FakeClient({-1001: [FakeMessage(-1001, 5, "old")]})
        self.run_once(client)
        client.chats[-1001].append(FakeMessage(-1001, 6, KOL_ASK))
        stats = self.run_once(client)
        batch.record_run(self.storage.connection, datetime.now(timezone.utc), 30.0, stats)
        text = batch.build_health_report(
            self.storage.connection, firsay_enabled=False, x_enabled=False, gigs_enabled=True,
        )
        self.assertIn("Здоровье парсера", text)
        self.assertIn("найдено 1, в Избранное 1", text)
        self.assertIn("1 за сутки, упало 0", text)
        self.assertNotIn("Поиск в X", text)  # switched off on purpose: no line, no warning
        self.assertIn("всё работает", text)


class BatchHelpersTest(unittest.TestCase):
    def test_alert_on_the_second_failure_in_a_row_only(self):
        connection = sqlite3.connect(":memory:")
        batch.ensure_tables(connection)

        def run(ok: bool) -> None:
            batch.record_run(connection, datetime.now(timezone.utc), 1.0,
                             batch.RunStats(error="" if ok else "ValueError"))

        self.assertFalse(batch.should_alert(connection))  # no runs yet
        run(True)
        self.assertFalse(batch.should_alert(connection))  # the previous run was fine
        run(False)
        self.assertTrue(batch.should_alert(connection))   # one failure behind: this one is the second
        run(False)
        self.assertFalse(batch.should_alert(connection))  # already alerted

    def test_due(self):
        connection = sqlite3.connect(":memory:")
        batch.ensure_tables(connection)
        self.assertTrue(batch.due(connection, "k", 60, now=1000.0))
        batch.kv_set(connection, "k", "1000")
        self.assertFalse(batch.due(connection, "k", 60, now=1000.0 + 30 * 60))
        self.assertTrue(batch.due(connection, "k", 60, now=1000.0 + 59 * 60))

    def test_cookie_formats(self):
        from offer_parser.x_browser import parse_cookies

        header = parse_cookies("auth_token=aaa; ct0=bbb; lang=en")
        self.assertEqual({c["name"] for c in header}, {"auth_token", "ct0", "lang"})
        exported = parse_cookies('[{"name":"auth_token","value":"a","domain":".x.com"},'
                                 '{"name":"ct0","value":"b","domain":".x.com"},'
                                 '{"name":"sid","value":"c","domain":".google.com"}]')
        self.assertEqual({c["name"] for c in exported}, {"auth_token", "ct0"})
        with self.assertRaises(ValueError) as raised:
            parse_cookies("ct0=secretvalue")
        self.assertNotIn("secretvalue", str(raised.exception))
        self.assertIn("нашлось: ct0", str(raised.exception))
        devtools = parse_cookies("auth_token\taaa\t.x.com\t/\nct0\tbbb\t.x.com\t/")
        self.assertEqual({c["name"]: c["value"] for c in devtools}, {"auth_token": "aaa", "ct0": "bbb"})
        lines = parse_cookies("auth_token: aaa\nct0: bbb")
        self.assertEqual({c["name"]: c["value"] for c in lines}, {"auth_token": "aaa", "ct0": "bbb"})


class XRetryTest(unittest.TestCase):
    def test_retries_slow_down_after_the_first(self):
        self.assertEqual([batch.x_retry_minutes(n, 180) for n in range(1, 7)], [30, 180, 360, 720, 1440, 1440])

    def test_the_user_agent_names_the_real_chrome(self):
        from offer_parser.x_browser import user_agent

        self.assertIn("Chrome/140.0.0.0", user_agent("140.0.7339.16"))
        self.assertIn("Linux", user_agent("140.0.7339.16"))


if __name__ == "__main__":
    unittest.main()
