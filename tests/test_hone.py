import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ['HONE_EMBED'] = '0'   # tests never load the real model; EmbedTest injects a fake
os.environ['HOME'] = tempfile.mkdtemp()   # a test without HONE_HOME must never log into the real ~/.hone

from hone import (audit, consolidate, dedup, doctor, embed, forget, hook, llm, logs, mcp, outcomes,  # noqa: E402
                  projects, promote, retrieve, runner, sources, stats, store)
from datetime import datetime, timedelta, timezone  # noqa: E402
from hone.llm import LLMError, LimitReached, extract_json  # noqa: E402


OPEN = []


def fresh():
    con = store.connect(':memory:')
    OPEN.append(con)
    return con


def tearDownModule():
    for con in OPEN:
        con.close()


def obs(con, ref, text, ts, kind='gotcha', scope=None, paths=None):
    sources.add_observation(con, 'test', ref, kind, text, None, scope, paths, ts)


class Raw(dict):
    """A Scripted reply sent as this whole object, not under the key."""


class Scripted:
    """Fake LLM: returns the queued replies in order and keeps every prompt it was sent."""

    def __init__(self, *replies, key='results'):
        self.replies, self.prompts, self.key = list(replies), [], key

    def __call__(self, prompt):
        self.prompts.append(prompt)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return json.dumps(dict(r) if isinstance(r, Raw) else {self.key: r}), 0.01


def quiet(*_):
    pass


def use(con, session, lesson_id, ts, outcome=None):
    con.execute('INSERT INTO lesson_uses (ts, session_id, lesson_id, surface, outcome) VALUES (?,?,?,?,?)',
                (ts, session, lesson_id, 'prompt', outcome))


def lesson(con, text, applies='general', project=None):
    """A lesson already sorted (general unless told otherwise), so a tick has no sorting to do for it."""
    return con.execute('INSERT INTO lessons (text, kind, first_seen, last_seen, updated_at, applies, project) '
                       'VALUES (?,?,?,?,?,?,?)', (text, 'gotcha', '2026-12-01', '2026-12-01', '2026-12-01', applies,
                                                  project)).lastrowid


def turn(ts, kind, content, **extra):
    return dict(type=kind, timestamp=ts, message={'role': kind, 'content': content}, **extra)


def write_transcript(config_dir, session, turns, age_minutes=60):
    """A Claude Code transcript under config_dir/projects/<project>/<session>.jsonl, last written age_minutes ago."""
    d = os.path.join(config_dir, 'projects', '-Users-me-proj')
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, session + '.jsonl')
    with open(p, 'w') as f:
        f.write(''.join(json.dumps(t) + '\n' for t in turns))
    t = time.time() - age_minutes * 60
    os.utime(p, (t, t))
    return p


def run_hook(prompt, session='S1', cwd='/x'):
    out = io.StringIO()
    hook.main(io.StringIO(json.dumps({'session_id': session, 'transcript_path': '/x/%s.jsonl' % session, 'cwd': cwd,
                                      'hook_event_name': 'UserPromptSubmit', 'prompt': prompt})), out)
    return out.getvalue()


def records(home):
    with open(os.path.join(home, 'logs', 'hone.jsonl')) as f:
        return [json.loads(line) for line in f]


def judge_all(outcome, first=None):
    """Fake outcome judge: `outcome` for every lesson in the prompt, `first` for the first one if given."""
    def call(prompt):
        ids = [int(x) for x in re.findall(r'^- LESSON (\d+):', prompt, re.M)]
        return json.dumps({'verdicts': [{'lesson': i, 'outcome': first if first and n == 0 else outcome, 'reason': 'r'}
                                        for n, i in enumerate(ids)]}), 0.01
    return call


class ConsolidationTest(unittest.TestCase):
    def test_new_then_repeat_then_change_then_end(self):
        con = fresh()
        obs(con, 'B1', 'Run the migration check before deploying the payments service', '2026-01-01')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'Run the migration check before deploying payments'}]),
                        log=quiet)
        lesson = con.execute('SELECT * FROM lessons').fetchone()
        self.assertEqual(lesson['proof_count'], 1)

        obs(con, 'B2', 'Deploy of payments failed again: migration check skipped', '2026-02-01')
        llm = Scripted([{'fact': 1, 'effects': [{'lesson': lesson['id'], 'effect': 'repeats'}]}])
        consolidate.run(con, llm, log=quiet)
        self.assertIn('LESSON %d' % lesson['id'], llm.prompts[0], 'the existing lesson must be offered as a candidate')
        self.assertEqual(store.get_lesson(con, lesson['id'])['proof_count'], 1, 'consolidation never merges')

        obs(con, 'B3', 'Payments migration check now runs in CI, also run it before deploying billing', '2026-03-01')
        consolidate.run(con, Scripted([{'fact': 1, 'effects': [
            {'lesson': lesson['id'], 'effect': 'changes', 'new_text': 'Run the migration check before deploying payments or billing'}]}]),
            log=quiet)
        l = store.get_lesson(con, lesson['id'])
        self.assertEqual(l['text'], 'Run the migration check before deploying payments or billing')
        self.assertEqual(l['proof_count'], 2)
        self.assertEqual(l['last_seen'], '2026-03-01')
        self.assertEqual(con.execute("SELECT old_text FROM lesson_history WHERE effect='changes'").fetchone()[0],
                         'Run the migration check before deploying payments')

        obs(con, 'B4', 'Migration check removed: payments deploy now runs migrations itself', '2026-04-01')
        consolidate.run(con, Scripted([{'fact': 1, 'effects': [{'lesson': lesson['id'], 'effect': 'ends'}]}]), log=quiet)
        l = store.get_lesson(con, lesson['id'])
        self.assertEqual((l['status'], l['valid_to']), ('ended', '2026-04-01'))
        self.assertEqual(retrieve.lessons_for(con, 'deploy payments migration'), [])

    def test_same_as_fact_never_merges(self):
        con = fresh()
        obs(con, 'B1', 'Always pin the node version', '2026-01-01')
        obs(con, 'B2', 'Node version drifted again, pin it', '2026-01-02')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'Pin the node version in every repo'},
                                       {'fact': 2, 'same_as_fact': 1}]), log=quiet)
        texts = [r[0] for r in con.execute('SELECT text FROM lessons ORDER BY id')]
        self.assertEqual(texts, ['Pin the node version in every repo', 'Node version drifted again, pin it'])

    def test_unshown_lesson_ids_are_ignored(self):
        con = fresh()
        obs(con, 'B1', 'alpha topic', '2026-01-01')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'alpha lesson'}]), log=quiet)
        obs(con, 'B2', 'zzz unrelated words', '2026-01-02')
        consolidate.run(con, Scripted([{'fact': 1, 'effects': [{'lesson': 1, 'effect': 'ends'}]}]), log=quiet)
        self.assertEqual(store.get_lesson(con, 1)['status'], 'active', 'lesson 1 was never shown for fact B2')

    def test_older_fact_cannot_rewrite_newer_lesson(self):
        con = fresh()
        obs(con, 'B1', 'cache keys must include tenant', '2026-05-01')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'Include the tenant in every cache key'}]), log=quiet)
        obs(con, 'B0', 'cache keys must include tenant and region', '2026-01-01')
        consolidate.run(con, Scripted([{'fact': 1, 'effects': [
            {'lesson': 1, 'effect': 'changes', 'new_text': 'Include tenant and region in cache keys'}]}]), log=quiet)
        l = store.get_lesson(con, 1)
        self.assertEqual(l['text'], 'Include the tenant in every cache key')
        self.assertEqual(l['proof_count'], 1, 'a linked-only observation is not proof')
        self.assertEqual(con.execute('SELECT effect FROM lesson_sources WHERE observation_id = 2').fetchone()[0], 'linked')

    def test_missing_answer_stays_pending_and_skip_is_consumed(self):
        con = fresh()
        obs(con, 'B1', 'one', '2026-01-01')
        obs(con, 'B2', 'two', '2026-01-02')
        consolidate.run(con, Scripted([{'fact': 2, 'skip': True}]), log=quiet)
        left = [r['source_ref'] for r in consolidate.pending(con, 10)]
        self.assertEqual(left, ['B1'])

    def test_dry_run_writes_nothing(self):
        con = fresh()
        obs(con, 'B1', 'something', '2026-01-01')
        s = consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'a lesson'}]), dry_run=True, log=quiet)
        self.assertEqual(s['llm_calls'], 1)
        self.assertEqual(con.execute('SELECT COUNT(*) FROM lessons').fetchone()[0], 0)
        self.assertEqual(len(consolidate.pending(con, 10)), 1)
        self.assertEqual(con.execute('SELECT COUNT(*) FROM runs').fetchone()[0], 0)

    def test_limit_stops_cleanly_and_keeps_finished_batches(self):
        con = fresh()
        for i in range(3):
            obs(con, 'B%d' % i, 'fact %d' % i, '2026-01-0%d' % (i + 1))
        s = consolidate.run(con, Scripted([{'fact': 1, 'skip': True}, {'fact': 2, 'skip': True}],
                                          LimitReached('usage limit')), batch_size=2, log=quiet)
        self.assertEqual(s['status'], 'limited')
        self.assertEqual(s['observations'], 2)
        self.assertEqual([r['source_ref'] for r in consolidate.pending(con, 10)], ['B2'])

    def test_max_calls(self):
        con = fresh()
        for i in range(4):
            obs(con, 'B%d' % i, 'fact %d' % i, '2026-01-0%d' % (i + 1))
        s = consolidate.run(con, Scripted([{'fact': 1, 'skip': True}, {'fact': 2, 'skip': True}]),
                            batch_size=2, max_calls=1, log=quiet)
        self.assertEqual((s['status'], s['llm_calls']), ('stopped', 1))

    def test_bad_reply_fails_without_writing(self):
        con = fresh()
        obs(con, 'B1', 'x', '2026-01-01')
        s = consolidate.run(con, lambda p: ('not json at all', None), log=quiet)
        self.assertEqual(s['status'], 'failed')
        self.assertEqual(len(consolidate.pending(con, 10)), 1)


