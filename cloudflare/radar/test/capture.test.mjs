// node --test cloudflare/radar/test/  — the JS capture rules must match apps/obsidian-bot/capture.py.
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { classify, formatLine, relativeTarget, msk } from "../src/capture.js";
import { validateInitData, cleanItem, inHomeTopic } from "../src/lib.js";

const here = path.dirname(fileURLToPath(import.meta.url));
const botDir = path.resolve(here, "../../../apps/obsidian-bot");

const SAMPLES = [
  "оплатил Claude", "идея: бот для заметок", "Идеи - много", "💡 сделать радар", "задача: позвонить",
  "todo купить молоко", "✅ сдать отчёт", "☑️ отправить счёт", "дневник: спал 8 часов", "лог — встал рано",
  "хочу сделать канал", "Хочу сделать", "а что если продать", "мысль про рынок", "придумал схему",
  "надо купить билеты", "Нужно позвонить маме", "не забыть паспорт", "позвонить Пете", "Купить хлеб",
  "опять проспал", "Знать бы заранее", "пять задач сегодня", "сегодня новая идея: агенты",
  "https://x.com/a/status/1", "смотри t.me/abc", "раз\nдва\nтри\nчетыре",
  "очень длинное сообщение " + "слово ".repeat(25), "ok", "   ", "", "Идея:", "идея:   ",
  "спал плохо 05.12", "надоело всё", "нужнооо", "делать нечего", "учиться", "смеяться весело",
  "TODO: deploy", "To do: fix", "IDEA new app", "Задача — купить", "мыслитель пришёл",
];

test("classify matches capture.py", () => {
  const script = [
    "import json, sys", `sys.path.insert(0, ${JSON.stringify(botDir)})`, "from capture import classify",
    "samples = json.loads(sys.stdin.read())",
    "print(json.dumps([None if (c := classify(s)) is None else [c.kind, c.text] for s in samples], ensure_ascii=False))",
  ].join("\n");
  const out = execFileSync("python", ["-I", "-X", "utf8", "-c", script], { input: JSON.stringify(SAMPLES), encoding: "utf-8", env: { ...process.env, PYTHONIOENCODING: "utf-8" } });
  const expected = JSON.parse(out);
  SAMPLES.forEach((sample, i) => {
    const got = classify(sample);
    assert.deepEqual(got ? [got.kind, got.text] : null, expected[i], `sample ${JSON.stringify(sample)}`);
  });
});

test("lines and targets", () => {
  const now = msk(Date.UTC(2026, 11, 6, 21, 30)); // 00:30 MSK on 7 December
  assert.equal(now.ddmm, "07.12");
  assert.equal(formatLine("log", "спал", now), "спал 07.12");
  assert.equal(formatLine("log", "спал 05.12", now), "спал 05.12");
  assert.equal(formatLine("idea", "x", now), "- x (07.12)");
  assert.equal(formatLine("task", "x", now), "- [ ] x ➕ 2026-12-07");
  assert.equal(relativeTarget("log", "x", now), "Месяца/Декабрь.md");
  assert.equal(relativeTarget("idea", "про Firsay", now), "02 Projects/Мой AI проект/Разное (мысли, идеи).md");
  assert.equal(now.iso, "2026-12-07T00:30:00+03:00");
});

async function signed(token, fields) {
  const enc = new TextEncoder();
  const key = async (k) => crypto.subtle.importKey("raw", k, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const secret = new Uint8Array(await crypto.subtle.sign("HMAC", await key(enc.encode("WebAppData")), enc.encode(token)));
  const check = Object.keys(fields).sort().map((k) => `${k}=${fields[k]}`).join("\n");
  const hash = [...new Uint8Array(await crypto.subtle.sign("HMAC", await key(secret), enc.encode(check)))].map((b) => b.toString(16).padStart(2, "0")).join("");
  return new URLSearchParams({ ...fields, hash }).toString();
}

test("initData", async () => {
  const now = 1_800_000_000;
  const raw = await signed("123:abc", { auth_date: String(now), user: JSON.stringify({ id: 42, first_name: "Я" }), query_id: "q" });
  assert.equal((await validateInitData(raw, "123:abc", new Set(["42"]), 86400, now)).id, 42);
  await assert.rejects(validateInitData(raw, "123:abd", new Set(["42"]), 86400, now), /invalid_hash/);
  await assert.rejects(validateInitData(raw, "123:abc", new Set(["7"]), 86400, now), /forbidden_user/);
  await assert.rejects(validateInitData(raw, "123:abc", new Set(["42"]), 86400, now + 90000), /expired/);
  await assert.rejects(validateInitData("", "123:abc", new Set(), 86400, now), /missing_hash/);
});

test("cleanItem bounds items", () => {
  assert.equal(cleanItem({ id: "bad", kind: "offer" }), null);
  assert.equal(cleanItem({ id: "tg:-100:5", kind: "spam" }), null);
  const { item } = cleanItem({ id: "tg:-100:5", kind: "offer", title: "t".repeat(500), url: "javascript:x", score: 300, metrics: { views: "12", likes: null } });
  assert.equal(item.title.length, 200);
  assert.equal(item.url, null);
  assert.equal(item.score, 99);
  assert.deepEqual(item.metrics, { views: 12 });
});

test("group messages are taken only from the configured topic", () => {
  const env = { GROUP_CHAT_ID: "-100123", GROUP_THREAD_ID: "7" };
  const msg = (chat, thread) => ({ chat: { id: chat, type: "supergroup" }, is_topic_message: thread != null, message_thread_id: thread });
  assert.equal(inHomeTopic(msg(-100123, 7), env), true);
  assert.equal(inHomeTopic(msg(-100123, 8), env), false);
  assert.equal(inHomeTopic(msg(-100123, null), env), false);
  assert.equal(inHomeTopic(msg(-100999, 7), env), false);
  assert.equal(inHomeTopic(msg(-100123, 7), {}), false);
});
