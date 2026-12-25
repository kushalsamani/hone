"""Optional local embeddings: match lessons by meaning, not only by shared words.

Active only when numpy and fastembed import, which is true when hone runs from its own environment
(~/.hone/venv, made by scripts/install-embeddings.sh). Otherwise every caller falls back to keywords alone.
The model runs on the CPU; after a one-time download it needs no network and sends nothing anywhere.
"""
import os

from .store import home

MODEL = os.environ.get('HONE_EMBED_MODEL', 'BAAI/bge-small-en-v1.5')
MIN_SIM = 0.6          # cosine floor for a meaning match; tune after measuring

_model = None
_encoder = None        # tests set this to a fake: list[str] -> numpy array


def available():
    if _encoder is not None:
        return True
    if os.environ.get('HONE_EMBED', '1') == '0':
        return False
    try:
        import fastembed  # noqa: F401
        import numpy  # noqa: F401
        return True
    except ImportError:
        return False


def encode(texts):
    """Unit-length float32 vectors, one row per text."""
    import numpy as np
    global _model
    if _encoder is not None:
        vecs = np.asarray(_encoder(list(texts)), dtype=np.float32)
    else:
        if _model is None:
            from fastembed import TextEmbedding
            _model = TextEmbedding(MODEL, cache_dir=os.path.join(home(), 'models'))
        vecs = np.asarray(list(_model.embed(list(texts))), dtype=np.float32)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return vecs / norms


def sync(con):
    """Embed every lesson that has no vector yet (new lessons, and rewritten ones whose vector was dropped)."""
    if not available():
        return 0
    rows = con.execute('SELECT l.id, l.text FROM lessons l LEFT JOIN lesson_vectors v ON v.lesson_id = l.id '
                       'WHERE v.lesson_id IS NULL').fetchall()
    for start in range(0, len(rows), 256):
        part = rows[start:start + 256]
        vecs = encode([r['text'] for r in part])
        con.executemany('INSERT OR REPLACE INTO lesson_vectors (lesson_id, model, vec) VALUES (?,?,?)',
                        [(r['id'], MODEL, v.tobytes()) for r, v in zip(part, vecs)])
    return len(rows)


def search_many(con, qvecs, k=10, min_sim=MIN_SIM, scores=False):
    """For each query vector, the ids of the k most similar active lessons above min_sim, best first
    (with scores=True, (id, similarity) pairs)."""
    import numpy as np
    rows = con.execute("SELECT v.lesson_id, v.vec FROM lesson_vectors v JOIN lessons l ON l.id = v.lesson_id "
                       "WHERE l.status = 'active' AND v.model = ?", (MODEL,)).fetchall()
    if not rows:
        return [[] for _ in range(len(qvecs))]
    ids = [r[0] for r in rows]
    mat = np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
    out = []
    for sims in np.asarray(qvecs, dtype=np.float32) @ mat.T:
        order = np.argsort(-sims)[:k]
        out.append([(ids[i], float(sims[i])) if scores else ids[i] for i in order if sims[i] >= min_sim])
    return out
