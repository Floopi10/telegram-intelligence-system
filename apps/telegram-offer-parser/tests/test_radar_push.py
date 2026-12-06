from __future__ import annotations

import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from offer_parser import radar_push, x_radar
from offer_parser.batch import ensure_tables
from offer_parser.storage import OfferRecord, Storage

NOW = datetime.now(timezone.utc)


def record(message_id: int, text: str = "Looking for KOLs, paid campaign $500, DM") -> OfferRecord:
    return OfferRecord(
        chat_id=-100, message_id=message_id, chat_title="Jobs", sender_id=1, sender_name="A",
        message_date=NOW, text=text, score=8, matched_rules="kol", compensation="$500",
        source_url=f"https://t.me/jobs/{message_id}",
    )


class RadarTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.dir.name) / "parser.db")
        self.db = self.storage.connection
        ensure_tables(self.db)
        x_radar.ensure_table(self.db)
        env = {"RADAR_URL": "https://radar.example", "RADAR_INGEST_TOKEN": "t"}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.storage.close()
        self.dir.cleanup()

    def test_links_from_text_entities_and_preview(self):
        message = SimpleNamespace(
            id=7, raw_text="look https://twitter.com/Alice/status/12345678 and https://x.com/i/status/99999",
            entities=[SimpleNamespace(url="https://x.com/bob/status/22222222?s=20"), SimpleNamespace()],
            media=SimpleNamespace(webpage=SimpleNamespace(url="https://fxtwitter.com/alice/status/12345678")),
        )
        self.assertEqual(x_radar.note_message(self.db, -100, message, "Chat"), 3)
        self.assertEqual(x_radar.note_message(self.db, -100, message, "Chat"), 0)
        urls = {row[0] for row in self.db.execute("SELECT url FROM x_radar")}
        self.assertEqual(urls, {"https://x.com/Alice/status/12345678", "https://x.com/bob/status/22222222",
                                "https://x.com/alice/status/12345678"})

    def test_offers_and_gigs_are_pushed_once(self):
        self.storage.save_unique(record(1), "offer")
        self.storage.save_unique(record(2, "Ghostwriter needed for X threads, $40 per thread"), "gig")
        self.storage.save_unique(record(3, "random knowledge"), "knowledge")
        sent = []
        result = radar_push.push(self.db, post=lambda url, token, payload: sent.append(payload) or {"ok": True})
        self.assertEqual(result, "radar_sent=1")  # gigs stay out unless RADAR_KINDS asks for them
        self.assertEqual([item["kind"] for item in sent[0]["items"]], ["offer"])
        self.assertIn("day_stats", sent[0])
        self.assertEqual(sent[0]["items"][0]["id"], "tg:-100:1")
        sent.clear()
        self.assertEqual(radar_push.push(self.db, post=lambda *a: sent.append(a[2]) or {}), "radar_sent=0")
        self.assertEqual(sent[0]["items"], [])

    def test_gigs_on_request(self):
        self.storage.save_unique(record(2, "Ghostwriter needed for X threads, $40 per thread"), "gig")
        sent = []
        with mock.patch.dict(os.environ, {"RADAR_KINDS": "offer,gig"}):
            radar_push.push(self.db, post=lambda *a: sent.append(a[2]) or {})
        self.assertEqual([item["kind"] for item in sent[0]["items"]], ["vacancy"])

    def test_failed_push_keeps_items_queued(self):
        self.storage.save_unique(record(1), "offer")

        def broken(*_):
            raise OSError("down")

        self.assertEqual(radar_push.push(self.db, post=broken), "radar_error=OSError")
        sent = []
        radar_push.push(self.db, post=lambda *a: sent.append(a[2]) or {})
        self.assertEqual(len(sent[0]["items"]), 1)

    def test_metrics_gate_and_push(self):
        now = time.time()
        for index in range(30):
            self.db.execute("INSERT INTO x_radar (url, chat_id, message_id, seen_at) VALUES (?, -1, ?, ?)",
                            (f"https://x.com/u{index}/status/{1000 + index}", index, now - 3600))
        posts = {f"https://x.com/u{i}/status/{1000 + i}": {
            "author": f"u{i}", "text": f"Post {i}\nmore", "published_at": now - 7200,
            "views": 50 * (i + 1), "likes": i, "reposts": 0, "replies": 0, "bookmarks": 0,
        } for i in range(30)}
        posts["https://x.com/u29/status/1029"].update(views=20_000, likes=900)
        posts["https://x.com/u3/status/1003"] = None  # deleted
        with mock.patch.dict(os.environ, {"X_RADAR_NEW_PER_RUN": "100"}):
            counts = x_radar.refresh(self.db, fetcher=lambda url: posts[url], now=now)
        self.assertEqual(counts["gone"], 1)
        self.assertEqual(counts["fetched"], 29)
        self.assertGreaterEqual(counts["radar"], 1)
        winner = self.db.execute("SELECT tier, score FROM x_radar WHERE url = 'https://x.com/u29/status/1029'").fetchone()
        self.assertEqual(tuple(winner), ("winner", 10))
        small = self.db.execute("SELECT tier FROM x_radar WHERE url = 'https://x.com/u0/status/1000'").fetchone()
        self.assertIsNone(small[0])

        sent = []
        radar_push.push(self.db, post=lambda *a: sent.append(a[2]) or {})
        x_items = [item for item in sent[0]["items"] if item["kind"] == "twitter"]
        self.assertTrue(any(item["id"] == "x:https://x.com/u29/status/1029" for item in x_items))
        self.assertEqual(x_items[0]["metrics"]["views"] >= 500, True)
        # nothing changed: nothing is pushed again, and a re-rank alone does not re-queue posts
        x_radar.rank(self.db, now + 60)
        sent.clear()
        radar_push.push(self.db, post=lambda *a: sent.append(a[2]) or {})
        self.assertEqual([i for i in sent[0]["items"] if i["kind"] == "twitter"], [])

    def test_fetch_errors_stop_after_three(self):
        now = time.time()
        for index in range(6):
            self.db.execute("INSERT INTO x_radar (url, chat_id, message_id, seen_at) VALUES (?, -1, ?, ?)",
                            (f"https://x.com/u/status/{5000 + index}", index, now))
        calls = []

        def failing(url):
            calls.append(url)
            raise x_radar.FetchError("HTTP 500")

        counts = x_radar.refresh(self.db, fetcher=failing, now=now)
        self.assertEqual((len(calls), counts["errors"]), (3, 3))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM x_radar WHERE status = 'new'").fetchone()[0], 6)


if __name__ == "__main__":
    unittest.main()
