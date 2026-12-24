from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

from offer_parser.asks_backfill import collect
from offer_parser.firsay_asks import closed_since
from offer_parser.storage import Storage

NOW = datetime.now(timezone.utc)


def message(chat_id, number, text, *, days=1, username=None, **chat):
    group = NS(username=username, title="Secret Deals", megagroup=True, broadcast=False, **chat)
    return NS(chat_id=chat_id, id=number, message=text, date=NOW - timedelta(days=days), out=False, chat=group, sender=NS(username="alice_bd"))


class FakeClient:
    def __init__(self, messages):
        self.messages = messages

    def iter_messages(self, _chat, search, limit):
        async def walk():
            for item in self.messages:
                if search in item.message.lower():
                    yield item
        return walk()


class BackfillTest(unittest.TestCase):
    def test_only_groups_the_parser_reads_and_only_the_last_days(self):
        private = message(77, 9, "Kol needed for launch, DM me")
        private.chat = NS(first_name="Bob", username="bob")
        client = FakeClient([
            message(-1001234567890, 1, "Kol series T DM me  X"),
            message(-1001234567890, 2, "KOL here, DM me"),
            message(-1009999999999, 3, "Looking for KOLs for our Solana token launch"),
            private,
            message(-1001234567890, 4, "Looking for KOLs for our Base token launch", days=9),
        ])
        with tempfile.TemporaryDirectory() as folder:
            storage = Storage(Path(folder) / "p.db")
            count = asyncio.run(collect(client, storage, {-1001234567890, 77}, 7))
            items = closed_since(storage.connection, 7)
            storage.close()
        self.assertEqual((count["checked"], count["asks"], count["new"], count["closed"]), (2, 1, 1, 1))
        self.assertEqual([item["text"] for item in items], ["Kol series T DM me X"])


if __name__ == "__main__":
    unittest.main()