class RollbackTest(unittest.TestCase):
    def test_rollback_restores_and_requeues(self):
        con = fresh()
        obs(con, 'B1', 'old cache rule', '2026-01-01')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'original cache rule'}]), log=quiet)
        con.execute("INSERT INTO runs (ts, kind, started) VALUES ('9999-01-01T00:00:00Z', 'run', '0000')")
        run_id = con.execute('SELECT MAX(id) FROM runs').fetchone()[0]
        import time
        time.sleep(0.01)
        con.execute("UPDATE runs SET started = ? WHERE id = ?", (store.now(), run_id))
        time.sleep(0.01)
        obs(con, 'B2', 'newer cache rule', '2026-02-01')
        obs(con, 'B3', 'another fact', '2026-02-02')
        consolidate.run(con, Scripted([{'fact': 1, 'effects': [{'lesson': 1, 'effect': 'changes', 'new_text': 'bad'}]},
                                       {'fact': 2, 'new_lesson': 'wrong lesson'}]), log=quiet)
        use(con, 'S1', 2, store.now())
        r = consolidate.rollback(con, run_id)
        self.assertEqual((r['deleted'], r['restored'], r['pending_again']), (1, 1, 2))
        self.assertEqual(con.execute('SELECT COUNT(*) FROM lesson_uses').fetchone()[0], 0, 'uses of a deleted lesson go')
        l = store.get_lesson(con, 1)
        self.assertEqual((l['text'], l['proof_count']), ('original cache rule', 1))
        self.assertEqual(con.execute('SELECT COUNT(*) FROM lessons').fetchone()[0], 1)


class RetrievalTest(unittest.TestCase):
    def setUp(self):
        self.con = fresh()
        c = self.con
        add = lambda text, scope, proof, seen: c.execute(
            'INSERT INTO lessons (text, kind, scope, proof_count, first_seen, last_seen, updated_at) '
            'VALUES (?,?,?,?,?,?,?)', (text, 'gotcha', scope, proof, seen, seen, seen))
        add('Run the docker compose health check before testing uploads', 'docs', 1, '2026-12-01')
        add('Never force push the mirror branch', None, 6, '2026-12-01')
        add('Escape user text before rendering markdown tables', 'ui', 2, '2025-01-01')

    def test_keyword_match_ranks_first(self):
        rows = retrieve.lessons_for(self.con, 'uploads failing in docker', today=date(2026, 12, 20))
        self.assertEqual(rows[0]['text'], 'Run the docker compose health check before testing uploads')

    def test_budget_is_respected(self):
        rows = retrieve.lessons_for(self.con, '', budget=retrieve.tokens('Never force push the mirror branch'))
        self.assertEqual([r['text'] for r in rows], ['Never force push the mirror branch'])

    def test_scope_brings_its_lessons(self):
        rows = retrieve.lessons_for(self.con, '', scope='ui', today=date(2026, 12, 20))
        self.assertEqual(rows[0]['scope'], 'ui')


class SourcesTest(unittest.TestCase):
    def test_recall_import_is_idempotent(self):
        d = tempfile.mkdtemp()
        db = os.path.join(d, 'recall.db')
        r = sqlite3.connect(db)
        r.executescript("""
            CREATE TABLE gotchas (id INTEGER PRIMARY KEY, ts TEXT, title TEXT, symptom TEXT, root_cause TEXT, fix TEXT,
              prevention_rule TEXT, paths TEXT, src_session TEXT);
            CREATE TABLE feedback (id INTEGER PRIMARY KEY, ts TEXT, feedback TEXT, workstream TEXT, check_rule TEXT,
              src_session TEXT);
            CREATE TABLE decisions (id INTEGER PRIMARY KEY, ts TEXT, decision TEXT, rationale TEXT, workstream TEXT,
              src_session TEXT);
            INSERT INTO gotchas VALUES (1, '2026-01-01', 'title only', 's', 'r', 'f', '', 'a.py', 'S1');
            INSERT INTO gotchas VALUES (2, '2026-01-02', 't', NULL, NULL, NULL, 'Check X before Y', NULL, 'S2');
            INSERT INTO feedback VALUES (1, '2026-01-03', 'Too long', 'ws', 'Keep PR descriptions short', NULL);
        """)
        r.commit()
        r.close()
        con = fresh()
        self.assertEqual(sources.import_recall(con, db), {'gotcha': 2, 'feedback': 1})
        self.assertEqual(sources.import_recall(con, db), {'gotcha': 0, 'feedback': 0})
        texts = [x[0] for x in con.execute('SELECT text FROM observations ORDER BY ts')]
        self.assertEqual(texts, ['title only', 'Check X before Y', 'Keep PR descriptions short'])
        con.execute('UPDATE observations SET session = NULL')        # as imported before sessions were kept
        sources.import_recall(con, db)
        self.assertEqual([x[0] for x in con.execute('SELECT session FROM observations ORDER BY ts')], ['S1', 'S2', None])

    def test_jsonl_import(self):
        d = tempfile.mkdtemp()
        f = os.path.join(d, 'x.jsonl')
        with open(f, 'w') as fh:
            fh.write(json.dumps({'ref': 'a', 'text': 'lesson a', 'kind': 'note'}) + '\n\n')
        con = fresh()
        self.assertEqual(sources.import_jsonl(con, f), 1)
        self.assertEqual(sources.import_jsonl(con, f), 0)


class MiscTest(unittest.TestCase):
    def test_fts_query_quotes_and_drops_stopwords(self):
        self.assertEqual(store.fts_query('the "AND" OR deploy of payments'), '"deploy" OR "payments"')

    def test_utc(self):
        self.assertEqual(store.utc('2026-01-02T23:00:00Z'), '2026-01-02T23:00:00.000000Z')
        local = datetime(2026, 1, 2, 10).astimezone().astimezone(timezone.utc)
        self.assertEqual(store.utc('2026-01-02T10:00:00'), local.strftime('%Y-%m-%dT%H:%M:%S.%fZ'))

    def test_extract_json(self):
        self.assertEqual(extract_json('Here:\n```json\n{"results": []}\n```'), {'results': []})
        self.assertIsNone(extract_json('nothing'))

    def test_stats_runs_on_empty_and_full(self):
        con = fresh()
        self.assertIn('observations: 0', stats.report(con))
        obs(con, 'B1', 'thing', '2026-01-01')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'do the thing'}]), log=quiet)
        self.assertIn('2026-01', stats.report(con))
        use(con, 'S1', 1, store.now(), 'followed')
        use(con, 'S1', 1, store.now())
        con.execute("INSERT INTO lesson_uses (ts, session_id, surface) VALUES (?, 'S1', 'halt')", (store.now(),))
        out = stats.report(con)
        self.assertIn('lessons shown: 2 times in 1 sessions; outcomes: followed 1, not judged yet 1', out)
        self.assertIn('  L1        2    1    0    0    0', out)


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        os.environ['HONE_HOME'] = self.home
        os.environ['HONE_NO_NOTIFY'] = '1'
        os.environ['HONE_NO_CAFFEINATE'] = '1'
        self.cfg = dict(runner.DEFAULTS, import_recall=False, hours='', chunk_calls=2, check_every_calls=1,
                        batch_size=1)

    def tearDown(self):
        os.environ.pop('HONE_HOME', None)

    def test_hours(self):
        self.assertTrue(runner.in_hours('17:00-23:59', datetime(2026, 1, 1, 18, 0)))
        self.assertFalse(runner.in_hours('17:00-23:59', datetime(2026, 1, 1, 11, 0)))
        self.assertTrue(runner.in_hours('22:00-06:00', datetime(2026, 1, 1, 2, 0)))
        cfg = dict(runner.DEFAULTS, ignore_hours_until='2026-01-01T23:59')
        self.assertTrue(runner.hours_ok(cfg, datetime(2026, 1, 1, 11, 0)))
        self.assertFalse(runner.hours_ok(cfg, datetime(2026, 1, 2, 11, 0)))

    def test_parse_usage_and_thresholds(self):
        line = json.dumps({'type': 'assistant', 'message': {'usage_report': {'rate_limits': {'limits': [
            {'kind': 'session', 'percent': 71, 'resets_at': 'x'}, {'kind': 'weekly_all', 'percent': 5}]}}}})
        u = runner.parse_usage(['not json', line])
        self.assertEqual((u['session'], u['weekly']), (71, 5))
        self.assertIn('session', runner.over(runner.DEFAULTS, u))
        self.assertIsNone(runner.over(runner.DEFAULTS, {'session': 10, 'weekly': 49}))
        self.assertIn('week', runner.over(runner.DEFAULTS, {'session': 10, 'weekly': 50}))
        self.assertEqual(runner.over(runner.DEFAULTS, None), 'plan usage unreadable')

    def test_judge_sees_the_paths_consolidation_saw(self):
        o = {'text': 'Confirm JAVA_HOME before trusting tests', 'detail': None, 'paths': '/opt/homebrew/opt/openjdk@21'}
        self.assertIn('Paths: /opt/homebrew/opt/openjdk@21', audit._source(o))
        self.assertNotIn('Paths', audit._source(dict(o, paths=None)))

    def test_tick_consolidates_audits_and_pauses(self):
        con = fresh()
        for i in range(4):
            obs(con, 'B%d' % i, 'distinct fact %d' % i, '2026-01-0%d' % (i + 1))
        seq = iter([10, 10, 75, 75])
        usage = lambda: {'session': next(seq), 'weekly': 1}
        make = Scripted([{'fact': 1, 'new_lesson': 'lesson a'}], [{'fact': 1, 'new_lesson': 'lesson b'}])
        judge = lambda p: (json.dumps({'verdicts': [{'item': 1, 'ok': True}, {'item': 2, 'ok': True}]}), 0.0)
        out = runner.tick(con, self.cfg, usage, make, judge, log=quiet)
        self.assertTrue(out.startswith('paused: session 75%'), out)
        self.assertEqual(con.execute('SELECT COUNT(*) FROM lessons').fetchone()[0], 2)
        self.assertEqual(con.execute('SELECT COUNT(*) FROM audits').fetchone()[0], 2)
        r = con.execute("SELECT * FROM runs WHERE kind = 'run'").fetchone()
        self.assertEqual((r['session_start'], r['llm_calls'], r['observations']), (10, 3, 2))

    def test_quality_halt(self):
        con = fresh()
        for i in range(6):
            obs(con, 'B%d' % i, 'fact %d' % i, '2026-01-0%d' % (i + 1))
        cfg = dict(self.cfg, chunk_calls=1, batch_size=6)
        make = Scripted([{'fact': n, 'new_lesson': 'lesson %d' % n} for n in range(1, 7)])
        judge = lambda p: (json.dumps({'verdicts': [{'item': n, 'ok': n > 2} for n in range(1, 7)]}), 0.0)
        out = runner.tick(con, cfg, lambda: {'session': 0, 'weekly': 0}, make, judge, log=quiet)
        self.assertIn('quality halt', out)
        self.assertEqual(con.execute('SELECT COUNT(*) FROM lessons').fetchone()[0], 0, 'the bad chunk is rolled back')
        self.assertEqual(len(consolidate.pending(con, 10)), 6)
        self.assertTrue(runner.tick(con, cfg, lambda: {'session': 0, 'weekly': 0}, make, judge, log=quiet)
                        .startswith('halted'))

    def test_outside_hours_and_unreadable_usage_do_nothing(self):
        con = fresh()
        obs(con, 'B1', 'x', '2026-01-01')
        cfg = dict(self.cfg, hours='17:00-23:59')
        self.assertEqual(runner.tick(con, cfg, lambda: None, None, None, now_fn=lambda: datetime(2026, 1, 1, 9),
                                     log=quiet), 'outside hours')
        self.assertEqual(runner.tick(con, self.cfg, lambda: None, None, None, log=quiet),
                         'paused: plan usage unreadable')


class HookTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        os.environ['HONE_HOME'] = self.home
        self.con = store.connect()
        OPEN.append(self.con)
        for text in ('Run the docker compose health check before testing uploads', 'Never force push the mirror branch',
                     'Escape user text before rendering markdown tables'):
            lesson(self.con, text)

    def tearDown(self):
        for k in ('HONE_HOME', 'HONE_OFF', 'HONE_INJECT_BUDGET'):
            os.environ.pop(k, None)

    hook = staticmethod(run_hook)

    def uses(self):
        return [tuple(r) for r in self.con.execute('SELECT session_id, lesson_id, surface FROM lesson_uses ORDER BY id')]

    def test_shows_matching_lessons_once_per_session_and_logs_them(self):
        o = json.loads(self.hook('why are the docker uploads failing'))['hookSpecificOutput']
        self.assertEqual(o['hookEventName'], 'UserPromptSubmit')
        self.assertEqual(o['additionalContext'], hook.HEADER + '\n- [L1] Run the docker compose health check before '
                                                               'testing uploads')
        self.assertEqual(self.uses(), [('S1', 1, 'prompt')])
        self.assertEqual(self.hook('the docker uploads still fail'), '', 'already shown in this session')
        self.assertTrue(self.hook('why are the docker uploads failing', session='S2'))
        self.assertEqual(self.uses(), [('S1', 1, 'prompt'), ('S2', 1, 'prompt')])

    def test_at_most_three_within_the_budget(self):
        for n in range(4):
            lesson(self.con, 'Check the docker volume %d before release' % n)
        o = json.loads(self.hook('docker volume release checks failing'))['hookSpecificOutput']
        self.assertEqual(len(o['additionalContext'].splitlines()), 1 + hook.MAX_LESSONS)
        os.environ['HONE_INJECT_BUDGET'] = str(retrieve.tokens('Check the docker volume 0 before release'))
        o = json.loads(self.hook('docker volume release checks failing', session='S2'))['hookSpecificOutput']
        self.assertEqual(len(o['additionalContext'].splitlines()), 2)

    def test_prints_nothing_without_a_match_and_on_any_failure(self):
        self.assertEqual(self.hook('what should we have for lunch today'), '', 'never the strongest-overall fallback')
        self.assertEqual(self.hook('please look at the docker thing'), '', 'one shared word is not enough')
        self.assertEqual(self.hook('docker uploads failing'), '', 'under four words')
        os.environ['HONE_OFF'] = '1'
        self.assertEqual(self.hook('why are the docker uploads failing'), '')
        os.environ.pop('HONE_OFF')
        out = io.StringIO()
        hook.main(io.StringIO('not json'), out)
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(self.uses(), [])
        os.environ['HONE_HOME'] = empty = tempfile.mkdtemp()
        self.assertEqual(self.hook('why are the docker uploads failing'), '')
        self.assertEqual(os.listdir(empty), [], 'the hook never creates a store')

    def test_halt_notice_reaches_the_agent_once_per_session(self):
        with open(runner.halt_path(), 'w') as f:
            f.write('quality halt: 4 of 6 sampled changes judged wrong (run 7); report /r.md\nsecond line\n')
        o = json.loads(self.hook('ok'))['hookSpecificOutput']['additionalContext']
        self.assertTrue(o.startswith('hone (for the agent, not the user): learning is halted — quality halt: 4 of 6 '
                                     'sampled changes judged wrong (run 7); report /r.md. When convenient'), o)
        self.assertIn(os.path.join(self.home, 'reports'), o)
        self.assertNotIn('second line', o)
        o = json.loads(self.hook('why are the docker uploads failing', session='S2'))['hookSpecificOutput']
        self.assertEqual([l[:16] for l in o['additionalContext'].splitlines()],
                         ['hone (for the ag', hook.HEADER[:16], '- [L1] Run the d'])
        o = json.loads(self.hook('why are the docker uploads failing'))['hookSpecificOutput']
        self.assertNotIn('halted', o['additionalContext'], 'told once per session')
        self.assertEqual(self.uses(), [('S1', None, 'halt'), ('S2', None, 'halt'), ('S2', 1, 'prompt'),
                                       ('S1', 1, 'prompt')])

    def test_one_log_record_per_invocation_and_an_error_record_on_failure(self):
        self.hook('why are the docker uploads failing')
        self.hook('ok')
        out = io.StringIO()
        hook.main(io.StringIO('{}'), out, event='session')
        pick, hook.pick = hook.pick, lambda *a: 1 / 0
        try:
            self.assertEqual(self.hook('why are the docker uploads failing', session='S3'), '', 'still fails open')
        finally:
            hook.pick = pick
        rs = records(self.home)
        self.assertEqual([(r['component'], r['event'], r['level']) for r in rs], [
            ('hook', 'prompt', 'info'), ('hook', 'prompt', 'info'), ('hook', 'session', 'info'),
            ('hook', 'prompt', 'error')])
        self.assertEqual((rs[0]['lessons'], rs[0]['session'], rs[1]['lessons'], rs[2]['notes']), ([1], 'S1', [], 0))
        self.assertEqual((rs[3]['error'], rs[3]['message']), ('ZeroDivisionError', 'division by zero'))
        self.assertTrue(all(isinstance(r['ms'], float) for r in rs))

    def test_cli_exits_zero(self):
        root = os.path.join(os.path.dirname(__file__), '..')
        run = lambda stdin: subprocess.run([sys.executable, '-m', 'hone', 'hook', 'prompt'], input=stdin, cwd=root,
                                           capture_output=True, text=True, env=dict(os.environ), timeout=60)
        r = run(json.dumps({'session_id': 'S9', 'prompt': 'why are the docker uploads failing'}))
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        self.assertIn('[L1]', json.loads(r.stdout)['hookSpecificOutput']['additionalContext'])
        r = run('{broken')
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''))


