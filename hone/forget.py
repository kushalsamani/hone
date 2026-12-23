"""Forgetting: lessons nobody needs stop competing for the agent's attention. No model call.

The runner does this at most once a day, after all other work. It retires active lessons that have been in hone for
STALE_DAYS (hone's own 'created' time, not the source's date, which would retire a whole backfill at once), were taught
by a single observation, and were neither followed nor violated in that time; then, above max_active_lessons, the
weakest by (proof, last shown, last seen). Installed rules that have not matched a tool call in STALE_DAYS are only
proposed for retirement: the user decides. Retired lessons stay in the store and in `hone show`; they are never shown.
"""
from datetime import datetime, timedelta, timezone

from . import logs
from .store import now

STALE_DAYS = 90
LOG = logs.get('forget')


def plan(con, max_active, at=None):
    """{'stale': [lesson ids], 'weakest': [lesson ids], 'rules': [promotion ids]}; writes nothing."""
    since = ((at or datetime.now(timezone.utc)) - timedelta(days=STALE_DAYS)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    stale = [r[0] for r in con.execute(
        "SELECT id FROM lessons l WHERE status = 'active' AND proof_count = 1 AND (SELECT MIN(ts) FROM lesson_history "
        "h WHERE h.lesson_id = l.id AND h.effect = 'created') <= ? AND NOT EXISTS (SELECT 1 FROM lesson_uses u WHERE "
        "u.lesson_id = l.id AND u.ts >= ? AND u.outcome IN ('followed', 'violated')) ORDER BY id", (since, since))]
    excess = con.execute("SELECT COUNT(*) FROM lessons WHERE status = 'active'").fetchone()[0] - len(stale) - max_active
    weakest = []
    if excess > 0:
        gone = set(stale)
        weakest = [i for (i,) in con.execute(
            "SELECT id FROM lessons l WHERE status = 'active' ORDER BY proof_count, (SELECT MAX(ts) FROM lesson_uses u "
            "WHERE u.lesson_id = l.id), last_seen, id") if i not in gone][:excess]
    rules = [r[0] for r in con.execute(
        "SELECT id FROM promotions WHERE form = 'rule' AND status = 'installed' AND MAX(decided, COALESCE(last_matched, "
        "'')) < ? ORDER BY id", (since,))]
    return {'stale': stale, 'weakest': weakest, 'rules': rules}


def run(con, max_active, log=print, at=None):
    p = plan(con, max_active, at)
    con.execute('BEGIN IMMEDIATE')
    try:
        con.executemany("UPDATE lessons SET status = 'retired', updated_at = ? WHERE id = ?",
                        [(now(), i) for i in p['stale'] + p['weakest']])
        con.executemany("UPDATE promotions SET status = 'retire_proposed', reason = ? WHERE id = ?",
                        [('no match in %d days' % STALE_DAYS, i) for i in p['rules']])
        note = '%d stale and %d over the cap retired; %d rules proposed for retirement' % (
            len(p['stale']), len(p['weakest']), len(p['rules']))
        con.execute("INSERT INTO runs (ts, kind, status, note, started, ended) VALUES (?, 'forget', 'ok', ?, ?, ?)",
                    (now(), note, now(), now()))
        con.execute('COMMIT')
    except Exception:
        con.execute('ROLLBACK')
        raise
    log('forget: %s; lessons %s; rules %s' % (note, ' '.join('L%d' % i for i in p['stale'] + p['weakest']) or '-',
                                              ' '.join('P%d' % i for i in p['rules']) or '-'))
    LOG.info('end', stale=p['stale'], weakest=p['weakest'], rules=p['rules'])
    return p
