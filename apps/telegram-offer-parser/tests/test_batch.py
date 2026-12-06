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
    def __init__(self, chat_id: int, message_id: int, text: str, out: bool = False):
        self.chat_id = chat_id
        self.id = message_id
        self.raw_text = text
        self.out = out
        self.date = datetime.now(timezone.utc) - timedelta(minutes=3)
        self.sender = SimpleNamespace(username="hirer")

    async def get_chat(self):
        return SimpleNamespace(username="kolgigs")

    async def get_sender(self):
        return self.sender


class FakeClient:
    def __init__(self, chats: dict[int, list[FakeMessage]]):
        self.chats = chats
        self.history_calls: list[tuple[int, int]] = []

    def dialog(self, chat_id: int):
        top = max((m.id for m in self.chats[chat_id]), default=0)
        return SimpleNamespace(
            id=chat_id, name=f"chat {chat_id}", is_group=True, is_channel=False,
            dialog=SimpleNamespace(top_message=top), input_entity=chat_id,
        )

    async def iter_dialogs(self, **_kwargs):
        for chat_id in self.chats:
            yield self.dialog(chat_id)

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

    def test_a_chat_joined_later_starts_from_its_newest_message(self):
        client = FakeClient({-1001: [FakeMessage(-1001, 1, "x")]})
        self.run_once(client)
        client.chats[-1003] = [FakeMessage(-1003, 40, KOL_ASK)]
        stats = self.run_once(client)
        self.assertEqual((stats.new_chats, stats.messages), (1, 0))
        self.assertEqual(self.outbox(), [])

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


class BatchHelpersTest(unittest.TestCase):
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
        with self.assertRaises(ValueError):
            parse_cookies("ct0=only")


if __name__ == "__main__":
    unittest.main()
