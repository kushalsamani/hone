"""Retrieval: the few lessons worth putting in front of an agent for this task, within a token budget.

Two ranked lists are fused by reciprocal rank (k=60): a BM25 keyword match on the task and paths, and the
best-supported lessons in the current scope. Fused scores are then nudged by recency and by how many observations
back the lesson, raised for the project being worked in and lowered for another project's (hone/projects.py), and
lessons are added in order until the budget is spent.
"""
from datetime import date

from . import embed, projects
from .store import day, fts_query

RRF_K = 60
RECENCY_WINDOW_DAYS = 365
RECENCY_ALPHA = 0.2
PROOF_ALPHA = 0.1
PROOF_CAP = 10
SCOPE_BOOST = 1.2
HERE_BOOST = 1.2                  # a lesson of the project being worked in
ELSEWHERE = 0.8                   # another project's lesson


def rrf(*ranked_lists):
    scores = {}
    for ids in ranked_lists:
        for rank, i in enumerate(ids, 1):
            scores[i] = scores.get(i, 0.0) + 1.0 / (RRF_K + rank)
    return scores


def recency(last_seen, today=None):
    try:
        d = date.fromisoformat(day(last_seen))
    except ValueError:
        return 0.5
    age = ((today or date.today()) - d).days
    return max(0.1, 1.0 - max(age, 0) / RECENCY_WINDOW_DAYS)


def tokens(text):
    return len(text) // 4 + 8


def lessons_for(con, task='', paths=(), scope=None, budget=1000, depth=50, today=None, here=None):
    keyword, strong = [], []
    q = fts_query(' '.join([task or ''] + list(paths or ())))
    if q:
        keyword = [r[0] for r in con.execute(
            "SELECT l.id FROM lessons_fts f JOIN lessons l ON l.id = f.rowid "
            "WHERE lessons_fts MATCH ? AND l.status = 'active' ORDER BY bm25(lessons_fts) LIMIT ?", (q, depth))]
    if scope:
        strong = [r[0] for r in con.execute(
            "SELECT id FROM lessons WHERE status = 'active' AND scope = ? "
            "ORDER BY proof_count DESC, last_seen DESC LIMIT ?", (scope, depth))]
    meaning = []
    text = ' '.join([task or ''] + list(paths or ())).strip()
    if text and embed.available():
        meaning = embed.search_many(con, embed.encode([text]), k=depth)[0]
    if not keyword and not strong and not meaning:
        strong = [r[0] for r in con.execute(
            "SELECT id FROM lessons WHERE status = 'active' ORDER BY proof_count DESC, last_seen DESC LIMIT ?",
            (depth,))]
    fused = rrf(keyword, strong, meaning)
    if not fused:
        return []
    marks = ','.join('?' * len(fused))
    rows = con.execute('SELECT * FROM lessons WHERE id IN (%s)' % marks, list(fused)).fetchall()
    scored = []
    for r in rows:
        s = fused[r['id']]
        s *= 1 + RECENCY_ALPHA * (recency(r['last_seen'], today) - 0.5)
        s *= 1 + PROOF_ALPHA * (min(r['proof_count'], PROOF_CAP) / PROOF_CAP - 0.5)
        if scope and r['scope'] == scope:
            s *= SCOPE_BOOST
        if projects.elsewhere(r, here):
            s *= ELSEWHERE
        elif r['applies'] == 'project':
            s *= HERE_BOOST
        scored.append((s, r))
    scored.sort(key=lambda x: (-x[0], x[1]['id']))
    out, used = [], 0
    for s, r in scored:
        cost = tokens(r['text'])
        if used + cost > budget:
            continue
        used += cost
        out.append(r)
    return out


def render(rows, here=None):
    return '\n'.join('- [L%d x%d%s] %s' % (r['id'], r['proof_count'], projects.label(r, here), r['text'])
                     for r in rows)
