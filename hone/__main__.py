"""hone: make a coding agent better over time.

  hone import recall [--db PATH] [--kinds gotcha,feedback] [--since DATE]
  hone import jsonl FILE [--source NAME]
  hone add TEXT [--kind K] [--scope S] [--paths P]
  hone consolidate [--limit N] [--batch N] [--max-calls N] [--model M] [--dry-run]
  hone lessons [--task TEXT] [--paths P ...] [--scope S] [--cwd DIR] [--budget TOKENS] [--json]
  hone show L12
  hone stats
  hone run                 one scheduled tick (see runner.py); hone status; hone resume (clear a quality halt)
  hone embed               embed every lesson that has no vector yet
  hone hook prompt         Claude Code UserPromptSubmit hook: show matching lessons, log them (never fails a prompt)
  hone hook tool|session   PreToolUse / SessionStart hooks: installed rules' messages / standing notes (fail-open)
  hone review [--cap N]     draft promotion proposals for lessons that keep being needed (calls an LLM)
  hone promote list|show|approve|reject|retire [P4]     what waits for a yes, and the answers
  hone outcomes [--model M] [--max-calls N]     judge whether lessons shown in finished sessions helped
  hone validate outcomes [--n 100]              may Haiku judge outcomes? compares it with Sonnet on the same uses
  hone logs [-n 50] [-f] [--run N] [--component C] [--level warn] [--since 1h] [--json]    the structured log
  hone doctor              one health summary of the background work; exit code 1 when a check fails
"""
import argparse
import json
import os
import sys

from . import (consolidate, dedup, embed, hook, llm, logs, outcomes, projects, promote, retrieve, runner, sources, stats,
               store)

DEFAULT_RECALL_DB = '~/.claude-tools/recall/recall.db'
LOG = logs.get('cli')


def cmd_import(a, con):
    if a.what == 'recall':
        db = os.path.expanduser(a.db or os.environ.get('HONE_RECALL_DB', DEFAULT_RECALL_DB))
        kinds = [k.strip() for k in a.kinds.split(',') if k.strip()]
        counts = sources.import_recall(con, db, kinds, a.since)
        print('imported from recall: ' + ', '.join('%s %d new' % kv for kv in counts.items()))
    else:
        if not a.file:
            sys.exit('hone import jsonl needs a FILE')
        print('imported %d new from %s' % (sources.import_jsonl(con, a.file, a.source or 'jsonl'), a.file))


def cmd_add(a, con):
    print('added', sources.add_manual(con, a.text, a.kind, a.scope, a.paths))


def cmd_consolidate(a, con):
    backend = llm.backend(a.model, 'consolidate')
    s = consolidate.run(con, backend, limit=a.limit, batch_size=a.batch, max_calls=a.max_calls, dry_run=a.dry_run)
    legend = {'+': 'new', '=': 'repeats', '~': 'changed', 'x': 'ended', '.': 'linked', '-': 'skipped',
              '?': 'left pending', '!': 'ignored'}
    print('\n%s%s: %d observations, %d LLM calls, $%.2f reported. %s'
          % ('DRY RUN (nothing written) ' if a.dry_run else '', s['status'], s['observations'], s['llm_calls'],
             s['cost_usd'], ', '.join('%s %d' % (legend[k], v) for k, v in sorted(s['actions'].items()))))
    if s['note']:
        print('note:', s['note'])
    if s['status'] in ('failed', 'limited'):
        sys.exit(1)


def cmd_lessons(a, con):
    here = projects.of(a.cwd or os.getcwd())
    rows = retrieve.lessons_for(con, a.task or '', a.paths or (), a.scope, a.budget, here=here)
    if a.json:
        print(json.dumps([{k: r[k] for k in r.keys()} for r in rows], indent=1))
    else:
        print(retrieve.render(rows, here) or 'no lessons yet')


