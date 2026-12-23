"""Structured log: what the background work did, one JSON object per line in ~/.hone/logs/hone.jsonl.

The runner, every hook invocation, the MCP server and the CLI write here, often at the same moment. Each record is
one os.write to a descriptor opened with O_APPEND, so lines never interleave. Past HONE_LOG_MAX_BYTES (default 5 MB)
the file moves to hone.jsonl.1 .. .HONE_LOG_KEEP (default 5) under an flock on a separate lock file, so two processes
never rotate twice. HONE_LOG_LEVEL (debug, info, warn, error; default info) drops the levels below it. Logging must
never break or slow its caller, so a record that cannot be written is dropped.

Privacy: a record holds ids (L12, BUG123, P4, run and session ids), counts, sizes in characters, durations, models,
tokens, costs and statuses. Never prompt, transcript, lesson or observation text. An error is its class and a message
of at most ERROR_CHARS. Fields that are None are left out.

  log = logs.get('runner'); log.info('tick_start', pending=12); log.exception('tick_failed')
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

from .store import home

LEVELS = {'debug': 10, 'info': 20, 'warn': 30, 'error': 40}
ERROR_CHARS = 300
TRACE_CHARS = 4096
TS = '%Y-%m-%dT%H:%M:%S.%fZ'

_run = None


def path():
    return os.path.join(home(), 'logs', 'hone.jsonl')


def max_bytes():
    return int(os.environ.get('HONE_LOG_MAX_BYTES', 5 * 1024 * 1024))


def keep():
    return max(1, int(os.environ.get('HONE_LOG_KEEP', 5)))


def set_run(run_id):
    """Tag every record with this run id until it is set back to None (the runner, for the run in progress)."""
    global _run
    _run = run_id


def ms(t0):
    """Milliseconds since time.monotonic() returned t0."""
    return round((time.monotonic() - t0) * 1000, 1)


def err(e):
    """An exception as fields: its class and a capped message (for a BadReply, the one without the model's words)."""
    return {'error': type(e).__name__, 'message': (getattr(e, 'logged', None) or str(e))[:ERROR_CHARS]}


def stamp(t):
    """An aware datetime as a record's ts: UTC, milliseconds, Z."""
    return t.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


class Logger:
    def __init__(self, component):
        self.component = component

    def log(self, level, event, **fields):
        write(level, self.component, event, fields)

    def debug(self, event, **fields):
        write('debug', self.component, event, fields)

    def info(self, event, **fields):
        write('info', self.component, event, fields)

    def warn(self, event, **fields):
        write('warn', self.component, event, fields)

    def error(self, event, **fields):
        write('error', self.component, event, fields)

    def exception(self, event, **fields):
        """An error record for the exception being handled. The traceback keeps the frames, not the message, whose
        capped form is in `message`."""
        try:
            import traceback
            e = sys.exc_info()[1]
            fields.update(err(e) if e else {})
            fields['traceback'] = ''.join(traceback.format_tb(e.__traceback__))[-TRACE_CHARS:] if e else None
        except Exception:
            pass
        write('error', self.component, event, fields)


def get(component):
    return Logger(component)


def write(level, component, event, fields):
    try:
        if LEVELS[level] < LEVELS.get(os.environ.get('HONE_LOG_LEVEL', 'info').lower(), 20):
            return
        rec = {'ts': stamp(datetime.now(timezone.utc)), 'level': level, 'component': component, 'event': event}
        if _run is not None:
            rec['run'] = _run
        rec['pid'] = os.getpid()
        rec.update((k, v) for k, v in fields.items() if v is not None)
        line = (json.dumps(rec, separators=(',', ':'), default=str) + '\n').encode()
        p, flags = path(), os.O_WRONLY | os.O_APPEND | os.O_CREAT
        try:
            fd = os.open(p, flags, 0o600)
        except FileNotFoundError:
            try:
                os.mkdir(os.path.dirname(p))   # never HONE_HOME itself: a hook must not create a store
            except FileExistsError:            # another process made it first; its record and ours both count
                pass
            fd = os.open(p, flags, 0o600)
        try:
            os.write(fd, line)
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
        if size > max_bytes():
            rotate(p)
    except Exception:
        pass


def rotate(p):
    """hone.jsonl -> .1 -> .2 ... under an exclusive flock; a process that gets the lock second finds it done."""
    import fcntl
    fd = os.open(p + '.lock', os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.path.getsize(p) <= max_bytes():
            return
        for i in range(keep() - 1, 0, -1):
            if os.path.exists('%s.%d' % (p, i)):
                os.replace('%s.%d' % (p, i), '%s.%d' % (p, i + 1))
        os.replace(p, p + '.1')
    finally:
        os.close(fd)


def files():
    """The log and its rotations that exist, newest first."""
    p = path()
    return [f for f in [p] + ['%s.%d' % (p, i) for i in range(1, keep() + 1)] if os.path.exists(f)]


def records():
    """Every record, newest first. A line that does not parse (a crash mid-write) is skipped."""
    for f in files():
        try:
            with open(f, 'rb') as fh:
                lines = fh.read().splitlines()
        except FileNotFoundError:          # rotated away since files() looked
            continue
        for line in reversed(lines):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                yield r


def since(spec):
    """'30m', '1h' or '2d' ago, as a ts that compares as text with a record's."""
    m = re.fullmatch(r'(\d+)([mhd])', spec.strip())
    if not m:
        raise ValueError('--since takes a number and m, h or d (30m, 1h, 2d), not %r' % spec)
    unit = {'m': 'minutes', 'h': 'hours', 'd': 'days'}[m.group(2)]
    return stamp(datetime.now(timezone.utc) - timedelta(**{unit: int(m.group(1))}))


def _value(v):
    if isinstance(v, str) and v and not any(c.isspace() or c in '"=' for c in v):
        return v
    return json.dumps(v)


def render(r):
    """One record for people: local time, level, component, event, run, then its fields; a traceback below it."""
    try:
        t = datetime.strptime(r['ts'], TS).replace(tzinfo=timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M:%S')
    except (KeyError, TypeError, ValueError):
        t = str(r.get('ts'))
    line = '%s %-5s %-11s %s' % (t, r.get('level'), r.get('component'), r.get('event'))
    line += ''.join(' %s=%s' % (k, _value(v)) for k, v in r.items()
                    if k not in ('ts', 'level', 'component', 'event', 'pid', 'traceback'))
    if r.get('traceback'):
        line += '\n    ' + str(r['traceback']).rstrip().replace('\n', '\n    ')
    return line


def show(out, n=50, follow=False, run=None, component=None, level=None, since_spec=None, as_json=False):
    """`hone logs`: the last n matching records (0: all), oldest first; with follow, then new ones as they come."""
    after = since(since_spec) if since_spec else None
    floor = LEVELS[level] if level else 0

    def ok(r):
        return ((run is None or r.get('run') == run) and (component is None or r.get('component') == component)
                and LEVELS.get(r.get('level'), 0) >= floor and (after is None or str(r.get('ts')) >= after))

    fmt = (lambda r: json.dumps(r, separators=(',', ':'))) if as_json else render
    f = None
    for p in files()[:1] if follow else ():         # the newest file, opened first so nothing written meanwhile is lost
        f = open(p, 'rb')
        f.seek(0, os.SEEK_END)
    picked = []
    for r in records():
        if after is not None and str(r.get('ts')) < after:
            break
        if ok(r):
            picked.append(r)
            if n and len(picked) >= n:
                break
    for r in reversed(picked):
        print(fmt(r), file=out)
    if follow:
        tail(f, ok, fmt, out)


def tail(f, ok, fmt, out, interval=0.5):
    """Print matching records as they are appended, until Ctrl-C. `f` (the newest file, or None) stays open; once it
    is read to the end, the file written after it is opened, found by inode among the rotations, so rotations between
    two polls lose nothing."""
    buf = b''
    try:
        while True:
            chunk = f.read() if f else b''
            if chunk:
                *lines, buf = (buf + chunk).split(b'\n')     # a partial last line waits for the rest
                for line in lines:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and ok(r):
                        print(fmt(r), file=out)
                continue
            chain = []                                    # (inode, path), newest first
            for p in files():
                try:
                    chain.append((os.stat(p).st_ino, p))
                except FileNotFoundError:
                    pass
            inodes = [i for i, _ in chain]
            mine = os.fstat(f.fileno()).st_ino if f else None
            at = inodes.index(mine) if mine in inodes else len(chain)    # gone or none: every file is newer
            if at:
                ino, p = chain[at - 1]
                try:
                    new = open(p, 'rb')
                except FileNotFoundError:
                    continue
                if os.fstat(new.fileno()).st_ino != ino:  # rotated again meanwhile: look again
                    new.close()
                    continue
                if f:
                    f.close()
                f, buf = new, b''
                continue
            out.flush()
            time.sleep(interval)
    except KeyboardInterrupt:
        pass
    finally:
        if f:
            f.close()
