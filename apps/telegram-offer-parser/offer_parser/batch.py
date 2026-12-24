"""One short run of the parser for GitHub Actions: read what is new since the last run and exit.

There is no server any more (GCP stopped in December 2026). A Cloudflare cron trigger dispatches
the workflow every few minutes; each run:

1. reads the account's groups and channels and, for every chat with a newer top message than
   the saved cursor, fetches only the new messages (``min_id``), oldest first;
2. sends them through the same KOL-offer and writer-gig filters the old ``monitor`` used;
3. pulls the Firsay feed when it is due (FIRSAY_FEED_INTERVAL_MIN, default 60) and posts its own
   new offers from public groups to Firsay's ask feed (firsay_asks, FIRSAY_ASKS_PUSH=0 turns it off);
4. searches X for writer gigs when it is due and Playwright is installed (``--x``);
5. queues the daily health report after HEALTH_REPORT_HOUR_MSK;
6. drains the outbox (Saved Messages through the account, the friend's bot through the Bot API).

The first run only remembers the newest message of every chat, so old messages never flood
Saved Messages; a chat joined later starts from its newest message too.

The repository is public, so the Actions log must never show chat names, message texts or
people: the full log goes to data/run.log (kept in the encrypted state) and stdout gets counts.

Env: TELEGRAM_API_ID, TELEGRAM_API_HASH, TG_SESSION (Telethon StringSession), NOTIFY_TARGET
(default "me"), PARSER_DB (default data/parser.db), PARSER_FOLDER_IDS (Telegram folder ids,
comma-separated; empty: every non-archived group and channel), PARSER_INCLUDE_ARCHIVED (1 to
read archived chats too), PARSER_SKIP_CHATS (chat ids to skip), PARSER_MAX_PER_CHAT (default
300), ALERT_BOT_TARGET ("bot:<chat_id>" for crash alerts when the account itself is not usable),
plus the stream settings of kol_pipeline, gig_pipeline, firsay_feed and x_gig_search.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

LOGGER = logging.getLogger("offer_parser.batch")
MSK = ZoneInfo("Europe/Moscow")
X_SEARCH_KEY = "x_search_at"
X_FAILS_KEY = "x_search_fails"
READ_KEY = "read_at"
# Dialogs come newest first: stop at the first one whose last message predates the previous read
# by more than this, so a run asks Telegram for one page of dialogs instead of all of them.
READ_OVERLAP_S = 600
FIRSAY_KEY = "firsay_at"
FIRSAY_ASKS_KEY = "firsay_asks_at"


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)).strip() or default)
    except ValueError:
        return default


def _ids_env(name: str) -> set[int]:
    result = set()
    for part in os.getenv(name, "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            result.add(int(part))
    return result


@dataclass
class RunStats:
    mode: str = "tg"
    chats: int = 0
    new_chats: int = 0
    active_chats: int = 0
    messages: int = 0
    kol: int = 0
    gigs: int = 0
    firsay: int = -1
    x_posts: int = -1
    x_gigs: int = 0
    gig_new: int = 0
    outbox: str = ""
    x_error: str = ""
    x_links: int = 0
    radar: str = ""
    sent: int = 0
    scanned: int = 0
    seconds: float = 0.0
    error: str = ""
    notes: list[str] = field(default_factory=list)

    def line(self) -> str:
        parts = [
            f"chats={self.chats}", f"new_chats={self.new_chats}", f"active={self.active_chats}",
            f"messages={self.messages}", f"kol={self.kol}", f"gigs={self.gigs}",
            f"firsay={'skip' if self.firsay < 0 else self.firsay}",
            f"x_posts={'skip' if self.x_posts < 0 else self.x_posts}", f"x_gigs={self.x_gigs}",
            f"sent={self.sent}", f"scanned={self.scanned}", f"seconds={self.seconds:.0f}",
        ]
        if self.outbox:
            parts.append(self.outbox)
        if self.x_error:
            parts.append(f"x_error={self.x_error}")
        if self.radar:
            parts.append(f"x_links={self.x_links} {self.radar}")
        if self.error:
            parts.append(f"error={self.error}")
        return "RUN " + " ".join(parts)


# ---------------------------------------------------------------- state tables


def ensure_tables(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS chat_cursors (
            chat_id INTEGER PRIMARY KEY,
            last_id INTEGER NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS batch_kv (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS batch_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            seconds REAL NOT NULL,
            mode TEXT NOT NULL,
            ok INTEGER NOT NULL,
            chats INTEGER NOT NULL,
            messages INTEGER NOT NULL,
            kol INTEGER NOT NULL,
            gigs INTEGER NOT NULL,
            firsay INTEGER NOT NULL,
            x_posts INTEGER NOT NULL,
            x_gigs INTEGER NOT NULL,
            x_error TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT ''
        );
        DELETE FROM batch_runs WHERE started_at < datetime('now', '-30 days');
        """
    )
    connection.commit()


