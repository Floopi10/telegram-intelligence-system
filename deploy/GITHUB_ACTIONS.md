# Парсер на GitHub Actions

С декабря 2026 сервера Google нет. Парсер не висит постоянно: каждые 5 минут Cloudflare Worker
`hermes-dispatch` запускает workflow `.github/workflows/parser.yml`. Запуск длится около минуты:
он забирает из чатов только сообщения новее сохранённой точки, прогоняет их через фильтры и выходит.

Что работает:

- офферы «ищут KOL» из всех групп и каналов аккаунта (кроме архива) → Избранное, «💸 ИЩУТ KOL»;
- вакансии reply guy / гострайтер для знакомого → его бот (`GIG_NOTIFY_TARGET`, `GIG_BOT_TOKEN`);
- поиск таких вакансий в X раз в 3 часа, через куки аккаунта X (Chromium в том же запуске);
- лента Firsay (`scope=kol`) раз в час, если задан `FIRSAY_FEED_TOKEN`;
- раз в час свои новые офферы из публичных групп уходят в ленту запросов Firsay (`POST /api/asks`,
  тот же `FIRSAY_FEED_TOKEN`); закрытые чаты и сообщения без username автора не отправляются;
- ежедневный отчёт о здоровье в 09:00 МСК в Избранное;
- алерт в Избранное, когда запуск упал (один раз, до следующего успешного);
- 1-го и 15-го числа в 08:00 МСК — скан KOL-офферов по всем чатам аккаунта (`offer_parser.kol_scan`):
  архивные группы с офферами добавляются в чтение, сводка приходит в Избранное;
- в конце запуска новые офферы, вакансии и X-посты уходят в мини-приложение Radar
  (Cloudflare Worker `radar-bot`, см. `cloudflare/radar/README.md`), если заданы `RADAR_URL`
  (переменная) и `RADAR_INGEST_TOKEN` (секрет). X-посты — ссылки на x.com из чатов, метрики
  с api.fxtwitter.com, без AI-разбора.

Что не переносили: AI-разбор X-постов, knowledge-поток, старый поток вакансий.

Задержка: от 5 до ~7 минут (интервал плюс время запуска). Постоянно запущенный процесс на
GitHub держать нельзя: это нарушает правила GitHub Actions.

## Где что хранится

- Код и workflow — в публичном репозитории. Логи запусков тоже публичные, поэтому в них только
  числа (`RUN chats=… messages=… kol=…`), без названий чатов и текстов.
- Состояние (база SQLite с точками чтения, очередью отправки и решениями фильтров, `run.log`)
  — файл `state.tar.gz.enc` в ветке `state`, зашифрован AES-256 ключом из секрета `STATE_KEY`.
- Сессия Telegram — только секрет `TG_SESSION`, в репозиторий не попадает.

## Секреты (Settings → Secrets and variables → Actions)

| Секрет | Что это | Как задать |
|---|---|---|
| `STATE_KEY` | ключ шифрования состояния | случайный, задаётся один раз |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TG_SESSION` | вход в аккаунт парсера | `python deploy/gh_login.py` |
| `GIG_BOT_TOKEN` | токен бота, через который вакансии идут знакомому | `gh secret set GIG_BOT_TOKEN` |
| `GIG_NOTIFY_TARGET` | кому слать вакансии: `bot:<chat_id>`, через запятую | `gh secret set GIG_NOTIFY_TARGET` |
| `ALERT_BOT_TARGET` | необязательно: `bot:<твой chat_id>` для алерта, когда сессия Telegram слетела | `gh secret set ALERT_BOT_TARGET` |
| `FIRSAY_FEED_TOKEN` | необязательно: ключ выгрузки Firsay (`INTEL_EXPORT_TOKEN` в Vercel) | `gh secret set FIRSAY_FEED_TOKEN` |
| `X_COOKIES` | куки X: `auth_token=…; ct0=…` | `gh secret set X_COOKIES` |

Все команды — с `-R Floopi10/telegram-intelligence-system`; `gh` спросит значение сам.

## Переменные (Variables)

- `PARSER_ENABLED=1` — включает запуски (без неё workflow пропускается).
- `PARSER_FOLDER_IDS` — читать только эти папки Telegram (id через запятую); пусто — все группы и каналы.
- `PARSER_SKIP_CHATS` — chat id, которые не читать.
- `GIG_X_SEARCH=0` — выключить поиск в X; `GIG_X_INTERVAL_MIN` — интервал (по умолчанию 180).
- `FIRSAY_ASKS_PUSH=0` — не отправлять свои офферы в ленту запросов Firsay (по умолчанию отправляются).
- `KOL_NOTIFY_LIMIT` (40), `GIG_NOTIFY_LIMIT` (30), `HEALTH_REPORT_HOUR_MSK` (9).

## Первый запуск

Первый запуск только запоминает последнее сообщение каждого чата и присылает в Избранное
«✅ Парсер офферов теперь работает на GitHub Actions». Старые сообщения не отправляются.
Новый чат, в который аккаунт вступит позже, тоже читается с его последнего сообщения.

## Куки X

1. Открой x.com в браузере, где вошёл в аккаунт для поиска.
2. F12 → Application (Chrome) / Storage (Firefox) → Cookies → `https://x.com`.
3. Скопируй значения `auth_token` и `ct0`.
4. `gh secret set X_COOKIES -R Floopi10/telegram-intelligence-system` и вставь строку
   `auth_token=…; ct0=…`.

Если X попросит проверку (`x.com/account/access`), отчёт о здоровье покажет «нужны новые куки X»:
пройди проверку в браузере и обнови секрет.

## Ручной запуск и отладка

```
gh workflow run parser.yml -R Floopi10/telegram-intelligence-system
gh run list -R Floopi10/telegram-intelligence-system -w parser.yml -L 5
```
