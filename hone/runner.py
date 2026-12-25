"""`hone run`: one scheduled tick. Safe to start every few minutes; it decides for itself whether to work.

  1. one runner at a time (file lock); stop if a quality halt is in place
  2. import new observations from recall (no LLM) and embed new lessons (local)
  3. nothing to consolidate or merge, and no outcomes due -> exit
  4. outside the allowed hours -> exit (unless an override is in force)
  5. plan usage from `claude -p /usage` (no model call): session >= pause % or week >= pause % -> exit
  6. consolidate in chunks; re-check hours and usage every few calls; grade each chunk; halt if too much is wrong
  7. with consolidation and dedup idle: judge the outcomes of lessons shown in sessions that have gone quiet, at most
     check_every_calls sessions per tick (each tick re-checks hours and usage first)
  8. with all of that idle, once a day: forget (hone/forget.py, no model call), inside the same hours and usage gates

The daily promotion review runs from this same tick: the first tick at or after REVIEW_AT drafts proposals when
candidates exist, whatever `hours` says (no second launchd job, lock or gate to keep in step). If usage is over the
thresholds then, it is recorded as due and runs on the first tick where usage allows.

Usage limits are shared with your own work, so the thresholds leave you the rest of the window.
"""
import fcntl
import json
import os
import shutil
import subprocess
import time
from datetime import datetime

from . import audit, consolidate, dedup, embed, forget, llm, logs, outcomes, projects, promote, sources, store

LOG = logs.get('runner')

REVIEW_AT = '12:00'               # local time of the daily promotion review

DEFAULTS = {
    'hours': '17:00-23:59',            # local time; "" means any time
    'ignore_hours_until': '',          # local ISO datetime; work outside the hours until then (a one-off backlog)
    'session_pause_pct': 70,
    'weekly_pause_pct': 50,
    'chunk_calls': 50,                 # LLM calls between quality checks
    'check_every_calls': 5,            # re-check hours and usage this often
    'batch_size': 8,
    'audit_max_wrong': 0.10,
    'consolidate_model': 'sonnet',
    'audit_model': 'sonnet',
    'outcome_model': 'sonnet',         # `hone validate outcomes` may switch it to Haiku
    'promote_model': 'sonnet',         # drafts a durable form for a lesson: judgment, so the stronger model
    'review_cap': 3,                   # promotions waiting for the user's answer, at most
    'review_paused': False,            # true: no daily review and no asking, e.g. while a backlog is consolidated
    'max_active_lessons': 4000,
    'import_recall': True,
    'recall_db': '~/.claude-tools/recall/recall.db',
    'recall_kinds': 'gotcha,feedback',
    'launchd_label': 'local.hone.run',  # the job `hone doctor` checks: the LABEL scripts/install-launchd.sh used
}


def config():
    cfg = dict(DEFAULTS)
    p = os.path.join(store.home(), 'config.json')
    if os.path.exists(p):
        with open(p) as f:
            cfg.update(json.load(f))
    return cfg


def save_config(**changes):
    """Merge keys into config.json, keeping the rest."""
    p = os.path.join(store.home(), 'config.json')
    cfg = {}
    if os.path.exists(p):
        with open(p) as f:
            cfg = json.load(f)
    cfg.update(changes)
    with open(p, 'w') as f:
        json.dump(cfg, f, indent=2)
        f.write('\n')


def halt_path():
    return os.path.join(store.home(), 'HALT')


def in_hours(spec, t):
    """'17:00-23:59' against a datetime; a start after the end wraps past midnight; '' is always."""
    if not spec:
        return True
    a, b = spec.split('-')
    cur = t.strftime('%H:%M')
    return a <= cur <= b if a <= b else (cur >= a or cur <= b)


def hours_ok(cfg, t=None):
    t = t or datetime.now()
    until = cfg.get('ignore_hours_until')
    if until and t <= datetime.fromisoformat(until):
        return True
    return in_hours(cfg.get('hours', ''), t)


def parse_usage(stream_lines):
    """Pull the plan's session and weekly percentages out of `claude -p /usage` stream-json output."""
    for line in stream_lines:
        try:
            o = json.loads(line)
        except ValueError:
            continue
        rep = None
        if isinstance(o.get('message'), dict):
            rep = o['message'].get('usage_report')
        rep = rep or o.get('usage_report')
        if not isinstance(rep, dict):
            continue
        out = {}
        for lim in (rep.get('rate_limits') or {}).get('limits') or []:
            if lim.get('kind') == 'session':
                out['session'], out['session_resets'] = lim.get('percent'), lim.get('resets_at')
            elif lim.get('kind') == 'weekly_all':
                out['weekly'], out['weekly_resets'] = lim.get('percent'), lim.get('resets_at')
        if 'session' in out:
            out.setdefault('weekly', 0)
            return out
    return None


