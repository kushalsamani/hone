import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from hone import consolidate, retrieve, sources, stats, store  # noqa: E402
from hone.llm import LimitReached, extract_json  # noqa: E402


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


class Scripted:
    """Fake LLM: returns the queued replies in order and keeps every prompt it was sent."""

    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return json.dumps({'results': r}), 0.01


def quiet(*_):
    pass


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
        self.assertEqual(store.get_lesson(con, lesson['id'])['proof_count'], 2)

        obs(con, 'B3', 'Payments migration check now runs in CI, also run it before deploying billing', '2026-03-01')
        consolidate.run(con, Scripted([{'fact': 1, 'effects': [
            {'lesson': lesson['id'], 'effect': 'changes', 'new_text': 'Run the migration check before deploying payments or billing'}]}]),
            log=quiet)
        l = store.get_lesson(con, lesson['id'])
        self.assertEqual(l['text'], 'Run the migration check before deploying payments or billing')
        self.assertEqual(l['proof_count'], 3)
        self.assertEqual(l['last_seen'], '2026-03-01')
        self.assertEqual(con.execute("SELECT old_text FROM lesson_history WHERE effect='changes'").fetchone()[0],
                         'Run the migration check before deploying payments')

        obs(con, 'B4', 'Migration check removed: payments deploy now runs migrations itself', '2026-04-01')
        consolidate.run(con, Scripted([{'fact': 1, 'effects': [{'lesson': lesson['id'], 'effect': 'ends'}]}]), log=quiet)
        l = store.get_lesson(con, lesson['id'])
        self.assertEqual((l['status'], l['valid_to']), ('ended', '2026-04-01'))
        self.assertEqual(retrieve.lessons_for(con, 'deploy payments migration'), [])

    def test_same_as_fact_merges_within_a_batch(self):
        con = fresh()
        obs(con, 'B1', 'Always pin the node version', '2026-01-01')
        obs(con, 'B2', 'Node version drifted again, pin it', '2026-01-02')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'Pin the node version in every repo'},
                                       {'fact': 2, 'same_as_fact': 1}]), log=quiet)
        rows = con.execute('SELECT * FROM lessons').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['proof_count'], 2)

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
              prevention_rule TEXT, paths TEXT);
            CREATE TABLE feedback (id INTEGER PRIMARY KEY, ts TEXT, feedback TEXT, workstream TEXT, check_rule TEXT);
            CREATE TABLE decisions (id INTEGER PRIMARY KEY, ts TEXT, decision TEXT, rationale TEXT, workstream TEXT);
            INSERT INTO gotchas VALUES (1, '2026-01-01', 'title only', 's', 'r', 'f', '', 'a.py');
            INSERT INTO gotchas VALUES (2, '2026-01-02', 't', NULL, NULL, NULL, 'Check X before Y', NULL);
            INSERT INTO feedback VALUES (1, '2026-01-03', 'Too long', 'ws', 'Keep PR descriptions short');
        """)
        r.commit()
        r.close()
        con = fresh()
        self.assertEqual(sources.import_recall(con, db), {'gotcha': 2, 'feedback': 1})
        self.assertEqual(sources.import_recall(con, db), {'gotcha': 0, 'feedback': 0})
        texts = [x[0] for x in con.execute('SELECT text FROM observations ORDER BY ts')]
        self.assertEqual(texts, ['title only', 'Check X before Y', 'Keep PR descriptions short'])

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

    def test_extract_json(self):
        self.assertEqual(extract_json('Here:\n```json\n{"results": []}\n```'), {'results': []})
        self.assertIsNone(extract_json('nothing'))

    def test_stats_runs_on_empty_and_full(self):
        con = fresh()
        self.assertIn('observations: 0', stats.report(con))
        obs(con, 'B1', 'thing', '2026-01-01')
        consolidate.run(con, Scripted([{'fact': 1, 'new_lesson': 'do the thing'}]), log=quiet)
        self.assertIn('2026-01', stats.report(con))


if __name__ == '__main__':
    unittest.main()
