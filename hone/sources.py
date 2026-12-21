"""Sources feed observations into the store. Import is idempotent: (source, source_ref) is unique.

  recall   a recall knowledge store (gotchas, feedback, decisions), read-only; keeps the Claude Code session each
           came from, so a mistake recorded again in a session where its lesson was shown counts against that lesson
  jsonl    one JSON object per line: {"ref", "kind", "text", "detail"?, "scope"?, "paths"?, "ts"?}
  manual   `hone add`
"""
import json
import os
import sqlite3
import uuid

from .store import now

RECALL_QUERIES = {
    # prevention_rule is the lesson; symptom, root cause and fix are the context it came from
    'gotcha': ("BUG", "SELECT id, COALESCE(NULLIF(TRIM(prevention_rule), ''), title) AS text, "
                      "TRIM(COALESCE(symptom, '') || ' ' || COALESCE(root_cause, '') || ' ' || COALESCE(fix, '')) "
                      "AS detail, NULL AS scope, paths, ts, src_session AS session FROM gotchas"),
    # check_rule is the lesson; the feedback itself is the context
    'feedback': ("FB", "SELECT id, COALESCE(NULLIF(TRIM(check_rule), ''), feedback) AS text, feedback AS detail, "
                       "workstream AS scope, NULL AS paths, ts, src_session AS session FROM feedback"),
    'decision': ("DEC", "SELECT id, decision AS text, rationale AS detail, workstream AS scope, NULL AS paths, ts, "
                        "src_session AS session FROM decisions"),
}


def add_observation(con, source, ref, kind, text, detail=None, scope=None, paths=None, ts=None, session=None):
    """Insert one observation; returns True when it was new."""
    text = (text or '').strip()
    if not text:
        return False
    cur = con.execute(
        'INSERT OR IGNORE INTO observations (source, source_ref, kind, text, detail, scope, paths, ts, imported_at, '
        'session) VALUES (?,?,?,?,?,?,?,?,?,?)',
        (source, str(ref), kind, text, (detail or '').strip() or None, scope or None, paths or None,
         ts or now(), now(), session or None))
    return cur.rowcount == 1


def import_recall(con, db, kinds=('gotcha', 'feedback'), since=None):
    if not os.path.exists(db):
        raise FileNotFoundError(db)
    src = sqlite3.connect('file:%s?mode=ro' % db, uri=True)
    src.row_factory = sqlite3.Row
    counts = {}
    con.execute('BEGIN IMMEDIATE')
    try:
        for kind in kinds:
            if kind not in RECALL_QUERIES:
                raise ValueError('unknown recall kind %r (choose from %s)' % (kind, ', '.join(RECALL_QUERIES)))
            prefix, sql = RECALL_QUERIES[kind]
            params = ()
            if since:
                sql = 'SELECT * FROM (%s) WHERE ts >= ?' % sql
                params = (since,)
            new = 0
            for r in src.execute(sql, params):
                ref = '%s%s' % (prefix, r['id'])
                new += add_observation(con, 'recall', ref, kind, r['text'], r['detail'], r['scope'], r['paths'],
                                       r['ts'], r['session'])
                if r['session']:       # rows imported before hone kept sessions
                    con.execute("UPDATE observations SET session = ? WHERE source = 'recall' AND source_ref = ? "
                                "AND session IS NULL", (r['session'], ref))
            counts[kind] = new
        con.execute('COMMIT')
    except Exception:
        con.execute('ROLLBACK')
        raise
    finally:
        src.close()
    return counts


def import_jsonl(con, path, source='jsonl'):
    new = 0
    con.execute('BEGIN IMMEDIATE')
    try:
        with open(path) as f:
            for n, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                o = json.loads(line)
                if not o.get('ref') or not o.get('text'):
                    raise ValueError('%s:%d needs "ref" and "text"' % (path, n))
                new += add_observation(con, source, o['ref'], o.get('kind', 'note'), o['text'], o.get('detail'),
                                       o.get('scope'), o.get('paths'), o.get('ts'))
        con.execute('COMMIT')
    except Exception:
        con.execute('ROLLBACK')
        raise
    return new


def add_manual(con, text, kind='note', scope=None, paths=None, detail=None):
    ref = 'M' + uuid.uuid4().hex[:12]
    add_observation(con, 'manual', ref, kind, text, detail, scope, paths)
    return ref
