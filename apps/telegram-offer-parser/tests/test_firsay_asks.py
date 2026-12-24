from __future__ import annotations

import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from offer_parser import firsay_asks
from offer_parser.batch import FIRSAY_ASKS_KEY, RunStats, ensure_tables, kv_get, push_firsay_asks
from offer_parser.firsay_asks import AsksConfig, ask_kind, is_public_url, push_once, sender_username, to_item
from offer_parser.firsay_feed import read_cursor
from offer_parser.storage import OfferRecord, Storage

NOW = datetime.now(timezone.utc)
OK = {"ok": True, "received": 1, "added": 1, "skipped": 0}


def record(
    message_id: int, *, url: str | None = "", sender: str = "@alice_bd", title: str = "KOL Deals",
    rules: str = "kol: Web3/CT", text: str = "", date: datetime = NOW,
) -> OfferRecord:
    return OfferRecord(
        chat_id=-1001, message_id=message_id, chat_title=title, sender_id=None, sender_name=sender,
        message_date=date, score=8, matched_rules=rules, compensation="$500",
        text=text or f"Looking for crypto KOLs for launch number {message_id * 7919}, $500 per post, DM me.",
        source_url=f"https://t.me/koldeals/{message_id}" if url == "" else url,
    )


def config(directory: str) -> AsksConfig:
    return AsksConfig(url="https://firsay.test/api/asks", token="t" * 40, interval_s=3600,
                      cursor_path=Path(directory) / "firsay_asks_cursor.txt")


class RulesTest(unittest.TestCase):
    def test_public_and_private_links(self):
        self.assertTrue(is_public_url("https://t.me/koldeals/42"))
        for url in ("https://t.me/c/1234567890/7", "https://t.me/c/7", "https://t.me/abc/1", "https://t.me/koldeals",
                    "http://t.me/koldeals/1", "https://x.com/koldeals/1", "https://t.me/koldeals/1?x=1", "", None):
            self.assertFalse(is_public_url(url), url)

    def test_sender_username(self):
        self.assertEqual(sender_username("@alice_bd"), "alice_bd")
        for name in ("неизвестно", "Alice Smith", "@abc", "@" + "a" * 33, "alice_bd", "", None):
            self.assertEqual(sender_username(name), "", name)

    def test_kind_mapping(self):
        cases = {
            "kol: Web3/CT, AI": "kols",
            "kol: any": "kols",
            "looking for kol, paid collab, budget": "kols",
            "ищем инфлюенсеров, оплата": "kols",
            "looking for ambassadors, web3": "marketing",
            "hiring a moderator, remote": "marketing",
            "community manager, hiring": "marketing",
            "content creator, hiring, crypto": "creative",
            "paid partnership, budget": "partners",
            "платное сотрудничество": "partners",
            "grants program, web3": "builders",
            "hiring, budget, crypto": "kols",
            "": "kols",
        }
        for rules, kind in cases.items():
            self.assertEqual(ask_kind(rules), kind, rules)

    def test_item_shape(self):
        row = {"chat_title": "KOL Deals", "sender_name": "@alice_bd", "matched_rules": "kol: AI",
               "message_date": "2026-12-09T10:00:00+00:00", "source_url": "https://t.me/koldeals/5",
               "text": "  Looking for AI KOLs, $300 per post, DM me.  "}
        item = to_item(row, datetime(2026, 12, 9, 12, tzinfo=timezone.utc))
        self.assertEqual(item, {
            "kind": "kols", "username": "alice_bd", "name": "alice_bd",
            "text": "Looking for AI KOLs, $300 per post, DM me.", "url": "https://t.me/koldeals/5",
            "publishedAt": "2026-12-09T10:00:00Z",
        })
        self.assertIsNone(to_item({**row, "text": "Need KOLs, DM"}))
        self.assertIsNone(to_item(row, datetime(2027, 1, 20, tzinfo=timezone.utc)))


class ConfigTest(unittest.TestCase):
    def test_off_without_token_or_with_the_switch(self):
        with patch.dict("os.environ", {"FIRSAY_FEED_TOKEN": "", "FIRSAY_ASKS_PUSH": "1"}):
            self.assertIsNone(AsksConfig.from_env(Path(".")))
        with patch.dict("os.environ", {"FIRSAY_FEED_TOKEN": "x" * 40, "FIRSAY_ASKS_PUSH": "0"}):
            self.assertIsNone(AsksConfig.from_env(Path(".")))

    def test_on_by_default_with_the_token(self):
        env = {"FIRSAY_FEED_TOKEN": "x" * 40, "FIRSAY_ASKS_PUSH": "", "FIRSAY_ASKS_URL": "",
               "FIRSAY_ASKS_INTERVAL_MIN": ""}
        with patch.dict("os.environ", env):
            cfg = AsksConfig.from_env(Path("data"))
        self.assertEqual((cfg.url, cfg.interval_s), ("https://firsay.io/api/asks", 3600))
        self.assertEqual(cfg.cursor_path, Path("data") / "firsay_asks_cursor.txt")


class PushTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.dir.name) / "parser.db")
        self.db = self.storage.connection
        ensure_tables(self.db)
        self.config = config(self.dir.name)
        self.calls: list[list[dict]] = []

    def tearDown(self):
        self.storage.close()
        self.dir.cleanup()

    def post(self, cfg, items):
        self.calls.append(items)
        return {"ok": True, "received": len(items), "added": len(items), "skipped": 0}

    def cursor(self) -> str:
        return read_cursor(self.config.cursor_path)

    def last_id(self) -> int:
        return int(self.db.execute("SELECT MAX(id) FROM offers").fetchone()[0])

    def test_only_public_offers_with_a_username_are_sent(self):
        self.storage.save(record(1), "offer")
        self.storage.save(record(2, url="https://t.me/c/1234567890/2"), "offer")
        self.storage.save(record(3, url=None), "offer")
        self.storage.save(record(4, sender="неизвестно"), "offer")
        self.storage.save(record(5, sender="Alice Smith"), "offer")
        self.storage.save(record(6, title="Firsay · Web3 Jobs"), "offer")
        self.storage.save(record(7, text="Need KOLs, DM"), "offer")
        self.storage.save(record(8, date=NOW - timedelta(days=45)), "offer")
        self.storage.save(record(9), "gig")
        self.storage.save(record(10), "knowledge")
        self.storage.save(record(11, rules="looking for ambassadors, web3"), "offer")
        result = push_once(self.db, self.config, self.post)
        self.assertEqual((result.sent, result.added), (2, 2))
        self.assertEqual([[item["url"] for item in call] for call in self.calls],
                         [["https://t.me/koldeals/1", "https://t.me/koldeals/11"]])
        self.assertEqual([item["kind"] for item in self.calls[0]], ["kols", "marketing"])
        self.assertEqual({item["username"] for item in self.calls[0]}, {"alice_bd"})
        self.assertNotIn("t.me/c/", str(self.calls))

    def test_nothing_is_sent_twice(self):
        self.storage.save(record(1), "offer")
        push_once(self.db, self.config, self.post)
        self.assertEqual(self.cursor(), str(self.last_id()))
        self.assertEqual(push_once(self.db, self.config, self.post).sent, 0)
        self.storage.save(record(2), "offer")
        push_once(self.db, self.config, self.post)
        self.assertEqual([[item["url"] for item in call] for call in self.calls],
                         [["https://t.me/koldeals/1"], ["https://t.me/koldeals/2"]])

    def test_a_failed_call_keeps_the_cursor(self):
        self.storage.save(record(1), "offer")
        self.config.cursor_path.write_text("0", encoding="utf-8")

        def fail(cfg, items):
            raise urllib.error.HTTPError(cfg.url, 500, "error", None, None)

        with self.assertRaises(urllib.error.HTTPError):
            push_once(self.db, self.config, fail)
        self.assertEqual(self.cursor(), "0")
        with self.assertRaises(ValueError):
            push_once(self.db, self.config, lambda cfg, items: {"ok": False, "error": "unauthorized"})
        self.assertEqual(self.cursor(), "0")
        self.assertEqual(push_once(self.db, self.config, self.post).sent, 1)

    def test_a_failure_in_the_second_call_keeps_the_first_one_done(self):
        for number in range(1, 151):
            self.storage.save(record(number), "offer")
        seen = []

        def flaky(cfg, items):
            if seen:
                raise TimeoutError
            seen.append(len(items))
            return OK

        with self.assertRaises(TimeoutError):
            push_once(self.db, self.config, flaky)
        self.assertEqual((seen, self.cursor()), ([100], "100"))
        push_once(self.db, self.config, self.post)
        self.assertEqual([len(call) for call in self.calls], [50])
        self.assertEqual(self.calls[0][0]["url"], "https://t.me/koldeals/101")

    def test_one_run_stops_at_the_call_limit(self):
        for number in range(1, 8):
            self.storage.save(record(number), "offer")
        with patch.object(firsay_asks, "BATCH", 2), patch.object(firsay_asks, "MAX_CALLS", 2):
            self.assertEqual(push_once(self.db, self.config, self.post).sent, 4)
            self.assertEqual(self.cursor(), "4")
            self.assertEqual(push_once(self.db, self.config, self.post).sent, 3)
        self.assertEqual(self.cursor(), "7")

    def test_filtered_rows_move_the_cursor_too(self):
        self.storage.save(record(1, url="https://t.me/c/1234567890/1"), "offer")
        self.assertEqual(push_once(self.db, self.config, self.post).sent, 0)
        self.assertEqual((self.calls, self.cursor()), ([], str(self.last_id())))

    def test_the_first_push_takes_the_last_week_only(self):
        self.storage.save(record(1), "offer")
        self.storage.save(record(2), "offer")
        self.db.execute("UPDATE offers SET created_at = datetime('now', '-9 days') WHERE message_id = 1")
        self.db.commit()
        push_once(self.db, self.config, self.post)
        self.assertEqual([item["url"] for item in self.calls[0]], ["https://t.me/koldeals/2"])

    def test_request_carries_the_token_and_the_items(self):
        seen = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"ok": true, "received": 1, "added": 1, "skipped": 0}'

        def urlopen(request, timeout):
            seen.update(url=request.full_url, method=request.get_method(), body=request.data,
                        auth=request.get_header("Authorization"))
            return Response()

        self.storage.save(record(1), "offer")
        with patch("offer_parser.firsay_asks.urllib.request.urlopen", urlopen):
            result = push_once(self.db, self.config)
        self.assertEqual((result.sent, result.added), (1, 1))
        self.assertEqual((seen["url"], seen["method"], seen["auth"]),
                         ("https://firsay.test/api/asks", "POST", "Bearer " + "t" * 40))
        self.assertIn(b'"items"', seen["body"])


class BatchHookTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.dir.name) / "parser.db")
        self.db = self.storage.connection
        ensure_tables(self.db)
        self.storage.save(record(1), "offer")

    def tearDown(self):
        self.storage.close()
        self.dir.cleanup()

    def run_hook(self, env: dict, post) -> RunStats:
        stats = RunStats()
        with patch.dict("os.environ", {"FIRSAY_ASKS_PUSH": "", **env}), patch.object(firsay_asks, "post_items", post):
            with patch.object(firsay_asks.push_once, "__defaults__", (post,)):
                push_firsay_asks(self.db, Path(self.dir.name), stats)
        return stats

    def test_off_without_token_and_with_the_switch(self):
        calls = []
        post = lambda cfg, items: calls.append(items) or OK
        self.assertEqual(self.run_hook({"FIRSAY_FEED_TOKEN": ""}, post).notes, [])
        self.assertEqual(self.run_hook({"FIRSAY_FEED_TOKEN": "x" * 40, "FIRSAY_ASKS_PUSH": "0"}, post).notes, [])
        self.assertEqual(calls, [])
        self.assertIsNone(kv_get(self.db, FIRSAY_ASKS_KEY))

    def test_runs_once_an_hour_and_reports_counts_only(self):
        calls = []
        post = lambda cfg, items: calls.append(items) or OK
        env = {"FIRSAY_FEED_TOKEN": "x" * 40}
        self.assertEqual(self.run_hook(env, post).notes, ["asks_sent=1 asks_added=1"])
        self.storage.save(record(2), "offer")
        self.assertEqual(self.run_hook(env, post).notes, [])
        self.assertEqual(len(calls), 1)
        self.db.execute("UPDATE batch_kv SET value = ? WHERE key = ?", (str(time.time() - 3700), FIRSAY_ASKS_KEY))
        self.assertEqual(self.run_hook(env, post).notes, ["asks_sent=1 asks_added=1"])

    def test_a_failure_does_not_stop_the_run(self):
        def fail(cfg, items):
            raise TimeoutError

        stats = self.run_hook({"FIRSAY_FEED_TOKEN": "x" * 40}, fail)
        self.assertEqual(stats.notes, ["asks_error=TimeoutError"])
        self.assertEqual(read_cursor(Path(self.dir.name) / "firsay_asks_cursor.txt"), "")

    def test_an_http_failure_shows_its_status(self):
        def fail(cfg, items):
            raise urllib.error.HTTPError(cfg.url, 401, "unauthorized", None, None)

        self.assertEqual(self.run_hook({"FIRSAY_FEED_TOKEN": "x" * 40}, fail).notes, ["asks_error=HTTP401"])


if __name__ == "__main__":
    unittest.main()
