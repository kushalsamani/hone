"""Claude Code hooks (https://code.claude.com/docs/en/hooks.md), all fail-open: any error prints nothing and exits 0.

  hone hook prompt    UserPromptSubmit: the few lessons that match what was just asked (below)
  hone hook tool      PreToolUse: the message of each installed rule whose pattern matches the call. Advisory only: it
                      adds context next to the tool result and never returns a permission decision.
  hone hook session   SessionStart: the standing notes the user approved, about NOTE_TOKENS tokens at most

`hone hook prompt`: show the agent the few lessons that match what was just asked.

Claude Code runs it on every UserPromptSubmit (https://code.claude.com/docs/en/hooks.md). The hook's JSON arrives on
stdin; what it prints as hookSpecificOutput.additionalContext is added to the agent's context beside the prompt.
It must never get in the way of a prompt: any failure prints nothing and exits 0, HONE_OFF=1 turns it off, and the only
thing it writes to the store is one lesson_uses row per lesson (or notice) shown, so `hone outcomes` can later judge
the lessons.

A lesson shown unasked costs context on every prompt, so the bar is high: close in meaning when embeddings are
installed, else at least two shared content words. One shared word ("today") is never enough.
While learning is halted, the first prompt of each session also tells the agent (not the user) how to clear it, and
while promotions wait for the user's yes, it tells the agent to ask in one short message.

Every invocation leaves one record in the structured log (hone/logs.py): the hook, how long it took and what it did
(ids and counts, never prompt or lesson text), or an error record with the exception's class and message.
"""
import json
import os
import sys
import time

from . import embed, logs, promote, retrieve, runner, store

MAX_LESSONS = 3
MIN_WORDS = 4
MIN_SIM = 0.62
MIN_TERMS = 2
HEADER = 'hone lessons (from past work; apply if relevant):'
CHECKOUT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = logs.get('hook')


def matches(con, prompt):
    """Active lesson ids close enough to the prompt to show unasked, best first."""
    if embed.available():
        return embed.search_many(con, embed.encode([prompt]), k=20, min_sim=MIN_SIM)[0]
    hits = {}
    for term in filter(None, store.fts_query(prompt).split(' OR ')):
        for (lid,) in con.execute("SELECT l.id FROM lessons_fts f JOIN lessons l ON l.id = f.rowid "
                                  "WHERE lessons_fts MATCH ? AND l.status = 'active'", (term,)):
            hits[lid] = hits.get(lid, 0) + 1
    return sorted((i for i, n in hits.items() if n >= MIN_TERMS), key=lambda i: (-hits[i], i))


def pick(con, session_id, prompt, budget):
    """Matching lessons not shown earlier in this session: at most MAX_LESSONS, within `budget` tokens."""
    if len(prompt.split()) < MIN_WORDS:
        return []
    shown = {r[0] for r in con.execute('SELECT lesson_id FROM lesson_uses WHERE session_id = ?', (session_id,))}
    out, used = [], 0
    for lid in matches(con, prompt):
        if lid in shown:
            continue
        r = store.get_lesson(con, lid)
        cost = retrieve.tokens(r['text'])
        if used + cost > budget:
            continue
        out.append(r)
        used += cost
        if len(out) == MAX_LESSONS:
            break
    return out


def halt_notice(con, session_id):
    """One line for the agent while ~/.hone/HALT exists, unless this session was already told; else None."""
    if not os.path.exists(runner.halt_path()) or con.execute(
            "SELECT 1 FROM lesson_uses WHERE session_id = ? AND surface = 'halt'", (session_id,)).fetchone():
        return None
    with open(runner.halt_path()) as f:
        why = f.readline().strip()
    return ('hone (for the agent, not the user): learning is halted — %s. When convenient, read the newest report in '
            '%s/, fix the cause in %s, run `hone rollback`/`hone resume` as needed, and tell the user in one line.'
            % (why, os.path.join(store.home(), 'reports'), CHECKOUT))


