"""Per-project memory: which project a lesson belongs to, if any, and which project a session is working in.

A project is a git repository, named by its folder (a worktree counts as its main repository). A lesson is either
general (it would help in any project) or belongs to one project. A model sorts each active lesson once, from its text
and hints: the folders its observations were recorded in (from their Claude Code transcripts), the recall workstream
and the paths. Rewriting a lesson's text clears its sorting (a trigger in hone/store.py), so it is sorted again.

The hooks then show general lessons and this project's lessons at the usual bar, and another project's lessons only on
a stronger match, labelled with where they came from (hone/hook.py, hone/retrieve.py).
"""
import glob
import json
import os
import re
import time

from . import logs, outcomes
from .llm import BadReply, LLMError, LimitReached, extract_json
from .store import now

LOG = logs.get('projects')
BATCH = 20
UNKNOWN = 'unknown'
NAME = re.compile(r'[^\w.\- ]+')

PROMPT = """Each lesson below was learned while working with a coding agent. Decide where each one applies.

- general: it would help in any project. Lessons about tools, git, the shell, Claude Code, testing practice, writing,
  how the user likes to work, or engineering practice in general are general, even when they were learned in one
  project and name that project's files or classes as examples.
- project: it only makes sense in one codebase or deployment. That codebase's own files, classes, tables, endpoints,
  services, data, environments, people or conventions are the point of the lesson, not just examples.

For a project lesson, name the project. A project is a repository, never a feature, page, agent, module, service or
workstream inside one: a lesson about such a part belongs to the repository it lives in. Known projects: %s. The hints
say which folders the lesson's sources were recorded in, the workstream and the paths: use them, but trust the lesson's
text when they disagree. Name a project outside the list only when the text makes plain it is a different repository.
When a lesson is project-specific but you cannot tell which project, use "unknown".

Answer with JSON only: {"lessons": [{"id": <lesson id>, "applies": "general" or "project", "project": "<name>" or null}]}

"""


def of(path):
    """The project (git repository folder name) that `path` sits in, a worktree counting as its main repository;
    None outside any repository. A folder that no longer exists is named by its last component."""
    if not path:
        return None
    d = os.path.abspath(os.path.expanduser(path))
    if not os.path.exists(d):
        return os.path.basename(d.rstrip(os.sep)) or None
    while True:
        g = os.path.join(d, '.git')
        if os.path.isdir(g):
            return os.path.basename(d)
        if os.path.isfile(g):          # a worktree or submodule: .git names its git dir
            try:
                with open(g) as f:
                    gitdir = f.read().split('gitdir:', 1)[1].strip()
                gitdir = os.path.normpath(os.path.join(d, gitdir))
                with open(os.path.join(gitdir, 'commondir')) as f:   # only worktrees have one
                    common = os.path.normpath(os.path.join(gitdir, f.read().strip()))
                return os.path.basename(os.path.dirname(common))
            except (OSError, IndexError):
                return os.path.basename(d)
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def session_cwd(session_id, _cache={}):
    """The folder a Claude Code session ran in, from its transcript; None when the transcript is gone."""
    if session_id in _cache:
        return _cache[session_id]
    cwd = None
    for p in glob.glob(os.path.join(outcomes.projects_dir(), '*', glob.escape(session_id) + '.jsonl')):
        with open(p, errors='replace') as f:
            for n, line in enumerate(f):
                if '"cwd"' in line:
                    try:
                        cwd = json.loads(line).get('cwd')
                    except ValueError:
                        pass
                if cwd or n > 200:
                    break
        if cwd:
            break
    _cache[session_id] = cwd
    return cwd


def unsorted(con, limit):
    return con.execute("SELECT * FROM lessons WHERE status IN ('active', 'promoted') AND applies IS NULL "
                       "ORDER BY id LIMIT ?", (limit,)).fetchall()


def hints(con, lesson_id):
    """Where a lesson's observations came from: folders with counts, workstreams, paths."""
    folders, streams, paths = {}, set(), set()
    for o in con.execute('SELECT o.* FROM lesson_sources s JOIN observations o ON o.id = s.observation_id '
                         'WHERE s.lesson_id = ?', (lesson_id,)):
        cwd = o['session'] and session_cwd(o['session'])
        if cwd:
            cwd = cwd.replace(os.path.expanduser('~'), '~', 1)
            folders[cwd] = folders.get(cwd, 0) + 1
        if o['scope']:
            streams.add(o['scope'])
        if o['paths']:
            paths.add(o['paths'][:120])
    out = []
    if folders:
        out.append('folders: ' + ', '.join('%s (%d)' % kv for kv in sorted(folders.items(), key=lambda kv: -kv[1])))
    if streams:
        out.append('workstream: ' + ', '.join(sorted(streams)))
    if paths:
        out.append('paths: ' + '; '.join(sorted(paths)[:3]))
    return '; '.join(out) or 'none', folders


