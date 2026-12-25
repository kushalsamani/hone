"""`hone mcp`: the lesson store as a local MCP server (stdio, JSON-RPC 2.0, one message per line), so any agent that
speaks MCP (Cursor, Codex, Claude Code) can ask for the lessons that fit its task and record new observations.

Local only: it reads and writes ~/.hone on this machine and opens no network connection. Observations recorded here
are consolidated by the scheduled runner like any other source.
"""
import json
import os
import sys
import time

from . import logs, projects, retrieve, sources, store
from . import __version__

PROTOCOL = '2025-06-18'
LOG = logs.get('mcp')
TOOLS = [
    {'name': 'lessons_for',
     'description': 'Lessons learned from past work that apply to a task. Call before starting non-trivial work.',
     'inputSchema': {'type': 'object', 'properties': {
         'task': {'type': 'string', 'description': 'What you are about to do, in a sentence.'},
         'paths': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Files involved, if known.'},
         'cwd': {'type': 'string', 'description': 'The folder you are working in, so lessons of this project rank '
                                                  'first and those of other projects are labelled.'},
         'budget': {'type': 'integer', 'description': 'Token budget for the answer (default 800).'}},
         'required': ['task']}},
    {'name': 'show_lesson',
     'description': 'One lesson with the observations behind it.',
     'inputSchema': {'type': 'object', 'properties': {'id': {'type': 'string', 'description': 'e.g. L12'}},
                     'required': ['id']}},
    {'name': 'record_observation',
     'description': 'Record something worth learning: a mistake and how to prevent it, feedback from a person, or a '
                    'decision. It becomes a lesson after the next consolidation.',
     'inputSchema': {'type': 'object', 'properties': {
         'text': {'type': 'string', 'description': 'The reusable rule, in one or two sentences.'},
         'kind': {'type': 'string', 'enum': ['gotcha', 'feedback', 'decision', 'note']},
         'detail': {'type': 'string', 'description': 'What happened, briefly.'}},
         'required': ['text']}},
]


def call(con, name, args):
    if name == 'lessons_for':
        here = projects.of(args.get('cwd') or os.getcwd())
        rows = retrieve.lessons_for(con, args.get('task', ''), args.get('paths') or (), None,
                                    int(args.get('budget') or 800), here=here)
        return retrieve.render(rows, here) or 'No lessons match.'
    if name == 'show_lesson':
        l = store.get_lesson(con, store.parse_lesson_ref(args['id']))
        if not l:
            raise ValueError('no lesson %s' % args['id'])
        src = con.execute('SELECT o.source_ref, o.text FROM lesson_sources s JOIN observations o ON o.id = '
                          's.observation_id WHERE s.lesson_id = ? ORDER BY o.ts', (l['id'],)).fetchall()
        return '\n'.join(['L%d (%s, %s, confirmed %dx): %s' % (l['id'], l['kind'], l['status'], l['proof_count'],
                                                               l['text']), 'sources:'] +
                         ['- %s: %s' % (r['source_ref'], r['text'][:300]) for r in src])
    if name == 'record_observation':
        ref = sources.add_manual(con, args['text'], args.get('kind') or 'note', detail=args.get('detail'))
        return 'Recorded as %s; it is consolidated into lessons on the next scheduled run.' % ref
    raise ValueError('unknown tool %s' % name)


def handle(con, msg):
    """One JSON-RPC message in, one response out (None for notifications)."""
    mid, method, params = msg.get('id'), msg.get('method'), msg.get('params') or {}
    if mid is None:
        return None
    if method == 'initialize':
        result = {'protocolVersion': params.get('protocolVersion') or PROTOCOL, 'capabilities': {'tools': {}},
                  'serverInfo': {'name': 'hone', 'version': __version__}}
    elif method == 'tools/list':
        result = {'tools': TOOLS}
    elif method == 'tools/call':
        t0, failed = time.monotonic(), {}
        try:
            text, err = call(con, params.get('name'), params.get('arguments') or {}), False
        except Exception as e:
            text, err, failed = str(e), True, logs.err(e)
        LOG.log('warn' if err else 'info', 'tool_call', tool=params.get('name'), ms=logs.ms(t0), ok=not err, **failed)
        result = {'content': [{'type': 'text', 'text': text}], 'isError': err}
    elif method == 'ping':
        result = {}
    else:
        return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32601, 'message': 'method not found: %s' % method}}
    return {'jsonrpc': '2.0', 'id': mid, 'result': result}


def serve(stdin=None, stdout=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    con = store.connect()
    LOG.info('start')
    try:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                reply = handle(con, json.loads(line))
            except ValueError:
                reply = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'parse error'}}
            if reply is not None:
                stdout.write(json.dumps(reply) + '\n')
                stdout.flush()
    finally:
        con.close()
        LOG.info('stop')
