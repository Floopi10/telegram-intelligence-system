"""Send new Radar items to the Cloudflare Worker radar-bot (cloudflare/radar) at the end of a run.

The Radar mini app used to read the parser's SQLite on the same server. The parser now runs on
GitHub Actions with its database encrypted in the state branch, so each run pushes what is new:
KOL offers (tab "Офферы"), writer gigs (tab "Вакансии") and X posts that passed the metric gate.
Items carry chat names and texts, so nothing of them goes to the public log: only counts.

Env: RADAR_URL (https://radar-bot.<subdomain>.workers.dev), RADAR_INGEST_TOKEN, RADAR_KINDS (parser
item kinds to show, comma-separated: offer, gig; default "offer": the owner does not want gigs
in the Radar for now, they still reach the friend's bot).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

LOGGER = logging.getLogger("offer_parser.radar_push")
MSK = ZoneInfo("Europe/Moscow")
CURSOR_KEY = "radar_offer_id"
KIND_TO_TAB = {"offer": "offer", "gig": "vacancy"}


def radar_kinds() -> dict[str, str]:
    wanted = {part.strip() for part in os.getenv("RADAR_KINDS", "").split(",") if part.strip()} or {"offer"}
    return {kind: tab for kind, tab in KIND_TO_TAB.items() if kind in wanted}
BATCH = 100
NICHE_PRIORITY = ("Роботы", "BD", "AI", "Финансы", "Безопасность", "Инструменты", "Маркетинг", "Web3", "Контент")


def enabled() -> bool:
    return bool(os.getenv("RADAR_URL", "").strip() and os.getenv("RADAR_INGEST_TOKEN", "").strip())


def _kv_get(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM batch_kv WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _kv_set(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT INTO batch_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _preview(value: str, limit: int) -> str:
    compact = " ".join((value or "").split())
    return compact if len(compact) <= limit else compact[: limit - 1].rstrip() + "…"


def classify_niche(text: str) -> str:
    from .knowledge_balance import classify_niches

    niches = classify_niches(text)
    return next((name for name in NICHE_PRIORITY if name in niches), "Другое")


def offer_items(connection: sqlite3.Connection, after_id: int) -> tuple[list[dict], int]:
    kinds = radar_kinds()
    rows = connection.execute(
        f"""SELECT id, chat_id, message_id, text, score, source_url, chat_title, message_date, item_kind
            FROM offers WHERE id > ? AND item_kind IN ({",".join("?" * len(kinds))})
            ORDER BY id LIMIT 500""",
        (after_id, *kinds),
    ).fetchall()
    last = int(connection.execute("SELECT COALESCE(MAX(id), 0) FROM offers").fetchone()[0])
    items = []
    for row_id, chat_id, message_id, text, score, url, chat_title, date, kind in rows:
        text = str(text or "")
        items.append({
            "id": f"tg:{chat_id}:{message_id}", "kind": kinds[kind],
            "title": _preview(text, 135), "text": _preview(text, 260), "full_text": text[:6000],
            "score": int(score or 0), "url": url, "source": chat_title, "date": date,
            "niche": classify_niche(text), "metrics": {},
        })
    # a full page moves the cursor only to its own last row
    cursor = int(rows[-1][0]) if len(rows) == 500 else max(last, after_id)
    return items, cursor


def day_stats(connection: sqlite3.Connection, now: datetime | None = None) -> dict:
    """Today's filter decisions (Moscow day) for the overview panel."""
    now = now or datetime.now(timezone.utc)
    start = now.astimezone(MSK).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    rows = connection.execute(
        "SELECT decision, COUNT(*) FROM audit_decisions WHERE created_at >= ? GROUP BY decision",
        (start.strftime("%Y-%m-%d %H:%M:%S"),),
    ).fetchall()
    counts = {str(decision): int(amount) for decision, amount in rows}
    return {
        "day": now.astimezone(MSK).date().isoformat(),
        "accepted": counts.get("accepted", 0),
        "rejected": counts.get("rejected", 0) + counts.get("ignored", 0),
        "duplicates": counts.get("duplicate", 0),
    }


def _post(url: str, token: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url.rstrip("/") + "/ingest", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "telegram-intelligence-parser"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def push(connection: sqlite3.Connection, post: Callable[[str, str, dict], dict] = _post) -> str:
    """Push everything new; a failed batch stays queued for the next run. Returns a log fragment."""
    from . import x_radar

    url, token = os.getenv("RADAR_URL", "").strip(), os.getenv("RADAR_INGEST_TOKEN", "").strip()
    after = int(_kv_get(connection, CURSOR_KEY) or 0)
    if after == 0:
        # the first push brings the last week, not the whole history
        week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        row = connection.execute("SELECT COALESCE(MAX(id), 0) FROM offers WHERE created_at < ?", (week_ago,)).fetchone()
        after = int(row[0])
    offers, cursor = offer_items(connection, after)
    x_ready = x_radar.radar_items(connection) if _has_table(connection, "x_radar") else []
    x_items = [item for _, item in x_ready if item is not None]
    items = offers + x_items
    sent = 0
    try:
        for start in range(0, max(1, len(items)), BATCH):
            payload = {"items": items[start:start + BATCH]}
            if start == 0:
                payload["day_stats"] = day_stats(connection)
            post(url, token, payload)
            sent += len(payload["items"])
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        LOGGER.warning("Radar не принял данные: %s", type(exc).__name__)
        return f"radar_error={type(exc).__name__}"
    _kv_set(connection, CURSOR_KEY, str(cursor))
    if x_ready:
        connection.executemany("UPDATE x_radar SET pushed_at = updated_at WHERE url = ?", [(u,) for u, _ in x_ready])
    connection.commit()
    return f"radar_sent={sent}"


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None