def known(con, folders=()):
    """Project names already assigned, plus those of the folders seen in hints."""
    names = {r[0] for r in con.execute("SELECT DISTINCT project FROM lessons WHERE project IS NOT NULL")}
    names.update(filter(None, (of(f) for f in folders)))
    return sorted(names)


def clean(name):
    name = NAME.sub('', (name or '').strip())[:60].strip()
    return None if not name or name.lower() == UNKNOWN else name


def run(con, llm, max_calls=None, log=print):
    """Sort unsorted active lessons, BATCH per call. A lesson the reply leaves out stays unsorted and comes back."""
    stats = {'sorted': 0, 'general': 0, 'project': 0, 'llm_calls': 0, 'cost_usd': 0.0, 'status': 'ok', 'note': ''}
    t0, failure = time.monotonic(), None
    while max_calls is None or stats['llm_calls'] < max_calls:
        batch = unsorted(con, BATCH)
        if not batch:
            break
        hinted = [(r, *hints(con, r['id'])) for r in batch]
        names = known(con, [f for _, _, folders in hinted for f in folders])
        by_lower = {n.lower(): n for n in names}
        prompt = PROMPT % (', '.join(names) or 'none yet') + '\n'.join(
            'LESSON %d: %s\n  hints: %s' % (r['id'], r['text'], h) for r, h, _ in hinted)
        stats['llm_calls'] += 1
        try:                           # no lock held while the model thinks
            reply, cost = llm(prompt)
            stats['cost_usd'] += cost or 0.0
            parsed = extract_json(reply)
            if not isinstance(parsed, dict) or not isinstance(parsed.get('lessons'), list):
                raise BadReply('reply was not {"lessons": [...]}', reply)
        except LimitReached as e:
            stats['status'], stats['note'], failure = 'limited', str(e)[:200], e
            break
        except LLMError as e:
            stats['status'], stats['note'], failure = 'failed', str(e)[:200], e
            break
        ids, ts = {r['id'] for r in batch}, now()
        rows = []
        for item in parsed['lessons']:
            if not isinstance(item, dict) or item.get('id') not in ids or item.get('applies') not in ('general', 'project'):
                continue
            ids.discard(item['id'])
            name = clean(item.get('project')) if item['applies'] == 'project' else None
            rows.append((item['applies'], name and by_lower.get(name.lower(), name), ts, item['id']))
        if not rows:                   # nothing usable: stop rather than ask the same question again
            stats['status'], stats['note'] = 'failed', 'no usable answer for lessons %s' % sorted(ids)[:5]
            failure = BadReply(stats['note'], reply)
            break
        con.execute('BEGIN IMMEDIATE')
        try:                           # only lessons still unsorted: a rewrite while the model thought wins
            con.executemany("UPDATE lessons SET applies = ?, project = ?, sorted_at = ? "
                            "WHERE id = ? AND applies IS NULL AND status IN ('active', 'promoted')", rows)
            con.execute('COMMIT')
        except Exception:
            con.execute('ROLLBACK')
            raise
        for applies, name, _, lid in rows:
            stats['sorted'] += 1
            stats[applies] += 1
            log('S L%d %s%s' % (lid, applies, ' ' + (name or UNKNOWN) if applies == 'project' else ''))
    LOG.log({'failed': 'error', 'limited': 'warn'}.get(stats['status'], 'info'), 'end', status=stats['status'],
            sorted=stats['sorted'], general=stats['general'], project=stats['project'], calls=stats['llm_calls'],
            cost_usd=round(stats['cost_usd'], 4), ms=logs.ms(t0), **(logs.err(failure) if failure else {}))
    return stats


def label(r, here):
    """How a shown lesson is labelled for the agent: nothing for a general (or not yet sorted) lesson."""
    if r['applies'] != 'project':
        return ''
    if here and r['project'] == here:
        return ', this project'
    return ', from %s: check it fits here' % (r['project'] or 'another project')


def elsewhere(r, here):
    """True for a lesson that belongs to a project other than `here` (or to an unknown one)."""
    return r['applies'] == 'project' and not (here and r['project'] == here)
