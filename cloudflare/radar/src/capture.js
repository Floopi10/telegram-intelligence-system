// Port of apps/obsidian-bot/capture.py: route the owner's own short messages into the diary,
// ideas and tasks notes. Keep both copies in step (test/capture.test.mjs compares them).
// JavaScript \b is ASCII-only, so word ends use a Unicode lookahead instead.

const END = "(?![\\p{L}\\p{N}_])";

export const MONTHS = [
  "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
  "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
];
export const KINDS = ["log", "idea", "task"];
export const FIRSAY_IDEAS = "02 Projects/Мой AI проект/Разное (мысли, идеи).md";
const MAX_WORDS_FOR_LOG = 20;
const MAX_CHARS = 400;

const IDEA_PREFIX = /^(?:💡|идея|идеи|idea)\s*[:\-—]?\s*/iu;
const TASK_PREFIX = /^(?:✅|☑️|задача|todo|туду|to do)\s*[:\-—]?\s*/iu;
const LOG_PREFIX = /^(?:📅|дневник|лог)\s*[:\-—]\s*/iu;
const IDEA_PHRASES = new RegExp(
  `^(?:хочу сделать|можно сделать|можно бы|было бы круто|а что если|придумал|мысль)${END}`, "iu",
);
const TASK_START = new RegExp(`^(?:надо|нужно|не забыть|напомни)${END}|^[а-яё]+(?:ть|ться|чь)${END}`, "iu");
const IDEA_NEAR_START = /^(?:\S+\s+){1,2}(?:идея|идеи)\s*[:\-—]/iu;
const NOT_INFINITIVES = new Set([
  "опять", "ебать", "блять", "бля", "кровать", "мать", "тетрадь", "пять", "шесть", "девять",
  "десять", "двадцать", "тридцать", "сорокать", "знать",
]);
const DATE_SUFFIX = /\s(\d{1,2}\.\d{1,2})\s*$/u;
const URL_RE = /https?:\/\/|t\.me\/|www\./i;

const words = (text) => text.split(/\s+/u).filter(Boolean);

/** A capture {kind, text} for a short own message, or null to make a regular note. */
export function classify(text) {
  const raw = text || "";
  const clean = words(raw).join(" ");
  if (!clean || [...clean].length > MAX_CHARS || URL_RE.test(clean) || (raw.match(/\n/g) || []).length > 2) {
    return null;
  }
  for (const [pattern, kind] of [[IDEA_PREFIX, "idea"], [TASK_PREFIX, "task"], [LOG_PREFIX, "log"]]) {
    const match = clean.match(pattern);
    if (match) {
      const rest = clean.slice(match[0].length).trim();
      if (rest) return { kind, text: rest };
    }
  }
  if (IDEA_PHRASES.test(clean) || IDEA_NEAR_START.test(clean)) return { kind: "idea", text: clean };
  const first = clean.split(" ")[0].toLowerCase().replace(/^[,.!?]+|[,.!?]+$/gu, "");
  if (TASK_START.test(clean) && !NOT_INFINITIVES.has(first)) return { kind: "task", text: clean };
  if (words(clean).length <= MAX_WORDS_FOR_LOG) return { kind: "log", text: clean };
  return null;
}

/** Moscow wall-clock parts of a moment (the vault notes are kept in Moscow time). */
export function msk(ms = Date.now()) {
  const d = new Date(ms + 3 * 3600 * 1000);
  const pad = (n, w = 2) => String(n).padStart(w, "0");
  const parts = {
    year: d.getUTCFullYear(), month: d.getUTCMonth() + 1, day: d.getUTCDate(),
    hour: d.getUTCHours(), minute: d.getUTCMinutes(), second: d.getUTCSeconds(),
  };
  parts.iso = `${parts.year}-${pad(parts.month)}-${pad(parts.day)}T${pad(parts.hour)}:${pad(parts.minute)}:${pad(parts.second)}+03:00`;
  parts.ddmm = `${pad(parts.day)}.${pad(parts.month)}`;
  parts.date = `${parts.year}-${pad(parts.month)}-${pad(parts.day)}`;
  return parts;
}

export function formatLine(kind, text, now) {
  if (kind === "log") return DATE_SUFFIX.test(text) ? text : `${text} ${now.ddmm}`;
  if (kind === "idea") return `- ${text} (${now.ddmm})`;
  return `- [ ] ${text} ➕ ${now.date}`;
}

export function relativeTarget(kind, text, now) {
  if (kind === "log") return `Месяца/${MONTHS[now.month - 1]}.md`;
  if (kind === "idea") return text.toLowerCase().includes("firsay") ? FIRSAY_IDEAS : "00 Inbox/Идеи.md";
  return "00 Inbox/Задачи.md";
}
