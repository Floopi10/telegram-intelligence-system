"""X posts for the Radar tab, collected from links in the chats the parser already reads.

The old server had an X collector and an LLM review for every link. Neither exists any more, so a
link found in a chat gets its public metrics from api.fxtwitter.com (no X login), is checked again
a few times while it is fresh, and enters the Radar only through the same metric gate as the old
digest (digest._quality_tier). There is no AI review: the "score" is the post's percentile.

Env: X_RADAR (default 1 when RADAR_URL is set), X_RADAR_NEW_PER_RUN (default 40),
X_RADAR_RECHECK_PER_RUN (default 30).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Callable, Iterable

LOGGER = logging.getLogger("offer_parser.x_radar")

STATUS_RE = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:x|twitter|fxtwitter|vxtwitter|fixupx)\.com/([A-Za-z0-9_]{1,15})/status(?:es)?/(\d{5,25})",
    re.IGNORECASE,
)
API = "https://api.fxtwitter.com/{user}/status/{id}"
USER_AGENT = "telegram-intelligence-radar/1.0"
RECHECK_AFTER_S = 3 * 3600
FRESH_FOR_S = 48 * 3600
MAX_CHECKS = 4
COHORT_DAYS = 14
MIN_COHORT = 20


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)).strip() or default)
    except ValueError:
        return default


def enabled() -> bool:
    value = os.getenv("X_RADAR", "").strip()  # an unset GitHub variable arrives as ""
    if not value:
        value = "1" if os.getenv("RADAR_URL", "").strip() else "0"
    return value == "1"


def ensure_table(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS x_radar (
            url TEXT PRIMARY KEY,
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            chat_title TEXT NOT NULL DEFAULT '',
            seen_at REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'new',
            author TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL DEFAULT '',
            published_at REAL,
            views INTEGER, likes INTEGER, reposts INTEGER, replies INTEGER, bookmarks INTEGER,
            checked_at REAL NOT NULL DEFAULT 0,
            checks INTEGER NOT NULL DEFAULT 0,
            tier TEXT,
            score INTEGER NOT NULL DEFAULT 0,
            views_per_hour REAL,
            updated_at REAL NOT NULL DEFAULT 0,
            pushed_at REAL NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_x_radar_seen ON x_radar(seen_at);
        DELETE FROM x_radar WHERE seen_at < strftime('%s', 'now', '-30 days');
        """
    )
    connection.commit()


def canonical_urls(texts: Iterable[str]) -> list[str]:
    urls: list[str] = []
    for text in texts:
        for user, status_id in STATUS_RE.findall(text or ""):
            if user.lower() in {"i", "intent", "share"}:
                continue
            url = f"https://x.com/{user}/status/{status_id}"
            if url not in urls:
                urls.append(url)
    return urls


def message_texts(message) -> list[str]:
    """The message text plus link targets hidden behind words and the link preview."""
    texts = [getattr(message, "raw_text", "") or ""]
    for entity in getattr(message, "entities", None) or []:
        url = getattr(entity, "url", None)
        if url:
            texts.append(url)
    webpage = getattr(getattr(message, "media", None), "webpage", None)
    if getattr(webpage, "url", None):
        texts.append(webpage.url)
    return texts


def note_message(connection: sqlite3.Connection, chat_id: int, message, chat_title: str) -> int:
    """Remember the X links of one message; returns how many were new."""
    added = 0
    for url in canonical_urls(message_texts(message))[:5]:
        cursor = connection.execute(
            "INSERT OR IGNORE INTO x_radar (url, chat_id, message_id, chat_title, seen_at) VALUES (?, ?, ?, ?, ?)",
            (url, chat_id, int(message.id), chat_title or "", time.time()),
        )
        added += cursor.rowcount
    return added


class FetchError(Exception):
    pass


