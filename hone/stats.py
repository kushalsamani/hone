"""Baseline and learning-curve numbers. The one to watch is the repeat rate: of the mistakes recorded each month,
how many were already known lessons. If the agent is learning, it falls."""


def report(con):
    q = lambda sql, *a: con.execute(sql, a).fetchall()
    one = lambda sql, *a: con.execute(sql, a).fetchone()[0]
    out = []
    total = one('SELECT COUNT(*) FROM observations')
    pend = one('SELECT COUNT(*) FROM observations WHERE consolidated_at IS NULL')
    out.append('observations: %d (%d pending consolidation)' % (total, pend))
    for r in q('SELECT source, kind, COUNT(*) n FROM observations GROUP BY 1, 2 ORDER BY 3 DESC'):
        out.append('  %-10s %-10s %6d' % (r['source'], r['kind'], r['n']))
    out.append('lessons: ' + ', '.join('%s %d' % (r['status'], r['n'])
                                       for r in q('SELECT status, COUNT(*) n FROM lessons GROUP BY 1 ORDER BY 2 DESC'))
               or 'lessons: none yet')
    done = total - pend
    made = one("SELECT COUNT(*) FROM lesson_sources WHERE effect = 'created'")
    if done:
        out.append('compression: %d consolidated observations -> %d lessons created (%.1fx)'
                   % (done, made, done / made if made else 0))
    out.append('proof: ' + ', '.join('%s %d' % (r['b'], r['n']) for r in q(
        "SELECT CASE WHEN proof_count >= 5 THEN '5+' ELSE CAST(proof_count AS TEXT) END b, COUNT(*) n "
        "FROM lessons WHERE status = 'active' GROUP BY 1 ORDER BY 1")))
    rows = q("SELECT substr(o.ts, 1, 7) m, COUNT(*) n, SUM(EXISTS (SELECT 1 FROM lesson_sources s WHERE "
             "s.observation_id = o.id AND s.effect IN ('repeats', 'changes', 'linked'))) rep "
             "FROM observations o WHERE o.kind = 'gotcha' AND o.consolidated_at IS NOT NULL GROUP BY 1 ORDER BY 1")
    if rows:
        out.append('repeat rate (gotchas that matched an existing lesson), by month:')
        for r in rows:
            out.append('  %s  %4d gotchas  %4d repeats  %5.1f%%' % (r['m'], r['n'], r['rep'], 100.0 * r['rep'] / r['n']))
    shown = one('SELECT COUNT(*) FROM lesson_uses WHERE lesson_id IS NOT NULL')
    if shown:
        out.append('lessons shown: %d times in %d sessions; outcomes: %s' % (
            shown, one('SELECT COUNT(DISTINCT session_id) FROM lesson_uses WHERE lesson_id IS NOT NULL'), ', '.join(
                '%s %d' % (r['o'], r['n']) for r in q("SELECT COALESCE(outcome, 'not judged yet') o, COUNT(*) n "
                                                       "FROM lesson_uses WHERE lesson_id IS NOT NULL "
                                                       "GROUP BY 1 ORDER BY 2 DESC, 1"))))
        out.append('most shown (shown / followed / ignored / violated / not applicable):')
        for r in q("SELECT lesson_id, COUNT(*) n, SUM(outcome IS 'followed') f, SUM(outcome IS 'ignored') i, "
                   "SUM(outcome IS 'violated') v, SUM(outcome IS 'not_applicable') na FROM lesson_uses "
                   "WHERE lesson_id IS NOT NULL GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 10"):
            out.append('  L%-5d %4d %4d %4d %4d %4d' % (r['lesson_id'], r['n'], r['f'], r['i'], r['v'], r['na']))
    days = q("SELECT substr(started, 1, 10) d, COUNT(*) runs, SUM(observations) obs, SUM(llm_calls) calls, "
             "SUM(cost_usd) cost, SUM((julianday(ended) - julianday(started)) * 1440) mins, "
             "SUM(MAX(COALESCE(session_end, session_start) - session_start, 0)) sess, "
             "MAX(weekly_end) - MIN(weekly_start) wk FROM runs WHERE kind = 'run' AND ended IS NOT NULL "
             "AND status NOT LIKE 'rolled back%' GROUP BY 1 ORDER BY 1 DESC LIMIT 14")
    if days:
        out.append('cost of learning per day (UTC days; usage points include your own work in the same window):')
        out.append('  day         runs   obs  calls  minutes  session pts  week pts  $ reported')
        for r in days:
            out.append('  %s  %4d  %4d  %5d  %7.0f  %11s  %8s  %10.2f' % (
                r['d'], r['runs'], r['obs'] or 0, r['calls'] or 0, r['mins'] or 0, r['sess'] if r['sess'] is not None
                else '?', r['wk'] if r['wk'] is not None else '?', r['cost'] or 0))
    promos = q('SELECT form, status, COUNT(*) n FROM promotions GROUP BY 1, 2 ORDER BY 1, 2')
    if promos:
        out.append('promotions: ' + ', '.join('%s %s %d' % (r['form'], r['status'], r['n']) for r in promos))
    calls, cost = con.execute("SELECT COALESCE(SUM(llm_calls), 0), COALESCE(SUM(cost_usd), 0) FROM runs").fetchone()
    out.append('LLM spend (consolidation, audits, outcomes, reviews): %d calls, $%.2f reported' % (calls, cost))
    return '\n'.join(out)
