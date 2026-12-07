# Telegram Intelligence System

A pipeline that reads every Telegram group and channel on one account, finds the messages that are worth money (people paying for KOLs and creators, ghostwriter and reply-guy gigs) and sends them to Telegram and a Mini App dashboard within minutes.

It runs for free: GitHub Actions does the work, a Cloudflare Worker starts it every 5 minutes, and nothing stays online between runs.

## In numbers

- 741 groups and channels read on every run; a run takes about a minute.
- 193 of the first 195 scheduled runs on GitHub Actions succeeded (December 2026).
- The KOL offer filter kept about 85% precision on a 30-day sample of real chats.
- ~330 automated tests, run on Python 3.11 and 3.12 in CI.
- 46 merged pull requests since October 2026.

## What it does

- KOL offers. Every new message goes through a rule-based detector (`kol_offers.py`, English and Russian) that looks for a buyer asking for KOLs, creators or paid posts, and rejects promotion sellers, agencies, salary bait, affiliate links, token-only pay, guides and scams. Hits go to Saved Messages at once.
- Writer gigs. A second filter catches reply-guy and ghostwriter vacancies and forwards them to other readers through a bot. Every 3 hours it also searches X for the same gigs through a logged-in browser session (Playwright).
- Radar Mini App. At the end of a run new offers, gigs and X posts found in chats go to a Cloudflare Worker with a D1 database, which serves a Telegram Mini App to browse, hide and save them. X metrics come from a public endpoint, no X login needed.
- Obsidian inbox bot. Short messages to the bot are sorted into diary, ideas and tasks; forwarded posts, links and files are queued, and a small script on the computer that holds the vault turns them into Markdown notes.
- Self-monitoring. A daily health report at 09:00 MSK, an alert when two runs in a row fail, and a full scan of all chats on the 1st and 15th that adds archived groups where offers showed up.
- Optional Firsay feed: classified Telegram messages from [Firsay](https://firsay.io) are pulled hourly and run through the same KOL filter.

## How it works

```
Cloudflare Worker (cron)  ── every 5 min ──▶  GitHub Actions: parser.yml
                                                  │
                     state branch (AES-256) ◀─────┤  restore cursors, outbox, filter decisions
                                                  │
                   Telegram account (Telethon) ◀──┤  read only messages newer than each chat's cursor
                                                  │
                         filters ─────────────────┤  KOL offers · writer gigs · X links
                                                  │
     Saved Messages / bots  ◀── outbox ───────────┤
     Radar Worker + D1 (Mini App) ◀── /ingest ────┘
                       ▲
     PC with the Obsidian vault ── /pull every 10 min
```

- Per-chat cursors: a run reads only what arrived since the last one and stops scanning the dialog list at the first chat with nothing new.
- A persistent outbox: a Telegram error or flood wait delays a notification instead of losing it.
- The repository and its Action logs are public, so logs print counts only (`RUN chats=741 messages=65 kol=0 ...`). The Telegram session lives in a secret; the SQLite state is encrypted before it is committed to the `state` branch.

Stack: Python 3.11+, Telethon, Playwright, SQLite, GitHub Actions, Cloudflare Workers + D1 (JavaScript).

## Repository layout

| Path | What it is |
|---|---|
| `apps/telegram-offer-parser` | The parser: batch runner, filters, outbox, health report, Radar push |
| `cloudflare/radar` | Radar Worker: Mini App, bot webhook, ingest and job queue on D1 |
| `apps/obsidian-bot` | Inbox bot logic and the vault-side note puller |
| `deploy/` | GitHub Actions setup (`GITHUB_ACTIONS.md`), Telegram login, state encryption, Radar setup |
| `tools/` | Full chat history exporter, KOL offer scanner over Telegram global search |
| `apps/miniapp`, `services/people-radar`, `services/x-collector` | Earlier server version (VM with systemd, LLM-ranked X digest, browser X collector). Kept and tested, not running now |

## Run it

On GitHub Actions (how it runs in production): fork, then follow [deploy/GITHUB_ACTIONS.md](deploy/GITHUB_ACTIONS.md). You need a Telegram `api_id`/`api_hash`, a session made with `python deploy/gh_login.py`, a random `STATE_KEY`, and the variable `PARSER_ENABLED=1`. The first run only records where each chat ends, so nothing old is sent.

Locally:

```bash
git clone https://github.com/Floopi10/telegram-intelligence-system.git
cd telegram-intelligence-system
cp .env.example .env          # fill it in, never commit it
python3 -m venv .venv && . .venv/bin/activate
pip install -e apps/telegram-offer-parser
offer-parser --help
```

Tests: `cd apps/telegram-offer-parser && python -m unittest discover -s tests`.

## Limits

- Use it only with accounts and chats you are allowed to read, and respect Telegram flood waits and X automation rules.
- The repository has no sessions, cookies, tokens, chat exports, databases or collected data.
- The X search needs fresh cookies when X asks the account to pass a check; the health report says so.

## Status

In daily use since October 2026; moved from a VM to GitHub Actions and Cloudflare in December 2026. The LLM-ranked X digest and the knowledge stream from the server version are not migrated.

## License

AGPL-3.0. If you host a modified version, you must publish its source under the same license.
