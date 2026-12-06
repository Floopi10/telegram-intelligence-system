#!/usr/bin/env python3
"""Write the bot's queued messages into the vault. Runs on the computer that owns the vault.

Since December 2026 the bot is a Cloudflare Worker (cloudflare/radar). It cannot reach the vault,
so it keeps a queue in D1; this script (Windows Task Scheduler, every 10 minutes) takes the queue,
does what bot.py used to do on the server and reports back, and the Worker edits its reply:

- capture: a diary/idea/task line -> Telegram/.bot-queue, merged at once by merge_queue.merge;
- note: a forwarded post, link, photo or file -> AI note in Telegram/<category>/ (llm.py, vault.py);
- radar: an item saved with the Radar button "В Obsidian" -> note without AI (machine_note.py);
- op: the card buttons "Категория" and "Удалить" -> move the note / put it in .trash.

Notes and attachments go only into the Telegram folder of the vault; captures append to the
diary and inbox notes, as merge_queue.py always did.

.env next to the script: RADAR_URL, PULL_TOKEN, OPENROUTER_API_KEY, OPENROUTER_MODEL, VAULT_PATH,
INBOX_FOLDER (default Telegram), LEDGER (merge_queue ledger file).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(HERE / ".env")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "unused-by-pull-notes")

from capture import target_path, write_queue_entry  # noqa: E402
from config import Settings, load_settings  # noqa: E402
from llm import LLM  # noqa: E402
from machine_note import structure_machine_message  # noqa: E402
from merge_queue import merge  # noqa: E402
from parser import parse_post  # noqa: E402
from tags import clean_tags  # noqa: E402
from ui import category_icon, saved_card, x_fetch_failed_text  # noqa: E402
from vault import Vault  # noqa: E402
from x_enrich import STATUS_RE, XPost, enriched_text, first_status_url, is_bare_link  # noqa: E402

log = logging.getLogger("pull-notes")
MSK = timezone(timedelta(hours=3))
USER_AGENT = "obsidian-pull-notes/1.0"


class Remote:
    """The Worker's /pull API."""

    def __init__(self, base_url: str, token: str, timeout: int = 60):
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _open(self, path: str, data: Optional[dict] = None):
        request = urllib.request.Request(
            self.base + path, method="POST" if data is not None else "GET",
            data=None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        return urllib.request.urlopen(request, timeout=self.timeout)

    def jobs(self) -> list[dict]:
        with self._open("/pull") as response:
            return json.loads(response.read().decode("utf-8"))["jobs"]

    def file(self, file_id: str) -> bytes:
        with self._open("/pull/file?" + urllib.parse.urlencode({"id": file_id})) as response:
            return response.read()

    def ack(self, results: list[dict]) -> None:
        with self._open("/pull/ack", {"results": results}) as response:
            response.read()


def fetch_x(url: str, timeout: float = 15) -> Optional[XPost]:
    """Text and metrics of an X post from api.fxtwitter.com (the server's collector is gone)."""
    match = STATUS_RE.search(url)
    if not match:
        return None
    request = urllib.request.Request(
        f"https://api.fxtwitter.com/{match.group(1)}/status/{match.group(2)}", headers={"User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            tweet = json.loads(response.read().decode("utf-8")).get("tweet") or {}
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        log.warning("X post not fetched: %s", type(exc).__name__)
        return None
    if not tweet.get("text"):
        return None
    published = tweet.get("created_timestamp")
    return XPost(
        url=url, author=str((tweet.get("author") or {}).get("screen_name") or match.group(1)),
        text=str(tweet["text"]),
        published_at=datetime.fromtimestamp(published, MSK).strftime("%Y-%m-%d %H:%M") if published else "",
        metrics={"views": tweet.get("views"), "likes": tweet.get("likes"), "reposts": tweet.get("retweets"),
                 "replies": tweet.get("replies"), "bookmarks": tweet.get("bookmarks")},
    )


METRIC_NAMES = (("views", "Просмотры"), ("likes", "Лайки"), ("reposts", "Репосты"),
                ("replies", "Ответы"), ("bookmarks", "Закладки"))


def machine_text(item: dict) -> str:
    """A Radar item in the parser's message format (machine_text of the old apps/miniapp/app.py)."""
    if item.get("kind") == "twitter":
        lines = [
            "TWITTER INTELLIGENCE FROM TELEGRAM", "",
            "Тип: Twitter Intelligence",
            f"Чат: {item.get('source') or 'Radar'}",
            f"X URL: {item['url']}",
            f"AI score: {item.get('score', 0)}/10",
            f"Тема: {item.get('topic') or item.get('niche') or 'X'}",
            f"Хук: {item['title']}", "",
            "Полный разбор:", item.get("full_text") or item.get("reason") or item["title"],
        ]
        if item.get("points"):
            lines.extend(["", "Ключевые мысли:", *(f"- {point}" for point in item["points"])])
        metrics = item.get("metrics") or {}
        shown = [f"- {label}: {metrics[key]}" for key, label in METRIC_NAMES if metrics.get(key) is not None]
        if shown:
            lines.extend(["", "Реальные метрики X:", *shown])
        lines.extend(["", "Цитата и источник:", item["url"]])
    else:
        kind = {"vacancy": "Вакансия", "offer": "Оффер"}.get(item.get("kind"), "Знание")
        lines = [
            "KNOWLEDGE CANDIDATE FROM TELEGRAM", "",
            f"Тип: {kind}",
            f"Ниша: {item.get('niche') or 'Другое'}",
            f"Чат: {item.get('source') or 'Telegram'}",
            f"Knowledge score: {item.get('score', 0)}",
            f"Источник: {item.get('url') or 'прямой ссылки нет'}", "",
            "Оригинальный текст:", item.get("full_text") or item.get("text") or "",
        ]
    text = "\n".join(lines)
    return text if len(text) <= 3900 else text[:3899] + "…"


@dataclass
class Puller:
    settings: Settings
    vault: Vault
    llm: LLM
    remote: Remote
    ledger: Path
    cache_path: Path = HERE / "done_jobs.json"
    fetch_post: Callable[[str], Optional[XPost]] = fetch_x

    def relative(self, path: Path) -> str:
        try:
            return path.relative_to(self.settings.inbox_path).as_posix()
        except ValueError:
            return path.name

    def inbox_note(self, relative: str) -> Optional[Path]:
        """A note path the Worker sent back, only if it stays inside the Telegram folder."""
        if not relative:
            return None
        path = (self.settings.inbox_path / relative).resolve()
        inbox = self.settings.inbox_path.resolve()
        return path if inbox in path.parents and path.suffix == ".md" else None

    def card(self, structured, parsed, note_path: Path, media_count: int, route: str, x_metrics=None) -> str:
        return saved_card(
            title=structured.title, summary=structured.summary, category=structured.category,
            tags=clean_tags(parsed.tags, structured.suggested_tags), media_count=media_count,
            note_path=note_path, inbox_path=self.settings.inbox_path, route=route, x_metrics=x_metrics,
        )

    async def note(self, job: dict) -> dict:
        payload = job["payload"]
        text = str(payload.get("text") or "")
        media_paths: list[Path] = []
        for media in payload.get("media") or []:
            if not media or not media.get("file_id"):
                continue
            try:
                media_paths.append(await self.vault.save_media(self.remote.file(media["file_id"]), media.get("name") or "file"))
            except Exception as exc:  # a too big or expired file must not lose the note
                log.warning("attachment not saved: %s", type(exc).__name__)
        parsed = parse_post(text)
        raw_for_llm = text or "[Пост без текста, только вложения: " + ", ".join(p.name for p in media_paths) + "]"
        structured = structure_machine_message(raw_for_llm)
        machine = structured is not None
        x_metrics = None
        x_url = None if machine else first_status_url(text)
        if x_url:
            post = self.fetch_post(x_url)
            if post is not None:
                raw_for_llm = enriched_text(raw_for_llm, post)
                x_metrics = post.metrics
            elif is_bare_link(text) and not media_paths:
                return {"status": "failed", "card": x_fetch_failed_text(x_url)}
        if structured is None:
            structured = await self.llm.structure(raw_for_llm)
        note_path = await self.vault.save_note(
            structured=structured, parsed=parsed, media_paths=media_paths,
            source_url=payload.get("source_url"), chat_title=payload.get("chat_title"), author=payload.get("author"),
        )
        route = "machine" if machine else "fallback" if structured.fallback else "ai"
        source = x_url or payload.get("source_url") or next((u for u in parsed.urls if u.startswith("https://")), None)
        return {
            "status": "done", "note_path": self.relative(note_path), "title": structured.title,
            "category": structured.category, "source_url": source,
            "card": self.card(structured, parsed, note_path, len(media_paths), route, x_metrics),
        }

    async def radar(self, job: dict) -> dict:
        item = job["payload"]["item"]
        text = machine_text(item)
        structured = structure_machine_message(text)
        if structured is None:
            return {"status": "failed"}
        parsed = parse_post(text)
        note_path = await self.vault.save_note(
            structured=structured, parsed=parsed, media_paths=[], source_url=item.get("url"),
            chat_title=item.get("source"), author=item.get("author"),
        )
        return {
            "status": "done", "note_path": self.relative(note_path), "title": structured.title,
            "category": structured.category, "card": self.card(structured, parsed, note_path, 0, "machine"),
        }

    def capture(self, job: dict) -> dict:
        payload = job["payload"]
        created = datetime.fromisoformat(payload["created"])
        write_queue_entry(self.settings.vault_path, f"w{job['id']}", payload["kind"], payload["text"], created)
        target = target_path(self.settings.vault_path, payload["kind"], payload["text"], created)
        return {"status": "done", "note_path": target.relative_to(self.settings.vault_path).as_posix()}

    def op(self, job: dict) -> dict:
        payload = job["payload"]
        path = self.inbox_note(job.get("note_path") or "")
        if path is None or not path.exists():
            return {"status": "failed", "error": "missing"}
        if payload.get("action") == "trash":
            self.vault.trash_note(path)
            return {"status": "done"}
        category = str(payload.get("category") or "")
        if category not in self.settings.categories:
            return {"status": "failed"}
        old_relative = self.relative(path)
        moved = self.vault.move_note(path, category)
        card = str(job.get("card") or "")
        old_category = str(job.get("category") or "")
        if card:
            card = card.replace(f"<code>{escape(old_relative)}</code>", f"<code>{escape(self.relative(moved))}</code>")
            if old_category:
                card = card.replace(f"{category_icon(old_category)} {escape(old_category)}",
                                    f"{category_icon(category)} {escape(category)}", 1)
        return {"status": "done", "note_path": self.relative(moved), "card": card}

    def _done_cache(self) -> dict:
        try:
            return json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    async def run_once(self) -> dict:
        jobs = self.remote.jobs()
        results, counts = [], {}
        captured = False
        # A job whose report did not reach the Worker comes back later: answer it from the cache
        # instead of writing the note a second time.
        cache = self._done_cache()
        for job in jobs:
            kind = job.get("type")
            if str(job["id"]) in cache:
                results.append({"id": job["id"], **cache[str(job["id"])]})
                continue
            try:
                if kind == "note":
                    result = await self.note(job)
                elif kind == "radar":
                    result = await self.radar(job)
                elif kind == "capture":
                    result = self.capture(job)
                    captured = True
                elif kind == "op":
                    result = self.op(job)
                else:
                    result = {"status": "failed"}
            except Exception:
                log.exception("job %s (%s) failed", job.get("id"), kind)
                result = {"status": "failed"}
            results.append({"id": job["id"], **result})
            cache[str(job["id"])] = result
            counts[f"{kind}_{result['status']}"] = counts.get(f"{kind}_{result['status']}", 0) + 1
        if captured:
            merged = merge(self.settings.vault_path, self.ledger, datetime.now(MSK), min_age=timedelta(0))
            counts["merged"] = merged["merged"]
        if results:
            recent = sorted(cache, key=int)[-500:]
            self.cache_path.write_text(json.dumps({key: cache[key] for key in recent}, ensure_ascii=False), encoding="utf-8")
            self.remote.ack(results)
        return counts


def build() -> Puller:
    settings = load_settings()
    base_url = os.getenv("RADAR_URL", "").strip()
    token = os.getenv("PULL_TOKEN", "").strip()
    if not base_url or not token:
        raise RuntimeError("RADAR_URL и PULL_TOKEN должны быть в .env рядом со скриптом")
    ledger = Path(os.getenv("LEDGER", str(HERE / "processed.txt"))).expanduser()
    return Puller(
        settings=settings, vault=Vault(settings),
        llm=LLM(settings.openrouter_api_key, settings.openrouter_model, settings.categories),
        remote=Remote(base_url, token), ledger=ledger,
    )


def main() -> int:
    logging.basicConfig(
        filename=str(HERE / "pull_notes.log"), level=logging.INFO, encoding="utf-8",
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    lock = HERE / ".pull.lock"
    try:
        if lock.exists() and datetime.now().timestamp() - lock.stat().st_mtime < 20 * 60:
            log.info("another run is still working")
            return 0
        lock.write_text(str(os.getpid()), encoding="utf-8")
        counts = asyncio.run(build().run_once())
        if counts:
            log.info("run: %s", " ".join(f"{key}={value}" for key, value in sorted(counts.items())))
        return 0
    except Exception:
        log.exception("run failed")
        return 1
    finally:
        lock.unlink(missing_ok=True)
        _trim_log(HERE / "pull_notes.log")


def _trim_log(path: Path, keep: int = 5000) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) > keep * 2:
            path.write_text("\n".join(lines[-keep:]) + "\n", encoding="utf-8")
    except OSError:
        pass


if __name__ == "__main__":
    raise SystemExit(main())
