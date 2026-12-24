from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import patch
from pathlib import Path

from offer_parser import firsay_asks
from offer_parser.batch import RunStats, note_closed_asks, push_firsay_asks
from offer_parser.closed_cards import card, earlier_refs
from offer_parser.firsay_asks import AsksConfig, push_once
from offer_parser.firsay_scrub import scrub
from offer_parser.kol_offers import detect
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
        self.assertEqual(result.closed_refs, [closed[0]["ref"]])

    def test_owner_gets_the_number_and_the_link(self):
        self.save_both()
        cfg = replace(self.config, closed=True)
        with patch.object(firsay_asks.AsksConfig, "from_env", return_value=cfg), \
                patch.object(firsay_asks, "post_items", self.closed_post), \
                patch.object(firsay_asks.push_once, "__defaults__", (self.closed_post,)):
            stats = RunStats(mode="tg")
            refs = push_firsay_asks(self.db, Path(self.dir.name), stats)

        async def about(_client, username):
            self.assertEqual(username, "alice_bd")
            return "BD at Moonfrog, moonfrog.xyz"

        with patch("offer_parser.closed_cards.enqueue_cards.__defaults__", (about,)):
            for _ in range(2):  # a second run sends nothing again
                asyncio.run(note_closed_asks(None, self.storage, refs, "me", stats))
        bodies = [row["body"] for row in self.storage.outbox_due()]
        self.assertEqual(len(bodies), 1)
        for part in (f"#ask{refs[0]} ", "https://t.me/c/1234567890/2", "Secret Deals", "@alice_bd", "BD at Moonfrog", "moonfrog.xyz"):
            self.assertIn(part, bodies[0])
        self.assertNotIn("Вопрос автору", bodies[0])
        self.assertNotIn("Moonfrog", stats.line())

    def test_no_company_named_gives_the_owner_a_question_to_ask(self):
        row = {"id": 133, "chat_title": "Chat", "sender_name": "@steve", "text": "Kol series T DM me X", "matched_rules": "kol: any",
               "source_url": "https://t.me/c/1/2"}
        for about in ("", None, "just steve, dm @steve"):
            note = card(row, about)
            self.assertIn("Компания не названа", note)
            self.assertIn("Which project is it for?", note)
        self.assertIn("$FROG", card({**row, "text": "KOLs for $FROG, dm"}, ""))
        self.assertIn("без username", card({**row, "sender_name": "неизвестно"}, None))

    def test_bare_number_lines_sent_before_become_notes(self):
        self.save_both()
        ref = self.db.execute("SELECT id FROM offers WHERE source_url LIKE '%/c/%'").fetchone()[0]
        self.storage.enqueue_message(dedupe_key=f"firsay-closed:#{ref}", target="me", body=f"Firsay: просьбы\n#{ref} https://t.me/c/1234567890/2")
        self.assertEqual(earlier_refs(self.db), [ref])

    def test_personal_data_inside_the_text_stays_in_the_parser(self):
        text = ("Hey, Anna Petrova from Moonfrog ($FROG) here. We are looking for KOLs for our Solana token launch, "
                "10k+ followers, $200 per post. Write @anna_bd or t.me/moonfrog, moonfrog.xyz/kols, anna@moonfrog.xyz, "
                "WhatsApp +380 67 123 45 67, wallet 0x52908400098527886E0F7030069857D2E4169EE7. Анна Петрова, 王伟")
        hidden = ("anna", "petrova", "moonfrog", "frog", "t.me", ".xyz", "@", "380", "123", "0x", "анна", "петрова", "王", "whatsapp")
        row = {"id": 5, "source_url": "https://t.me/c/1234567890/5", "chat_title": "Secret Deals", "sender_name": "@anna_bd",
               "message_date": record(1).message_date if hasattr(record(1), "message_date") else "", "matched_rules": "kol: solana", "text": text}
        item = firsay_asks.to_closed_item(row)
        self.assertIsNotNone(item)
        for word in hidden:
            self.assertNotIn(word, item["text"].lower())
        for fact in ("looking for KOLs", "Solana token launch", "10k+ followers", "$200 per post"):
            self.assertIn(fact, item["text"])

    def test_names_no_rule_could_catch_do_not_pass(self):
        for text in ("we need KOLs, ask Bob Lee at Tigerfish Labs", "ask bob.lee or tiger_fish", "ищем инфлюенсеров, писать Маше Ивановой",
                     "BOB says we need KOLs", "call 0671234567 or 067-123-45-67", "Will and Max need KOLs", "code bob2026", "bob/tigerfish need kols", "ｂｏｂ needs KOLs"):
            clean = scrub(text).lower()
            for word in ("bob", "lee", "will", "max", "2026", "tiger", "fish", "labs", "маш", "иванов", "067", "ｂｏｂ"):
                self.assertNotIn(word, clean, text)

    def test_one_line_call_is_an_ask_and_a_creator_offering_himself_is_not(self):
        for text in ("Kol series T DM me  X", "KOLs hmu", "kol dm me", "нужны колы в лс"):
            self.assertTrue(detect(text).is_offer, text)
        for text in ("DM", "KOL here, DM me", "I'm a KOL dm me", "active kol dm", "KOL available, dm for collab", "any KOL? dm", "best kols, dm for price"):
            self.assertFalse(detect(text).is_offer, text)
        self.assertEqual(scrub("Kol series T DM me  X"), "Kol series T DM me X")


del Base
