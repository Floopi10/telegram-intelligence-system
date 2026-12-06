// Bot reply texts, Telegram HTML. Mirrors apps/obsidian-bot/ui.py; the saved-note card itself
// is rendered on the computer (pull_notes.py uses ui.saved_card) and only stored here.

export const CATEGORY_ICONS = {
  "Twitter Intelligence": "𝕏", "Вакансии": "💼", "AI": "🧠", "Claude": "🧠", "Промпты": "🧠",
  "Web3": "⛓", "AirDrop": "⛓", "Финансы": "📈", "Роботы": "🤖", "BD": "🤝", "Нетворкинг": "🤝",
  "Маркетинг": "📣", "SMM": "📣", "Шиллинг": "📣", "Контент": "✍️", "Twitter": "✍️", "YouTube": "✍️",
  "Инструменты": "🛠", "Автоматизация": "🛠", "Vibe-кодинг": "🛠", "Безопасность": "🔒", "Дизайн": "🎨",
  "Идеи": "💡", "Гайды": "📘", "Ресурсы": "📘", "Новости": "📰", "Задачи": "☑️", "Личное": "🗂",
};

// config.py defaults plus _with_required_categories, in the same order.
export const CATEGORIES = [...new Set([
  ..."AI,Идеи,AirDrop,Vibe-кодинг,Claude,Контент,Twitter,YouTube,Маркетинг,Дизайн,SMM,Шиллинг,Амбассадорки,Нетворкинг,Промпты,Автоматизация,Безопасность,Гайды,Финансы,Задачи,Ресурсы,Новости,Личное,Другое".split(","),
  "Twitter Intelligence", "Вакансии", "Web3", "BD", "AI", "Роботы",
  "Финансы", "Маркетинг", "Контент", "Инструменты", "Безопасность",
])];

export const CAPTURE_LABELS = { log: ["📅", "В дневник"], idea: ["💡", "В идеи"], task: ["☑️", "В задачи"] };

export const icon = (category) => CATEGORY_ICONS[category] || "🗂";
export const esc = (value) => String(value ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

export function plural(count, one, few, many) {
  const tail = count % 100;
  if (tail >= 11 && tail <= 14) return many;
  const last = count % 10;
  if (last === 1) return one;
  if (last >= 2 && last <= 4) return few;
  return many;
}

export function queuedText(text, mediaCount) {
  const parts = [];
  const n = (text || "").split(/\s+/u).filter(Boolean).length;
  if (n) parts.push(`${n} ${plural(n, "слово", "слова", "слов")}`);
  if (mediaCount) parts.push(`${mediaCount} ${plural(mediaCount, "вложение", "вложения", "вложений")}`);
  return `⏳ <b>Принято, жду компьютер</b>\n<i>${esc(parts.join(" · ") || "пустое сообщение")}</i>\n` +
    "Заметку разберёт и положит в vault компьютер: обычно в течение 10 минут, если он включён.";
}

export function captureCard(kind, line, relativePath) {
  const [emoji, label] = CAPTURE_LABELS[kind];
  return `${emoji} <b>${label}</b>\n<i>${esc(line)}</i>\n<code>${esc(relativePath)}</code>\n` +
    "<i>Попадёт в Obsidian через 10 минут, когда компьютер заберёт очередь; до этого можно поправить кнопками.</i>";
}

export const captureUndoneText = (line) => `↩️ <b>Отменено</b>\n<s>${esc(line)}</s>`;
export const captureDoneText = (line, path) => `✅ <b>Записано</b>\n<i>${esc(line)}</i>\n<code>${esc(path)}</code>`;
export const categoryPickerText = (title) => `📁 <b>Куда перенести?</b>\n<i>${esc(title)}</i>`;
export const deleteConfirmText = (title) =>
  `🗑 <b>Удалить заметку?</b>\n<i>${esc(title)}</i>\n\nОна переедет в корзину Obsidian (.trash), её можно будет вернуть.`;
export const deletedText = (title) =>
  `🗑 <b>Заметка в корзине</b>\n<i>${esc(title)}</i>\nВернуть можно из папки .trash в Obsidian.`;
export const pendingOpText = (title, what) =>
  `⏳ <b>${esc(what)}</b>\n<i>${esc(title)}</i>\nСделаю, когда компьютер заберёт очередь.`;
export const failureText = () =>
  "❌ <b>Заметка не сохранена</b>\nПерешли сообщение ещё раз. Если повторится, причина в журнале pull_notes на компьютере.";

export function welcomeText(today) {
  return "<b>Obsidian Inbox</b>\n" +
    "Пересылай сюда посты, ссылки, фото и файлы: я разберу их и положу заметку в нужную папку vault.\n\n" +
    `Сегодня сохранено: <b>${today}</b> ${plural(today, "заметка", "заметки", "заметок")}\n\n` +
    "<b>Свои мысли раскладываю сам</b>\n«оплатил Claude» → дневник в Месяца\n«идея: …» → идеи, «надо …» → задачи\n" +
    "Пересланные посты и ссылки → заметки\n\n" +
    "<b>Команды</b>\n/stats — что сохранено за неделю\n/help — категории\n\n" +
    "<i>Заметки пишет в vault компьютер раз в 10 минут. Дашборд Radar открывается кнопкой меню слева от поля ввода.</i>";
}

export function helpText() {
  return "<b>Категории</b>\nAI выбирает одну. Сообщения парсера сохраняются без повторного запроса к AI.\n\n" +
    CATEGORIES.map((name) => `${icon(name)} ${esc(name)}`).join("\n");
}

export function statsText({ today, week, total, top, last, waiting }) {
  const lines = ["<b>Vault за неделю</b>", `Сегодня: <b>${today}</b> · 7 дней: <b>${week}</b> · всего через бота: <b>${total}</b>`];
  if (top.length) {
    const max = Math.max(...top.map((row) => row.count));
    lines.push("");
    for (const row of top) {
      lines.push(`${icon(row.category)} ${esc(row.category)}  <code>${"▰".repeat(Math.max(1, Math.round(row.count / max * 8)))}</code> ${row.count}`);
    }
  } else {
    lines.push("", "<i>За неделю заметок нет.</i>");
  }
  if (last) lines.push("", `Последняя: <i>${esc(last)}</i>`);
  if (waiting) lines.push("", `⏳ Ждут компьютера: <b>${waiting}</b>`);
  return lines.join("\n");
}
