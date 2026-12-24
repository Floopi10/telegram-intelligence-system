"""Hourly push of the parser's own offers from PUBLIC groups to Firsay's ask feed.

The other direction of firsay_feed: Firsay shows a feed of public asks ("who asks today for
what you sell"), and the offers this parser finds in the owner's groups (KOL hiring, paid
collabs, ambassador hiring) are exactly such asks. Once an hour the new rows of the offers
table with item_kind "offer" are posted to POST /api/asks.

What is never sent:
- messages of closed chats, unless FIRSAY_ASKS_CLOSED=1. Then the row goes out as {closed, ref, kind,
  text, publishedAt}: no link, no group, no sender, and the text keeps only the words of a fixed list
  (firsay_scrub): any name, project, @username, link or phone number in it becomes "~". Firsay keeps only its own retelling of the facts,
  and the owner gets "ask #ref -> link" so he can find the original and make the intro;
- rows without the sender's Telegram username (Firsay needs somebody to write to);
- rows that came from Firsay's own feed (chat title "Firsay · ...");
- texts under 30 characters (one-line calls for KOLs excepted) and messages older than 30 days (Firsay rejects them anyway).

The cursor (last handled offers.id) lives in data/firsay_asks_cursor.txt and moves only after
Firsay accepted a call, so a failed call is repeated on the next run and nothing is sent twice.
Nothing of the items goes to the log: only counts.

Env: FIRSAY_FEED_TOKEN (required to turn it on, the same token firsay_feed uses),
FIRSAY_ASKS_PUSH (0 turns the push off, default on), FIRSAY_ASKS_CLOSED (1 also sends asks of
closed groups, default off), FIRSAY_ASKS_URL,
FIRSAY_ASKS_INTERVAL_MIN (default 60).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .kol_offers import is_short_call
from .firsay_scrub import scrub
from .firsay_feed import _parse_date, read_cursor, write_cursor

LOGGER = logging.getLogger(__name__)

DEFAULT_URL = "https://firsay.io/api/asks"
BATCH = 100  # Firsay takes at most 100 items a call
MAX_CALLS = 10  # and at most 30 calls an hour; one run stays well under it
SCAN_LIMIT = 2000
FIRST_RUN_DAYS = 7
MAX_AGE_DAYS = 30
MIN_TEXT = 30
MIN_SHORT_CALL = 10  # "Kol series T DM me X" is a whole ask
MAX_TEXT = 4000
OFF_VALUES = {"0", "false", "off", "no"}
PUBLIC_URL_RE = re.compile(r"^https://t\.me/(?!c/)[A-Za-z][A-Za-z0-9_]{3,31}/\d+$")
CLOSED_URL_RE = re.compile(r"^https://t\.me/c/\d+/\d+$")
USERNAME_RE = re.compile(r"^@([A-Za-z0-9_]{4,32})$")
FIRSAY_TITLE_PREFIX = "Firsay"

# The parser's matched rules (rules.json phrases, or "kol: <niches>" from kol_pipeline) -> Firsay
# kind. A KOL rule always wins; the first matching line below decides the rest; default "kols".
KOL_RULE_RE = re.compile(r"^kol:|\bkols?\b|influencer|колов|инфлюенсер", re.IGNORECASE)
KIND_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("creative", re.compile(r"content creator|creator program|контент-мейкер|контент райтер", re.IGNORECASE)),
    ("marketing", re.compile(
        r"ambassador|амбассадор|moderator|модератор|community manager|комьюнити-менеджер|bounty|баунти",
        re.IGNORECASE)),
    ("partners", re.compile(
        r"paid collab|paid partnership|оплачиваемая коллаборация|платное сотрудничество", re.IGNORECASE)),
    ("builders", re.compile(r"grants program|грантовая программа", re.IGNORECASE)),
)


@dataclass(frozen=True)
class AsksConfig:
    url: str
    token: str
    interval_s: int
    cursor_path: Path
    closed: bool = False

    @classmethod
    def from_env(cls, data_dir: Path) -> "AsksConfig | None":
        token = os.getenv("FIRSAY_FEED_TOKEN", "").strip()
        if not token or os.getenv("FIRSAY_ASKS_PUSH", "1").strip().lower() in OFF_VALUES:
            return None
        try:
            minutes = int(os.getenv("FIRSAY_ASKS_INTERVAL_MIN", "60").strip() or 60)
        except ValueError:
            minutes = 60
        return cls(
            url=os.getenv("FIRSAY_ASKS_URL", DEFAULT_URL).strip() or DEFAULT_URL,
            token=token,
            interval_s=max(15, minutes) * 60,
            cursor_path=data_dir / "firsay_asks_cursor.txt",
            closed=os.getenv("FIRSAY_ASKS_CLOSED", "0").strip().lower() in {"1", "true", "on", "yes"},
        )


def ask_kind(matched_rules: str) -> str:
    rules = matched_rules or ""
    if rules.startswith("need: "):
        return rules[len("need: "):]
    if KOL_RULE_RE.search(rules):
        return "kols"
    return next((kind for kind, pattern in KIND_RULES if pattern.search(rules)), "kols")


def is_public_url(url: object) -> bool:
    return bool(PUBLIC_URL_RE.match(str(url or "")))


def sender_username(sender_name: object) -> str:
    """kol_pipeline keeps the sender as "@username"; a display name alone is not a username."""
    match = USERNAME_RE.match(str(sender_name or "").strip())
    return match.group(1) if match else ""


def says_enough(text: str) -> bool:
    return len(text) >= MIN_TEXT or (len(text) >= MIN_SHORT_CALL and is_short_call(" ".join(text.split())))


def to_item(row: sqlite3.Row | dict, now: datetime | None = None) -> dict | None:
    """One offers row -> one Firsay ask, or None when the row must not be sent."""
    now = now or datetime.now(timezone.utc)
    url = str(row["source_url"] or "")
    username = sender_username(row["sender_name"])
    text = str(row["text"] or "").strip()
    if not is_public_url(url) or not username or not says_enough(text):
        return None
    if str(row["chat_title"] or "").startswith(FIRSAY_TITLE_PREFIX):
        return None
    published = _parse_date(row["message_date"])
    if now - published > timedelta(days=MAX_AGE_DAYS):
        return None
    return {
        "kind": ask_kind(str(row["matched_rules"] or "")),
        "username": username,
        "name": username,
        "text": text[:MAX_TEXT],
        "url": url,
        "publishedAt": published.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def to_closed_item(row: sqlite3.Row | dict, now: datetime | None = None) -> dict | None:
    """One offers row of a closed group -> an ask with nothing that names the group or the sender."""
    now = now or datetime.now(timezone.utc)
    original = str(row["text"] or "").strip()
    text = scrub(original)
    published = _parse_date(row["message_date"])
    if (not CLOSED_URL_RE.match(str(row["source_url"] or "")) or not says_enough(original)
            or str(row["chat_title"] or "").startswith(FIRSAY_TITLE_PREFIX)
            or now - published > timedelta(days=MAX_AGE_DAYS)):
        return None
    return {
        "closed": True,
        "ref": str(row["id"]),
        "kind": ask_kind(str(row["matched_rules"] or "")),
        "text": text[:MAX_TEXT],
        "publishedAt": published.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def closed_links(connection: sqlite3.Connection, accepted: list) -> list[str]:
    """"#ref link" lines for the owner: Firsay shows only the number of a closed ask."""
    refs = [int(ref) for ref in accepted if str(ref).isdigit()]
    if not refs:
        return []
    marks = ",".join("?" * len(refs))
    rows = connection.execute(f"SELECT id, source_url FROM offers WHERE id IN ({marks}) ORDER BY id", refs)
    return [f"#{row[0]} {row[1]}" for row in rows.fetchall()]


def start_cursor(connection: sqlite3.Connection, cursor_path: Path) -> int:
    saved = read_cursor(cursor_path)
    if saved.isdigit():
        return int(saved)
    # the first push brings the last week, not the whole history
    week_ago = (datetime.now(timezone.utc) - timedelta(days=FIRST_RUN_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    return int(connection.execute(
        "SELECT COALESCE(MAX(id), 0) FROM offers WHERE created_at < ?", (week_ago,)
    ).fetchone()[0])


def pending(
    connection: sqlite3.Connection, after_id: int, closed: bool = False,
) -> tuple[list[tuple[int, dict]], int]:
    """New offer rows as [(row id, item)] plus the id of the last row looked at."""
    rows = connection.execute(
        """SELECT id, chat_title, sender_name, message_date, text, matched_rules, source_url
           FROM offers WHERE id > ? AND item_kind IN ('offer', 'ask') ORDER BY id LIMIT ?""",
        (after_id, SCAN_LIMIT),
    ).fetchall()
    columns = ("id", "chat_title", "sender_name", "message_date", "text", "matched_rules", "source_url")
    now = datetime.now(timezone.utc)
    items = []
    for row in rows:
        record = dict(zip(columns, row))
        item = to_item(record, now) or (to_closed_item(record, now) if closed else None)
        if item is not None:
            items.append((int(row[0]), item))
    return items, int(rows[-1][0]) if rows else after_id


def closed_since(connection: sqlite3.Connection, days: int) -> list[dict]:
    """Asks of closed groups of the last days, whatever the cursor says. Firsay skips a number it already has."""
    columns = ("id", "chat_title", "sender_name", "message_date", "text", "matched_rules", "source_url")
    rows = connection.execute(
        f"SELECT {', '.join(columns)} FROM offers WHERE item_kind IN ('offer', 'ask') AND source_url LIKE 'https://t.me/c/%' ORDER BY id DESC LIMIT ?",
        (SCAN_LIMIT,)).fetchall()
    now = datetime.now(timezone.utc)
    records = [dict(zip(columns, row)) for row in rows]
    fresh = [record for record in records if now - _parse_date(record["message_date"]) <= timedelta(days=days)]
    return [item for item in (to_closed_item(record, now) for record in fresh) if item is not None]


def post_items(config: AsksConfig, items: list[dict]) -> dict:
    request = urllib.request.Request(
        config.url, data=json.dumps({"items": items}, ensure_ascii=False).encode("utf-8"), method="POST",
        headers={"Authorization": f"Bearer {config.token}", "Content-Type": "application/json",
                 "User-Agent": "telegram-intelligence-parser"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))


@dataclass
class PushResult:
    sent: int = 0
    added: int = 0
    skipped: int = 0
    closed_links: list[str] = field(default_factory=list)

    def line(self) -> str:
        return f"asks_sent={self.sent} asks_added={self.added}"


def push_once(
    connection: sqlite3.Connection, config: AsksConfig, post: Callable[[AsksConfig, list[dict]], dict] = post_items,
) -> PushResult:
    """One run: at most MAX_CALLS calls of BATCH items. The cursor moves only after an accepted call.

    A failed call raises (urllib errors, or ValueError when Firsay answers without ok); the rows
    of that call and everything after it stay for the next run.
    """
    result = PushResult()
    cursor = start_cursor(connection, config.cursor_path)
    items, scanned_to = pending(connection, cursor, config.closed)
    batches = [items[start:start + BATCH] for start in range(0, len(items), BATCH)]
    for batch in batches[:MAX_CALLS]:
        answer = post(config, [item for _, item in batch])
        if not isinstance(answer, dict) or not answer.get("ok"):
            raise ValueError("Firsay did not accept the asks")
        result.sent += len(batch)
        result.added += int(answer.get("added") or 0)
        result.skipped += int(answer.get("skipped") or 0)
        result.closed_links += closed_links(connection, answer.get("refs") or [])
        cursor = batch[-1][0]
        write_cursor(config.cursor_path, str(cursor))
    if len(batches) <= MAX_CALLS and scanned_to > cursor:
        # rows after the last sent one were all filtered out: do not look at them again
        write_cursor(config.cursor_path, str(scanned_to))
    return result
