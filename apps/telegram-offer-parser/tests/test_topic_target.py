import asyncio
from types import SimpleNamespace

import pytest

from offer_parser import kol_pipeline, outbox


class FakeClient:
    def __init__(self):
        self.calls = []

    async def send_message(self, target, body, **kwargs):
        self.calls.append((target, body, kwargs))


def test_topic_target_goes_to_the_thread():
    client = FakeClient()
    asyncio.run(outbox.send(client, "topic:-1001234567890:55", "hi"))
    assert client.calls == [(-1001234567890, "hi", {"link_preview": False, "reply_to": 55})]


def test_plain_target_is_unchanged():
    client = FakeClient()
    asyncio.run(outbox.send(client, "me", "hi"))
    assert client.calls == [("me", "hi", {"link_preview": False})]


def test_bad_topic_target_is_an_error():
    with pytest.raises(ValueError):
        outbox.parse_topic("topic:abc")


def test_kol_target_env_overrides_default(monkeypatch):
    settings = SimpleNamespace(notify_target="me")
    monkeypatch.delenv("KOL_NOTIFY_TARGET", raising=False)
    assert kol_pipeline.notify_target(settings) == "me"
    monkeypatch.setenv("KOL_NOTIFY_TARGET", "topic:-100:7")
    assert kol_pipeline.notify_target(settings) == "topic:-100:7"
