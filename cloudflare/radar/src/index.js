// radar-bot: the Radar mini app and the Obsidian Telegram bot on Cloudflare (December 2026, after the
// GCP server was stopped).
//
//   GET  /                 mini app (apps/miniapp/index.html)
//   GET  /api/dashboard    Radar data from D1           (Telegram initData)
//   POST /api/hide|save    hide an item / queue it for Obsidian
//   POST /ingest           new items from the parser    (Bearer RADAR_INGEST_TOKEN, GitHub Actions)
//   POST /tg               Telegram webhook             (X-Telegram-Bot-Api-Secret-Token = WEBHOOK_SECRET)
//   GET  /pull, /pull/file, POST /pull/ack              (Bearer PULL_TOKEN, pull_notes.py on the computer)
//   GET  /setup            points the bot's webhook and menu button at this Worker (idempotent)
//
// The vault lives only on the owner's computer, so the bot queues notes here and the computer
// writes them. Secrets: TELEGRAM_BOT_TOKEN, ALLOWED_USER_IDS, WEBHOOK_SECRET, RADAR_INGEST_TOKEN, PULL_TOKEN.

import HTML from "../../../apps/miniapp/index.html";
import { classify, formatLine, msk, relativeTarget, KINDS } from "./capture.js";
import * as ui from "./ui.js";
import { ITEM_ID_RE, KIND_LIMITS, cleanItem, clip, inHomeTopic, same, validateInitData } from "./lib.js";

const VERSION = "3.0-cf";
const DAY = 86_400_000;
const CAPTURE_EDIT_WINDOW = 10 * 60_000;  // buttons may change a capture this long before the computer takes it
const NOTE_SETTLE = 15_000;               // album parts arrive as separate updates
const TAKEN_TIMEOUT = 30 * 60_000;

const json = (data, status = 200) => new Response(JSON.stringify(data), {
  status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
});

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;
    try {
      if (request.method === "GET" && (path === "/" || path === "/index.html")) {
        return new Response(HTML, { headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store, no-cache, must-revalidate" } });
      }
      if (path === "/health") return json({ status: "ok", version: VERSION, bot: Boolean(env.TELEGRAM_BOT_TOKEN) });
      if (path === "/api/dashboard" && request.method === "GET") return withUser(request, env, () => dashboard(env));
      if (path === "/api/hide" && request.method === "POST") return withUser(request, env, () => hide(request, env));
      if (path === "/api/save" && request.method === "POST") return withUser(request, env, () => saveItem(request, env));
      if (path === "/ingest" && request.method === "POST") {
        if (!bearer(request, env.RADAR_INGEST_TOKEN)) return json({ error: "unauthorized" }, 401);
        return ingest(request, env);
      }
      if (path === "/tg" && request.method === "POST") {
        if (!env.WEBHOOK_SECRET || !same(request.headers.get("x-telegram-bot-api-secret-token") || "", env.WEBHOOK_SECRET)) {
          return new Response("forbidden", { status: 403 });
        }
        const update = await request.json();
        await onUpdate(update, env);
        return new Response("ok");
      }
      if (path.startsWith("/pull")) {
        if (!bearer(request, env.PULL_TOKEN)) return json({ error: "unauthorized" }, 401);
        if (path === "/pull" && request.method === "GET") return pull(env);
        if (path === "/pull/file" && request.method === "GET") return pullFile(url, env);
        if (path === "/pull/ack" && request.method === "POST") return ack(request, env);
      }
      if (path === "/setup" && request.method === "GET") return setup(url, env);
      return new Response("not found", { status: 404 });
    } catch (error) {
      console.log(`error ${path}: ${error && error.stack || error}`);
      return json({ error: "internal" }, 500);
    }
  },
};

// ------------------------------------------------------------------ auth

function bearer(request, token) {
  const header = request.headers.get("authorization") || "";
  return Boolean(token) && same(header, `Bearer ${token}`);
}

const allowedIds = (env) => new Set(String(env.ALLOWED_USER_IDS || "").split(",").map((v) => v.trim()).filter(Boolean));