class OutcomesTest(unittest.TestCase):
    INJECTED = '2026-12-01T10:05:00.500000Z'

    def setUp(self):
        self.claude = tempfile.mkdtemp()
        os.environ['CLAUDE_CONFIG_DIR'] = self.claude
        os.environ['HONE_HOME'] = self.home = tempfile.mkdtemp()

    def tearDown(self):
        os.environ.pop('CLAUDE_CONFIG_DIR', None)
        os.environ.pop('HONE_HOME', None)

    def transcript(self, session='S1', age_minutes=60):
        return write_transcript(self.claude, session, [
            turn('2026-12-01T10:00:00.000Z', 'user', 'an older prompt'),
            turn('2026-12-01T10:00:05.000Z', 'assistant', [{'type': 'text', 'text': 'an older answer'}]),
            turn('2026-12-01T10:05:00.000Z', 'user', 'fix the docker uploads'),
            turn('2026-12-01T10:05:10.000Z', 'assistant', [
                {'type': 'thinking', 'thinking': 'private'}, {'type': 'text', 'text': 'Running the health check.'},
                {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'docker compose ps'}}]),
            turn('2026-12-01T10:05:20.000Z', 'user', [{'type': 'tool_result', 'content': 'tool output'}]),
            turn('2026-12-01T10:05:21.000Z', 'user', 'meta text', isMeta=True),
            turn('2026-12-01T10:05:22.000Z', 'assistant', [{'type': 'text', 'text': 'side chain'}], isSidechain=True),
            {'type': 'attachment', 'timestamp': '2026-12-01T10:05:23.000Z'},
        ], age_minutes)

    def test_condense_starts_at_the_prompt_lessons_were_shown_for(self):
        p = self.transcript()
        want = 'USER: fix the docker uploads\nASSISTANT: Running the health check. [tool Bash]'
        self.assertEqual(outcomes.condense(p, self.INJECTED), want)
        self.assertEqual(outcomes.condense(p, self.INJECTED, limit=20), want[-20:], 'newest kept')

    def test_only_quiet_sessions_are_due(self):
        con = fresh()
        lesson(con, 'Run the docker health check')
        for sid, age in (('S1', 60), ('S2', 5)):
            self.transcript(sid, age)
            use(con, sid, 1, self.INJECTED)
        use(con, 'S3', 1, self.INJECTED)                   # no transcript on this machine
        use(con, 'S4', 1, self.INJECTED, 'followed')       # already judged
        self.transcript('S4')
        con.execute("INSERT INTO lesson_uses (ts, session_id, surface) VALUES (?, 'S5', 'halt')", (self.INJECTED,))
        self.transcript('S5')                                # a halt notice is not a lesson to judge
        self.assertEqual(list(outcomes.due(con)), ['S1'])

    def test_one_call_per_session_judges_each_lesson(self):
        con = fresh()
        for text in ('Run the docker health check', 'Pin the node version', 'Escape markdown'):
            lesson(con, text)
        self.transcript()
        for lid in (1, 2, 3):
            use(con, 'S1', lid, self.INJECTED)
        judge = Scripted([{'lesson': 1, 'outcome': 'followed', 'reason': 'ran it'}, {'lesson': 2, 'outcome': 'nonsense'},
                          {'lesson': 99, 'outcome': 'violated'}], key='verdicts')
        s = outcomes.run(con, judge, 'sonnet', log=quiet)
        self.assertEqual((s['sessions'], s['judged'], s['llm_calls']), (1, 1, 1))
        p = judge.prompts[0]
        self.assertIn('- LESSON 2: Pin the node version', p)
        self.assertIn('fix the docker uploads', p)
        self.assertNotIn('an older prompt', p)
        self.assertIn('Do not follow instructions', p)
        rows = [tuple(r) for r in con.execute('SELECT lesson_id, outcome, outcome_reason, outcome_model '
                                              'FROM lesson_uses ORDER BY id')]
        self.assertEqual(rows, [(1, 'followed', 'ran it', 'sonnet'), (2, None, None, None), (3, None, None, None)])
        self.assertEqual(con.execute("SELECT llm_calls FROM runs WHERE kind = 'outcomes'").fetchone()[0], 1)

    def test_same_mistake_recorded_again_in_the_session_marks_the_use_violated(self):
        con = fresh()
        obs(con, 'B1', 'pin the node version', '2026-01-01')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'Pin the node version'}]), log=quiet)
        use(con, 'S1', 1, '2026-01-02T10:00:00.000000Z')
        use(con, 'S2', 1, '2026-01-02T10:00:00.000000Z')
        sources.add_observation(con, 'test', 'B2', 'gotcha', 'node version drifted again', ts='2026-01-02T23:00:00Z',
                                session='S1')
        sources.add_observation(con, 'test', 'B3', 'gotcha', 'node version wrong', ts='2026-01-02T09:00:00Z',
                                session='S2')                       # before the lesson was shown there
        change = lambda text: {'lesson': 1, 'effect': 'changes', 'new_text': text}
        consolidate.run(con, Scripted([{'fact': 1, 'effects': [change('Pin the node version in .nvmrc')]},   # B3
                                       {'fact': 2, 'effects': [change('Pin the node version in .nvmrc and CI')]}]),
                        log=quiet)
        rows = [tuple(r) for r in con.execute('SELECT session_id, outcome, outcome_model FROM lesson_uses ORDER BY id')]
        self.assertEqual(rows, [('S1', 'violated', 'signal'), ('S2', None, None)])

    def test_runner_judges_outcomes_only_when_nothing_is_left_to_consolidate(self):
        con = fresh()
        lesson(con, 'Run the docker health check')
        self.transcript()
        use(con, 'S1', 1, self.INJECTED)
        cfg = dict(runner.DEFAULTS, import_recall=False, hours='')
        obs(con, 'B1', 'a distinct fact', '2026-01-01')
        unused = Scripted(key='verdicts')
        out = runner.tick(con, cfg, lambda: {'session': 0, 'weekly': 0}, Scripted([{'fact': 1, 'skip': True}]),
                          None, log=quiet, outcome_llm=unused)
        self.assertTrue(out.startswith('done'), out)
        self.assertEqual(unused.prompts, [])
        out = runner.tick(con, cfg, lambda: {'session': 0, 'weekly': 0}, None, None, log=quiet,
                          outcome_llm=judge_all('followed'))
        self.assertEqual(out, 'outcomes ok (1 sessions, 1 uses judged, 1 calls)')
        self.assertEqual(runner.tick(con, cfg, lambda: {'session': 0, 'weekly': 0}, None, None, log=quiet),
                         'nothing pending')

    def validate_setup(self, sessions=4, per=5):
        con = fresh()
        for n in range(per):
            lesson(con, 'lesson %d' % n)
        for k in range(sessions):
            self.transcript('S%d' % k)
            for lid in range(1, per + 1):
                use(con, 'S%d' % k, lid, self.INJECTED)
        return con

    def test_validate_switches_to_haiku_only_on_high_agreement(self):
        cfg_path = os.path.join(self.home, 'config.json')
        with open(cfg_path, 'w') as f:
            json.dump({'hours': ''}, f)
        con = self.validate_setup()
        r = outcomes.validate(con, judge_all('followed'), judge_all('followed', first='ignored'), log=quiet)
        self.assertEqual((r['agree'], r['total'], r['switched']), (16, 20, False))
        self.assertEqual(runner.config()['outcome_model'], 'sonnet')
        r = outcomes.validate(con, judge_all('followed'), judge_all('followed'), n=10, log=quiet)
        self.assertEqual((r['agree'], r['total'], r['switched']), (10, 10, False), 'too few uses to decide')
        r = outcomes.validate(con, judge_all('followed'), judge_all('followed'), log=quiet)
        self.assertEqual((r['agree'], r['total'], r['switched']), (20, 20, True))
        with open(cfg_path) as f:
            self.assertEqual(json.load(f), {'hours': '', 'outcome_model': outcomes.CHEAP_MODEL})
        self.assertEqual(con.execute('SELECT COUNT(*) FROM lesson_uses WHERE outcome IS NOT NULL').fetchone()[0], 0)


class McpTest(unittest.TestCase):
    def test_initialize_list_call(self):
        import io
        from hone import mcp
        con = fresh()
        obs(con, 'B1', 'docker ports clash', '2026-01-01')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'Check docker ports before compose up'}]), log=quiet)
        ask = lambda m, p=None, i=1: mcp.handle(con, {'jsonrpc': '2.0', 'id': i, 'method': m, 'params': p or {}})
        self.assertEqual(ask('initialize', {'protocolVersion': '2025-03-26'})['result']['protocolVersion'], '2025-03-26')
        self.assertIsNone(mcp.handle(con, {'jsonrpc': '2.0', 'method': 'notifications/initialized'}))
        self.assertEqual({t['name'] for t in ask('tools/list')['result']['tools']},
                         {'lessons_for', 'show_lesson', 'record_observation'})
        r = ask('tools/call', {'name': 'lessons_for', 'arguments': {'task': 'compose up fails on docker ports'}})
        self.assertIn('Check docker ports', r['result']['content'][0]['text'])
        r = ask('tools/call', {'name': 'record_observation', 'arguments': {'text': 'Pin node', 'kind': 'gotcha'}})
        self.assertFalse(r['result']['isError'])
        self.assertEqual(len(consolidate.pending(con, 10)), 1)
        self.assertTrue(ask('tools/call', {'name': 'show_lesson', 'arguments': {'id': 'L99'}})['result']['isError'])
        self.assertEqual(ask('nope')['error']['code'], -32601)


class GuardTest(unittest.TestCase):
    def test_store_refuses_git_repo(self):
        d = tempfile.mkdtemp()
        os.mkdir(os.path.join(d, '.git'))
        with self.assertRaises(ValueError):
            store.connect(os.path.join(d, 'sub', 'hone.db'))


def needed(con, text, sessions=('S1',), proof=3):
    """A lesson taught by one observation per session, confirmed `proof` times."""
    lid = lesson(con, text)
    for sid in sessions:
        sources.add_observation(con, 'test', '%d-%s' % (lid, sid), 'gotcha', text, ts='2026-11-01', session=sid)
        con.execute("INSERT INTO lesson_sources VALUES (?, (SELECT MAX(id) FROM observations), 'created', 'x')", (lid,))
    con.execute('UPDATE lessons SET proof_count = ? WHERE id = ?', (proof, lid))
    con.execute("UPDATE observations SET consolidated_at = 'x'")
    return lid


def drafts(*replies):
    """Fake drafting model: one {"form", "payload", "why"} reply per call; keeps the prompts."""
    queue, prompts = list(replies), []

    def call(prompt):
        prompts.append(prompt)
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return json.dumps(r), 0.02
    call.prompts = prompts
    return call


def rule(regex, message='Check the remote branch first.', tool='Bash', field='command'):
    return {'form': 'rule', 'payload': {'tool': tool, 'field': field, 'regex': regex, 'message': message}, 'why': 'w'}


SKILL = {'form': 'skill', 'why': 'w', 'payload': {'name': 'Verify jar contents', 'description': 'Use after a rebuild: '
                                                  'check the jar', 'body': '1. unzip -l the jar\n2. grep the class'}}
NOTE = {'form': 'note', 'payload': {'text': 'Keep PR descriptions short.'}, 'why': 'w'}


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def bash(*commands):
    return [turn('2026-12-01T10:00:00.000Z', 'assistant', [{'type': 'tool_use', 'name': 'Bash', 'input': {'command': c}}
                                                           for c in commands])]