def usage():
    """Current plan usage, or None when it cannot be read (then nothing runs: unknown is not safe)."""
    cmd = ['claude', '-p', '/usage', '--safe-mode', '--tools', '', '--output-format', 'stream-json', '--verbose',
           '--no-session-persistence']
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120, cwd='/')
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return parse_usage(r.stdout.splitlines())


def over(cfg, u):
    if u is None:
        return 'plan usage unreadable'
    if u['session'] >= cfg['session_pause_pct']:
        return 'session %s%% >= %s%% (resets %s)' % (u['session'], cfg['session_pause_pct'], u.get('session_resets'))
    if u['weekly'] >= cfg['weekly_pause_pct']:
        return 'week %s%% >= %s%% (resets %s)' % (u['weekly'], cfg['weekly_pause_pct'], u.get('weekly_resets'))
    return None


def write_report(name, text):
    d = os.path.join(store.home(), 'reports')
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, '%s-%s.md' % (datetime.now().strftime('%Y%m%d-%H%M'), name))
    with open(path, 'w') as f:
        f.write(text)
    return path


def halt_report(con, run_id, checked, wrong):
    lines = ['# hone stopped itself: quality check failed', '',
             '%d of %d sampled changes in run %d were judged wrong (limit: %d%%).' % (
                 wrong, checked, run_id, 100 * DEFAULTS['audit_max_wrong']),
             'The chunk was rolled back automatically, so none of its changes remain. Nothing more is written until',
             'the halt is cleared. This report is for the agent that fixes the cause (the items below,',
             '`hone logs --run %d`, `hone status`); the person using hone has nothing to do.' % run_id, '',
             '## Items judged wrong', '']
    for a in con.execute('SELECT a.kind, a.reason, o.source_ref, o.text otext, l.text ltext FROM audits a '
                         'JOIN observations o ON o.id = a.observation_id LEFT JOIN lessons l ON l.id = a.lesson_id '
                         'WHERE a.run_id = ? AND a.ok = 0', (run_id,)):
        lines += ['- **%s** (%s): %s' % (a['kind'], a['source_ref'], a['reason']),
                  '  - source: %s' % a['otext'][:300], '  - lesson: %s' % (a['ltext'] or '')[:300], '']
    return '\n'.join(lines)


def quiet(*_):
    """The runner has no terminal: the lines the CLI prints (lesson text included) go nowhere. The structured log
    keeps the ids, counts and timings."""


def read_usage(usage_fn, phase):
    """usage_fn(), with one record of what it read and how long the read took."""
    t0 = time.monotonic()
    u = usage_fn()
    LOG.log('info' if u else 'warn', 'usage', phase=phase, ok=bool(u), ms=logs.ms(t0), **(u or {}))
    return u


def over_logged(cfg, u, event, **fields):
    """over(), and when it says stop, one record with the readings and the thresholds."""
    why = over(cfg, u)
    if why:
        LOG.info(event, reason='paused' if u else 'usage_unreadable', session=(u or {}).get('session'),
                 weekly=(u or {}).get('weekly'), session_pause_pct=cfg['session_pause_pct'],
                 weekly_pause_pct=cfg['weekly_pause_pct'], **fields)
    return why


def review_tick(con, cfg, usage_fn, t, review_llm, log):
    """The daily promotion review, when due. Returns a status string when it worked or was deferred, else None."""
    if cfg.get('review_paused'):
        return None
    if not (store.get_meta(con, 'review_due') or (t.strftime('%H:%M') >= REVIEW_AT and
                                                  store.get_meta(con, 'review_last') != t.date().isoformat())):
        return None
    if len(promote.pending(con)) < cfg['review_cap'] and promote.candidates(con):
        why = over_logged(cfg, read_usage(usage_fn, 'review'), 'review_deferred')
        if why:
            store.set_meta(con, 'review_due', t.isoformat(timespec='minutes'))
            return 'review deferred: ' + why
        s = promote.review(con, review_llm or llm.backend(cfg['promote_model'], 'promote'), cfg['review_cap'],
                           log=log)
        if s['status'] == 'limited':
            store.set_meta(con, 'review_due', t.isoformat(timespec='minutes'))
            return 'review limited: ' + s['note']
        out = 'review %s (%d proposed, %d dropped, %d calls)' % (s['status'], s['proposed'], s['dropped'], s['llm_calls'])
    else:
        out = None
    store.set_meta(con, 'review_last', t.date().isoformat())
    store.set_meta(con, 'review_due', None)
    return out