def cmd_show(a, con):
    lid = store.parse_lesson_ref(a.ref)
    l = store.get_lesson(con, lid)
    if not l:
        sys.exit('no lesson L%d' % lid)
    print('L%d  %s  %s  confirmed %dx  %s..%s%s' % (l['id'], l['kind'], l['status'], l['proof_count'],
                                                   store.day(l['first_seen']), store.day(l['last_seen']),
                                                   '  scope: %s' % l['scope'] if l['scope'] else ''))
    print('applies: %s' % ('not sorted yet' if not l['applies'] else 'general' if l['applies'] == 'general'
                            else 'project %s' % (l['project'] or '(unknown)')))
    print(l['text'])
    print('\nsources:')
    for r in con.execute('SELECT s.effect, o.source, o.source_ref, o.ts, o.text FROM lesson_sources s JOIN observations o '
                         'ON o.id = s.observation_id WHERE s.lesson_id = ? ORDER BY o.ts', (lid,)):
        print('  %-8s %s:%s %s  %s' % (r['effect'], r['source'], r['source_ref'], store.day(r['ts']), r['text'][:120]))
    hist = con.execute('SELECT * FROM lesson_history WHERE lesson_id = ? AND effect != ? ORDER BY id',
                       (lid, 'created')).fetchall()
    if hist:
        print('\nhistory:')
        for h in hist:
            print('  %s %s: %s' % (store.day(h['ts']), h['effect'], h['old_text'] or ''))


def cmd_outcomes(a, con):
    model = a.model or runner.config()['outcome_model']
    s = outcomes.run(con, llm.backend(model, 'outcomes'), model, max_calls=a.max_calls)
    print('\n%s: %d sessions, %d uses judged, %d LLM calls, $%.2f reported.'
          % (s['status'], s['sessions'], s['judged'], s['llm_calls'], s['cost_usd']))
    if s['note']:
        print('note:', s['note'])
    if s['status'] in ('failed', 'limited'):
        sys.exit(1)


def cmd_validate(a, con):
    r = outcomes.validate(con, llm.backend(outcomes.STRONG_MODEL, 'validate'),
                          llm.backend(outcomes.CHEAP_MODEL, 'validate'), a.n)
    print('agreement %d/%d (%.1f%%) between %s and %s, $%.2f reported'
          % (r['agree'], r['total'], 100.0 * r['agree'] / r['total'] if r['total'] else 0, outcomes.STRONG_MODEL,
             outcomes.CHEAP_MODEL, r['cost_usd']))
    print('outcome_model set to %s in config.json' % outcomes.CHEAP_MODEL if r['switched'] else
          'outcome_model unchanged (needs %d%% agreement on at least %d uses)'
          % (100 * outcomes.AGREEMENT, outcomes.MIN_ITEMS))


def cmd_review(a, con):
    cfg = runner.config()
    s = promote.review(con, llm.backend(cfg['promote_model'], 'promote'), a.cap or cfg['review_cap'])
    print('%s: %d proposed, %d dropped, %d LLM calls, $%.2f reported. %s'
          % (s['status'], s['proposed'], s['dropped'], s['llm_calls'], s['cost_usd'], s['note']))


def cmd_promote(a, con):
    if a.action == 'list':
        for p in con.execute('SELECT p.*, l.text lesson FROM promotions p JOIN lessons l ON l.id = p.lesson_id '
                             'ORDER BY p.id'):
            print('%-16s L%-5d %s' % (p['status'], p['lesson_id'], promote.describe(p)))
        return
    if not a.ref:
        sys.exit('hone promote %s needs a P<id>' % a.action)
    if a.action == 'show':
        p = promote.get(con, a.ref)
        print('%s  %s  lesson L%d: %s' % (promote.describe(p), p['status'], p['lesson_id'], p['lesson']))
        print(json.dumps(json.loads(p['payload']), indent=2))
        for k in ('replay', 'reason', 'installed_path', 'last_matched'):
            if p[k]:
                print('%s: %s' % (k, p[k]))
        return
    print({'approve': promote.approve, 'reject': promote.reject, 'retire': promote.retire}[a.action](con, a.ref))


