from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
os.environ.setdefault("OPENROUTER_API_KEY", "test")

import pull_notes  # noqa: E402
from config import Settings  # noqa: E402
from llm import StructuredPost  # noqa: E402
from vault import Vault  # noqa: E402
from x_enrich import XPost  # noqa: E402

CATEGORIES = ["AI", "Контент", "Другое", "Вакансии", "Twitter Intelligence"]


class FakeRemote:
    def __init__(self, jobs):
        self._jobs = jobs
        self.acks = []

    def jobs(self):
        return self._jobs

    def file(self, file_id):
        return b"\x89PNG" + file_id.encode()

    def ack(self, results):
        self.acks.extend(results)


class FakeLLM:
    def __init__(self):
        self.inputs = []

    async def structure(self, raw):
        self.inputs.append(raw)
        return StructuredPost(title="Hook Study (Разбор хука)", summary="Коротко.", body_md="## Суть\nТекст.",
                              category="Контент", suggested_tags=["x", "hooks"])


class PullTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.vault_path = Path(self.dir.name) / "vault"
        (self.vault_path / "00 Inbox").mkdir(parents=True)
        (self.vault_path / "Личное").mkdir()
        (self.vault_path / "Личное" / "мой.md").write_text("не трогать", encoding="utf-8")
        self.settings = Settings(
            bot_token="", openrouter_api_key="", openrouter_model="", vault_path=self.vault_path,
            inbox_folder="Telegram", attachments_folder="attachments", categories=CATEGORIES,
        )
        self.llm = FakeLLM()

    def tearDown(self):
        self.dir.cleanup()

    def puller(self, jobs, fetch_post=lambda url: None):
        remote = FakeRemote(jobs)
        puller = pull_notes.Puller(
            settings=self.settings, vault=Vault(self.settings), llm=self.llm, remote=remote,
            ledger=Path(self.dir.name) / "processed.txt", cache_path=Path(self.dir.name) / "done.json",
            fetch_post=fetch_post,
        )
        return puller, remote

    def run_once(self, puller):
        return asyncio.run(puller.run_once())

    def test_note_with_x_post_and_photo(self):
        post = XPost(url="https://x.com/alice/status/123", author="alice", text="The hook", published_at="",
                     metrics={"views": 1000, "likes": 50})
        puller, remote = self.puller([{"id": 5, "type": "note", "payload": {
            "text": "смотри https://x.com/alice/status/123", "media": [{"file_id": "AgACAgIAAxkB", "name": "photo_1.jpg"}],
            "source_url": None, "chat_title": None, "author": "Me",
        }}], fetch_post=lambda url: post)
        counts = self.run_once(puller)
        self.assertEqual(counts, {"note_done": 1})
        result = remote.acks[0]
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["category"], "Контент")
        self.assertEqual(result["source_url"], "https://x.com/alice/status/123")
        self.assertIn("Просмотры: 1000", self.llm.inputs[0])
        note = self.vault_path / "Telegram" / result["note_path"]
        self.assertTrue(note.exists())
        self.assertIn("![[../attachments/photo_1.jpg]]", note.read_text(encoding="utf-8"))
        self.assertIn("Сохранено в Obsidian", result["card"])

    def test_bare_link_that_cannot_be_fetched_is_not_saved(self):
        puller, remote = self.puller([{"id": 6, "type": "note", "payload": {"text": "https://x.com/a/status/9", "media": []}}])
        self.run_once(puller)
        self.assertEqual(remote.acks[0]["status"], "failed")
        self.assertIn("Не смог получить пост", remote.acks[0]["card"])
        self.assertFalse((self.vault_path / "Telegram" / "Контент").exists())

    def test_capture_is_merged_into_the_diary(self):
        puller, remote = self.puller([{"id": 7, "type": "capture", "payload": {
            "kind": "task", "text": "купить билеты", "created": "2026-12-06T20:00:00+03:00"}}])
        counts = self.run_once(puller)
        self.assertEqual(counts["merged"], 1)
        tasks = (self.vault_path / "00 Inbox" / "Задачи.md").read_text(encoding="utf-8")
        self.assertIn("- [ ] купить билеты ➕ 2026-12-06", tasks)
        self.assertEqual(remote.acks[0]["note_path"], "00 Inbox/Задачи.md")
        # the same job again (its report was lost) is answered from the cache, not merged twice
        puller._jobs = None
        again, remote2 = self.puller([{"id": 7, "type": "capture", "payload": {
            "kind": "task", "text": "купить билеты", "created": "2026-12-06T20:00:00+03:00"}}])
        self.run_once(again)
        self.assertEqual(remote2.acks[0]["status"], "done")
        self.assertEqual((self.vault_path / "00 Inbox" / "Задачи.md").read_text(encoding="utf-8").count("купить билеты"), 1)
        self.assertEqual((self.vault_path / "Личное" / "мой.md").read_text(encoding="utf-8"), "не трогать")

    def test_radar_item_without_ai_then_move_and_trash(self):
        item = {"id": "tg:-100:5", "kind": "offer", "title": "Looking for KOLs", "text": "Looking for KOLs",
                "full_text": "Looking for KOLs, paid campaign $500, DM @brand", "score": 8,
                "url": "https://t.me/jobs/5", "source": "Jobs", "niche": "Маркетинг"}
        puller, remote = self.puller([{"id": 8, "type": "radar", "payload": {"item_id": item["id"], "item": item}}])
        self.run_once(puller)
        saved = remote.acks[0]
        self.assertEqual(saved["status"], "done")
        self.assertEqual(self.llm.inputs, [])
        path = self.vault_path / "Telegram" / saved["note_path"]
        self.assertTrue(path.exists())

        move, remote = self.puller([{"id": 9, "type": "op", "note_path": saved["note_path"], "card": saved["card"],
                                     "category": saved["category"], "payload": {"action": "move", "category": "AI", "note_job": 8}}])
        self.run_once(move)
        moved = remote.acks[0]
        self.assertEqual(moved["status"], "done")
        self.assertTrue(moved["note_path"].startswith("AI/"))
        self.assertIn(f"<code>{moved['note_path']}</code>", moved["card"])
        self.assertIn("🧠 AI", moved["card"])

        trash, remote = self.puller([{"id": 10, "type": "op", "note_path": moved["note_path"],
                                      "payload": {"action": "trash", "note_job": 8}}])
        self.run_once(trash)
        self.assertEqual(remote.acks[0]["status"], "done")
        self.assertFalse((self.vault_path / "Telegram" / moved["note_path"]).exists())
        self.assertEqual(len(list((self.vault_path / ".trash").glob("*.md"))), 1)

    def test_op_refuses_paths_outside_the_telegram_folder(self):
        puller, remote = self.puller([{"id": 11, "type": "op", "note_path": "../Личное/мой.md",
                                       "payload": {"action": "trash", "note_job": 1}}])
        self.run_once(puller)
        self.assertEqual(remote.acks[0], {"id": 11, "status": "failed", "error": "missing"})
        self.assertTrue((self.vault_path / "Личное" / "мой.md").exists())


if __name__ == "__main__":
    unittest.main()