def tick(con, cfg=None, usage_fn=usage, consolidate_llm=None, audit_llm=None, now_fn=datetime.now, log=None,
         outcome_llm=None, review_llm=None):
    """One scheduled pass. Returns a short status string; what it weighed, decided and did goes to the structured
    log, between tick_start and tick_end (or tick_failed, with the traceback)."""
    t0 = time.monotonic()
    try:
        out = _tick(con, cfg or config(), usage_fn, consolidate_llm, audit_llm, now_fn, log or quiet, outcome_llm,
                    review_llm)
        LOG.info('tick_end', status=out.split(':')[0].split(' (')[0], ms=logs.ms(t0))
        return out
    except Exception:
        LOG.exception('tick_failed', ms=logs.ms(t0))
        raise
    finally:
        logs.set_run(None)


def _tick(con, cfg, usage_fn, consolidate_llm, audit_llm, now_fn, log, outcome_llm, review_llm):
    halted = os.path.exists(halt_path())
    LOG.info('tick_start', halted=halted, hours=cfg.get('hours'), in_hours=hours_ok(cfg, now_fn()),
             override=cfg.get('ignore_hours_until') or None,
             pending=con.execute('SELECT COUNT(*) FROM observations WHERE consolidated_at IS NULL').fetchone()[0])
    if halted:
        LOG.info('skip', reason='halted')
        with open(halt_path()) as f:
            return 'halted: ' + f.read().strip()
    # We hold the run lock, so a run still marked 'running' was cut short (crash, sleep, kill): say so.
    cut = [r[0] for r in con.execute("SELECT id FROM runs WHERE status = 'running'")]
    if cut:
        LOG.warn('interrupted_runs', runs=cut)
    con.execute("UPDATE runs SET status = 'interrupted', ended = COALESCE(ended, ?) WHERE status = 'running'",
                (store.now(),))
    if cfg.get('import_recall'):
        db = os.path.expanduser(cfg['recall_db'])
        if os.path.exists(db):
            got = sources.import_recall(con, db, [k for k in cfg['recall_kinds'].split(',') if k])
            if any(got.values()):
                LOG.info('import', source='recall', **got)
    n = embed.sync(con)
    if n:
        LOG.info('embedded', lessons=n)
    t = now_fn()
    reviewed = review_tick(con, cfg, usage_fn, t, review_llm, log)
    if reviewed:
        return reviewed
    busy = consolidate.pending(con, 1) or dedup.pairs(con, limit=1) or projects.unsorted(con, 1)
    due = {} if busy else outcomes.due(con)
    forgetting = not busy and not due and store.get_meta(con, 'forget_last') != t.date().isoformat() \
        and any(forget.plan(con, cfg['max_active_lessons']).values())
    if not busy and not due and not forgetting:
        LOG.info('skip', reason='nothing_pending')
        return 'nothing pending'
    work = 'consolidate' if busy else 'outcomes' if due else 'forget'
    if not hours_ok(cfg, now_fn()):
        LOG.info('skip', reason='outside_hours', work=work)
        return 'outside hours'
    u0 = read_usage(usage_fn, 'start')
    why = over_logged(cfg, u0, 'skip', work=work)
    if why:
        return 'paused: ' + why
    LOG.info('work', kind=work, sessions=len(due) or None)
    if forgetting:                 # everything else idle: once a day, no model call
        p = forget.run(con, cfg['max_active_lessons'], log=log)
        store.set_meta(con, 'forget_last', t.date().isoformat())
        return 'forgot: %d stale, %d over the cap, %d rules proposed for retirement' % (
            len(p['stale']), len(p['weakest']), len(p['rules']))
    if shutil.which('caffeinate') and not os.environ.get('HONE_NO_CAFFEINATE'):
        subprocess.Popen(['caffeinate', '-i', '-w', str(os.getpid())])
    if not busy:                   # consolidation and dedup idle: judge outcomes
        s = outcomes.run(con, outcome_llm or llm.backend(cfg['outcome_model'], 'outcomes'), cfg['outcome_model'], due,
                         max_calls=cfg['check_every_calls'], log=log)
        return 'outcomes %s (%d sessions, %d uses judged, %d calls)' % (s['status'], s['sessions'], s['judged'],
                                                                         s['llm_calls'])
    dedup_llm = consolidate_llm or llm.backend(cfg['consolidate_model'], 'dedup')
    sort_llm = consolidate_llm or llm.backend(cfg['consolidate_model'], 'projects')
    consolidate_llm = consolidate_llm or llm.backend(cfg['consolidate_model'], 'consolidate')
    audit_llm = audit_llm or llm.backend(cfg['audit_model'], 'audit')
    started = store.now()
    run_id = con.execute('INSERT INTO runs (ts, kind, status, started, session_start, weekly_start) VALUES (?,?,?,?,?,?)',
                         (started, 'run', 'running', started, u0['session'], u0['weekly'])).lastrowid
    logs.set_run(run_id)
    calls = observed = 0
    cost = 0.0
    status = 'ok'
    while status == 'ok':
        chunk_start, chunk_calls = store.now(), 0
        while chunk_calls < cfg['chunk_calls']:
            step = min(cfg['check_every_calls'], cfg['chunk_calls'] - chunk_calls)
            if consolidate.pending(con, 1):
                s = consolidate.run(con, consolidate_llm, limit=step * cfg['batch_size'],
                                    batch_size=cfg['batch_size'], max_calls=step, record=False, log=log)
            elif dedup.pairs(con, limit=1):    # backlog clear: merge near-duplicates, the only place lessons merge
                s = dedup.run(con, dedup_llm, max_calls=step, log=log)
                s['observations'] = 0
            else:                      # merged too: sort lessons into general and per-project (hone/projects.py)
                s = projects.run(con, sort_llm, max_calls=step, log=log)
                s['observations'] = 0
            embed.sync(con)
            chunk_calls += s['llm_calls']
            calls += s['llm_calls']
            observed += s['observations']
            cost += s['cost_usd']
            if s['status'] in ('limited', 'failed'):
                status = '%s: %s' % (s['status'], s['note'])
                break
            if not consolidate.pending(con, 1) and not dedup.pairs(con, limit=1) \
                    and (s['llm_calls'] == 0 or not projects.unsorted(con, 1)):
                status = 'done'
                break
            if not hours_ok(cfg, now_fn()):
                status = 'stopped: outside hours'
                LOG.info('stop', reason='outside_hours')
                break
            why = over_logged(cfg, read_usage(usage_fn, 'check'), 'stop')
            if why:
                status = 'paused: ' + why
                break
        if chunk_calls:
            try:
                checked, wrong, acost = audit.check(con, audit_llm, chunk_start, run_id)
            except llm.LLMError as e:
                checked, wrong, acost = 0, 0, 0.0
                LOG.warn('audit_failed', **logs.err(e))
            calls += 1 if checked else 0
            cost += acost
            if checked >= 5 and wrong / checked > cfg['audit_max_wrong']:
                msg = 'quality halt: %d of %d sampled changes judged wrong (run %d)' % (wrong, checked, run_id)
                report = write_report('halt', halt_report(con, run_id, checked, wrong))
                undone = consolidate.rollback_since(con, chunk_start)
                with open(halt_path(), 'w') as f:
                    f.write('%s; chunk rolled back %s; report %s\n' % (msg, undone, report))
                LOG.error('quality_halt', checked=checked, wrong=wrong, max_wrong=cfg['audit_max_wrong'],
                          report=report, **undone)
                status = msg
    u1 = read_usage(usage_fn, 'end')
    con.execute('UPDATE runs SET status = ?, ended = ?, observations = ?, llm_calls = ?, cost_usd = ?, '
                'session_end = ?, weekly_end = ? WHERE id = ?',
                (status, store.now(), observed, calls, cost, (u1 or {}).get('session'), (u1 or {}).get('weekly'),
                 run_id))
    LOG.info('run_end', status=status.split(':')[0], observations=observed, calls=calls, cost_usd=round(cost, 4),
             session_start=u0['session'], session_end=(u1 or {}).get('session'), weekly_start=u0['weekly'],
             weekly_end=(u1 or {}).get('weekly'))
    if status == 'done' and con.execute('SELECT COUNT(*) FROM observations').fetchone()[0] > 500 \
            and not con.execute("SELECT value FROM meta WHERE key = 'backfill_done'").fetchone():
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('backfill_done', ?)", (store.now(),))
        LOG.info('backfill_done')
    return '%s (%d observations, %d calls)' % (status, observed, calls)


def main():
    os.makedirs(store.home(), exist_ok=True)
    lockfile = open(os.path.join(store.home(), 'run.lock'), 'a')
    try:
        fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        LOG.info('skip', reason='locked')
        return 'another run is in progress'
    try:
        con = store.connect()
    except Exception:          # a scheduled job must leave a trace, not a silent exit (tick() logs its own failures)
        LOG.exception('tick_failed')
        raise
    try:
        return tick(con)
    finally:
        con.close()
