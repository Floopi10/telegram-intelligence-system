# radar-bot: мини-приложение Radar и Obsidian-бот на Cloudflare

С декабря 2026 сервера Google нет. Всё, что жило на нём в `obsidian-miniapp` и
`obsidian-telegram-bot`, теперь работает так:

```
GitHub Actions (парсер, каждые 10 мин) ──POST /ingest──▶ Worker radar-bot ◀── Telegram (webhook /tg, мини-приложение /)
                                                            │  D1 "radar": items, hidden, saved, jobs
компьютер с vault (pull_notes.py, каждые 10 мин) ◀─/pull────┘
```

- **Radar.** Парсер в конце запуска отправляет новые офферы «ищут KOL» (вкладка «Офферы»), вакансии
  гострайтеров («Вакансии») и X-посты (`offer_parser/radar_push.py`, `x_radar.py`). X-посты — это
  ссылки на x.com из прочитанных чатов: метрики берутся с api.fxtwitter.com без входа в X, в Radar
  попадает только то, что прошло прежний фильтр `digest._quality_tier`. AI-разбора нет. Вкладка
  «Knowledge» скрыта, пока в ней нет записей: поток знаний выключен.
- **Бот.** Свои короткие сообщения он раскладывает по типам дневник/идея/задача (`src/capture.js`, копия
  `apps/obsidian-bot/capture.py`, тест сверяет обе). Остальное (пересланные посты, ссылки, фото,
  файлы, альбомы) ставит в очередь. До vault Worker не дотягивается, поэтому очередь забирает
  `apps/obsidian-bot/pull_notes.py` на компьютере: он делает то же, что `bot.py` делал на сервере
  (AI-разбор через OpenRouter free, `vault.py`, связи), и сообщает Worker'у результат. Worker после
  этого превращает ответ бота в обычную карточку с кнопками «Категория» и «Удалить». Кнопки тоже
  выполняет компьютер при следующем заборе очереди.
- Заметки пишутся только в `Telegram/` vault'а. Захваты (дневник/идеи/задачи) дописываются в
  `Месяца/…`, `00 Inbox/Идеи.md`, `00 Inbox/Задачи.md` через `merge_queue.merge`, как и раньше.
  Если компьютер выключен, заметки ждут в D1 и придут после включения.

## Установка

Один раз, на компьютере с vault, из корня репозитория:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\radar-setup.ps1
```

Скрипт спросит токен бота, твой Telegram ID и ключ OpenRouter (ввод скрыт). Остальные токены он
создаст сам: `WEBHOOK_SECRET`, `RADAR_INGEST_TOKEN`, `PULL_TOKEN`. Дальше скрипт по порядку:
деплоит Worker, кладёт секреты (`wrangler secret bulk`), задаёт `RADAR_INGEST_TOKEN` и `RADAR_URL`
в GitHub, ставит `pull_notes.py` в `Documents\vault-tools\obsidian-pull` с задачей Планировщика
«Obsidian pull» и вызывает `/setup`: это webhook, кнопка меню Radar и команды бота.

База D1 `radar` уже создана, миграции лежат в `migrations/` (`npx wrangler d1 migrations apply radar --remote`).

После изменений в `apps/obsidian-bot`: `deploy\install-vault-puller.ps1` (`.env` сохраняется).
После изменений Worker'а: `cd cloudflare\radar; npx wrangler deploy`.

## Проверка

- `https://radar-bot.mytodofloopi.workers.dev/health` — версия и наличие токена;
- журнал компьютера: `Documents\vault-tools\obsidian-pull\pull_notes.log`;
- тесты: `node --test cloudflare/radar/test/*.mjs`, `pytest apps/telegram-offer-parser/tests`,
  `pytest apps/obsidian-bot/tests`.

## Лимиты бесплатного плана

Worker: 100 тыс. запросов в день, 10 мс CPU на запрос. Поэтому дашборд отдаёт JSON записей как
есть, без разбора. D1: 5 млн чтений и 100 тыс. записей в день. Записи Radar хранятся 3 недели,
тексты выполненных заданий бота стираются через неделю.