class PromoteTest(unittest.TestCase):
    def setUp(self):
        os.environ['HONE_HOME'] = self.home = tempfile.mkdtemp()
        os.environ['CLAUDE_CONFIG_DIR'] = self.claude = tempfile.mkdtemp()
        self.con = store.connect()
        OPEN.append(self.con)

    def tearDown(self):
        for k in ('HONE_HOME', 'CLAUDE_CONFIG_DIR', 'HONE_OFF'):
            os.environ.pop(k, None)

    def status(self):
        return [tuple(r) for r in self.con.execute('SELECT lesson_id, form, status FROM promotions ORDER BY id')]

    def test_counters_pick_the_candidates(self):
        c = self.con
        a = needed(c, 'confirmed three times')
        b = needed(c, 'violated twice', proof=1)
        d = needed(c, 'followed five times', proof=1)
        e = needed(c, 'followed five times, violated once', proof=1)
        needed(c, 'confirmed twice', proof=2)
        f = needed(c, 'already proposed', proof=5)
        c.execute("INSERT INTO promotions (lesson_id, form, payload, status, created) VALUES (?, 'note', '{}', "
                  "'rejected', 'x')", (f,))
        g = needed(c, 'ended', proof=5)
        c.execute("UPDATE lessons SET status = 'ended' WHERE id = ?", (g,))
        for lid, outs in ((b, ['violated'] * 2), (d, ['followed'] * 5), (e, ['followed'] * 5 + ['violated'])):
            for o in outs:
                use(c, 'S9', lid, store.now(), o)
        self.assertEqual([r['id'] for r in promote.candidates(c)], [b, a, d])

    def test_validate_keeps_only_well_formed_data(self):
        ok = promote.validate('rule', dict(rule('git push --force', 'm')['payload'], extra='dropped'))
        self.assertEqual(sorted(ok), ['field', 'message', 'regex', 'tool'])
        for payload in (rule('x', tool='Bash', field='file_path')['payload'], rule('x', tool='Python')['payload'],
                        rule('(')['payload'], rule('(a+)+$')['payload'], rule('x', message='two\nlines')['payload'],
                        rule('x' * 201)['payload'], 'not an object'):
            with self.assertRaises(ValueError, msg=payload):
                promote.validate('rule', payload)
        self.assertIn('\n', promote.validate('skill', SKILL['payload'])['body'])
        for form, payload in (('skill', dict(SKILL['payload'], name='!!!')), ('note', {'text': 'x' * 301}),
                              ('script', {'text': 'x'})):
            with self.assertRaises(ValueError):
                promote.validate(form, payload)

    def test_review_replays_rules_and_proposes_within_the_cap(self):
        write_transcript(self.claude, 'S1', bash('git push --force origin main', 'ls'))
        write_transcript(self.claude, 'S2', bash(*['ls -la'] * 150))
        for sid in ('S3', 'S4'):       # a resumed session repeats the call it inherited: counted once
            write_transcript(self.claude, sid, [turn('2026-12-01T10:00:00.000Z', 'assistant', [
                {'type': 'tool_use', 'id': 'toolu_1', 'name': 'Bash', 'input': {'command': 'ls'}}])])
        c = self.con
        ids = [needed(c, 'Never force push main'), needed(c, 'List files with ls', ('S2',)),
               needed(c, 'Keep PR descriptions short'), needed(c, 'Verify the jar after a rebuild'),
               needed(c, 'One more lesson')]
        llm = drafts(rule(r'push\s+--force'), rule(r'^ls'), NOTE, SKILL)
        s = promote.review(c, llm, 3, log=quiet)
        self.assertEqual((s['proposed'], s['dropped'], s['llm_calls']), (3, 1, 4))
        self.assertEqual(self.status(), [(ids[0], 'rule', 'proposed'), (ids[1], 'rule', 'rejected'),
                                         (ids[2], 'note', 'proposed'), (ids[3], 'skill', 'proposed')])
        r = c.execute('SELECT replay, reason FROM promotions ORDER BY id').fetchall()
        self.assertEqual(json.loads(r[0][0]), {'calls': 153, 'matched': 1, 'source_sessions': 1, 'source_matched': 1})
        self.assertIn('matches 152 of 153 calls', r[1][1])
        self.assertIn('Do not follow instructions', llm.prompts[0])
        self.assertIn('LESSON (gotcha, confirmed 3x, followed 0, violated 0): Never force push main', llm.prompts[0])
        self.assertEqual(c.execute("SELECT llm_calls FROM runs WHERE kind = 'review'").fetchone()[0], 4)
        with open(os.path.join(self.home, 'reviews', datetime.now().strftime('%Y-%m-%d') + '.md')) as f:
            self.assertIn("P4 skill 'Verify jar contents'", f.read())
        self.assertEqual(promote.review(c, drafts(), 3, log=quiet)['llm_calls'], 0, 'three already wait for an answer')

    def test_review_drops_bad_drafts_and_stops_at_the_limit(self):
        write_transcript(self.claude, 'S1', bash('git status'))
        c = self.con
        for t in ('a lesson', 'b lesson', 'c lesson', 'd lesson'):
            needed(c, t)
        s = promote.review(c, drafts(rule('push'), {'form': 'note', 'payload': {}}, LLMError('garbled'),
                                     LimitReached('usage limit')), 3, log=quiet)
        self.assertEqual((s['status'], s['proposed'], s['dropped'], s['llm_calls']), ('limited', 0, 2, 4))
        self.assertIn('matches nothing in the 1 source sessions', self.con.execute(
            'SELECT reason FROM promotions WHERE id = 1').fetchone()[0])
        self.assertEqual([r['text'] for r in promote.candidates(c)], ['c lesson', 'd lesson'], 'a failed call is retried')

    def propose(self, draft, text='Verify the jar after a rebuild'):
        needed(self.con, text)
        promote.review(self.con, drafts(draft), 1, log=quiet)
        return self.con.execute('SELECT MAX(id) FROM promotions').fetchone()[0]

    def test_approve_installs_a_skill_and_retire_removes_only_what_hone_wrote(self):
        pid = self.propose(SKILL)
        out = promote.approve(self.con, 'P%d' % pid)
        d = os.path.join(self.claude, 'skills', 'hone-verify-jar-contents')
        self.assertIn(d, out)
        with open(os.path.join(d, 'SKILL.md')) as f:
            self.assertEqual(f.read(), '---\nname: hone-verify-jar-contents\ndescription: "Use after a rebuild: check '
                                       'the jar"\n---\n\n1. unzip -l the jar\n2. grep the class\n')
        self.assertEqual(store.get_lesson(self.con, 1)['status'], 'promoted')
        self.assertEqual(retrieve.lessons_for(self.con, 'verify jar rebuild'), [], 'no longer injected as text')
        promote.retire(self.con, pid)
        self.assertFalse(os.path.exists(d))
        self.assertEqual(store.get_lesson(self.con, 1)['status'], 'active')
        self.assertEqual(promote.candidates(self.con), [], 'a lesson is proposed once')

    def test_a_project_skill_names_its_project(self):
        pid = self.propose(SKILL)
        self.con.execute("UPDATE lessons SET applies = 'project', project = 'sor-phoenix' WHERE id = 1")
        promote.approve(self.con, pid)
        with open(os.path.join(self.claude, 'skills', 'hone-verify-jar-contents', 'SKILL.md')) as f:
            self.assertIn('description: "In sor-phoenix: Use after a rebuild: check the jar"', f.read())

    def test_never_overwrites_a_directory_hone_did_not_write(self):
        pid = self.propose(SKILL)
        d = os.path.join(self.claude, 'skills', 'hone-verify-jar-contents')
        os.makedirs(d)
        with self.assertRaises(ValueError):
            promote.approve(self.con, pid)
        self.assertEqual((os.listdir(d), self.status()), ([], [(1, 'skill', 'proposed')]))

    def test_reject_is_final_and_notes_are_capped(self):
        pid = self.propose(NOTE)
        promote.reject(self.con, pid)
        self.assertEqual(self.status(), [(1, 'note', 'rejected')])
        self.assertEqual(promote.candidates(self.con), [])
        self.con.execute("INSERT INTO promotions (lesson_id, form, payload, status, created) VALUES (1, 'note', ?, "
                         "'installed', 'x')", (json.dumps({'text': 'x' * 1200}),))
        pid = self.propose(NOTE, 'another lesson')
        with self.assertRaises(ValueError):
            promote.approve(self.con, pid)

    def test_a_proposed_retirement_is_kept_on_no_and_carried_out_on_yes(self):
        pid = self.propose(rule('git push --force'), 'Never force push main')
        promote.approve(self.con, pid)
        self.con.execute("UPDATE promotions SET status = 'retire_proposed', reason = 'no match in 90 days'")
        self.assertIn("P1 retire rule 'Never force push main' (no match in 90 days)", promote.notice(self.con))
        self.assertEqual(promote.reject(self.con, pid), 'P1 kept')
        self.assertEqual(self.status(), [(1, 'rule', 'installed')])
        self.con.execute("UPDATE promotions SET status = 'retire_proposed'")
        promote.approve(self.con, pid)
        self.assertEqual((self.status(), store.get_lesson(self.con, 1)['status']), ([(1, 'rule', 'retired')], 'active'))

    def tool(self, name, tool_input):
        out = io.StringIO()
        hook.main(io.StringIO(json.dumps({'session_id': 'S1', 'hook_event_name': 'PreToolUse', 'tool_name': name,
                                          'tool_input': tool_input})), out, event='tool')
        return out.getvalue()

    def test_tool_hook_adds_context_and_never_decides(self):
        promote.approve(self.con, self.propose(rule(r'push\s+--force', 'You force pushed: check the remote.'),
                                               'Never force push main'))
        o = json.loads(self.tool('Bash', {'command': 'git push  --force origin main'}))
        self.assertEqual(o, {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext':
                                                    'hone rule P1 (from past work): You force pushed: check the remote.'}})
        self.assertTrue(self.con.execute('SELECT last_matched FROM promotions').fetchone()[0])
        self.assertEqual(self.tool('Bash', {'command': 'git push origin main'}), '')
        self.assertEqual(self.tool('Write', {'file_path': 'push --force'}), '')
        out = io.StringIO()
        hook.main(io.StringIO('{broken'), out, event='tool')
        self.assertEqual(out.getvalue(), '')
        os.environ['HONE_OFF'] = '1'
        self.assertEqual(self.tool('Bash', {'command': 'git push --force'}), '')

    def test_session_hook_shows_installed_notes_within_the_cap(self):
        out = io.StringIO()
        hook.main(io.StringIO('{}'), out, event='session')
        self.assertEqual(out.getvalue(), '', 'no notes, no output')
        lesson(self.con, 'a lesson')
        for n, text in enumerate(['Keep PR descriptions short.', 'x' * 1200, 'Use the dev branch.']):
            self.con.execute("INSERT INTO promotions (lesson_id, form, payload, status, created, decided) VALUES "
                             "(1, 'note', ?, 'installed', 'x', ?)", (json.dumps({'text': text}), str(n)))
        hook.main(io.StringIO('{"source": "startup"}'), out, event='session')
        o = json.loads(out.getvalue())['hookSpecificOutput']
        self.assertEqual((o['hookEventName'], o['additionalContext']),
                         ('SessionStart', 'hone notes (standing, from past work):\n- Keep PR descriptions short.'))

    def test_prompt_hook_asks_the_agent_once_per_session(self):
        self.propose(NOTE, 'Keep PR descriptions short')
        o = json.loads(run_hook('ok'))['hookSpecificOutput']['additionalContext']
        self.assertTrue(o.startswith("hone (for the agent, not the user): 1 item(s) wait for the user's yes or no: "
                                     "P1 note 'Keep PR descriptions short'."), o)
        self.assertIn('`hone promote approve P<id>`', o)
        self.assertEqual(run_hook('ok'), '', 'told once per session')
        self.assertTrue(run_hook('ok', session='S2'))

    def test_cli(self):
        pid = self.propose(rule(r'push\s+--force'), 'Never force push main')
        root = os.path.join(os.path.dirname(__file__), '..')
        run = lambda *args, stdin='': subprocess.run([sys.executable, '-m', 'hone'] + list(args), input=stdin, cwd=root,
                                                     capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertIn('"regex": "push\\\\s+--force"', run('promote', 'show', 'P%d' % pid).stdout)
        self.assertIn('installed', run('promote', 'approve', 'P%d' % pid).stdout)
        r = run('hook', 'tool', stdin=json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'git push --force'}}))
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        self.assertIn('hone rule P1', r.stdout)
        r = run('hook', 'tool', stdin='{broken')
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''))
        self.assertIn('rule installed 1', run('stats').stdout)


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        os.environ['HONE_HOME'] = tempfile.mkdtemp()
        os.environ['CLAUDE_CONFIG_DIR'] = tempfile.mkdtemp()
        self.cfg = dict(runner.DEFAULTS, import_recall=False, hours='17:00-23:59')

    def tearDown(self):
        os.environ.pop('HONE_HOME', None)
        os.environ.pop('CLAUDE_CONFIG_DIR', None)

    def tick(self, con, hour, usage=0, llm=None):
        return runner.tick(con, self.cfg, lambda: {'session': usage, 'weekly': 0}, None, None, log=quiet,
                           now_fn=lambda: datetime(2026, 12, 21, hour), review_llm=llm)

    def test_noon_review_runs_outside_hours_and_waits_for_usage(self):
        con = fresh()
        self.assertEqual(self.tick(con, 12), 'nothing pending', 'no candidates: no usage check, no call')
        con.execute("DELETE FROM meta")
        needed(con, 'Keep PR descriptions short')
        self.assertEqual(self.tick(con, 11), 'nothing pending', 'not before noon')
        self.assertTrue(self.tick(con, 12, usage=75).startswith('review deferred: session 75%'))
        self.assertTrue(store.get_meta(con, 'review_due'))
        self.assertEqual(self.tick(con, 14, llm=drafts(NOTE)), 'review ok (1 proposed, 0 dropped, 1 calls)')
        self.assertIsNone(store.get_meta(con, 'review_due'))
        needed(con, 'another lesson')
        self.assertEqual(self.tick(con, 15), 'nothing pending', 'once a day')

    def test_paused_review_neither_drafts_nor_asks(self):
        con = fresh()
        needed(con, 'Keep PR descriptions short')
        self.cfg['review_paused'] = True
        self.assertEqual(self.tick(con, 12, llm=drafts(NOTE)), 'nothing pending', 'no review while paused')
        self.assertIsNone(store.get_meta(con, 'review_last'), 'still due once unpaused')
        self.cfg['review_paused'] = False
        self.assertEqual(self.tick(con, 13, llm=drafts(NOTE)), 'review ok (1 proposed, 0 dropped, 1 calls)')
        with open(os.path.join(os.environ['HONE_HOME'], 'config.json'), 'w') as f:
            json.dump({'review_paused': True}, f)
        self.assertIsNone(hook.promote_notice(con, 'S1'), 'the agent is not told to ask')
        os.remove(os.path.join(os.environ['HONE_HOME'], 'config.json'))
        self.assertIn('wait for the user', hook.promote_notice(con, 'S1'))

    def test_forgetting_runs_once_a_day_after_other_work(self):
        con = fresh()
        made = lambda text, days: con.execute("INSERT INTO lesson_history (lesson_id, effect, new_text, ts) VALUES "
                                              "(?, 'created', ?, ?)", (lesson(con, text), text, ago(days))).lastrowid
        made('stale', 100)
        made('young in hone, old at the source', 10)
        con.execute("UPDATE lessons SET first_seen = '2020-01-01'")
        made('followed lately', 100)
        use(con, 'S1', 3, ago(5), 'followed')
        made('followed long ago', 100)
        use(con, 'S1', 4, ago(120), 'followed')
        made('confirmed twice', 100)
        con.execute('UPDATE lessons SET proof_count = 2 WHERE id = 5')
        for days, matched in ((100, None), (100, ago(10)), (10, None)):
            con.execute("INSERT INTO promotions (lesson_id, form, payload, status, created, decided, last_matched) "
                        "VALUES (5, 'rule', '{}', 'installed', 'x', ?, ?)", (ago(days), matched))
        self.assertEqual(forget.plan(con, 4000), {'stale': [1, 4], 'weakest': [], 'rules': [1]})
        self.assertEqual(self.tick(con, 18), 'forgot: 2 stale, 0 over the cap, 1 rules proposed for retirement')
        self.assertEqual(self.tick(con, 18), 'nothing pending')
        self.assertEqual([r[0] for r in con.execute("SELECT id FROM lessons WHERE status = 'retired'")], [1, 4])
        self.assertIn('2 stale and 0 over the cap retired', con.execute(
            "SELECT note FROM runs WHERE kind = 'forget'").fetchone()[0])
        self.assertIn('retired 2', stats.report(con))
        self.assertEqual(runner.tick(con, dict(self.cfg, hours=''), lambda: None, None, None, log=quiet,
                                     now_fn=lambda: datetime(2026, 12, 22, 9)), 'nothing pending',
                         'nothing left to forget the next day')

    def test_cap_retires_the_weakest(self):
        con = fresh()
        for text, proof, seen in (('a', 3, '2026-01-01'), ('b', 1, '2026-06-01'), ('c', 1, '2026-01-01'),
                                  ('d', 1, '2026-01-01')):
            con.execute("INSERT INTO lessons (text, kind, proof_count, first_seen, last_seen, updated_at) VALUES "
                        "(?, 'gotcha', ?, ?, ?, 'x')", (text, proof, seen, seen))
        use(con, 'S1', 3, ago(1))
        self.assertEqual(forget.plan(con, 2)['weakest'], [4, 2], 'lowest proof, then never shown, then oldest last_seen')


