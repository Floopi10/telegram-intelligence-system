-- Radar items pushed by the parser (GitHub Actions) and the bot's queue for the computer.

CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY,            -- tg:<chat>:<message> or x:<url>
  kind TEXT NOT NULL,             -- offer | vacancy | twitter | knowledge
  ts INTEGER NOT NULL,            -- item date, ms
  source TEXT NOT NULL DEFAULT '',
  payload TEXT NOT NULL,          -- the dashboard JSON object of the item
  first_seen INTEGER NOT NULL,    -- ms
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_kind_ts ON items(kind, ts DESC);
CREATE INDEX IF NOT EXISTS idx_items_seen ON items(first_seen);

CREATE TABLE IF NOT EXISTS hidden (
  item_id TEXT PRIMARY KEY,
  hidden_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS saved (
  item_id TEXT PRIMARY KEY,
  job_id INTEGER NOT NULL,
  note_path TEXT NOT NULL DEFAULT '',
  saved_at INTEGER NOT NULL
);

-- Filter counts of a Moscow day, sent by the parser.
CREATE TABLE IF NOT EXISTS day_stats (
  day TEXT PRIMARY KEY,
  payload TEXT NOT NULL
);

-- Work for the computer that owns the vault (pull_notes.py):
-- capture: a diary/idea/task line; note: a message to turn into a note;
-- radar: a Radar item saved with the "В Obsidian" button; op: move or trash a saved note.
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',  -- pending | taken | done | failed | cancelled | trashed
  chat_id INTEGER,
  message_id INTEGER,                      -- the bot's reply to edit
  group_id TEXT,                           -- media_group_id of an album
  payload TEXT NOT NULL,
  note_path TEXT NOT NULL DEFAULT '',      -- relative to the Telegram folder
  title TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  card TEXT NOT NULL DEFAULT '',           -- the saved card HTML, for the "back" button
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_group ON jobs(group_id) WHERE group_id IS NOT NULL;
