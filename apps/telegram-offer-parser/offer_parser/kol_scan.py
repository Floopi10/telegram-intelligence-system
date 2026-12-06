"""Every two weeks: which groups of the account had KOL offers, and which of them the parser misses.

The batch run reads every non-archived group and channel, so the groups it can miss are the
archived ones (and those in PARSER_SKIP_CHATS). Telegram's global search covers all chats of the
account, archive included: a few keyword searches over the last --days days, each hit through the
KOL filter, show every group with real offers. Archived groups with at least --min-offers offers
are added to the batch run's reading list (batch_kv "kol_extra_chats"), and a summary goes to
Saved Messages.

  python -m offer_parser.kol_scan [--days 14] [--min-offers 1] [--no-add]

Like the batch run it prints only counts: the Actions log of the public repository shows no names.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOGGER = logging.getLogger("offer_parser.kol_scan")
EXTRA_KEY = "kol_extra_chats"
KEYWORDS = (
    "kol", "kols", "creator", "creators", "influencer", "influencers", "ambassador", "ambassadors",
    "shillers", "callers", "paid post", "per post",
    "креатор", "креаторы", "креаторов", "блогер", "блогеры", "блогеров", "инфлюенсер", "амбассадор", "колов",
)


def is_group(chat) -> bool:
    """Groups and supergroups only: global search also returns private dialogs, bots and channels."""
    if chat is None or hasattr(chat, "first_name") or getattr(chat, "bot", False):
        return False
    if getattr(chat, "broadcast", False) and not getattr(chat, "megagroup", False):
        return False
    return True


def extra_chats(connection) -> dict[int, str]:
    from .batch import kv_get

    raw = kv_get(connection, EXTRA_KEY)
    try:
        return {int(key): str(value) for key, value in json.loads(raw).items()} if raw else {}
    except (ValueError, AttributeError):
        return {}


def save_extra_chats(connection, chats: dict[int, str]) -> None:
    from .batch import kv_set

    kv_set(connection, EXTRA_KEY, json.dumps({str(key): value for key, value in chats.items()}, ensure_ascii=False))


async def search_offers(client, days: int) -> tuple[int, dict[int, dict]]:
    """(messages checked, chat_id -> {"title", "username", "offers": {text_key: date}})."""
    from telethon.errors import FloodWaitError
    from telethon.utils import get_display_name

    from .kol_offers import detect

    since = datetime.now(timezone.utc) - timedelta(days=days)
    seen: set[tuple[int, int]] = set()
    chats: dict[int, dict] = {}
    offers: dict[int, dict[str, str]] = defaultdict(dict)
    checked = 0
    for keyword in KEYWORDS:
        while True:
            try:
                async for message in client.iter_messages(None, search=keyword, limit=None):
                    if message.date < since:
                        break
                    key = (message.chat_id, message.id)
                    if key in seen or not message.message or message.out:
                        continue
                    seen.add(key)
                    checked += 1
                    if not detect(message.message).is_offer or not is_group(message.chat):
                        continue
                    chats.setdefault(message.chat_id, {
                        "title": get_display_name(message.chat) or str(message.chat_id),
                        "username": getattr(message.chat, "username", None) or "",
                    })
                    offers[message.chat_id].setdefault(" ".join(message.message.split())[:200], message.date.isoformat())
                break
            except FloodWaitError as error:
                LOGGER.warning("FloodWait %ss на ключе %s", error.seconds, keyword)
                await asyncio.sleep(error.seconds + 1)
    for chat_id, info in chats.items():
        info["offers"] = offers[chat_id]
    return checked, chats


async def archived_ids(client) -> set[int]:
    ids = set()
    async for dialog in client.iter_dialogs(archived=True, ignore_migrated=True):
        ids.add(dialog.id)
    return ids


def build_report(chats: dict[int, dict], *, read: set[int], archived: set[int], added: dict[int, str],
                 days: int, checked: int) -> str:
    rows = sorted(chats.items(), key=lambda item: -len(item[1]["offers"]))
    lines = [f"🔎 Скан KOL-офферов за {days} дн.: проверено сообщений {checked}, групп с офферами {len(rows)}"]
    if added:
        lines += ["", f"Добавлены в чтение (были в архиве): {len(added)}"]
        lines += [f"• {title}" for title in list(added.values())[:20]]
    missed = [(cid, info) for cid, info in rows if cid not in read and cid not in added]
    if missed:
        lines += ["", "С офферами, но парсер их не читает (пропуск или папки):"]
        lines += [f"• {info['title']} — {len(info['offers'])}" for _, info in missed[:15]]
    if rows:
        lines += ["", "Больше всего офферов:"]
        for cid, info in rows[:15]:
            mark = " (архив)" if cid in archived else ""
            lines.append(f"• {info['title']}{mark} — {len(info['offers'])}")
    return "\n".join(lines)[:3900]


async def run(days: int, min_offers: int, add: bool) -> str:
    from .batch import drain, ensure_tables, load_cursors, make_client, make_settings, _ids_env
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
        checked, chats = await search_offers(client, days)
        archived = await archived_ids(client)
        skip = _ids_env("PARSER_SKIP_CHATS")
        extra = extra_chats(connection)
        read = (set(load_cursors(connection)) | set(extra)) - skip
        added = {
            cid: info["title"] for cid, info in chats.items()
            if add and cid in archived and cid not in read and cid not in skip and len(info["offers"]) >= min_offers
        }
        if added:
            save_extra_chats(connection, {**extra, **added})
        day = datetime.now(timezone.utc).date().isoformat()
        storage.enqueue_message(
            dedupe_key=f"kol_scan:{day}", target=settings.notify_target,
            body=build_report(chats, read=read, archived=archived, added=added, days=days, checked=checked),
        )
        await drain(client, storage)
        return f"KOL_SCAN checked={checked} groups_with_offers={len(chats)} added={len(added)}"
    finally:
        try:
            await client.disconnect()
        finally:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            storage.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KOL offer scan over every chat of the account")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--min-offers", type=int, default=1)
    parser.add_argument("--no-add", action="store_true", help="only report, do not add archived groups")
    args = parser.parse_args(argv)
    from dotenv import load_dotenv

    from .batch import setup_logging
    from .config import PROJECT_DIR

    load_dotenv(PROJECT_DIR / ".env")
    setup_logging(Path(os.getenv("PARSER_LOG", str(PROJECT_DIR / "data" / "run.log"))))
    try:
        print(asyncio.run(run(args.days, args.min_offers, not args.no_add)))
    except Exception as exc:
        LOGGER.exception("Скан упал")
        print(f"KOL_SCAN error={type(exc).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
