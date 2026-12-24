from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch
from pathlib import Path

from offer_parser import firsay_asks
from offer_parser.batch import RunStats, push_firsay_asks
from offer_parser.firsay_asks import AsksConfig, push_once
from test_firsay_asks import PushTest as Base, record


class ClosedAsksTest(Base):
    def closed_post(self, cfg, items):
        self.calls.append(items)
        return {"ok": True, "added": len(items), "skipped": 0, "refs": [i["ref"] for i in items if i.get("closed")]}

    def save_both(self):
        self.storage.save(record(1), "offer")
        self.storage.save(record(2, url="https://t.me/c/1234567890/2", title="Secret Deals"), "offer")

    def test_switch_is_off_by_default(self):
        with patch.dict("os.environ", {"FIRSAY_FEED_TOKEN": "x" * 40, "FIRSAY_ASKS_CLOSED": ""}):
            self.assertFalse(AsksConfig.from_env(Path(".")).closed)

    def test_closed_ask_names_nobody(self):
        self.save_both()
        result = push_once(self.db, replace(self.config, closed=True), self.closed_post)
        closed = [item for item in self.calls[0] if item.get("closed")]
        self.assertEqual(len(closed), 1)
        self.assertEqual(set(closed[0]), {"closed", "ref", "kind", "text", "publishedAt"})
        for hidden in ("t.me/c/", "Secret Deals", "alice_bd"):
            self.assertNotIn(hidden, str(closed))
        self.assertEqual(result.closed_links, [f"#{closed[0]['ref']} https://t.me/c/1234567890/2"])

    def test_owner_gets_the_number_and_the_link(self):
        self.save_both()
        cfg = replace(self.config, closed=True)
        with patch.object(firsay_asks.AsksConfig, "from_env", return_value=cfg), \
                patch.object(firsay_asks, "post_items", self.closed_post), \
                patch.object(firsay_asks.push_once, "__defaults__", (self.closed_post,)):
            push_firsay_asks(self.db, Path(self.dir.name), RunStats(mode="tg"), self.storage, "me")
        bodies = [row["body"] for row in self.storage.outbox_due()]
        self.assertEqual(len(bodies), 1)
        self.assertIn("https://t.me/c/1234567890/2", bodies[0])


del Base
