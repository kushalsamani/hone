"""`hone doctor`: is the background work healthy? One line per check, each OK, WARN or FAIL; exit code 1 on any FAIL.

It reads the structured log (hone/logs.py), the store (opened read-only) and, on macOS, launchd. It writes nothing.
"""
import math
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone

from . import dedup, embed, logs, runner, store

STALE_MINUTES = 45      # the job runs every 15 minutes: three missed ticks while work waits is worth a look
SLOW_HOOK_MS = 1000     # a p95 above this delays prompts or tool calls noticeably


def launchd(label):
    """(state, last exit code) of a loaded launchd job, or None when it is not loaded."""
    try:
        r = subprocess.run(['launchctl', 'print', 'gui/%d/%s' % (os.getuid(), label)], capture_output=True,
                           text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode:
        return None
    found = {}
    for k, v in re.findall(r'^\s*(state|last exit code) = (.*)$', r.stdout, re.M):
        found.setdefault(k, v.strip())             # the job's own lines come first; nested sections repeat keys
    return found.get('state'), found.get('last exit code')


def parse(ts):
    return datetime.strptime(ts, logs.TS).replace(tzinfo=timezone.utc)


def age(ts, now):
    s = (now - parse(ts)).total_seconds()
    return '%d min' % (s // 60) if s < 7200 else '%d h' % (s // 3600) if s < 172800 else '%d d' % (s // 86400)


def pct(values, q):
    """Nearest-rank percentile."""
    v = sorted(values)
    return v[max(0, math.ceil(q * len(v)) - 1)]


def checks(now=None, launchd_fn=launchd):
    """[(level, text)], one per check."""
    now = now or datetime.now(timezone.utc)
    db = store.db_path()
    if not os.path.exists(db):
        return [('FAIL', 'store: none at %s' % db)]
    cfg = runner.config()
    day = logs.stamp(now - timedelta(days=1))
    tick = error = None
    hooks, calls = {}, []
    for r in logs.records():                       # newest first, one pass
        ts = str(r.get('ts'))
        if tick is None and r.get('component') == 'runner' and r.get('event') in ('tick_end', 'tick_failed'):
            tick = r
        if error is None and r.get('level') == 'error':
            error = r
        if ts < day:
            if tick and error:
                break
            continue
        if r.get('component') == 'hook':
            hooks.setdefault(r.get('event'), []).append(r)
        elif r.get('component') == 'llm' and r.get('event') == 'call':
            calls.append(r)
    con = sqlite3.connect('file:%s?mode=ro' % db, uri=True)
    try:
        pending = con.execute('SELECT COUNT(*) FROM observations WHERE consolidated_at IS NULL').fetchone()[0]
        pairs = len(dedup.pairs(con))
    finally:
        con.close()
    out = []

    if tick is None:
        out.append(('WARN', 'last tick: none in the log yet'))
    elif tick['event'] == 'tick_failed':
        out.append(('FAIL', 'last tick: failed %s ago (%s: %s); traceback in `hone logs --level error`'
                    % (age(tick['ts'], now), tick.get('error'), tick.get('message'))))
    else:
        late = (now - parse(tick['ts']) > timedelta(minutes=STALE_MINUTES) and (pending or pairs)
                and runner.hours_ok(cfg, now.astimezone().replace(tzinfo=None)))
        out.append(('WARN' if late else 'OK', 'last tick: %s ago, %s%s' % (
            age(tick['ts'], now), tick.get('status'), '; work is pending inside hours' if late else '')))

    if os.path.exists(runner.halt_path()):
        with open(runner.halt_path()) as f:
            out.append(('FAIL', 'halted: %s (fix the cause, then `hone resume`)' % f.readline().strip()))
    else:
        out.append(('OK', 'halted: no'))

    if sys.platform == 'darwin':
        label = cfg['launchd_label']
        job = launchd_fn(label)
        if job is None:
            out.append(('WARN', 'launchd: %s is not loaded (set launchd_label in config.json if you installed '
                                'another LABEL)' % label))
        else:
            code = job[1] or ''
            crashed = re.fullmatch(r'-?\d+', code) and int(code) != 0
            out.append(('FAIL' if crashed else 'OK', 'launchd: %s %s, last exit %s%s' % (
                label, job[0], code, '; see ~/.hone/logs/launchd.err' if crashed else '')))

    if error is None:
        out.append(('OK', 'last error: none'))
    else:
        out.append(('WARN' if str(error.get('ts')) >= day else 'OK', 'last error: %s ago, %s %s (%s: %s)' % (
            age(error['ts'], now), error.get('component'), error.get('event'), error.get('error'),
            error.get('message'))))

    if not hooks:
        out.append(('WARN', 'hooks (24 h): none logged (not wired, or failing before hone starts)'))
    else:
        parts, bad = [], False
        for name in sorted(hooks, key=str):
            rs = hooks[name]
            errs = sum(r.get('level') == 'error' for r in rs)
            ms = [r['ms'] for r in rs if isinstance(r.get('ms'), (int, float))] or [0]
            bad = bad or errs or pct(ms, 0.95) > SLOW_HOOK_MS
            parts.append('%s %d (%d errors, p50 %.0f ms, p95 %.0f ms)' % (name, len(rs), errs, pct(ms, 0.5),
                                                                       pct(ms, 0.95)))
        out.append(('WARN' if bad else 'OK', 'hooks (24 h): ' + '; '.join(parts)))

    failed = sum(not c.get('ok') and not c.get('limited') for c in calls)
    tokens = lambda k: sum(c.get(k) or 0 for c in calls)
    out.append(('WARN' if failed else 'OK', 'LLM calls (24 h): %d, %d failed, %d hit the usage limit; tokens in %s, '
                'out %s, cache read %s, cache write %s; $%.2f reported' % (
                    len(calls), failed, sum(bool(c.get('limited')) for c in calls), format(tokens('input_tokens'), ','),
                    format(tokens('output_tokens'), ','), format(tokens('cache_read_tokens'), ','),
                    format(tokens('cache_creation_tokens'), ','), sum(c.get('cost_usd') or 0 for c in calls))))

    out.append(('OK', 'pending: %d observations, %s dedup pairs' % (pending, pairs if pairs < 400 else '400+')))
    out.append(('OK', 'meaning match: %s' % ('on (%s)' % embed.MODEL if embed.available() else 'off (keywords only)')))
    logdir = os.path.dirname(logs.path())
    size = lambda paths: sum(os.path.getsize(p) for p in paths if os.path.isfile(p)) / 1e6
    out.append(('OK', 'size: store %.1f MB, logs %.1f MB' % (
        size([db, db + '-wal', db + '-shm']),
        size([os.path.join(logdir, f) for f in os.listdir(logdir)] if os.path.isdir(logdir) else []))))
    return out


def main(out=None, **kw):
    lines = checks(**kw)
    for level, text in lines:
        print('%-4s %s' % (level, text), file=out or sys.stdout)
    return 1 if any(level == 'FAIL' for level, _ in lines) else 0
