import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from offer_parser import kol_pipeline, outbox


class FakeClient:
    def __init__(self):
        self.calls = []

    async def send_message(self, target, body, **kwargs):
        self.calls.append((target, body, kwargs))


class TopicTargetTest(unittest.TestCase):
    def test_topic_target_goes_to_the_thread(self):
        client = FakeClient()
        asyncio.run(outbox.send(client, "topic:-1001234567890:55", "hi"))
        self.assertEqual(client.calls, [(-1001234567890, "hi", {"link_preview": False, "reply_to": 55})])

    def test_plain_target_is_unchanged(self):
        client = FakeClient()
        asyncio.run(outbox.send(client, "me", "hi"))
        self.assertEqual(client.calls, [("me", "hi", {"link_preview": False})])

    def test_bad_topic_target_is_an_error(self):
        with self.assertRaises(ValueError):
            outbox.parse_topic("topic:abc")

    def test_kol_target_env_overrides_default(self):
        settings = SimpleNamespace(notify_target="me")
        with patch.dict(os.environ):
            os.environ.pop("KOL_NOTIFY_TARGET", None)
            self.assertEqual(kol_pipeline.notify_target(settings), "me")
            os.environ["KOL_NOTIFY_TARGET"] = "topic:-100:7"
            self.assertEqual(kol_pipeline.notify_target(settings), "topic:-100:7")


if __name__ == "__main__":
    unittest.main()