def kv_get(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM batch_kv WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def kv_set(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT INTO batch_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    connection.commit()


def due(connection: sqlite3.Connection, key: str, every_minutes: int, now: float | None = None) -> bool:
    last = kv_get(connection, key)
    now = time.time() if now is None else now
    try:
        return last is None or now - float(last) >= every_minutes * 60 - 90
    except ValueError:
        return True


def load_cursors(connection: sqlite3.Connection) -> dict[int, int]:
    return {int(row[0]): int(row[1]) for row in connection.execute("SELECT chat_id, last_id FROM chat_cursors")}


def save_cursor(connection: sqlite3.Connection, chat_id: int, last_id: int, title: str) -> None:
    connection.execute(
        """INSERT INTO chat_cursors (chat_id, last_id, title) VALUES (?, ?, ?)
           ON CONFLICT(chat_id) DO UPDATE SET last_id = MAX(last_id, excluded.last_id),
               title = excluded.title, updated_at = CURRENT_TIMESTAMP""",
        (chat_id, last_id, title),
    )


def record_run(connection: sqlite3.Connection, started: datetime, seconds: float, stats: RunStats) -> None:
    connection.execute(
        """INSERT INTO batch_runs (started_at, seconds, mode, ok, chats, messages, kol, gigs, firsay,
               x_posts, x_gigs, x_error, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            started.strftime("%Y-%m-%d %H:%M:%S"), round(seconds, 1), stats.mode, int(not stats.error),
            stats.chats, stats.messages, stats.kol, stats.gigs, stats.firsay, stats.x_posts, stats.x_gigs,
            stats.x_error[:300], stats.error[:200],
        ),
    )
    connection.commit()


def last_run_ok(connection: sqlite3.Connection) -> bool:
    row = connection.execute("SELECT ok FROM batch_runs ORDER BY id DESC LIMIT 1").fetchone()
    return row is None or bool(row[0])


def should_alert(connection: sqlite3.Connection) -> bool:
    """Alert on the second failed run in a row: one failure is usually Telegram not answering
    for a moment ("Request was unsuccessful 6 time(s)"), and the next run five minutes later is fine."""
    rows = [bool(row[0]) for row in connection.execute("SELECT ok FROM batch_runs ORDER BY id DESC LIMIT 2")]
    return len(rows) >= 1 and not rows[0] and (len(rows) == 1 or rows[1])


def bot_messages_sent(connection: sqlite3.Connection) -> int:
    return int(connection.execute(
        """SELECT COUNT(*) FROM outbox WHERE status = 'sent' AND target LIKE 'bot:%'
           AND created_at >= datetime('now', '-1 day')"""
    ).fetchone()[0])


# ---------------------------------------------------------------- health report


def build_health_report(connection: sqlite3.Connection, *, firsay_enabled: bool, x_enabled: bool,
                        gigs_enabled: bool, now: datetime | None = None) -> str:
    from .gig_pipeline import STREAM as GIG_STREAM
    from .health_report import BAD, OK, WARN, Check, check_outbox
    from .kol_pipeline import STREAM as KOL_STREAM
    from .x_gig_search import X_CHAT_ID

    now = now or datetime.now(timezone.utc)
    runs, failed, messages, longest = connection.execute(
        """SELECT COUNT(*), COALESCE(SUM(ok = 0), 0), COALESCE(SUM(messages), 0), 0
           FROM batch_runs WHERE started_at >= datetime('now', '-1 day')"""
    ).fetchone()
    stamps = [
        datetime.fromisoformat(row[0]).replace(tzinfo=timezone.utc)
        for row in connection.execute(
            "SELECT started_at FROM batch_runs WHERE started_at >= datetime('now', '-1 day') ORDER BY started_at"
        )
    ]
    gaps = [(b - a).total_seconds() / 60 for a, b in zip(stamps, stamps[1:])]
    longest = max(gaps, default=0)
    chats = connection.execute("SELECT COUNT(*) FROM chat_cursors").fetchone()[0]
    checks: list[Check] = []
    if not runs:
        checks.append(Check(BAD, "Запуски", "за сутки ни одного запуска на GitHub"))
    else:
        status = BAD if failed > runs / 2 else WARN if failed or longest > 45 else OK
        detail = f"{runs} за сутки, упало {failed}, самый долгий перерыв {longest:.0f} мин"
        checks.append(Check(status, "Запуски", detail))
    checks.append(Check(OK if messages else WARN, "Telegram",
                        f"чатов читается {chats}, новых сообщений за сутки {messages}"))

    def count(stream: str, reason: str | None = None, x_only: bool | None = None) -> int:
        # new items only: the same post seen again (X search repeats, reposts) is a "duplicate"
        sql = """SELECT COUNT(*) FROM audit_decisions WHERE stream = ? AND decision = 'accepted'
                 AND created_at >= datetime('now', '-1 day')"""
        args: list[object] = [stream]
        if reason:
            sql += " AND reason = ?"
            args.append(reason)
        if x_only is True:
            sql += " AND chat_id = ?"
            args.append(X_CHAT_ID)
        elif x_only is False:
            sql += " AND chat_id != ?"
            args.append(X_CHAT_ID)
        return int(connection.execute(sql, args).fetchone()[0])

    checks.append(Check(OK, "Офферы «ищут KOL»",
                        f"найдено {count(KOL_STREAM, x_only=False)}, в Избранное {count(KOL_STREAM, 'notified')}"))
    if gigs_enabled:
        checks.append(Check(OK, "Вакансии reply guy / гострайтер",
                            f"Telegram {count(GIG_STREAM, x_only=False)}, X {count(GIG_STREAM, x_only=True)}, "
                            f"отправлено {count(GIG_STREAM, 'notified')} "
                            f"(сообщений боту {bot_messages_sent(connection)})"))
    else:
        checks.append(Check(WARN, "Вакансии reply guy / гострайтер", "выключены: нет GIG_NOTIFY_TARGET"))
    if x_enabled:
        row = connection.execute(
            """SELECT started_at, x_posts, x_error FROM batch_runs WHERE x_posts >= 0 OR x_error != ''
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        if row is None:
            checks.append(Check(WARN, "Поиск в X", "ещё ни разу не запускался"))
        elif row[2]:
            hint = " — нужны новые куки X" if "login" in row[2].casefold() else ""
            checks.append(Check(BAD, "Поиск в X", f"последний поиск не удался: {row[2][:80]}{hint}"))
        else:
            checks.append(Check(OK, "Поиск в X", f"последний поиск {row[0][11:16]} UTC, постов {row[1]}"))
    # switched off on purpose (GIG_X_SEARCH=0: X flagged the account): no daily warning about it
    if firsay_enabled:
        total = connection.execute(
            """SELECT COALESCE(SUM(firsay), 0) FROM batch_runs
               WHERE firsay > 0 AND started_at >= datetime('now', '-1 day')"""
        ).fetchone()[0]
        checks.append(Check(OK if total else WARN, "Firsay",
                            f"сообщений за сутки {total}" if total else "за сутки ни одного сообщения, проверь ключ"))
    else:
        checks.append(Check(OK, "Firsay", "подхват выключен"))
    checks.append(check_outbox([connection]))
    bad = sum(check.status == BAD for check in checks)
    warn = sum(check.status == WARN for check in checks)
    head = "всё работает" if not bad and not warn else f"проблем {bad}, предупреждений {warn}"
    title = f"🩺 Здоровье парсера (GitHub) · {now.astimezone(MSK):%d.%m} · {head}"
    return "\n".join([title, "", *(check.line() for check in checks)])


# ---------------------------------------------------------------- the run


def make_settings():
    from .config import Settings

    os.environ.setdefault("DATABASE_PATH", os.getenv("PARSER_DB", "data/parser.db"))
    os.environ.setdefault("KNOWLEDGE_DATABASE_PATH", os.getenv("PARSER_DB", "data/parser.db"))
    os.environ.setdefault("LEGACY_OFFERS", "0")
    os.environ.setdefault("FIRSAY_FEED_MODE", "kol")
    return Settings.load(require_api=True)


def build_pipeline(settings, storage):
    from .matcher import OfferMatcher
    from .service import MessagePipeline

    knowledge_matcher = (
        OfferMatcher(settings.knowledge_rules_file) if settings.knowledge_rules_file.exists() else None
    )
    return MessagePipeline(
        settings=settings, selected_by_id={}, matcher=OfferMatcher(settings.rules_file), storage=storage,
        knowledge_by_id={}, knowledge_matcher=knowledge_matcher, knowledge_storage=storage,
        twitter_priority_by_id={}, twitter_ai=None, twitter_strength=None, kol_by_id={},
    )


def wanted_dialog(dialog, folder_chat_ids: set[int] | None, skip: set[int]) -> bool:
    if not (dialog.is_group or dialog.is_channel):
        return False
    if dialog.id in skip:
        return False
    if folder_chat_ids is not None and dialog.id not in folder_chat_ids:
        return False
    return True


async def folder_chats(client, folder_ids: set[int]) -> set[int] | None:
    """Chat ids of the given Telegram folders (explicit chats only), or None for "every chat"."""
    if not folder_ids:
        return None
    from telethon import functions, utils

    result = await client(functions.messages.GetDialogFiltersRequest())
    filters = getattr(result, "filters", result)
    ids: set[int] = set()
    for item in filters:
        if getattr(item, "id", None) in folder_ids:
            for peer in list(getattr(item, "include_peers", [])) + list(getattr(item, "pinned_peers", [])):
                ids.add(utils.get_peer_id(peer))
    return ids


async def read_telegram(client, pipeline, connection, stats: RunStats) -> None:
    from .gig_pipeline import STREAM as GIG_STREAM
    from .kol_pipeline import STREAM as KOL_STREAM

    from . import x_radar

    cursors = load_cursors(connection)
    bootstrap = not cursors
    collect_x = x_radar.enabled()
    if collect_x:
        x_radar.ensure_table(connection)
    skip = _ids_env("PARSER_SKIP_CHATS")
    folder_ids = _ids_env("PARSER_FOLDER_IDS")
    allowed = await folder_chats(client, folder_ids)
    max_per_chat = max(10, _int_env("PARSER_MAX_PER_CHAT", 300))
    include_archived = os.getenv("PARSER_INCLUDE_ARCHIVED", "0").strip() == "1"
    before = _decisions(connection, (KOL_STREAM, GIG_STREAM))

    last_read = kv_get(connection, READ_KEY)
    since = None if bootstrap or last_read is None else float(last_read) - READ_OVERLAP_S
    read_started = time.time()
    dialogs = []
    async for dialog in client.iter_dialogs(archived=None if include_archived else False, ignore_migrated=True):
        stats.scanned += 1
        if since is not None and not dialog.pinned and dialog.date is not None and dialog.date.timestamp() < since:
            break
        if wanted_dialog(dialog, allowed, skip):
            dialogs.append(dialog)
    if not include_archived:
        # archived groups that the two-weekly KOL scan found offers in (offer_parser.kol_scan)
        from .kol_scan import extra_chats

        extra = set(extra_chats(connection)) - skip
        if extra:
            async for dialog in client.iter_dialogs(archived=True, ignore_migrated=True):
                stats.scanned += 1
                if since is not None and not dialog.pinned and dialog.date is not None and dialog.date.timestamp() < since:
                    break
                if dialog.id in extra:
                    dialogs.append(dialog)
    for dialog in dialogs:
        top = int(getattr(dialog.dialog, "top_message", 0) or 0)
        title = dialog.name or ""
        last = cursors.get(dialog.id)
        if last is None and since is None:
            # The very first run: start every chat from its newest message.
            save_cursor(connection, dialog.id, top, title)
            stats.new_chats += 1
            continue
        if last is None:
            # A chat seen for the first time later (joined, or quiet until now): read only the
            # messages posted since the previous run, never its history.
            stats.new_chats += 1
            last = 0
        if top <= last:
            continue
        stats.active_chats += 1
        messages = []
        try:
            async for message in client.iter_messages(dialog.input_entity, min_id=last, limit=max_per_chat if last else 50):
                messages.append(message)
        except Exception as exc:  # one broken chat must not stop the run
            LOGGER.warning("Чат %s не прочитан: %s", dialog.id, exc)
            continue
        newest = last
        for message in sorted(messages, key=lambda item: item.id):
            newest = max(newest, message.id)
            if since is not None and last == 0 and message.date.timestamp() < since:
                continue
            if message.out or not (message.raw_text or "").strip():
                continue
            stats.messages += 1
            pipeline.selected_by_id[dialog.id] = title
            await pipeline.handle(message)
            if collect_x:
                stats.x_links += x_radar.note_message(connection, dialog.id, message, title)
        save_cursor(connection, dialog.id, max(newest, top if len(messages) < max_per_chat else newest), title)
        connection.commit()
    kv_set(connection, READ_KEY, str(read_started))
    stats.chats = int(connection.execute("SELECT COUNT(*) FROM chat_cursors").fetchone()[0])
    connection.commit()
    after = _decisions(connection, (KOL_STREAM, GIG_STREAM))
    stats.kol = after[0] - before[0]
    stats.gigs = after[1] - before[1]
    if bootstrap:
        stats.notes.append("bootstrap")


TELEGRAM_RETRY_DELAYS_S = (20, 40, 60)


def telegram_outage(exc: Exception) -> bool:
    """Telegram's own short failures (e.g. around 00:00 UTC), not ours. After request_retries "internal
    error" answers Telethon gives up with a plain ValueError. raise_last_call_error would name the real
    error, but then is_user_authorized() takes an outage for a dead session."""
    if isinstance(exc, ValueError):
        return str(exc).startswith("Request was unsuccessful")
    return isinstance(exc, (ConnectionError, asyncio.TimeoutError))


async def read_telegram_patiently(client, pipeline, connection, stats: RunStats) -> None:
    """Check the login and read the chats, waiting out a short Telegram outage. Safe to repeat: every
    chat read before the failure has its cursor saved."""
    for delay in (*TELEGRAM_RETRY_DELAYS_S, None):
        try:
            if not client.is_connected():
                await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError("сессия Telegram недействительна: запусти deploy/gh_login.py заново")
            return await read_telegram(client, pipeline, connection, stats)
        except Exception as exc:
            if delay is None or not telegram_outage(exc):
                raise
            LOGGER.warning("Telegram временно не отвечает (%s), повтор через %s с", type(exc).__name__, delay)
            stats.notes.append(f"telegram_retry={type(exc).__name__}")
            await asyncio.sleep(delay)


def _decisions(connection, streams: tuple[str, str]) -> tuple[int, int]:
    def one(stream: str) -> int:
        return int(connection.execute(
            "SELECT COUNT(*) FROM audit_decisions WHERE stream = ? AND decision = 'accepted'", (stream,)
        ).fetchone()[0])

    return one(streams[0]), one(streams[1])


async def pull_firsay(pipeline, connection, data_dir: Path, stats: RunStats) -> bool:
    from .firsay_feed import FeedConfig, pull_once

    config = FeedConfig.from_env(data_dir)
    if config is None:
        return False
    if not due(connection, FIRSAY_KEY, config.interval_s // 60):
        return True
    try:
        stats.firsay = await pull_once(pipeline, config)
    except Exception as exc:
        LOGGER.warning("Firsay недоступен: %s", exc)
        stats.notes.append(f"firsay_error={type(exc).__name__}")
        stats.firsay = 0
    kv_set(connection, FIRSAY_KEY, str(time.time()))
    return True


def push_firsay_asks(connection, data_dir: Path, stats: RunStats) -> list[str]:
    """Own offers to Firsay's ask feed, once an hour; never fails the run.

    Returns the numbers of the new asks from closed groups: the owner gets a note on each.
    """
    from .firsay_asks import AsksConfig, push_once

    config = AsksConfig.from_env(data_dir)
    if config is None or not due(connection, FIRSAY_ASKS_KEY, config.interval_s // 60):
        return []
    refs: list[str] = []
    try:
        result = push_once(connection, config)
        stats.notes.append(result.line())
        refs = result.closed_refs
    except Exception as exc:  # the unsent rows stay behind the cursor for the next hour
        LOGGER.warning("Firsay не принял офферы: %s", type(exc).__name__)
        stats.notes.append(f"asks_error={type(exc).__name__}")
    kv_set(connection, FIRSAY_ASKS_KEY, str(time.time()))
    return refs


async def note_closed_asks(client, storage, refs: list[str], target: str, stats: RunStats) -> None:
    """The owner's notes on closed-group asks; never fails the run."""
    from .closed_cards import earlier_refs, enqueue_cards

    try:
        queued = await enqueue_cards(client, storage, [*refs, *earlier_refs(storage.connection)], target)
        if queued:
            stats.notes.append(f"ask_notes={queued}")
    except Exception as exc:
        LOGGER.warning("Карточки просьб не поставлены в очередь: %s", type(exc).__name__)
        stats.notes.append(f"ask_notes_error={type(exc).__name__}")


def x_search_wanted() -> bool:
    from .x_gig_search import enabled

    return enabled() and bool(os.getenv("X_COOKIES", "").strip())


def x_search_due(connection) -> bool:
    every = max(30, _int_env("GIG_X_INTERVAL_MIN", 180))
    forced = os.getenv("X_SEARCH_NOW", "").strip().casefold() in {"1", "true"}
    return x_search_wanted() and (forced or due(connection, X_SEARCH_KEY, every))


async def search_x(pipeline, connection, stats: RunStats) -> None:
    from . import x_browser

    try:
        seen, found = await x_browser.search_round(pipeline)
        stats.x_posts, stats.x_gigs = seen, found
    except Exception as exc:
        stats.x_error = f"{type(exc).__name__}: {str(exc)[:600]}"
        LOGGER.warning("Поиск в X не удался: %s", stats.x_error)
        every = max(30, _int_env("GIG_X_INTERVAL_MIN", 180))
        fails = int(kv_get(connection, X_FAILS_KEY) or 0) + 1
        kv_set(connection, X_FAILS_KEY, str(fails))
        wait = x_retry_minutes(fails, every)
        stats.notes.append(f"x_retry_in={wait}m")
        kv_set(connection, X_SEARCH_KEY, str(time.time() - (every - wait) * 60))
        return
    kv_set(connection, X_FAILS_KEY, "0")
    kv_set(connection, X_SEARCH_KEY, str(time.time()))


def x_retry_minutes(fails: int, every: int) -> int:
    """After a failed X search: one quick retry in 30 min (new cookies, a passing hiccup), then the normal
    interval, doubling up to a day. Hammering X when it already refuses the bot gets accounts banned."""
    if fails <= 1:
        return min(30, every)
    return min(every * 2 ** (fails - 2), 24 * 60)


def update_radar(connection, stats: RunStats) -> None:
    """Metrics for the X links, then the new items to the Radar Worker; never fails the run."""
    from . import radar_push, x_radar

    if not radar_push.enabled():
        return
    try:
        if x_radar.enabled():
            x_radar.ensure_table(connection)
            counts = x_radar.refresh(connection)
            stats.notes.append("x_radar=" + ",".join(f"{key}:{value}" for key, value in counts.items()))
        stats.radar = radar_push.push(connection)
    except Exception as exc:  # the Radar is a side view: offers must still reach Saved Messages
        LOGGER.warning("Radar не обновлён:\n%s", traceback.format_exc())
        stats.radar = f"radar_error={type(exc).__name__}"


async def drain(client, storage) -> int:
    from .outbox import drain_outbox

    sent = 0
    for _ in range(20):
        batch = await drain_outbox(client, storage, limit=20)
        sent += batch
        if batch < 20:
            break
    return sent


def outbox_summary(connection) -> str:
    """Queue counts by kind of target plus the last error class, no texts (the log is public)."""
    rows = connection.execute(
        """SELECT CASE WHEN target LIKE 'bot:%' THEN 'bot' ELSE 'tg' END, status, COUNT(*)
           FROM outbox WHERE created_at >= datetime('now', '-1 day') GROUP BY 1, 2"""
    ).fetchall()
    counts = ",".join(f"{kind}_{status}={count}" for kind, status, count in rows) or "empty"
    error = connection.execute(
        "SELECT last_error FROM outbox WHERE last_error != '' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    text = f"outbox24h={counts}"
    if error:
        text += " last_send_error=" + str(error[0]).splitlines()[0][:80].replace(" ", "_")
    return text


def make_client(settings):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    session = os.getenv("TG_SESSION", "").strip()
    if not session:
        raise RuntimeError("TG_SESSION не задан: запусти deploy/gh_login.py")
    return TelegramClient(
        StringSession(session), settings.api_id, settings.api_hash,
        flood_sleep_threshold=120, request_retries=5, retry_delay=2, proxy=settings.proxy,
        device_model="Telegram Intelligence (GitHub Actions)", app_version="batch",
        receive_updates=False,
    )


def send_alert_via_bot(text: str) -> None:
    from .outbox import BOT_PREFIX, send_via_bot

    target = os.getenv("ALERT_BOT_TARGET", "").strip()
    if not target.startswith(BOT_PREFIX) or not os.getenv("GIG_BOT_TOKEN", "").strip():
        return
    try:
        send_via_bot(target[len(BOT_PREFIX):].strip(), text)
    except Exception as exc:
        LOGGER.warning("Алерт через бота не отправлен: %s", exc)


async def run(with_x: bool) -> RunStats:
    from .gig_pipeline import gig_target
    from .health_report import report_hour
    from .storage import Storage

    settings = make_settings()
    data_dir = settings.database_path.parent
    storage = Storage(settings.database_path)
    connection = storage.connection
    ensure_tables(connection)
    stats = RunStats(mode="tg+x" if with_x else "tg")
    started = datetime.now(timezone.utc)
    clock = time.monotonic()
    client = None
    alert = should_alert(connection)
    try:
        client = make_client(settings)
        pipeline = build_pipeline(settings, storage)
        await read_telegram_patiently(client, pipeline, connection, stats)
        firsay_enabled = await pull_firsay(pipeline, connection, data_dir, stats)
        closed_refs = push_firsay_asks(connection, data_dir, stats)
        await note_closed_asks(client, storage, closed_refs, settings.notify_target, stats)
        if with_x and x_search_due(connection):
            await search_x(pipeline, connection, stats)
        update_radar(connection, stats)
        if "bootstrap" in stats.notes:
            storage.enqueue_message(
                dedupe_key="batch:bootstrap", target=settings.notify_target,
                body=(
                    "✅ Парсер офферов теперь работает на GitHub Actions.\n"
                    f"Читаю чатов: {stats.chats}. Старые сообщения пропущены, новые офферы «ищут KOL» "
                    "будут приходить сюда с задержкой до 5–7 минут."
                ),
            )
        hour = report_hour()
        now_msk = datetime.now(timezone.utc).astimezone(MSK)
        # not on the very first run: no run is recorded yet, the report would say "no runs"
        if 0 <= hour <= 23 and now_msk.hour >= hour and "bootstrap" not in stats.notes:
            health_target = os.getenv("HEALTH_REPORT_TARGET", "").strip() or settings.notify_target
            day = now_msk.date().isoformat()
            if not connection.execute("SELECT 1 FROM outbox WHERE dedupe_key = ?", (f"health:{day}",)).fetchone():
                storage.enqueue_message(
                    dedupe_key=f"health:{day}", target=health_target,
                    body=build_health_report(
                        connection, firsay_enabled=firsay_enabled, x_enabled=x_search_wanted(),
                        gigs_enabled=bool(gig_target()),
                    ),
                )
        stats.sent = await drain(client, storage)
        stats.outbox = outbox_summary(connection)
    except Exception as exc:
        stats.error = type(exc).__name__
        LOGGER.error("Запуск упал:\n%s", traceback.format_exc())
        if alert:
            text = f"⚠️ Парсер офферов на GitHub упал второй раз подряд: {type(exc).__name__}: {str(exc)[:200]}"
            sent = False
            if client is not None and client.is_connected():
                try:
                    if await client.is_user_authorized():
                        await client.send_message(settings.notify_target, text, link_preview=False)
                        sent = True
                except Exception:
                    pass
            if not sent:
                send_alert_via_bot(text)
    finally:
        stats.seconds = time.monotonic() - clock
        record_run(connection, started, stats.seconds, stats)
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        storage.close()
    return stats


def setup_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    logging.getLogger("telethon").setLevel(logging.WARNING)


def trim_log(log_path: Path, keep_lines: int = 20000) -> None:
    if not log_path.exists():
        return
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    if len(lines) > keep_lines:
        log_path.write_text("\n".join(lines[-keep_lines:]) + "\n", encoding="utf-8")


def x_due_cli() -> int:
    """`python -m offer_parser.batch --x-due`: print 1 when the X search should run in this run."""
    settings = make_settings()
    connection = sqlite3.connect(settings.database_path)
    try:
        ensure_tables(connection)
        print("1" if x_search_due(connection) else "0")
    finally:
        connection.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One GitHub Actions run of the offer parser")
    parser.add_argument("--x", action="store_true", help="search X for writer gigs when it is due")
    parser.add_argument("--x-due", action="store_true", help="only print whether the X search is due")
    args = parser.parse_args(argv)
    from dotenv import load_dotenv

    from .config import PROJECT_DIR

    load_dotenv(PROJECT_DIR / ".env")
    if args.x_due:
        return x_due_cli()
    log_path = Path(os.getenv("PARSER_LOG", str(PROJECT_DIR / "data" / "run.log")))
    setup_logging(log_path)
    stats = asyncio.run(run(args.x))
    trim_log(log_path)
    print(stats.line() + (" " + " ".join(stats.notes) if stats.notes else ""))
    return 1 if stats.error else 0


if __name__ == "__main__":
    sys.exit(main())
