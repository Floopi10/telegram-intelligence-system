"""X search for writer gigs from a GitHub Actions run: headless Chromium with the account's cookies.

The old setup asked a collector on its own VM; that VM is gone, so the run starts Playwright
itself, loads the cookies from the secret X_COOKIES and opens the "Latest" tab of x.com/search
for every query of x_gig_search (services/x-collector/x_search.py does the page work). Read only:
write operations are aborted by the same guard the collector used.

X_COOKIES: either the JSON export of a cookie extension (a list of {"name", "value", ...}) or a
header line "auth_token=...; ct0=...". Only auth_token and ct0 are required.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

LOGGER = logging.getLogger(__name__)
COLLECTOR_DIR = Path(__file__).resolve().parents[3] / "services" / "x-collector"
BLOCKED = (
    "CreateTweet", "DeleteTweet", "FavoriteTweet", "UnfavoriteTweet",
    "CreateRetweet", "DeleteRetweet", "CreateBookmark", "DeleteBookmark",
    "CreateFriendship", "DestroyFriendship", "SendMessage", "/logout",
)
NEEDED = ("auth_token", "ct0")


def user_agent(version: str) -> str:
    """A normal Chrome on Linux with the real major version: an old fixed Chrome/131 on a newer browser,
    or a Windows UA on a Linux runner, is an easy bot sign."""
    major = (version or "").split(".")[0] or "140"
    return f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"


def parse_cookies(raw: str) -> list[dict]:
    """Playwright cookies for .x.com from either a JSON export or a Cookie header line."""
    raw = (raw or "").strip()
    pairs: dict[str, str] = {}
    if raw.startswith("[") or raw.startswith("{"):
        data = json.loads(raw)
        if isinstance(data, dict):
            data = data.get("cookies", [data])
        for item in data:
            name, value = str(item.get("name") or ""), str(item.get("value") or "")
            domain = str(item.get("domain") or ".x.com")
            if name and value and ("x.com" in domain or "twitter.com" in domain):
                pairs[name] = value
    else:
        # "auth_token=...; ct0=...", one "name=value" / "name: value" per line, or rows copied
        # from the DevTools cookie table ("name<TAB>value<TAB>domain...")
        for part in raw.replace("\r", "").replace("\n", ";").split(";"):
            part = part.strip()
            for separator in ("=", "\t", ":", " "):
                if separator in part:
                    name, value = part.split(separator, 1)
                    value = value.strip().split("\t")[0].strip().strip('"')
                    if name.strip() and value:
                        pairs[name.strip()] = value
                    break
    missing = [name for name in NEEDED if name not in pairs]
    if missing:
        # names only: the values are secrets and the Actions log is public
        found = ", ".join(sorted(pairs)[:6]) or "ничего"
        raise ValueError(
            f"в X_COOKIES нет {', '.join(missing)} "
            f"(нашлось: {found}; строк {raw.count(chr(10)) + 1}, символов {len(raw)})"
        )
    return [
        {"name": name, "value": value, "domain": ".x.com", "path": "/", "secure": True,
         "httpOnly": name == "auth_token", "sameSite": "None"}
        for name, value in pairs.items()
    ]


MARKERS = ("primaryColumn", "emptyState", "error-detail", "loginButton", "signupButton", "SearchBox_Search_Input",
           "AppTabBar_Home_Link", "sheetDialog", "confirmationSheetDialog")
PHRASES = ("something went wrong", "try reloading", "rate limit", "suspended", "locked", "unusual activity",
           "verify", "sign in", "log in", "javascript is not available", "browser is no longer supported",
           "no results")


def page_report(page, context, api: list[str]) -> str:
    """What X shows instead of results. Public Actions log: only fixed markers and phrases, never page text
    or the account name."""
    try:
        seen = page.evaluate(
            """([markers, phrases]) => {
                const body = (document.body ? document.body.innerText : "").toLowerCase();
                return {
                    markers: markers.filter((m) => document.querySelector(`[data-testid="${m}"]`)),
                    phrases: phrases.filter((p) => body.includes(p)),
                    articles: document.querySelectorAll('article').length,
                    tweets: document.querySelectorAll('article[data-testid="tweet"]').length,
                    linked: document.querySelectorAll('article a[href*="/status/"]').length,
                    lang: document.querySelectorAll('article div[lang]').length,
                    chars: body.length,
                };
            }""",
            [list(MARKERS), list(PHRASES)],
        )
    except Exception as exc:
        seen = {"evaluate": type(exc).__name__}
    try:
        names = sorted({c["name"] for c in context.cookies("https://x.com")} & {"auth_token", "ct0", "twid"})
    except Exception:
        names = ["?"]
    path = page.url.split("?")[0].replace("https://x.com", "")
    return f"page={path} seen={seen} cookies={names} api={api[-6:]}"


def collect(queries: tuple[str, ...], cookies: list[dict], *, pause_s: float, limit: int = 30) -> list[dict]:
    """Posts of every query (sync Playwright; run it in a thread). Raises x_search.LoginRequired."""
    if str(COLLECTOR_DIR) not in sys.path:
        sys.path.insert(0, str(COLLECTOR_DIR))
    import x_search
    from playwright.sync_api import sync_playwright

    posts: list[dict] = []
    with sync_playwright() as playwright:
        # channel="chromium": the full browser in the new headless mode, not the stripped headless shell
        browser = playwright.chromium.launch(
            channel="chromium", headless=True,
            args=["--disable-gpu", "--disable-dev-shm-usage", "--no-first-run",
                  "--disable-blink-features=AutomationControlled"],
        )
        try:
            context = browser.new_context(
                user_agent=user_agent(browser.version), locale="en-US", viewport={"width": 1280, "height": 2000},
            )
            context.add_cookies(cookies)
            page = context.new_page()

            def guard(route):
                request = route.request
                if any(operation in request.url for operation in BLOCKED) or request.resource_type in {"image", "media", "font"}:
                    route.abort()
                else:
                    route.continue_()

            page.route("**/*", guard)
            api: list[str] = []  # X's own API answers: "SearchTimeline:200"

            def note(response):
                if "/i/api/" in response.url or "/graphql/" in response.url:
                    name = response.url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
                    if "SearchTimeline" in name or response.status >= 400:
                        api.append(f"{name}:{response.status}")

            page.on("response", note)
            for index, query in enumerate(queries):
                if index:
                    time.sleep(pause_s)
                try:
                    result = x_search.search_page(page, query, limit=limit)
                except x_search.LoginRequired:
                    raise
                except Exception as exc:
                    raise RuntimeError(f"{type(exc).__name__}; {page_report(page, context, api)}") from exc
                posts.extend(result["posts"])
        finally:
            browser.close()
    return posts


async def search_round(pipeline) -> tuple[int, int]:
    """One round of all queries through the gig filter. Returns (posts seen, gigs found)."""
    from .gig_pipeline import process_gig
    from .x_gig_search import queries, to_event

    cookies = parse_cookies(os.getenv("X_COOKIES", ""))
    try:
        pause = max(5.0, float(os.getenv("GIG_X_PAUSE_S", "20")))
    except ValueError:
        pause = 20.0
    posts = await asyncio.to_thread(collect, queries(), cookies, pause_s=pause)
    seen = found = 0
    unique: dict[str, dict] = {str(post.get("id")): post for post in posts}
    for post in unique.values():
        converted = to_event(post)
        if converted is None:
            continue
        event, title, url = converted
        seen += 1
        found += bool(await process_gig(pipeline, event, event.raw_text, title, url=url))
    LOGGER.info("X: постов %s, вакансий %s", seen, found)
    return seen, found