def fetch(url: str, timeout: float = 12) -> dict | None:
    """Public data of a post, or None when it is gone (deleted, private). FetchError: try later."""
    match = STATUS_RE.search(url)
    if not match:
        return None
    request = urllib.request.Request(
        API.format(user=match.group(1), id=match.group(2)), headers={"User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            return None
        raise FetchError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        raise FetchError(type(exc).__name__) from exc
    tweet = data.get("tweet") if isinstance(data, dict) else None
    if not tweet:
        return None
    author = (tweet.get("author") or {}).get("screen_name") or match.group(1)
    return {
        "author": str(author)[:60],
        "text": str(tweet.get("text") or "")[:6000],
        "published_at": float(tweet.get("created_timestamp") or 0) or None,
        "views": tweet.get("views"),
        "likes": tweet.get("likes"),
        "reposts": tweet.get("retweets"),
        "replies": tweet.get("replies"),
        "bookmarks": tweet.get("bookmarks"),
    }


def _number(value) -> int | None:
    try:
        return None if value is None else max(0, int(value))
    except (TypeError, ValueError):
        return None


def refresh(connection: sqlite3.Connection, fetcher: Callable[[str], dict | None] = fetch,
            now: float | None = None) -> dict:
    """Fetch metrics for new links and re-check fresh posts; returns counts for the run log."""
    now = time.time() if now is None else now
    new_rows = connection.execute(
        "SELECT url FROM x_radar WHERE status = 'new' ORDER BY seen_at DESC LIMIT ?",
        (max(0, _int_env("X_RADAR_NEW_PER_RUN", 40)),),
    ).fetchall()
    recheck_rows = connection.execute(
        """SELECT url FROM x_radar WHERE status = 'ok' AND checks < ? AND checked_at < ?
           AND COALESCE(published_at, seen_at) >= ? ORDER BY checked_at LIMIT ?""",
        (MAX_CHECKS, now - RECHECK_AFTER_S, now - FRESH_FOR_S, max(0, _int_env("X_RADAR_RECHECK_PER_RUN", 30))),
    ).fetchall()
    counts = {"fetched": 0, "gone": 0, "errors": 0}
    failures_in_row = 0
    for (url,) in [*new_rows, *recheck_rows]:
        if failures_in_row >= 3:
            break
        try:
            post = fetcher(url)
        except FetchError:
            counts["errors"] += 1
            failures_in_row += 1
            continue
        failures_in_row = 0
        if post is None:
            connection.execute(
                "UPDATE x_radar SET status = 'gone', checked_at = ?, checks = checks + 1 WHERE url = ?", (now, url)
            )
            counts["gone"] += 1
            continue
        connection.execute(
            """UPDATE x_radar SET status = 'ok', author = ?, text = ?, published_at = ?, views = ?, likes = ?,
               reposts = ?, replies = ?, bookmarks = ?, checked_at = ?, checks = checks + 1 WHERE url = ?""",
            (post["author"], post["text"], post["published_at"], _number(post["views"]), _number(post["likes"]),
             _number(post["reposts"]), _number(post["replies"]), _number(post["bookmarks"]), now, url),
        )
        counts["fetched"] += 1
    connection.commit()
    counts["radar"] = rank(connection, now)
    return counts


def _percentile(value: float, samples: list[float]) -> float:
    if len(samples) < MIN_COHORT:
        return 0.0
    return sum(1 for sample in samples if sample <= value) / len(samples)


def rank(connection: sqlite3.Connection, now: float) -> int:
    """Gate every checked post of the last weeks; returns how many are in the Radar."""
    from .digest import _quality_tier

    rows = connection.execute(
        """SELECT url, views, likes, reposts, replies, bookmarks, published_at, seen_at, checked_at, tier, score,
           updated_at FROM x_radar WHERE status = 'ok' AND views IS NOT NULL AND seen_at >= ?""",
        (now - COHORT_DAYS * 86400,),
    ).fetchall()
    measured = []
    for url, views, likes, reposts, replies, bookmarks, published, seen, checked, tier, score, updated in rows:
        age_hours = max(1.0, (checked - (published or seen)) / 3600)
        signal = (likes or 0) + (replies or 0) + 2 * (reposts or 0) + 2 * (bookmarks or 0)
        measured.append({
            "url": url, "views": views, "likes": likes, "reposts": reposts, "bookmarks": bookmarks,
            "views_per_hour": views / age_hours, "signal_rate": signal / views if views else 0.0,
            "old_tier": tier, "old_score": score, "remeasured": checked > updated,
        })
    velocities = [row["views_per_hour"] for row in measured]
    signals = [row["signal_rate"] for row in measured if row["views"] >= 100]
    in_radar = 0
    for row in measured:
        velocity = _percentile(row["views_per_hour"], velocities)
        signal = _percentile(row["signal_rate"], signals) if row["views"] >= 100 else 0.0
        tier = _quality_tier({
            **row, "velocity_percentile": velocity, "signal_percentile": signal,
            "strength_decision": "keep", "strength_kind": "", "content_score": 0,
        })
        score = 10 if tier and row["views"] >= 10_000 else round(max(velocity, signal) * 10)
        if tier:
            in_radar += 1
        if tier != row["old_tier"] or (tier and (score != row["old_score"] or row["remeasured"])):
            connection.execute(
                "UPDATE x_radar SET tier = ?, score = ?, views_per_hour = ?, updated_at = ? WHERE url = ?",
                (tier, score, round(row["views_per_hour"], 1), now, row["url"]),
            )
    connection.commit()
    return in_radar


def _preview(value: str, limit: int) -> str:
    compact = " ".join((value or "").split())
    return compact if len(compact) <= limit else compact[: limit - 1].rstrip() + "…"


def _iso(ts: float | None) -> str | None:
    return None if not ts else datetime.fromtimestamp(ts, timezone.utc).isoformat()


def radar_items(connection: sqlite3.Connection) -> list[tuple[str, dict | None]]:
    """Posts in the Radar changed since their last push, as dashboard items (None: leave it out)."""
    from .twitter_niches import classify_twitter_niche, is_sport

    rows = connection.execute(
        """SELECT url, chat_title, author, text, published_at, seen_at, views, likes, reposts, replies,
           bookmarks, views_per_hour, tier, score FROM x_radar
           WHERE tier IS NOT NULL AND updated_at > pushed_at ORDER BY updated_at LIMIT 300"""
    ).fetchall()
    items = []
    for (url, chat_title, author, text, published, seen, views, likes, reposts, replies, bookmarks,
         views_per_hour, tier, score) in rows:
        if is_sport(text or ""):  # as in the old Radar
            items.append((url, None))
            continue
        niche = classify_twitter_niche(url, text) or "Другое"
        first_line = next((line for line in (text or "").splitlines() if line.strip()), "") or f"Пост @{author}"
        # the mini app appends the views per hour itself
        reason = f"{views:,} просмотров на момент проверки".replace(",", " ") + ". Метрики fxtwitter, без AI-разбора"
        items.append((url, {
            "id": f"x:{url}", "kind": "twitter", "title": _preview(first_line, 160), "text": _preview(text, 260),
            "full_text": (text or "")[:6000], "points": [], "topic": "", "reason": reason, "score": score,
            "url": url, "source": chat_title, "author": author, "date": _iso(seen), "published": _iso(published),
            "niche": niche, "tier": tier,
            "metrics": {"views": views, "likes": likes, "reposts": reposts, "replies": replies,
                        "bookmarks": bookmarks, "views_per_hour": views_per_hour},
        }))
    return items