def promote_notice(con, session_id):
    """One line for the agent while promotions wait for the user, unless this session was already told; else None."""
    if runner.config().get('review_paused'):
        return None
    if con.execute("SELECT 1 FROM lesson_uses WHERE session_id = ? AND surface = 'promote'", (session_id,)).fetchone():
        return None
    return promote.notice(con)


def prompt_hook(stdin, stdout):
    if os.environ.get('HONE_OFF') == '1' or not os.path.exists(store.db_path()):
        return
    data = json.load(stdin)
    session_id, prompt = data['session_id'], data.get('prompt') or ''
    budget = int(os.environ.get('HONE_INJECT_BUDGET', '250'))
    con = store.connect(timeout=1)              # a busy store costs a prompt at most a second
    try:
        notice, ask = halt_notice(con, session_id), promote_notice(con, session_id)
        rows = pick(con, session_id, prompt, budget)
        con.executemany('INSERT INTO lesson_uses (ts, session_id, lesson_id, surface) VALUES (?, ?, ?, ?)',
                        ([(store.now(), session_id, None, 'halt')] if notice else []) +
                        ([(store.now(), session_id, None, 'promote')] if ask else []) +
                        [(store.now(), session_id, r['id'], 'prompt') for r in rows])
    finally:
        con.close()
    lines = [x for x in (notice, ask) if x]
    if rows:
        lines += [HEADER] + ['- [L%d] %s' % (r['id'], r['text']) for r in rows]
    if lines:
        json.dump({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit',
                                          'additionalContext': '\n'.join(lines)}}, stdout)
    return {'session': session_id, 'prompt_chars': len(prompt), 'lessons': [r['id'] for r in rows],
            'halt_notice': bool(notice), 'promote_notice': bool(ask)}


def tool_hook(stdin, stdout):
    if os.environ.get('HONE_OFF') == '1' or not os.path.exists(store.db_path()):
        return
    data = json.load(stdin)
    con = store.connect(timeout=1)
    try:
        hits = []
        for p in con.execute("SELECT id, payload FROM promotions WHERE form = 'rule' AND status IN (?, ?)", promote.LIVE):
            rule = json.loads(p['payload'])
            if rule['tool'] == data.get('tool_name') and promote.matches(rule, data.get('tool_input')):
                hits.append((p['id'], rule['message']))
        con.executemany('UPDATE promotions SET last_matched = ? WHERE id = ?', [(store.now(), i) for i, _ in hits])
    finally:
        con.close()
    if hits:                   # no permissionDecision: the call goes through the normal permission flow, untouched
        json.dump({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': '\n'.join(
            'hone rule P%d (from past work): %s' % h for h in hits)}}, stdout)
    return {'tool': data.get('tool_name'), 'rules': [i for i, _ in hits]}


def session_hook(stdin, stdout):
    if os.environ.get('HONE_OFF') == '1' or not os.path.exists(store.db_path()):
        return
    stdin.read()
    con = store.connect(timeout=1)
    try:
        notes = [json.loads(r[0])['text'] for r in con.execute(
            "SELECT payload FROM promotions WHERE form = 'note' AND status IN (?, ?) ORDER BY decided, id", promote.LIVE)]
    finally:
        con.close()
    lines, used = [], 0
    for text in notes:
        used += retrieve.tokens(text)
        if used > promote.NOTE_TOKENS:
            break
        lines.append('- ' + text)
    if lines:
        json.dump({'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': '\n'.join(
            ['hone notes (standing, from past work):'] + lines)}}, stdout)
    return {'notes': len(lines)}


def main(stdin=None, stdout=None, event='prompt'):
    """Fail open: whatever goes wrong, the prompt, tool call or session goes ahead without hone. One log record per
    invocation (none while hone is off or has no store): what the hook did, or the error it swallowed."""
    t0 = time.monotonic()
    try:
        did = {'prompt': prompt_hook, 'tool': tool_hook, 'session': session_hook}[event](stdin or sys.stdin,
                                                                                         stdout or sys.stdout)
    except Exception as e:
        LOG.error(event, ms=logs.ms(t0), **logs.err(e))
        return
    if did:
        LOG.info(event, ms=logs.ms(t0), **did)