async function withUser(request, env, handler) {
  try {
    await validateInitData(request.headers.get("x-telegram-init-data") || "", env.TELEGRAM_BOT_TOKEN || "", allowedIds(env));
  } catch (error) {
    return json({ error: String(error.message || error) }, 401);
  }
  return handler();
}

// ------------------------------------------------------------------ Radar

function mskDayStart(ms = Date.now()) {
  return Math.floor((ms + 3 * 3600_000) / DAY) * DAY - 3 * 3600_000;
}

async function dashboard(env) {
  const now = Date.now();
  const since = now - 7 * DAY;
  const today = mskDayStart(now);
  const kinds = Object.keys(KIND_LIMITS);
  const listSql = `SELECT payload, EXISTS(SELECT 1 FROM saved s WHERE s.item_id = i.id) AS saved FROM items i
    WHERE kind = ? AND first_seen >= ? AND NOT EXISTS(SELECT 1 FROM hidden h WHERE h.item_id = i.id)
    ORDER BY ts DESC LIMIT ?`;
  const statements = kinds.map((kind) => env.DB.prepare(listSql).bind(kind, since, KIND_LIMITS[kind]));
  statements.push(
    env.DB.prepare(`SELECT kind, COUNT(*) AS n FROM items WHERE ts >= ? AND NOT EXISTS(SELECT 1 FROM hidden h WHERE h.item_id = items.id) GROUP BY kind`).bind(today),
    env.DB.prepare(`SELECT COUNT(DISTINCT source) AS n FROM items WHERE kind != 'twitter' AND first_seen >= ?`).bind(today),
    env.DB.prepare(`SELECT source AS name, COUNT(*) AS count FROM items WHERE kind != 'twitter' AND first_seen >= ? AND source != ''
      GROUP BY source ORDER BY count DESC LIMIT 6`).bind(since),
    env.DB.prepare(`SELECT COUNT(*) AS n FROM hidden`),
    env.DB.prepare(`SELECT payload FROM day_stats WHERE day = ?`).bind(msk(now).date),
    env.DB.prepare(`SELECT MAX(updated_at) AS t FROM items`),
  );
  const results = await env.DB.batch(statements);
  // Payloads go out as stored, without a parse/stringify round trip (the free plan has 10 ms of CPU).
  const lists = {};
  kinds.forEach((kind, index) => {
    lists[kind] = "[" + results[index].results.map((row) => (row.saved ? `{"saved":true,${row.payload.slice(1)}` : row.payload)).join(",") + "]";
  });
  const [todayRows, sourcesToday, topSources, hiddenCount, dayStats, lastIngest] = results.slice(kinds.length).map((r) => r.results);
  const counts = Object.fromEntries(todayRows.map((row) => [row.kind, row.n]));
  let decisions = {};
  try { decisions = dayStats.length ? JSON.parse(dayStats[0].payload) : {}; } catch { decisions = {}; }
  const accepted = Number(decisions.accepted || 0);
  const rejected = Number(decisions.rejected || 0);
  const duplicates = Number(decisions.duplicates || 0);
  const total = accepted + rejected + duplicates;
  const stats = {
    vacancies_today: counts.vacancy || 0,
    knowledge_today: counts.knowledge || 0,
    offers_today: counts.offer || 0,
    twitter_today: counts.twitter || 0,
    sources_today: sourcesToday[0]?.n || 0,
    accepted, rejected, duplicates,
    acceptance_rate: total ? Math.round(accepted / total * 1000) / 10 : 0,
  };
  const body = `{"stats":${JSON.stringify(stats)},"vacancies":${lists.vacancy},"twitter":${lists.twitter},` +
    `"knowledge":${lists.knowledge},"offers":${lists.offer},"niches":{},"top_sources":${JSON.stringify(topSources)},` +
    `"hidden_count":${hiddenCount[0]?.n || 0},"updated_at":${Math.floor(now / 1000)},` +
    `"ingested_at":${Math.floor((lastIngest[0]?.t || 0) / 1000)}}`;
  return new Response(body, { headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" } });
}

async function readItemId(request) {
  let body;
  try { body = await request.json(); } catch { return [null, json({ error: "invalid_body" }, 400)]; }
  const id = body && typeof body === "object" ? String(body.id || "") : "";
  if (!ITEM_ID_RE.test(id)) return [null, json({ error: "invalid_id" }, 400)];
  return [{ id, body }, null];
}

async function hide(request, env) {
  const [parsed, error] = await readItemId(request);
  if (error) return error;
  if (parsed.body.hidden === false) await env.DB.prepare(`DELETE FROM hidden WHERE item_id = ?`).bind(parsed.id).run();
  else await env.DB.prepare(`INSERT OR IGNORE INTO hidden (item_id, hidden_at) VALUES (?, ?)`).bind(parsed.id, Date.now()).run();
  return json({ ok: true });
}

async function saveItem(request, env) {
  const [parsed, error] = await readItemId(request);
  if (error) return error;
  const existing = await env.DB.prepare(`SELECT note_path FROM saved WHERE item_id = ?`).bind(parsed.id).first();
  if (existing) return json({ ok: true, path: existing.note_path, already: true, queued: !existing.note_path });
  const item = await env.DB.prepare(`SELECT payload FROM items WHERE id = ?`).bind(parsed.id).first();
  if (!item) return json({ error: "not_found" }, 404);
  const now = Date.now();
  const job = await env.DB.prepare(`INSERT INTO jobs (type, payload, created_at, updated_at) VALUES ('radar', ?, ?, ?) RETURNING id`)
    .bind(JSON.stringify({ item_id: parsed.id, item: JSON.parse(item.payload) }), now, now).first();
  await env.DB.prepare(`INSERT OR IGNORE INTO saved (item_id, job_id, saved_at) VALUES (?, ?, ?)`).bind(parsed.id, job.id, now).run();
  return json({ ok: true, queued: true });
}

async function ingest(request, env) {
  let body;
  try { body = await request.json(); } catch { return json({ error: "invalid_body" }, 400); }
  const items = Array.isArray(body.items) ? body.items.slice(0, 300) : [];
  const now = Date.now();
  const statements = [];
  let accepted = 0;
  for (const raw of items) {
    const clean = cleanItem(raw);
    if (!clean) continue;
    accepted += 1;
    statements.push(env.DB.prepare(
      `INSERT INTO items (id, kind, ts, source, payload, first_seen, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, ts = excluded.ts, updated_at = excluded.updated_at`,
    ).bind(clean.item.id, clean.item.kind, clean.ts, clean.item.source, JSON.stringify(clean.item), now, now));
  }
  if (body.day_stats && typeof body.day_stats === "object" && /^\d{4}-\d\d-\d\d$/.test(String(body.day_stats.day || ""))) {
    const s = body.day_stats;
    statements.push(env.DB.prepare(`INSERT OR REPLACE INTO day_stats (day, payload) VALUES (?, ?)`).bind(
      s.day, JSON.stringify({ accepted: Number(s.accepted) || 0, rejected: Number(s.rejected) || 0, duplicates: Number(s.duplicates) || 0 }),
    ));
  }
  // retention: three weeks of items; texts of finished jobs are dropped after a week
  statements.push(
    env.DB.prepare(`DELETE FROM items WHERE first_seen < ? AND id NOT IN (SELECT item_id FROM saved)`).bind(now - 21 * DAY),
    env.DB.prepare(`UPDATE jobs SET payload = '{}' WHERE status IN ('done', 'cancelled', 'failed', 'trashed') AND updated_at < ? AND payload != '{}'`).bind(now - 7 * DAY),
    env.DB.prepare(`DELETE FROM day_stats WHERE day < ?`).bind(msk(now - 30 * DAY).date),
  );
  await env.DB.batch(statements);
  return json({ ok: true, accepted, rejected: items.length - accepted });
}

// ------------------------------------------------------------------ Telegram

async function tg(env, method, body) {
  const response = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!data.ok) console.log(`telegram ${method}: ${response.status} ${data.description || ""}`);
  return data;
}

const send = (env, chatId, text, markup) => tg(env, "sendMessage", {
  chat_id: chatId, text, parse_mode: "HTML", link_preview_options: { is_disabled: true }, ...(markup ? { reply_markup: markup } : {}),
});

// Answer where the message came from: in a forum group that is its topic.
const reply = (env, message, text, markup) => tg(env, "sendMessage", {
  chat_id: message.chat.id, ...(message.is_topic_message ? { message_thread_id: message.message_thread_id } : {}),
  text, parse_mode: "HTML", link_preview_options: { is_disabled: true }, ...(markup ? { reply_markup: markup } : {}),
});

const edit = (env, chatId, messageId, text, markup) => tg(env, "editMessageText", {
  chat_id: chatId, message_id: messageId, text, parse_mode: "HTML", link_preview_options: { is_disabled: true },
  reply_markup: markup || { inline_keyboard: [] },
});

const button = (text, data) => ({ text, callback_data: data });

function captureKeyboard(jobId, kind) {
  const others = Object.entries(ui.CAPTURE_LABELS).filter(([k]) => k !== kind).map(([k, [emoji, label]]) => button(`${emoji} ${label}`, `cap:${jobId}:${k}`));
  return { inline_keyboard: [others, [button("📝 Заметкой", `cap:${jobId}:note`), button("↩️ Отменить", `cap:${jobId}:undo`)]] };
}

function cardKeyboard(jobId, sourceUrl) {
  const rows = [];
  if (sourceUrl && /^https:\/\//.test(sourceUrl)) rows.push([{ text: "🔗 Источник", url: sourceUrl }]);
  rows.push([button("📁 Категория", `cat:${jobId}`), button("🗑 Удалить", `del:${jobId}`)]);
  return { inline_keyboard: rows };
}

function categoryKeyboard(jobId, current) {
  const buttons = ui.CATEGORIES.map((name, index) => [name, index]).filter(([name]) => name !== current)
    .map(([name, index]) => button(`${ui.icon(name)} ${name}`, `mv:${jobId}:${index}`));
  const rows = [];
  for (let i = 0; i < buttons.length; i += 2) rows.push(buttons.slice(i, i + 2));
  rows.push([button("← Назад", `back:${jobId}`)]);
  return { inline_keyboard: rows };
}

function isForwarded(message) {
  return ["forward_origin", "forward_from", "forward_from_chat", "forward_sender_name", "forward_date"].some((key) => message[key] != null);
}

function extractMedia(message) {
  if (message.photo && message.photo.length) {
    const photo = message.photo[message.photo.length - 1];
    return { file_id: photo.file_id, name: `photo_${photo.file_unique_id}.jpg`, size: photo.file_size || 0 };
  }
  for (const [key, prefix, ext] of [["video", "video", "mp4"], ["document", "document", ""], ["audio", "audio", "mp3"], ["voice", "voice", "ogg"], ["video_note", "videonote", "mp4"]]) {
    const media = message[key];
    if (media) {
      const fallback = `${prefix}_${media.file_unique_id}${ext ? "." + ext : ""}`;
      return { file_id: media.file_id, name: (key !== "voice" && key !== "video_note" && media.file_name) || fallback, size: media.file_size || 0 };
    }
  }
  return null;
}

const fullName = (user) => user ? ([user.first_name, user.last_name].filter(Boolean).join(" ") || user.username || null) : null;

/** Where a forwarded post came from, as _source_url/_author_name/_chat_title in bot.py. */
function origin(message) {
  const o = message.forward_origin;
  const chat = (o && (o.chat || o.sender_chat)) || message.forward_from_chat || null;
  const postId = (o && o.message_id) || message.forward_from_message_id;
  return {
    source_url: chat && chat.username && postId ? `https://t.me/${chat.username}/${postId}` : null,
    chat_title: chat ? (chat.title || (chat.username ? `@${chat.username}` : null)) : null,
    author: (chat && chat.title) || fullName((o && o.sender_user) || message.forward_from) ||
      (o && o.sender_user_name) || message.forward_sender_name || fullName(message.from),
  };
}

async function onUpdate(update, env) {
  if (update.callback_query) return onCallback(update.callback_query, env);
  const message = update.message;
  if (!message || !message.from) return;
  if (message.chat.type !== "private" && !inHomeTopic(message, env)) return;
  const allowed = allowedIds(env);
  if (!allowed.has(String(message.from.id))) {
    if ((message.text || "").startsWith("/start")) {
      await reply(env, message, `Этот бот закрытый. Доступа нет.\nТвой Telegram ID: <code>${message.from.id}</code>`);
    }
    return;
  }
  const text = message.text || message.caption || "";
  const command = text.startsWith("/") ? text.split(/[\s@]/)[0] : "";
  if (command === "/start") return reply(env, message, ui.welcomeText(await notesToday(env)));
  if (command === "/help") return reply(env, message, ui.helpText());
  if (command === "/stats") return reply(env, message, ui.statsText(await noteStats(env)));

  const media = extractMedia(message);
  if (!text && !media) return;
  const now = Date.now();
  if (message.media_group_id) return onAlbumPart(message, text, media, env, now);

  const capture = isForwarded(message) || media ? null : classify(text);
  if (capture) {
    const created = msk(now);
    const payload = { kind: capture.kind, text: capture.text, created: created.iso };
    const job = await env.DB.prepare(`INSERT INTO jobs (type, chat_id, payload, created_at, updated_at) VALUES ('capture', ?, ?, ?, ?) RETURNING id`)
      .bind(message.chat.id, JSON.stringify(payload), now, now).first();
    const sent = await reply(env, message, captureText(payload), captureKeyboard(job.id, capture.kind));
    if (sent.ok) await env.DB.prepare(`UPDATE jobs SET message_id = ? WHERE id = ?`).bind(sent.result.message_id, job.id).run();
    return;
  }
  const payload = { text, media: media ? [media] : [], ...origin(message), forwarded: isForwarded(message) };
  const job = await env.DB.prepare(`INSERT INTO jobs (type, chat_id, payload, created_at, updated_at) VALUES ('note', ?, ?, ?, ?) RETURNING id`)
    .bind(message.chat.id, JSON.stringify(payload), now, now).first();
  const sent = await reply(env, message, ui.queuedText(text, payload.media.length));
  if (sent.ok) await env.DB.prepare(`UPDATE jobs SET message_id = ? WHERE id = ?`).bind(sent.result.message_id, job.id).run();
}

function captureText(payload) {
  const created = msk(Date.parse(payload.created));
  return ui.captureCard(payload.kind, formatLine(payload.kind, payload.text, created), relativeTarget(payload.kind, payload.text, created));
}

async function onAlbumPart(message, text, media, env, now) {
  const group = `${message.chat.id}:${message.media_group_id}`;
  const payload = { text, media: media ? [media] : [], ...origin(message), forwarded: isForwarded(message) };
  const inserted = await env.DB.prepare(
    `INSERT OR IGNORE INTO jobs (type, chat_id, group_id, payload, created_at, updated_at) VALUES ('note', ?, ?, ?, ?, ?)`,
  ).bind(message.chat.id, group, JSON.stringify(payload), now, now).run();
  if (inserted.meta.changes === 1) {
    const sent = await reply(env, message, ui.queuedText(text, 0).replace("пустое сообщение", "альбом"));
    if (sent.ok) await env.DB.prepare(`UPDATE jobs SET message_id = ? WHERE group_id = ?`).bind(sent.result.message_id, group).run();
    return;
  }
  // a later part: append its file, and take its caption when the first part had none
  await env.DB.prepare(
    `UPDATE jobs SET payload = json_set(payload,
        '$.media', json_insert(json_extract(payload, '$.media'), '$[#]', json(?)),
        '$.text', CASE WHEN json_extract(payload, '$.text') = '' THEN ? ELSE json_extract(payload, '$.text') END),
      updated_at = ? WHERE group_id = ? AND status = 'pending'`,
  ).bind(JSON.stringify(media || null), text, now, group).run();
}

async function notesToday(env) {
  const row = await env.DB.prepare(`SELECT COUNT(*) AS n FROM jobs WHERE type IN ('note', 'radar') AND status = 'done' AND updated_at >= ?`)
    .bind(mskDayStart()).first();
  return row?.n || 0;
}

async function noteStats(env) {
  const now = Date.now();
  const [today, week, total, top, last, waiting] = (await env.DB.batch([
    env.DB.prepare(`SELECT COUNT(*) AS n FROM jobs WHERE type IN ('note','radar') AND status = 'done' AND updated_at >= ?`).bind(mskDayStart(now)),
    env.DB.prepare(`SELECT COUNT(*) AS n FROM jobs WHERE type IN ('note','radar') AND status = 'done' AND updated_at >= ?`).bind(now - 7 * DAY),
    env.DB.prepare(`SELECT COUNT(*) AS n FROM jobs WHERE type IN ('note','radar') AND status = 'done'`),
    env.DB.prepare(`SELECT category, COUNT(*) AS count FROM jobs WHERE type IN ('note','radar') AND status = 'done' AND updated_at >= ?
      GROUP BY category ORDER BY count DESC LIMIT 5`).bind(now - 7 * DAY),
    env.DB.prepare(`SELECT title FROM jobs WHERE type IN ('note','radar') AND status = 'done' ORDER BY updated_at DESC LIMIT 1`),
    env.DB.prepare(`SELECT COUNT(*) AS n FROM jobs WHERE status IN ('pending', 'taken') AND type != 'op'`),
  ])).map((r) => r.results);
  return {
    today: today[0].n, week: week[0].n, total: total[0].n,
    top: top.map((row) => ({ category: row.category || "Другое", count: row.count })),
    last: last[0]?.title || null, waiting: waiting[0].n,
  };
}

async function onCallback(query, env) {
  const answer = (text, alert = false) => tg(env, "answerCallbackQuery", { callback_query_id: query.id, ...(text ? { text, show_alert: alert } : {}) });
  if (!allowedIds(env).has(String(query.from.id)) || !query.message) return answer();
  const [action, idText, argument] = String(query.data || "").split(":");
  const job = await env.DB.prepare(`SELECT * FROM jobs WHERE id = ?`).bind(Number(idText) || 0).first();
  if (!job) return answer("Кнопка устарела.", true);
  const chatId = query.message.chat.id;
  const messageId = query.message.message_id;
  const now = Date.now();

  if (action === "cap") {
    if (job.status !== "pending") return answer("Уже записано в Obsidian, правь в заметке.", true);
    const payload = JSON.parse(job.payload);
    const line = formatLine(payload.kind, payload.text, msk(Date.parse(payload.created)));
    if (argument === "undo") {
      await env.DB.prepare(`UPDATE jobs SET status = 'cancelled', updated_at = ? WHERE id = ?`).bind(now, job.id).run();
      await edit(env, chatId, messageId, ui.captureUndoneText(line));
      return answer();
    }
    if (argument === "note") {
      const note = { text: payload.text, media: [], source_url: null, chat_title: null, author: fullName(query.from), forwarded: false };
      await env.DB.prepare(`UPDATE jobs SET type = 'note', payload = ?, created_at = ?, updated_at = ? WHERE id = ?`)
        .bind(JSON.stringify(note), now, now, job.id).run();
      await edit(env, chatId, messageId, ui.queuedText(payload.text, 0));
      return answer("Сделаю заметку");
    }
    if (KINDS.includes(argument)) {
      payload.kind = argument;
      await env.DB.prepare(`UPDATE jobs SET payload = ?, updated_at = ? WHERE id = ?`).bind(JSON.stringify(payload), now, job.id).run();
      await edit(env, chatId, messageId, captureText(payload), captureKeyboard(job.id, argument));
    }
    return answer();
  }

  // card buttons of a saved note
  if (job.type !== "note" && job.type !== "radar") return answer();
  if (job.status === "trashed") return answer("Заметка уже в корзине.", true);
  if (job.status !== "done") return answer("Заметка ещё не сохранена: компьютер не забрал очередь.", true);
  const pendingOp = await env.DB.prepare(`SELECT id FROM jobs WHERE type = 'op' AND status IN ('pending','taken') AND json_extract(payload, '$.note_job') = ?`).bind(job.id).first();
  if (pendingOp && action !== "back") return answer("Прошлое действие ещё ждёт компьютер.", true);
  const sourceUrl = (() => { try { return JSON.parse(job.payload).source_url; } catch { return null; } })();
  if (action === "cat") {
    await edit(env, chatId, messageId, ui.categoryPickerText(job.title), categoryKeyboard(job.id, job.category));
  } else if (action === "mv") {
    const category = ui.CATEGORIES[Number(argument)];
    if (!category) return answer();
    await queueOp(env, job, { action: "move", category }, chatId, messageId, now);
    await edit(env, chatId, messageId, ui.pendingOpText(job.title, `Перенесу в «${category}»`));
    return answer(`Перенесу в «${category}»`);
  } else if (action === "del") {
    await edit(env, chatId, messageId, ui.deleteConfirmText(job.title), {
      inline_keyboard: [[button("Да, удалить", `rm:${job.id}`), button("← Отмена", `back:${job.id}`)]],
    });
  } else if (action === "rm") {
    await queueOp(env, job, { action: "trash" }, chatId, messageId, now);
    await edit(env, chatId, messageId, ui.pendingOpText(job.title, "Удалю в корзину Obsidian"));
    return answer("Удалю");
  } else if (action === "back") {
    await edit(env, chatId, messageId, job.card || ui.esc(job.title), cardKeyboard(job.id, sourceUrl));
  }
  return answer();
}

function queueOp(env, noteJob, op, chatId, messageId, now) {
  return env.DB.prepare(`INSERT INTO jobs (type, chat_id, message_id, payload, created_at, updated_at) VALUES ('op', ?, ?, ?, ?, ?)`)
    .bind(chatId, messageId, JSON.stringify({ ...op, note_job: noteJob.id }), now, now).run();
}

// ------------------------------------------------------------------ the computer's queue

async function pull(env) {
  const now = Date.now();
  await env.DB.prepare(`UPDATE jobs SET status = 'pending' WHERE status = 'taken' AND updated_at < ?`).bind(now - TAKEN_TIMEOUT).run();
  const { results } = await env.DB.prepare(
    `SELECT j.id, j.type, j.payload, j.created_at, n.note_path AS target_path, n.title AS target_title,
       n.card AS target_card, n.category AS target_category FROM jobs j
     LEFT JOIN jobs n ON j.type = 'op' AND n.id = json_extract(j.payload, '$.note_job')
     WHERE j.status = 'pending' AND (
       (j.type = 'capture' AND j.updated_at < ?) OR (j.type = 'note' AND j.updated_at < ?) OR j.type IN ('radar', 'op'))
     ORDER BY j.id LIMIT 20`,
  ).bind(now - CAPTURE_EDIT_WINDOW, now - NOTE_SETTLE).all();
  if (results.length) {
    const ids = results.map((row) => row.id);
    await env.DB.prepare(`UPDATE jobs SET status = 'taken', updated_at = ? WHERE id IN (${ids.map(() => "?").join(",")})`).bind(now, ...ids).run();
  }
  return json({
    jobs: results.map((row) => ({
      id: row.id, type: row.type, created_at: row.created_at, payload: JSON.parse(row.payload),
      ...(row.type === "op" ? { note_path: row.target_path, title: row.target_title, card: row.target_card, category: row.target_category } : {}),
    })),
  });
}

async function pullFile(url, env) {
  const fileId = url.searchParams.get("id") || "";
  if (!/^[A-Za-z0-9_-]{10,200}$/.test(fileId)) return json({ error: "invalid_id" }, 400);
  const info = await tg(env, "getFile", { file_id: fileId });
  if (!info.ok) return json({ error: "file_unavailable", detail: info.description || "" }, 404);
  const file = await fetch(`https://api.telegram.org/file/bot${env.TELEGRAM_BOT_TOKEN}/${info.result.file_path}`);
  if (!file.ok) return json({ error: "download_failed" }, 502);
  return new Response(file.body, { headers: { "content-type": "application/octet-stream" } });
}

async function ack(request, env) {
  const body = await request.json();
  const results = Array.isArray(body.results) ? body.results.slice(0, 50) : [];
  const now = Date.now();
  for (const result of results) {
    const job = await env.DB.prepare(`SELECT * FROM jobs WHERE id = ?`).bind(Number(result.id) || 0).first();
    if (!job || job.status !== "taken") continue;
    const ok = result.status === "done";
    const notePath = clip(result.note_path || "", 400);
    if (job.type === "capture") {
      await env.DB.prepare(`UPDATE jobs SET status = ?, note_path = ?, updated_at = ? WHERE id = ?`).bind(ok ? "done" : "failed", notePath, now, job.id).run();
      if (ok && job.message_id) {
        const payload = JSON.parse(job.payload);
        const created = msk(Date.parse(payload.created));
        await edit(env, job.chat_id, job.message_id, ui.captureDoneText(formatLine(payload.kind, payload.text, created), notePath || relativeTarget(payload.kind, payload.text, created)));
      }
    } else if (job.type === "note" || job.type === "radar") {
      const source = typeof result.source_url === "string" && /^https:\/\//.test(result.source_url) ? clip(result.source_url, 500) : null;
      await env.DB.prepare(`UPDATE jobs SET status = ?, note_path = ?, title = ?, category = ?, card = ?, updated_at = ?,
          payload = CASE WHEN ? IS NULL THEN payload ELSE json_set(payload, '$.source_url', ?) END WHERE id = ?`)
        .bind(ok ? "done" : "failed", notePath, clip(result.title || "", 300), clip(result.category || "", 60), clip(result.card || "", 4000), now, source, source, job.id).run();
      if (job.type === "radar") {
        const itemId = JSON.parse(job.payload).item_id;
        if (ok) await env.DB.prepare(`UPDATE saved SET note_path = ? WHERE item_id = ?`).bind(notePath, itemId).run();
        else await env.DB.prepare(`DELETE FROM saved WHERE item_id = ?`).bind(itemId).run();
      } else if (job.message_id) {
        const sourceUrl = source || JSON.parse(job.payload).source_url;
        if (ok) await edit(env, job.chat_id, job.message_id, result.card || ui.esc(result.title || "Сохранено"), cardKeyboard(job.id, sourceUrl));
        else await edit(env, job.chat_id, job.message_id, result.card || ui.failureText());
      }
    } else if (job.type === "op") {
      const op = JSON.parse(job.payload);
      const note = await env.DB.prepare(`SELECT * FROM jobs WHERE id = ?`).bind(op.note_job).first();
      await env.DB.prepare(`UPDATE jobs SET status = ?, updated_at = ? WHERE id = ?`).bind(ok ? "done" : "failed", now, job.id).run();
      if (!note) continue;
      const sourceUrl = (() => { try { return JSON.parse(note.payload).source_url; } catch { return null; } })();
      if (ok && op.action === "trash") {
        await env.DB.prepare(`UPDATE jobs SET status = 'trashed', updated_at = ? WHERE id = ?`).bind(now, note.id).run();
        if (job.message_id) await edit(env, job.chat_id, job.message_id, ui.deletedText(note.title));
      } else if (ok && op.action === "move") {
        const card = clip(result.card || note.card, 4000);
        await env.DB.prepare(`UPDATE jobs SET note_path = ?, category = ?, card = ? WHERE id = ?`).bind(notePath || note.note_path, op.category, card, note.id).run();
        if (job.message_id) await edit(env, job.chat_id, job.message_id, card, cardKeyboard(note.id, sourceUrl));
      } else if (job.message_id) {
        const why = result.error === "missing" ? "Заметки уже нет на месте: её перенесли или удалили в Obsidian." : "Не получилось, попробуй ещё раз.";
        await edit(env, job.chat_id, job.message_id, `${note.card || ui.esc(note.title)}\n\n<i>${ui.esc(why)}</i>`, cardKeyboard(note.id, sourceUrl));
      }
    }
  }
  return json({ ok: true });
}

// ------------------------------------------------------------------ setup

async function setup(url, env) {
  if (!env.TELEGRAM_BOT_TOKEN || !env.WEBHOOK_SECRET) return json({ error: "secrets_missing" }, 503);
  const base = `https://${url.host}`;
  const results = {};
  results.webhook = (await tg(env, "setWebhook", {
    url: `${base}/tg`, secret_token: env.WEBHOOK_SECRET, allowed_updates: ["message", "callback_query"], max_connections: 10,
  })).ok;
  results.menu = (await tg(env, "setChatMenuButton", { menu_button: { type: "web_app", text: "Radar", web_app: { url: `${base}/` } } })).ok;
  results.commands = (await tg(env, "setMyCommands", {
    commands: [
      { command: "start", description: "Что умеет бот" },
      { command: "stats", description: "Что сохранено за неделю" },
      { command: "help", description: "Категории" },
    ],
  })).ok;
  return json(results);
}