def cmd_status(a, con):
    cfg = runner.config()
    halt = runner.halt_path()
    pend = con.execute('SELECT COUNT(*) FROM observations WHERE consolidated_at IS NULL').fetchone()[0]
    print('pending observations: %d' % pend)
    print('halted: %s' % (open(halt).read().strip() if os.path.exists(halt) else 'no'))
    print('hours: %s%s' % (cfg['hours'] or 'any', '  (override until %s)' % cfg['ignore_hours_until']
                           if cfg.get('ignore_hours_until') else ''))
    print('pause at: session %s%%, week %s%%' % (cfg['session_pause_pct'], cfg['weekly_pause_pct']))
    print('meaning match: %s' % ('on (%s)' % embed.MODEL if embed.available() else 'off (keywords only)'))
    print('audits: %s' % runner.audit.summary(con))
    by = dict(con.execute("SELECT COALESCE(applies, 'unsorted'), COUNT(*) FROM lessons WHERE status = 'active' "
                          "GROUP BY 1").fetchall())
    top = con.execute("SELECT COALESCE(project, '(unknown)'), COUNT(*) FROM lessons WHERE status = 'active' "
                      "AND applies = 'project' GROUP BY 1 ORDER BY 2 DESC LIMIT 6").fetchall()
    print('lessons: %d general, %d per project%s, %d not sorted yet' % (
        by.get('general', 0), by.get('project', 0), ' (%s)' % ', '.join('%s %d' % tuple(r) for r in top) if top else '',
        by.get('unsorted', 0)))
    for r in con.execute("SELECT * FROM runs WHERE kind = 'run' ORDER BY id DESC LIMIT 5"):
        print('  run %d %s..%s  %s obs  %s calls  session %s->%s%%  week %s->%s%%  %s'
              % (r['id'], (r['started'] or '')[5:16], (r['ended'] or '')[11:16], r['observations'], r['llm_calls'],
                 r['session_start'], r['session_end'], r['weekly_start'], r['weekly_end'], r['status']))


def cmd_resume(a, con):
    LOG.info('resume', halted=os.path.exists(runner.halt_path()))
    if os.path.exists(runner.halt_path()):
        os.remove(runner.halt_path())
        print('halt cleared; the next tick resumes')
    else:
        print('not halted')


