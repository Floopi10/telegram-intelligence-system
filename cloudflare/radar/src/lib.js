// Pure helpers of the Worker, importable by node --test (index.js imports the mini app HTML).

export const ITEM_ID_RE = /^(?:tg:-?\d{1,20}:\d{1,25}|x:https:\/\/x\.com\/[A-Za-z0-9_]{1,15}\/status\/\d{1,25})$/;
export const KIND_LIMITS = { vacancy: 80, offer: 100, twitter: 100, knowledge: 140 };

export function same(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

export async function hmac(key, data) {
  const k = await crypto.subtle.importKey("raw", key, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return new Uint8Array(await crypto.subtle.sign("HMAC", k, data));
}

/** Telegram WebApp initData check, as validate_init_data in apps/miniapp/app.py. */
export async function validateInitData(raw, botToken, allowed, maxAge = 86_400, now = Math.floor(Date.now() / 1000)) {
  const params = new URLSearchParams(raw || "");
  const received = params.get("hash") || "";
  if (!received) throw new Error("missing_hash");
  const entries = [...params.entries()].filter(([key]) => key !== "hash").sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  const check = entries.map(([key, value]) => `${key}=${value}`).join("\n");
  const enc = new TextEncoder();
  const secret = await hmac(enc.encode("WebAppData"), enc.encode(botToken));
  const expected = [...await hmac(secret, enc.encode(check))].map((b) => b.toString(16).padStart(2, "0")).join("");
  if (!same(expected, received)) throw new Error("invalid_hash");
  const authDate = Number(params.get("auth_date") || 0);
  if (authDate <= 0 || Math.abs(now - authDate) > maxAge) throw new Error("expired");
  const user = JSON.parse(params.get("user") || "{}");
  const id = String(user.id || "");
  if (!id || (allowed.size && !allowed.has(id))) throw new Error("forbidden_user");
  return user;
}

const KINDS_IN = new Set(Object.keys(KIND_LIMITS));
export const clip = (value, limit) => {
  const text = String(value ?? "");
  return text.length <= limit ? text : text.slice(0, limit - 1) + "…";
};

/** Items come already filtered by the parser; this only bounds their size and shape. */
export function cleanItem(raw) {
  if (!raw || typeof raw !== "object") return null;
  const id = String(raw.id || "");
  const kind = String(raw.kind || "");
  if (!ITEM_ID_RE.test(id) || !KINDS_IN.has(kind)) return null;
  const ts = Date.parse(raw.date || "") || Date.now();
  const metrics = {};
  for (const key of ["views", "likes", "reposts", "replies", "bookmarks", "views_per_hour"]) {
    const value = raw.metrics && raw.metrics[key];
    if (value !== null && value !== undefined && Number.isFinite(Number(value))) metrics[key] = Number(value);
  }
  const url = typeof raw.url === "string" && /^https:\/\//.test(raw.url) ? clip(raw.url, 500) : null;
  const item = {
    id, kind,
    title: clip(raw.title, 200), text: clip(raw.text, 300), full_text: clip(raw.full_text, 6000),
    score: Math.max(0, Math.min(99, Math.round(Number(raw.score) || 0))),
    url, source: clip(raw.source, 120), date: new Date(ts).toISOString(), niche: clip(raw.niche || "Другое", 40), metrics,
  };
  if (raw.author) item.author = clip(raw.author, 60);
  if (raw.published) item.published = clip(raw.published, 40);
  if (raw.tier) item.tier = clip(raw.tier, 20);
  if (raw.reason) item.reason = clip(raw.reason, 400);
  if (raw.topic) item.topic = clip(raw.topic, 200);
  if (Array.isArray(raw.points)) item.points = raw.points.slice(0, 6).map((p) => clip(p, 350));
  return { item, ts };
}

// The owner's forum group: the bot works in one topic of it (GROUP_CHAT_ID + GROUP_THREAD_ID)
// and ignores every other topic and every other group.
export function inHomeTopic(message, env) {
  if (!env.GROUP_CHAT_ID || !env.GROUP_THREAD_ID) return false;
  return String(message.chat.id) === String(env.GROUP_CHAT_ID) && Boolean(message.is_topic_message)
    && String(message.message_thread_id) === String(env.GROUP_THREAD_ID);
}