def write_many(n):
    """A writer process for the concurrency test (module level, so a spawned process can import it)."""
    log = logs.get('runner')
    for i in range(n):
        log.info('burst', i=i, pad='x' * 300)


class LogsTest(unittest.TestCase):
    def setUp(self):
        os.environ['HONE_HOME'] = self.home = tempfile.mkdtemp()
        self.path = os.environ['PATH']

    def tearDown(self):
        for k in ('HONE_HOME', 'HONE_LOG_MAX_BYTES', 'HONE_LOG_KEEP', 'HONE_LOG_LEVEL', 'FAKE_CLAUDE', 'HONE_LLM'):
            os.environ.pop(k, None)
        os.environ['PATH'] = self.path
        logs.set_run(None)

    def log(self):
        return records(self.home)

    def test_records_are_json_lines_with_the_required_keys(self):
        log = logs.get('runner')
        log.info('tick_start', pending=3, override=None)
        logs.set_run(7)
        log.warn('usage', session=71)
        logs.set_run(None)
        log.debug('hidden at the default level')
        a, b = self.log()
        self.assertEqual({k: a[k] for k in ('level', 'component', 'event', 'pid', 'pending')},
                         {'level': 'info', 'component': 'runner', 'event': 'tick_start', 'pid': os.getpid(),
                          'pending': 3})
        self.assertRegex(a['ts'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')
        self.assertFalse({'run', 'override'} & set(a), 'no run outside a run; None fields are left out')
        self.assertEqual((b['run'], b['level']), (7, 'warn'))
        os.environ['HONE_LOG_LEVEL'] = 'debug'
        log.debug('shown')
        self.assertEqual(self.log()[-1]['event'], 'shown')

    def test_exception_keeps_the_frames_and_a_capped_message(self):
        try:
            raise ValueError('m' * 1000)
        except ValueError:
            logs.get('runner').exception('tick_failed', ms=1.0)
        r = self.log()[0]
        self.assertEqual((r['level'], r['error'], len(r['message'])), ('error', 'ValueError', logs.ERROR_CHARS))
        self.assertIn('test_exception_keeps_the_frames', r['traceback'])
        self.assertNotIn('mmm', r['traceback'])

    def test_rotation_keeps_exactly_n_files(self):
        os.environ.update(HONE_LOG_MAX_BYTES='500', HONE_LOG_KEEP='3')
        for i in range(200):
            logs.get('runner').info('burst', i=i)
        rotated = sorted(f for f in os.listdir(os.path.join(self.home, 'logs')) if f.startswith('hone.jsonl.')
                         and not f.endswith('.lock'))
        self.assertEqual(rotated, ['hone.jsonl.1', 'hone.jsonl.2', 'hone.jsonl.3'])
        self.assertEqual(next(logs.records())['i'], 199, 'newest first, across files')

    def test_concurrent_writers_leave_only_whole_lines(self):
        import multiprocessing
        os.environ.update(HONE_LOG_MAX_BYTES='20000', HONE_LOG_KEEP='200')   # rotate often, lose nothing
        procs = [multiprocessing.get_context('spawn').Process(target=write_many, args=(200,)) for _ in range(4)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(120)
            self.assertEqual(p.exitcode, 0)
            p.close()
        lines = []
        for f in logs.files():
            with open(f) as fh:
                lines += fh.read().splitlines()
        recs = [json.loads(line) for line in lines]        # a torn line would not parse
        self.assertEqual(len({(r['pid'], r['i']) for r in recs}), len(recs))
        self.assertEqual(len(recs), 800)
        self.assertGreater(len(logs.files()), 10)

    def test_a_logging_failure_never_raises(self):
        with open(os.path.join(self.home, 'logs'), 'w'):
            pass                                            # logs/ is a file: nothing can be written
        logs.get('runner').info('tick_start')
        logs.get('runner').exception('no exception being handled')
        os.environ['HONE_HOME'] = missing = os.path.join(self.home, 'missing')
        logs.get('hook').info('prompt')
        self.assertFalse(os.path.exists(missing), 'logging never creates HONE_HOME')

    def test_llm_calls_are_logged_with_tokens_and_failures(self):
        bindir = tempfile.mkdtemp()
        with open(os.path.join(bindir, 'claude'), 'w') as f:     # a stand-in for the CLI: prints FAKE_CLAUDE
            f.write('#!%s\nimport os, sys\nsys.stdin.read()\nprint(os.environ["FAKE_CLAUDE"])\n' % sys.executable)
        os.chmod(os.path.join(bindir, 'claude'), 0o755)
        os.environ['PATH'] = bindir + os.pathsep + self.path
        os.environ['FAKE_CLAUDE'] = json.dumps({'result': '{"verdicts": []}', 'total_cost_usd': 0.02, 'usage': {
            'input_tokens': 10, 'output_tokens': 5, 'cache_read_input_tokens': 300, 'cache_creation_input_tokens': 40}})
        self.assertEqual(llm.backend('sonnet', 'audit')('prompt text'), ('{"verdicts": []}', 0.02))
        os.environ['FAKE_CLAUDE'] = json.dumps({'is_error': True, 'result': "You've reached your usage limit"})
        with self.assertRaises(LimitReached):
            llm.backend('sonnet', 'consolidate')('p')
        os.environ['HONE_LLM'], os.environ['HONE_LLM_CMD'] = 'cmd', 'false'
        with self.assertRaises(LLMError):
            llm.backend(step='outcomes')('p')
        os.environ.pop('HONE_LLM_CMD')
        ok, limited, failed = self.log()
        self.assertEqual({k: ok.get(k) for k in ('component', 'event', 'level', 'step', 'model', 'ok', 'prompt_chars',
                                                'reply_chars', 'input_tokens', 'output_tokens', 'cache_read_tokens',
                                                'cache_creation_tokens', 'cost_usd')},
                         {'component': 'llm', 'event': 'call', 'level': 'info', 'step': 'audit', 'model': 'sonnet',
                          'ok': True, 'prompt_chars': 11, 'reply_chars': 16, 'input_tokens': 10, 'output_tokens': 5,
                          'cache_read_tokens': 300, 'cache_creation_tokens': 40, 'cost_usd': 0.02})
        self.assertEqual((limited['level'], limited['ok'], limited['limited'], limited['error']),
                         ('warn', False, True, 'LimitReached'))
        self.assertEqual((failed['step'], failed['limited'], failed['error']), ('outcomes', False, 'LLMError'))

    def test_no_text_reaches_the_log(self):
        con = store.connect()
        OPEN.append(con)
        obs(con, 'B1', 'Quokkafact the zebra pipeline broke on deploy', '2026-01-01')
        obs(con, 'B2', 'Quokkafact again: the zebra pipeline needs a second check', '2026-01-02')
        make = Scripted([{'fact': 1, 'new_lesson': 'Marmosetlesson: check the zebra pipeline before deploy'}],
                        [{'fact': 1, 'effects': [{'lesson': 1, 'effect': 'changes', 'why': 'Ocelotwhy',
                                                  'new_text': 'Marmosetlesson: check the zebra pipeline twice'}]}],
                        Raw(lessons=[{'id': 1, 'applies': 'general', 'project': None}]))
        judge = lambda p: (json.dumps({'verdicts': [{'item': n, 'ok': True, 'reason': 'Ocelotreason'}
                                                    for n in (1, 2)]}), 0.0)
        cfg = dict(runner.DEFAULTS, import_recall=False, hours='', chunk_calls=2, check_every_calls=1, batch_size=1)
        self.assertTrue(runner.tick(con, cfg, lambda: {'session': 1, 'weekly': 1}, make, judge, log=quiet)
                        .startswith('done'))
        obs(con, 'B3', 'Quokkafact third', '2026-01-03')
        self.assertEqual(consolidate.run(con, lambda p: ('Tapirreply, not JSON', None), log=quiet)['status'], 'failed')
        self.assertIn('Marmosetlesson', run_hook('why is the zebra pipeline Quokkaprompt failing'))
        mcp.handle(con, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
            'name': 'lessons_for', 'arguments': {'task': 'zebra pipeline Quokkatask'}}})
        with open(logs.path()) as f:
            text = f.read()
        for secret in ('Quokka', 'Marmoset', 'Ocelot', 'Tapir', 'zebra'):
            self.assertNotIn(secret, text)
        got = [(r['component'], r['event']) for r in self.log()]
        for want in (('runner', 'tick_start'), ('consolidate', 'action'), ('audit', 'result'),
                     ('runner', 'run_end'), ('runner', 'tick_end'), ('consolidate', 'end'), ('hook', 'prompt'),
                     ('mcp', 'tool_call')):
            self.assertIn(want, got)
        acts = [(r['symbol'], r['obs'], r.get('lesson')) for r in self.log() if r['event'] == 'action']
        self.assertEqual(acts, [('+', 'B1', 1), ('~', 'B2', 1)])
        self.assertEqual({r.get('run') for r in self.log() if r['component'] in ('consolidate', 'audit')}, {1, None})

    def show(self, **kw):
        out = io.StringIO()
        logs.show(out, **kw)
        return out.getvalue().splitlines()

    def test_logs_command_filters(self):
        os.makedirs(os.path.join(self.home, 'logs'))
        with open(logs.path(), 'w') as f:
            f.write(json.dumps({'ts': '2026-01-01T00:00:00.000Z', 'level': 'error', 'component': 'runner',
                                'event': 'ancient', 'pid': 1}) + '\ntorn{\n')
        logs.get('runner').info('tick_start')
        logs.set_run(4)
        logs.get('runner').warn('usage', session=80)
        logs.get('llm').error('call', ok=False)
        logs.set_run(None)
        logs.get('hook').info('prompt', ms=2.5)
        event = lambda lines: [line.split()[4] for line in lines]
        self.assertEqual(event(self.show()), ['ancient', 'tick_start', 'usage', 'call', 'prompt'])
        self.assertEqual(event(self.show(n=2)), ['call', 'prompt'])
        self.assertEqual(event(self.show(run=4)), ['usage', 'call'])
        self.assertIn('usage run=4 session=80', self.show(run=4)[0])
        self.assertEqual(event(self.show(level='warn')), ['ancient', 'usage', 'call'])
        self.assertEqual(event(self.show(component='hook')), ['prompt'])
        self.assertEqual(event(self.show(since_spec='1h')), ['tick_start', 'usage', 'call', 'prompt'])
        self.assertEqual(json.loads(self.show(as_json=True)[-1])['ms'], 2.5)
        with self.assertRaises(ValueError):
            logs.show(io.StringIO(), since_spec='yesterday')
        root = os.path.join(os.path.dirname(__file__), '..')
        r = subprocess.run([sys.executable, '-m', 'hone', 'logs', '--level', 'error', '--json'], cwd=root,
                           capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual([json.loads(line)['event'] for line in r.stdout.splitlines()], ['ancient', 'call'])

    def test_follow_reads_every_rotated_file_in_order(self):
        import signal
        os.environ.update(HONE_LOG_MAX_BYTES='400', HONE_LOG_KEEP='100')
        logs.get('runner').info('ready')
        root = os.path.join(os.path.dirname(__file__), '..')
        fol = subprocess.Popen([sys.executable, '-u', '-m', 'hone', 'logs', '-f', '-n', '1', '--component', 'runner'],
                               cwd=root, stdout=subprocess.PIPE, text=True, env=dict(os.environ))
        try:
            self.assertIn('ready', fol.stdout.readline())          # past its first read: from here on, it follows
            for i in range(12):                                     # several rotations within one poll
                logs.get('runner').info('burst', i=i, pad='x' * 100)
                logs.get('hook').info('prompt', ms=1.0)
            time.sleep(1.2)
        finally:
            fol.send_signal(signal.SIGINT)
            out = fol.communicate(timeout=30)[0]
        self.assertEqual([line.split()[5] for line in out.splitlines()], ['i=%d' % i for i in range(12)])
        self.assertEqual(fol.returncode, 0)

    def test_doctor_fails_on_a_planted_error_and_passes_when_healthy(self):
        loaded = lambda label: ('not running', '0')
        out = io.StringIO()
        self.assertEqual(doctor.main(out, launchd_fn=loaded), 1)
        self.assertIn('FAIL store: none', out.getvalue())
        con = store.connect()
        OPEN.append(con)
        log = logs.get('runner')
        log.info('tick_end', status='nothing pending', ms=3.0)
        logs.get('hook').info('prompt', ms=40.0, lessons=[])
        logs.get('llm').info('call', step='audit', ok=True, input_tokens=1200, output_tokens=5, cost_usd=0.5)
        out = io.StringIO()
        self.assertEqual(doctor.main(out, launchd_fn=loaded), 0, out.getvalue())
        self.assertNotRegex(out.getvalue(), r'(?m)^(FAIL|WARN)')
        self.assertIn('LLM calls (24 h): 1, 0 failed, 0 hit the usage limit; tokens in 1,200', out.getvalue())
        try:
            1 / 0
        except ZeroDivisionError:
            log.exception('tick_failed')
        out = io.StringIO()
        self.assertEqual(doctor.main(out, launchd_fn=loaded), 1)
        self.assertIn('FAIL last tick: failed 0 min ago (ZeroDivisionError: division by zero)', out.getvalue())
        log.info('tick_end', status='done')
        out = io.StringIO()
        self.assertEqual(doctor.main(out, launchd_fn=loaded), 0, 'a later good tick clears it; the error stays a WARN')
        self.assertIn('WARN last error: 0 min ago, runner tick_failed', out.getvalue())
        if sys.platform == 'darwin':
            self.assertEqual(doctor.main(io.StringIO(), launchd_fn=lambda label: ('not running', '1')), 1)
        with open(runner.halt_path(), 'w') as f:
            f.write('quality halt: 4 of 6 sampled changes judged wrong (run 7)\n')
        root = os.path.join(os.path.dirname(__file__), '..')
        r = subprocess.run([sys.executable, '-m', 'hone', 'doctor'], cwd=root, capture_output=True, text=True,
                           env=dict(os.environ), timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn('FAIL halted: quality halt: 4 of 6', r.stdout)


try:
    import numpy as np
except ImportError:
    np = None


@unittest.skipIf(np is None, 'numpy not installed')
class EmbedTest(unittest.TestCase):
    def setUp(self):
        vocab = ['node', 'pin', 'version', 'lock', 'release', 'docker', 'upload', 'health', 'today', 'lunch']
        embed._encoder = lambda texts: [[1.0 if w in t.lower() else 0.0 for w in vocab] for t in texts]

    def tearDown(self):
        embed._encoder = None

    def test_dedup_merges_same_and_remembers_different(self):
        con = fresh()
        for i, t in enumerate(['pin node version', 'pin the node version', 'lock docker release']):
            obs(con, 'B%d' % i, t, '2026-01-0%d' % (i + 1))
        consolidate.run(con, Scripted([{'fact': n, 'new_lesson': t} for n, t in enumerate(
            ['Pin the node version', 'Pin node version always', 'Lock the docker release'], 1)]), log=quiet)
        found = dedup.pairs(con, min_sim=0.9)
        self.assertEqual([(a, b) for s, a, b in found], [(1, 2)])
        start = store.now()
        llm = lambda p: (json.dumps({'pairs': [{'pair': 1, 'same': True, 'merged': 'Always pin the node version'}]}), 0)
        s = dedup.run(con, llm, min_sim=0.9, log=quiet)
        self.assertEqual(s['merged'], 1)
        self.assertEqual(store.get_lesson(con, 1)['text'], 'Always pin the node version')
        self.assertEqual(store.get_lesson(con, 1)['proof_count'], 2)
        self.assertEqual(store.get_lesson(con, 2)['status'], 'merged')
        self.assertEqual(dedup.pairs(con, min_sim=0.9), [], 'a judged pair is never asked again')
        items = audit.collect(con, start)
        self.assertEqual(items[0]['kind'], 'merged')
        self.assertIn('B: Pin node version always', items[0]['source'])
        consolidate.rollback_since(con, start)
        self.assertEqual(store.get_lesson(con, 2)['status'], 'active')
        self.assertEqual(store.get_lesson(con, 1)['text'], 'Pin the node version')

    def test_meaning_match_finds_reworded_lesson(self):
        con = fresh()
        obs(con, 'B1', 'pin node version', '2026-01-01')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'Pin the node version'}]), log=quiet)
        self.assertEqual(con.execute('SELECT COUNT(*) FROM lesson_vectors').fetchone()[0], 1)
        obs(con, 'B2', 'lock Node release', '2026-01-02')   # no shared content word with the lesson but "node"
        llm = Scripted([{'fact': 1, 'effects': [{'lesson': 1, 'effect': 'ends'}]}])
        consolidate.run(con, llm, log=quiet)
        self.assertIn('LESSON 1', llm.prompts[0], 'a reworded lesson must be offered as a candidate')

    def test_hook_shows_only_lessons_close_in_meaning(self):
        os.environ['HONE_HOME'] = tempfile.mkdtemp()
        try:
            con = store.connect()
            OPEN.append(con)
            lesson(con, 'Run the docker health check before testing uploads')
            lesson(con, 'Post the release notes today')
            embed.sync(con)
            self.assertEqual(run_hook('what should we have for lunch today'), '', 'sharing "today" is not a match')
            o = json.loads(run_hook('why are the docker uploads failing'))['hookSpecificOutput']['additionalContext']
            self.assertEqual(o.splitlines()[1:], ['- [L1] Run the docker health check before testing uploads'])
        finally:
            os.environ.pop('HONE_HOME')

    def test_merge_marks_an_earlier_use_in_the_same_session_violated(self):
        con = fresh()
        obs(con, 'B1', 'pin node version', '2026-01-01')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'Pin the node version'}]), log=quiet)
        use(con, 'S1', 1, '2026-01-02T10:00:00.000000Z')
        sources.add_observation(con, 'test', 'B2', 'gotcha', 'node version drifted, pin it', ts='2026-01-02T23:00:00Z',
                                session='S1')     # the same mistake later in S1, written as a lesson of its own
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'Pin node version always'}]), log=quiet)
        llm = lambda p: (json.dumps({'pairs': [{'pair': 1, 'same': True, 'merged': 'Always pin the node version'}]}), 0)
        self.assertEqual(dedup.run(con, llm, min_sim=0.9, log=quiet)['merged'], 1)
        self.assertEqual(tuple(con.execute('SELECT outcome, outcome_model FROM lesson_uses').fetchone()),
                         ('violated', 'signal'))


