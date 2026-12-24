"""One-off: asks of the last week that the normal runs passed by go to Firsay.

The five-minute runs only look at new messages, so a rule added today (one-line calls, closed groups)
never sees yesterday's asks. This searches the groups the parser already reads (never private dialogs,
channels, skipped or unread chats) for KOL words, keeps the asks as usual and sends them. The owner gets no
alert per ask, only the "#number link" list of what Firsay took. Prints counts only.

  python -m offer_parser.asks_backfill [--days 7]
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# What the other asks name; Telegram's search matches whole words and their beginnings.
NEED_WORDS = (
    "market maker", "market making", "listing", "audit", "auditor", "marketing", "marketer", "investor", "investors",
    "looking for partners", "partnership", "designer", "video editor", "developer", "looking for dev", "need dev", "business development",
    "маркетолог", "маркетмейкер", "листинг", "аудит", "дизайнер", "разработчик", "инвестор",
)
LOGGER = logging.getLogger("offer_parser.asks_backfill")


def record_of(message, offer, need: str = ""):
    from telethon.utils import get_display_name

    from .kol_pipeline import message_url
    from .storage import OfferRecord

    author = str(getattr(getattr(message, "sender", None), "username", "") or "")
    return OfferRecord(
        chat_id=message.chat_id, message_id=message.id, chat_title=get_display_name(message.chat) or str(message.chat_id),
        sender_id=None, sender_name=f"@{author}" if author else "неизвестно", message_date=message.date.astimezone(timezone.utc),
        text=message.message, score=offer.score, matched_rules=f"need: {need}" if need else "kol: " + ", ".join(offer.niches or ("any",)),
        compensation=offer.pay, source_url=message_url(message.chat_id, getattr(message.chat, "username", None), message.id),
    )


async def collect(client, storage, allowed: set[int], days: int) -> dict[str, int]:
    from telethon.errors import FloodWaitError

    from .kol_offers import detect
    from .kol_scan import KEYWORDS, is_group
    from .need_asks import ITEM_KIND, need_kind

    since = datetime.now(timezone.utc) - timedelta(days=days)
    seen: set[tuple[int, int]] = set()
    count = {"checked": 0, "asks": 0, "new": 0, "closed": 0}
    for keyword in (*KEYWORDS, *NEED_WORDS):
        for _ in range(2):
            try:
                async for message in client.iter_messages(None, search=keyword, limit=None):
                    if message.date < since:
                        break
                    key = (message.chat_id, message.id)
                    if key in seen or message.chat_id not in allowed or not message.message or message.out or not is_group(message.chat):
                        continue
                    seen.add(key)
                    count["checked"] += 1
                    offer = detect(message.message)
                    need = "" if offer.is_offer else need_kind(message.message)
                    if not offer.is_offer and not need:
                        # why a message with a KOL word is no ask: a number per reason, no text
                        count[f"no_{offer.reason}"] = count.get(f"no_{offer.reason}", 0) + 1
                        continue
                    record = record_of(message, offer, need)
                    if need:
                        count[f"need_{need}"] = count.get(f"need_{need}", 0) + 1
                    count["asks"] += 1
                    count["closed"] += int(str(record.source_url or "").startswith("https://t.me/c/"))
                    saved, _reason = storage.save_unique(record, ITEM_KIND if need else "offer")
                    count["new"] += int(bool(saved))
                break
            except FloodWaitError as error:
                if error.seconds > 120:
                    count["flood"] = error.seconds
                    return count
                await asyncio.sleep(error.seconds + 1)
    return count


async def run(days: int) -> str:
    from .batch import _ids_env, drain, ensure_tables, load_cursors, make_client, make_settings
    from .firsay_asks import BATCH, AsksConfig, closed_links, closed_since, post_items, push_once
    from .kol_scan import extra_chats
    from .storage import Storage

    settings = make_settings()
    storage = Storage(settings.database_path)
    connection = storage.connection
    ensure_tables(connection)
    client = make_client(settings)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("сессия Telegram недействительна")
        allowed = (set(load_cursors(connection)) | set(extra_chats(connection))) - _ids_env("PARSER_SKIP_CHATS")
        count = await collect(client, storage, allowed, days)
        config = AsksConfig.from_env(settings.database_path.parent)
        added, links, sent = 0, [], 0
        if config is not None:
            # the public ones, and what is behind the cursor anyway
            first = push_once(connection, config)
            added, links, sent = first.added, first.closed_links, first.sent
            if config.closed:
                items = closed_since(connection, days)
                for start in range(0, len(items), BATCH):
                    answer = post_items(config, items[start:start + BATCH])
                    if not isinstance(answer, dict) or not answer.get("ok"):
                        raise ValueError("Firsay did not accept the asks")
                    sent += len(items[start:start + BATCH])
                    added += int(answer.get("added") or 0)
                    links += closed_links(connection, answer.get("refs") or [])
        for start in range(0, len(links), 30):
            lines = links[start:start + 30]
            storage.enqueue_message(dedupe_key=f"firsay-closed:{lines[0].split()[0]}", target=settings.notify_target,
                                    body="Firsay: просьбы из закрытых групп\n" + "\n".join(lines))
        await drain(client, storage)
        numbers = " ".join(f"{name}={value}" for name, value in count.items())
        return f"ASKS_BACKFILL chats={len(allowed)} {numbers} sent={sent} added={added} closed_added={len(links)}"
    finally:
        try:
            await client.disconnect()
        finally:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            storage.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Asks of the last days to Firsay")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args(argv)
    from dotenv import load_dotenv

    from .batch import setup_logging
    from .config import PROJECT_DIR

    load_dotenv(PROJECT_DIR / ".env")
    setup_logging(Path(os.getenv("PARSER_LOG", str(PROJECT_DIR / "data" / "run.log"))))
    try:
        print(asyncio.run(run(args.days)))
    except Exception as exc:
        LOGGER.exception("Добор просьб упал")
        print(f"ASKS_BACKFILL error={type(exc).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
