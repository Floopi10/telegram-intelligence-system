"""The owner's note about an ask of a closed group that Firsay shows.

Firsay shows such an ask without the group, the author and the wording, and the reader writes to the owner
with the ask's number. So the owner needs in one place what the number stands for: the group, the author, what
the author says about himself, whether a company is named at all, the message and its link. The tag
"#ask133" stands in the reader's message too: a tap on it in Telegram finds this note.

The note goes only to the owner's own chat. Nothing of it goes to Firsay or to the log.
"""
from __future__ import annotations

import logging
import re

from .firsay_asks import ask_kind, sender_username

LOGGER = logging.getLogger(__name__)

MAX_LOOKUPS = 10  # profiles read in one run
WANTS = {
    "kols": "KOL", "marketing": "маркетинг", "market_maker": "маркетмейкера", "listing": "листинг на бирже", "investors": "инвесторов",
    "partners": "партнёров", "bd": "BD", "creative": "контент или дизайн", "builders": "разработчиков", "audit": "аудит",
}
NEEDS = {
    "kols": "KOLs", "marketing": "marketing help", "market_maker": "a market maker", "listing": "a listing", "investors": "investors",
    "partners": "partners", "bd": "a BD person", "creative": "creators or designers", "builders": "developers", "audit": "an audit",
}
HANDLE_RE = re.compile(r"(?<![\w.@])@[A-Za-z][A-Za-z0-9_]{2,31}")
LINK_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:[a-z0-9-]+\.)+(?:com|io|xyz|org|net|app|fi|finance|ai|co|me|gg|fun|dev|network|pro|trade|exchange|money|world|tech|link)\b(?:/[^\s),]*)?", re.IGNORECASE)
TICKER_RE = re.compile(r"\$[A-Za-z][A-Za-z0-9]{1,9}\b")


def tag(ref: object) -> str:
    return f"#ask{ref}"


def card_key(ref: object) -> str:
    return f"firsay-card:{ref}"


def mentioned(author: str, *texts: str) -> list[str]:
    """Accounts, links and tickers named in the message or in the author's profile, the author left out."""
    found: list[str] = []
    for text in texts:
        for pattern in (HANDLE_RE, LINK_RE, TICKER_RE):
            for value in pattern.findall(text or ""):
                value = value.rstrip(".,)")
                own = author and value.casefold().rstrip("/").endswith((f"@{author}".casefold(), f"t.me/{author}".casefold()))
                if not own and value.casefold() not in {item.casefold() for item in found}:
                    found.append(value)
    return found[:8]


def card(row: dict, about: str | None) -> str:
    """about: the author's profile text, "" when it is empty, None when it could not be read."""
    author = sender_username(row["sender_name"])
    text = str(row["text"] or "").strip()
    kind = ask_kind(str(row["matched_rules"] or ""))
    names = mentioned(author, text, about or "")
    lines = [
        f"Просьба {tag(row['id'])} на Firsay: ищут {WANTS.get(kind, kind)}",
        f"Группа: {row['chat_title']}",
        f"Автор: @{author}" if author else "Автор: без username, открой сообщение по ссылке",
    ]
    if author:
        lines.append("О себе: " + (" ".join(about.split())[:300] if about else "пусто" if about is not None else "не удалось прочитать"))
    lines.append("Названо в тексте или профиле: " + ", ".join(names) if names
                 else "Компания не названа. Сначала спроси автора, для кого это.")
    lines += ["", "Сообщение:", text[:1200], "", str(row["source_url"])]
    if not names:
        lines += ["", "Вопрос автору:",
                  f"Hi! Saw your message that you need {NEEDS.get(kind, 'help')}. Which project is it for? Can you share its X or website? I may have the right people."]
    return "\n".join(lines)


def earlier_refs(connection) -> list[int]:
    """Numbers the owner got before as a bare "#133 link" line."""
    rows = connection.execute("SELECT body FROM outbox WHERE dedupe_key LIKE 'firsay-closed:%'").fetchall()
    return [int(ref) for row in rows for ref in re.findall(r"^#(\d+) https://t\.me/c/", row[0], re.MULTILINE)]


async def profile_text(client, username: str) -> str | None:
    from telethon.tl.functions.users import GetFullUserRequest

    try:
        answer = await client(GetFullUserRequest(username))
        return str(answer.full_user.about or "")
    except Exception as error:  # a closed or renamed account must not cost the owner the note
        LOGGER.warning("Профиль автора не прочитан: %s", type(error).__name__)
        return None


async def enqueue_cards(client, storage, refs: list, target: str, read_profile=profile_text) -> int:
    """One note per ask, each sent once."""
    connection = storage.connection
    queued = 0
    lookups = 0
    for ref in sorted({int(ref) for ref in refs if str(ref).isdigit()}):
        if connection.execute("SELECT 1 FROM outbox WHERE dedupe_key = ?", (card_key(ref),)).fetchone():
            continue
        found = connection.execute(
            "SELECT id, chat_title, sender_name, text, matched_rules, source_url FROM offers WHERE id = ?", (ref,)).fetchone()
        if found is None:
            continue
        row = dict(zip(("id", "chat_title", "sender_name", "text", "matched_rules", "source_url"), found))
        author = sender_username(row["sender_name"])
        about = None
        if author and lookups < MAX_LOOKUPS:
            lookups += 1
            about = await read_profile(client, author)
        queued += int(storage.enqueue_message(dedupe_key=card_key(ref), target=target, body=card(row, about)))
    return queued