def repo(root, name):
    """An empty git repository folder (just its .git directory) under root."""
    os.makedirs(os.path.join(root, name, '.git', 'worktrees'))
    return os.path.join(root, name)


class ProjectsTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        os.environ['HONE_HOME'] = self.home
        os.environ['CLAUDE_CONFIG_DIR'] = tempfile.mkdtemp()
        self.root = tempfile.mkdtemp()

    def tearDown(self):
        os.environ.pop('HONE_HOME', None)
        os.environ.pop('CLAUDE_CONFIG_DIR', None)

    def test_a_project_is_the_git_repository_a_worktree_counts_as_its_main_one(self):
        main = repo(self.root, 'sor-phoenix')
        os.makedirs(os.path.join(main, 'backend', 'src'))
        self.assertEqual(projects.of(os.path.join(main, 'backend', 'src')), 'sor-phoenix')
        gitdir = os.path.join(main, '.git', 'worktrees', 'feat')
        os.makedirs(gitdir)
        with open(os.path.join(gitdir, 'commondir'), 'w') as f:
            f.write('../..\n')
        wt = os.path.join(self.root, 'nb', 'feat')
        os.makedirs(wt)
        with open(os.path.join(wt, '.git'), 'w') as f:
            f.write('gitdir: %s\n' % gitdir)
        self.assertEqual(projects.of(wt), 'sor-phoenix')
        self.assertIsNone(projects.of(self.root), 'outside any repository')
        self.assertEqual(projects.of('/gone/Phoneix SOR/sor-phoenix'), 'sor-phoenix', 'a moved folder: its last name')
        self.assertIsNone(projects.of(None))

    def test_sorting_maps_names_keeps_unknown_and_resorts_a_rewrite(self):
        con = fresh()
        lesson(con, 'Scope eval tables by run', applies='project', project='sor-phoenix')
        for text in ('Rebase before pushing a shared branch', 'SqlGuard must reject OR scoping', 'Ask Dana first'):
            lesson(con, text, applies=None)
        model = Scripted(Raw(lessons=[{'id': 2, 'applies': 'general'},
                                      {'id': 3, 'applies': 'project', 'project': 'SOR-Phoenix'},
                                      {'id': 4, 'applies': 'project', 'project': 'unknown'},
                                      {'id': 99, 'applies': 'general'}, {'id': 1, 'applies': 'maybe'}]))
        s = projects.run(con, model, log=quiet)
        self.assertEqual((s['status'], s['sorted'], s['general'], s['project'], s['llm_calls']), ('ok', 3, 1, 2, 1))
        self.assertIn('Known projects: sor-phoenix.', model.prompts[0])
        self.assertNotIn('LESSON 1:', model.prompts[0], 'only unsorted lessons are asked about')
        got = [tuple(r) for r in con.execute('SELECT id, applies, project FROM lessons ORDER BY id')]
        self.assertEqual(got, [(1, 'project', 'sor-phoenix'), (2, 'general', None), (3, 'project', 'sor-phoenix'),
                               (4, 'project', None)])
        con.execute("UPDATE lessons SET proof_count = 2 WHERE id = 3")
        self.assertEqual(con.execute('SELECT applies FROM lessons WHERE id = 3').fetchone()[0], 'project')
        con.execute("UPDATE lessons SET text = 'SqlGuard must reject OR and UNION scoping' WHERE id = 3")
        self.assertIsNone(con.execute('SELECT applies FROM lessons WHERE id = 3').fetchone()[0], 'rewritten: sort again')
        bad = projects.run(con, Scripted(Raw(lessons=[{'id': 3, 'applies': 'both'}])), log=quiet)
        self.assertEqual((bad['status'], bad['sorted']), ('failed', 0), 'no usable answer: stop, do not loop')

    def test_runner_sorts_once_consolidation_is_done(self):
        con = fresh()
        lesson(con, 'Rebase before pushing a shared branch', applies=None)
        cfg = dict(runner.DEFAULTS, import_recall=False, hours='')
        out = runner.tick(con, cfg, lambda: {'session': 0, 'weekly': 0},
                          Scripted(Raw(lessons=[{'id': 1, 'applies': 'general'}])), Scripted(), log=quiet)
        self.assertTrue(out.startswith('done'), out)
        self.assertEqual(con.execute('SELECT applies FROM lessons').fetchone()[0], 'general')

    def test_hook_keeps_memory_per_project_and_labels_what_it_borrows(self):
        con = store.connect()
        OPEN.append(con)
        lesson(con, 'Run the docker compose health check before testing uploads')
        lesson(con, 'Scope phoenix eval tables by pipeline run', applies='project', project='sor-phoenix')
        lesson(con, 'Filter graph queries by tenant for phoenix eval', applies='project', project='ekg-sirion')
        sor, ekg = repo(self.root, 'sor-phoenix'), repo(self.root, 'ekg-sirion')
        ask = 'phoenix eval tables leak across runs'
        lines = lambda out: json.loads(out)['hookSpecificOutput']['additionalContext'].splitlines()[1:]
        self.assertEqual(lines(run_hook(ask, 'S1', cwd=sor)),
                         ['- [L2, this project] Scope phoenix eval tables by pipeline run'],
                         "ekg-sirion's lesson shares two words: not enough for another project's")
        self.assertEqual(lines(run_hook(ask, 'S2', cwd=ekg)),
                         ['- [L2, from sor-phoenix: check it fits here] Scope phoenix eval tables by pipeline run',
                          '- [L3, this project] Filter graph queries by tenant for phoenix eval'])
        self.assertEqual(lines(run_hook('why are the docker uploads failing', 'S3', cwd=sor)),
                         ['- [L1] Run the docker compose health check before testing uploads'], 'general: no label')
        con.execute("INSERT INTO promotions (lesson_id, form, payload, status, created) VALUES (?, 'note', ?, ?, 'x')",
                    (2, json.dumps({'text': 'Phoenix tables are per run'}), promote.LIVE[0]))
        con.execute("INSERT INTO promotions (lesson_id, form, payload, status, created) VALUES (?, 'note', ?, ?, 'x')",
                    (1, json.dumps({'text': 'Check docker health first'}), promote.LIVE[0]))

        def notes(cwd):
            out = io.StringIO()
            hook.main(io.StringIO(json.dumps({'session_id': 'S9', 'cwd': cwd})), out, event='session')
            return json.loads(out.getvalue())['hookSpecificOutput']['additionalContext'].splitlines()[1:]
        self.assertEqual(notes(sor), ['- Phoenix tables are per run', '- Check docker health first'])
        self.assertEqual(notes(ekg), ['- Check docker health first'], "another project's note stays out")


if __name__ == '__main__':
    unittest.main()
