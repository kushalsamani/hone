"""SQLite store. Observations come in from sources; lessons are what consolidation makes of them.

Standard library only. One file on disk, by default ~/.hone/hone.db (override with HONE_HOME).
"""
import os
import re
import sqlite3
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- What sources reported: one row per gotcha, piece of feedback, decision or note.
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,
  source_ref TEXT NOT NULL,
  kind TEXT NOT NULL,
  text TEXT NOT NULL,
  detail TEXT,
  scope TEXT,
  paths TEXT,
  ts TEXT NOT NULL,
  imported_at TEXT NOT NULL,
  consolidated_at TEXT,
  UNIQUE (source, source_ref)
);
CREATE INDEX IF NOT EXISTS observations_pending ON observations(consolidated_at, ts);

-- What was learned: merged, deduplicated and kept current by consolidation.
CREATE TABLE IF NOT EXISTS lessons (
  id INTEGER PRIMARY KEY,
  text TEXT NOT NULL,
  kind TEXT NOT NULL,
  scope TEXT,
  paths TEXT,
  status TEXT NOT NULL DEFAULT 'active',      -- active | ended | merged | promoted | retired
  proof_count INTEGER NOT NULL DEFAULT 1,     -- observations that taught or confirmed it
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  valid_to TEXT,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lesson_sources (
  lesson_id INTEGER NOT NULL REFERENCES lessons(id),
  observation_id INTEGER NOT NULL REFERENCES observations(id),
  effect TEXT NOT NULL,                       -- created | repeats | changes | ends | linked
  ts TEXT NOT NULL,
  PRIMARY KEY (lesson_id, observation_id)
);
CREATE TABLE IF NOT EXISTS lesson_history (
  id INTEGER PRIMARY KEY,
  lesson_id INTEGER NOT NULL REFERENCES lessons(id),
  effect TEXT NOT NULL,
  old_text TEXT,
  new_text TEXT,
  observation_id INTEGER,
  ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL,
  observations INTEGER DEFAULT 0,
  llm_calls INTEGER DEFAULT 0,
  cost_usd REAL DEFAULT 0,
  status TEXT,
  note TEXT
);
CREATE TABLE IF NOT EXISTS lesson_vectors (
  lesson_id INTEGER PRIMARY KEY REFERENCES lessons(id),
  model TEXT NOT NULL,
  vec BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS dedup_checked (
  a INTEGER NOT NULL,
  b INTEGER NOT NULL,
  sim REAL,
  same INTEGER NOT NULL,
  ts TEXT NOT NULL,
  PRIMARY KEY (a, b)
);
-- Every time a lesson was put in front of an agent, and later whether it helped.
CREATE TABLE IF NOT EXISTS lesson_uses (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  session_id TEXT NOT NULL,                   -- the Claude Code session it was shown in
  lesson_id INTEGER REFERENCES lessons(id),  -- NULL for a notice that is not a lesson (surface 'halt')
  surface TEXT NOT NULL,                      -- prompt (a lesson shown by the prompt hook) | halt (the halt notice)
  outcome TEXT,                               -- followed | not_applicable | ignored | violated; NULL until judged
  outcome_ts TEXT,
  outcome_reason TEXT,
  outcome_model TEXT                          -- the model that judged it, or 'signal' (the mistake was recorded again)
);
CREATE INDEX IF NOT EXISTS lesson_uses_session ON lesson_uses(session_id, lesson_id);
-- A lesson turned into a durable form (hone/promote.py). Nothing is installed until the user says yes.
CREATE TABLE IF NOT EXISTS promotions (
  id INTEGER PRIMARY KEY,
  lesson_id INTEGER NOT NULL REFERENCES lessons(id),
  form TEXT NOT NULL,                         -- rule | skill | note
  payload TEXT NOT NULL,                      -- JSON the model drafted and the code validated: data, never code
  replay TEXT,                                -- JSON counts from replaying a rule over past transcripts
  status TEXT NOT NULL,                       -- proposed | rejected | installed | retire_proposed | retired
  created TEXT NOT NULL,
  decided TEXT,
  installed_path TEXT,                        -- the skill directory hone wrote
  reason TEXT,                                -- why the model chose the form, or why hone dropped the draft
  last_matched TEXT                           -- a rule's latest match in a tool call (for forgetting)
);
CREATE TABLE IF NOT EXISTS audits (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  run_id INTEGER,
  kind TEXT NOT NULL,
  lesson_id INTEGER,
  observation_id INTEGER,
  ok INTEGER NOT NULL,
  reason TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS lessons_fts USING fts5(
  text, scope, paths, content='lessons', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS lessons_ai AFTER INSERT ON lessons BEGIN
  INSERT INTO lessons_fts(rowid, text, scope, paths) VALUES (new.id, new.text, new.scope, new.paths);
END;
CREATE TRIGGER IF NOT EXISTS lessons_ad AFTER DELETE ON lessons BEGIN
  INSERT INTO lessons_fts(lessons_fts, rowid, text, scope, paths)
    VALUES ('delete', old.id, old.text, old.scope, old.paths);
END;
CREATE TRIGGER IF NOT EXISTS lessons_au AFTER UPDATE OF text, scope, paths ON lessons BEGIN
  INSERT INTO lessons_fts(lessons_fts, rowid, text, scope, paths)
    VALUES ('delete', old.id, old.text, old.scope, old.paths);
  INSERT INTO lessons_fts(rowid, text, scope, paths) VALUES (new.id, new.text, new.scope, new.paths);
END;
"""

STOPWORDS = frozenset("""
a about above after again all also an and any are as at be because been before being below between both but by
can could did do does doing done down during each else ever every few for from further had has have having here
how if in into is it its just may might more most must never no nor not now of off on once only or other our out
over own same should so some such than that the their them then there these they this those through to too under
until up use used using very was we were what when where which while who why will with without would you your
""".split())

WORD = re.compile(r"[A-Za-z0-9_]{3,}")


def home():
    return os.environ.get('HONE_HOME') or os.path.expanduser('~/.hone')


def db_path():
    return os.path.join(home(), 'hone.db')


RUN_COLUMNS = {'started': 'TEXT', 'ended': 'TEXT', 'session_start': 'INTEGER', 'session_end': 'INTEGER',
               'weekly_start': 'INTEGER', 'weekly_end': 'INTEGER'}
# Columns added after a table first shipped; an older store gets them on connect.
ADDED_COLUMNS = {'runs': RUN_COLUMNS, 'observations': {'session': 'TEXT'},
                 # general | project, NULL until sorted (hone/projects.py); the project's name, NULL when unknown
                 'lessons': {'applies': 'TEXT', 'project': 'TEXT', 'sorted_at': 'TEXT'}}
# A rewritten lesson is sorted again: what it is about may have changed. Created after the columns it reads.
LATE_SCHEMA = """
CREATE TRIGGER IF NOT EXISTS lessons_resort AFTER UPDATE OF text ON lessons WHEN new.text IS NOT old.text BEGIN
  UPDATE lessons SET applies = NULL, sorted_at = NULL WHERE id = new.id;
END;
"""


def inside_git_repo(path):
    """True when `path` sits in a git working tree, where a stray `git add` could publish the store."""
    d = os.path.dirname(os.path.abspath(path))
    while True:
        if os.path.exists(os.path.join(d, '.git')):
            return True
        parent = os.path.dirname(d)
        if parent == d:
            return False
        d = parent


def connect(path=None, timeout=10):
    """Open (and if needed create) the store. Transactions are managed explicitly by callers.
    Refuses to keep the store inside a git repository: the data stays on this machine, never in a commit."""
    path = path or db_path()
    if path != ':memory:':
        if inside_git_repo(path):
            raise ValueError('refusing to keep the store inside a git repository: %s (set HONE_HOME elsewhere)' % path)
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    con = sqlite3.connect(path, timeout=timeout, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA foreign_keys=ON')
    con.executescript(SCHEMA)
    for table, cols in ADDED_COLUMNS.items():
        have = {r[1] for r in con.execute('PRAGMA table_info(%s)' % table)}
        for col, typ in cols.items():
            if col not in have:
                con.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, col, typ))
    con.executescript(LATE_SCHEMA)
    return con


def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def utc(ts):
    """An ISO timestamp in now()'s format, so it compares as text with ours. A time without a zone is local time
    (recall writes those)."""
    t = datetime.fromisoformat(ts.replace('Z', '+00:00'))
    return (t if t.tzinfo else t.astimezone()).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def day(ts):
    """First ten characters of any ISO-ish timestamp, or '' when there is none."""
    return (ts or '')[:10]


def fts_query(text, limit=16):
    """Turn free text into an FTS5 OR-query of up to `limit` distinct content words, each quoted."""
    seen, terms = set(), []
    for w in WORD.findall(text or ''):
        w = w.lower()
        if w in STOPWORDS or w in seen:
            continue
        seen.add(w)
        terms.append('"%s"' % w.replace('"', '""'))
        if len(terms) >= limit:
            break
    return ' OR '.join(terms)


def get_lesson(con, lesson_id):
    return con.execute('SELECT * FROM lessons WHERE id=?', (lesson_id,)).fetchone()


def get_meta(con, key):
    r = con.execute('SELECT value FROM meta WHERE key = ?', (key,)).fetchone()
    return r[0] if r else None


def set_meta(con, key, value):
    """None deletes the key."""
    if value is None:
        con.execute('DELETE FROM meta WHERE key = ?', (key,))
    else:
        con.execute('INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)', (key, value))


def parse_lesson_ref(ref):
    """'L12' or '12' -> 12."""
    m = re.fullmatch(r'[Ll]?(\d+)', str(ref).strip())
    if not m:
        raise ValueError('not a lesson reference: %r' % ref)
    return int(m.group(1))
