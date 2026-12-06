"""Log the parser's Telegram account in once and save the session as GitHub secrets.

Run it on your own computer (Windows PowerShell or WSL), not on GitHub:

    python -m pip install --user telethon==1.44.0
    python deploy/gh_login.py

It asks for api_id and api_hash (https://my.telegram.org -> API development tools), the phone
number, the login code Telegram sends, and the cloud password if the account has one. Nothing is
printed: api_id, api_hash and the session go straight into `gh secret set` of the repository
(TELEGRAM_API_ID, TELEGRAM_API_HASH, TG_SESSION). Without gh the session is written to a file
readable only by you, with the command to upload it.

The session gives full access to the account. It exists only as a GitHub secret; end it at any
time in Telegram: Settings -> Devices -> "Telegram Intelligence (GitHub Actions)".
"""
from __future__ import annotations

import asyncio
import getpass
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = os.getenv("PARSER_REPO", "Floopi10/telegram-intelligence-system")


def set_secret(name: str, value: str) -> bool:
    gh = shutil.which("gh")
    if not gh:
        return False
    result = subprocess.run(
        [gh, "secret", "set", name, "-R", REPO], input=value, text=True, capture_output=True,
    )
    if result.returncode != 0:
        print(f"gh secret set {name} не сработал: {result.stderr.strip()[:300]}")
        return False
    print(f"секрет {name} сохранён в {REPO}")
    return True


async def login(api_id: int, api_hash: str) -> str:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    client = TelegramClient(
        StringSession(), api_id, api_hash,
        device_model="Telegram Intelligence (GitHub Actions)", app_version="batch",
    )
    await client.start(
        phone=lambda: input("Телефон аккаунта (+7...): ").strip(),
        code_callback=lambda: input("Код из Telegram: ").strip(),
        password=lambda: getpass.getpass("Облачный пароль (2FA), если есть: "),
    )
    me = await client.get_me()
    print(f"Вход выполнен: {me.first_name or ''} (id {me.id})")
    session = client.session.save()
    await client.disconnect()
    return session


def main() -> int:
    try:
        api_id = int(input("api_id (цифры с my.telegram.org): ").strip())
    except ValueError:
        print("api_id — это число")
        return 2
    api_hash = getpass.getpass("api_hash (ввод не показывается): ").strip()
    if len(api_hash) < 16:
        print("api_hash слишком короткий")
        return 2
    session = asyncio.run(login(api_id, api_hash))
    ok = set_secret("TELEGRAM_API_ID", str(api_id)) and set_secret("TELEGRAM_API_HASH", api_hash)
    ok = ok and set_secret("TG_SESSION", session)
    if ok:
        print("Готово: все три секрета в GitHub, локально ничего не сохранено.")
        return 0
    path = Path.home() / ".tg_session_parser.txt"
    path.write_text(session, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    print(
        "gh недоступен. Сессия записана в файл " f"{path}\n"
        "Загрузи её и удали файл:\n"
        f"  gh secret set TG_SESSION -R {REPO} < \"{path}\"\n"
        f"  gh secret set TELEGRAM_API_ID -R {REPO}\n"
        f"  gh secret set TELEGRAM_API_HASH -R {REPO}\n"
        f"  rm \"{path}\""
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