def main(argv=None):
    p = argparse.ArgumentParser(prog='hone', description='Make a coding agent better over time.')
    sub = p.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('import', help='bring observations in from a source')
    s.add_argument('what', choices=['recall', 'jsonl'])
    s.add_argument('file', nargs='?')
    s.add_argument('--db')
    s.add_argument('--kinds', default='gotcha,feedback')
    s.add_argument('--since')
    s.add_argument('--source')
    s = sub.add_parser('add', help='record one observation by hand')
    s.add_argument('text')
    s.add_argument('--kind', default='note')
    s.add_argument('--scope')
    s.add_argument('--paths')
    s = sub.add_parser('consolidate', help='turn pending observations into lessons (calls an LLM)')
    s.add_argument('--limit', type=int, default=100)
    s.add_argument('--batch', type=int, default=8)
    s.add_argument('--max-calls', type=int)
    s.add_argument('--model')
    s.add_argument('--dry-run', action='store_true')
    s = sub.add_parser('lessons', help='the lessons worth showing an agent for a task')
    s.add_argument('--task')
    s.add_argument('--paths', nargs='*')
    s.add_argument('--scope')
    s.add_argument('--cwd', help='the folder worked in (default: here); its project ranks first')
    s.add_argument('--budget', type=int, default=1000)
    s.add_argument('--json', action='store_true')
    s = sub.add_parser('show', help='one lesson with its sources and history')
    s.add_argument('ref')
    sub.add_parser('stats', help='baseline and learning-curve numbers')
    sub.add_parser('mcp', help='serve lessons to any MCP client over stdio (local only)')
    sub.add_parser('run', help='one scheduled tick: import, check hours and plan usage, consolidate, audit')
    sub.add_parser('status', help='pending work, halt state, schedule, recent runs')
    sub.add_parser('resume', help='clear a quality halt')
    sub.add_parser('embed', help='embed lessons that have no vector yet')
    s = sub.add_parser('dedup', help='merge near-duplicate lessons (calls an LLM; needs embeddings)')
    s.add_argument('--max-calls', type=int, default=5)
    s = sub.add_parser('rollback', help='undo everything consolidation wrote since a run started (back up first)')
    s.add_argument('run', type=int)
    s = sub.add_parser('hook', help='Claude Code hook entry point (see README)')
    s.add_argument('event', choices=['prompt', 'tool', 'session'])
    s = sub.add_parser('review', help='draft promotion proposals now (calls an LLM; the runner does this daily)')
    s.add_argument('--cap', type=int, help='at most this many waiting for an answer (default: review_cap)')
    s = sub.add_parser('promote', help='promotions: list, show, and record the user\'s answers')
    s.add_argument('action', choices=['list', 'show', 'approve', 'reject', 'retire'])
    s.add_argument('ref', nargs='?')
    s = sub.add_parser('outcomes', help='judge whether lessons shown in finished sessions helped (calls an LLM)')
    s.add_argument('--model')
    s.add_argument('--max-calls', type=int)
    s = sub.add_parser('validate', help='compare a cheaper outcome judge with sonnet (calls an LLM)')
    s.add_argument('what', choices=['outcomes'])
    s.add_argument('--n', type=int, default=100)
    s = sub.add_parser('logs', help='the structured log, readable (ids and counts only, never text)')
    s.add_argument('-n', type=int, default=50, help='how many records, newest last (0: every match)')
    s.add_argument('-f', '--follow', action='store_true', help='then keep printing new records until Ctrl-C')
    s.add_argument('--run', type=int)
    s.add_argument('--component')
    s.add_argument('--level', choices=list(logs.LEVELS), help='this level and above')
    s.add_argument('--since', help='30m, 1h, 2d')
    s.add_argument('--json', action='store_true', help='raw JSON lines')
    sub.add_parser('doctor', help='one health summary: OK, WARN or FAIL per check; exit code 1 on any FAIL')
    a = p.parse_args(argv)
    if a.cmd == 'logs':                # reads the log files only
        try:
            logs.show(sys.stdout, a.n, a.follow, a.run, a.component, a.level, a.since, a.json)
        except ValueError as e:
            sys.exit('hone: %s' % e)
        return
    if a.cmd == 'doctor':              # reads only; the store is opened read-only
        from . import doctor
        sys.exit(doctor.main())
    if a.cmd == 'mcp':                 # long-lived stdio server; owns its connection
        from . import mcp
        mcp.serve()
        return
    if a.cmd == 'run':                 # owns its lock and connection
        print(runner.main())
        return
    if a.cmd == 'hook':                # fail-open; opens the store only if it exists
        hook.main(event=a.event)
        return
    con = store.connect()
    try:
        if a.cmd == 'stats':
            print(stats.report(con))
        elif a.cmd == 'rollback':
            import shutil
            backup = store.db_path() + '.bak-before-rollback-run%d' % a.run
            shutil.copy2(store.db_path(), backup)
            print('backup: %s' % backup)
            print(consolidate.rollback(con, a.run))
            embed.sync(con)
        elif a.cmd == 'dedup':
            print(dedup.run(con, llm.backend(runner.config()['consolidate_model'], 'dedup'), max_calls=a.max_calls))
        elif a.cmd == 'embed':
            print('embedded %d lessons' % embed.sync(con) if embed.available() else 'embeddings not installed')
        else:
            {'import': cmd_import, 'add': cmd_add, 'consolidate': cmd_consolidate, 'lessons': cmd_lessons,
             'show': cmd_show, 'status': cmd_status, 'resume': cmd_resume, 'outcomes': cmd_outcomes,
             'validate': cmd_validate, 'review': cmd_review, 'promote': cmd_promote}[a.cmd](a, con)
    except (llm.LLMError, FileNotFoundError, ValueError) as e:
        LOG.error('command_failed', command=a.cmd, **logs.err(e))
        sys.exit('hone: %s' % e)
    finally:
        con.close()


if __name__ == '__main__':
    main()
