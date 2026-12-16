"""Hybrid retrieval over the snippet corpus: vector + keyword + temporal bias.

The corpus (float32 matrix + row metadata) is cached per process and refreshed
via `PRAGMA data_version`, which SQLite bumps whenever ANOTHER connection
commits - so content added by an admin in one worker process becomes
visible to student chats in every other worker without a restart. Exact
cosine via numpy is deliberate: at course scale (thousands of snippets) it is
sub-millisecond, and the interface hides the math so an ANN library can be
swapped in if the corpus ever outgrows it.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from pathlib import Path

import numpy as np

import storage
from shared import llm

log = logging.getLogger(__name__)

TOP_K = int(os.environ.get('RETRIEVAL_TOP_K', '5'))
NEAR_WINDOW_MS = int(os.environ.get('RETRIEVAL_NEAR_WINDOW_MS', '45000'))
PAST_BONUS = float(os.environ.get('RETRIEVAL_PAST_BONUS', '0.04'))
NEAR_BONUS = float(os.environ.get('RETRIEVAL_NEAR_BONUS', '0.02'))
FUTURE_PENALTY = float(os.environ.get('RETRIEVAL_FUTURE_PENALTY', '-0.02'))
FTS_WEIGHT = float(os.environ.get('RETRIEVAL_FTS_WEIGHT', '0.08'))

_indexes: dict[str, 'RetrievalIndex'] = {}
_indexes_lock = threading.Lock()


def get_index(db_path: str | Path) -> 'RetrievalIndex':
    """Process-wide singleton index per database path."""
    key = str(db_path)
    with _indexes_lock:
        if key not in _indexes:
            _indexes[key] = RetrievalIndex(db_path)
        return _indexes[key]


def _bucket(
    snippet: dict,
    current_lecture_id: str | None,
    current_order: tuple[int, int] | None,
    current_ms: int | None,
) -> str:
    """Place a snippet on the course timeline relative to the student's playhead.

    Documents and lectures without ordering metadata land in 'unknown' (no
    bias). Their module_index is NULL, so it must never reach int(); a
    TypeError here would be swallowed upstream as 'zero evidence'.
    """
    if current_lecture_id and snippet['lecture_id'] == current_lecture_id:
        start_ms = snippet['start_ms']
        if start_ms is None or current_ms is None:
            return 'near'
        if start_ms < current_ms - NEAR_WINDOW_MS:
            return 'past'
        if start_ms <= current_ms + NEAR_WINDOW_MS:
            return 'near'
        return 'future'
    if current_order is None or snippet['module_index'] is None:
        return 'unknown'
    snippet_order = (snippet['module_index'], snippet['session_index'] or 0)
    return 'past' if snippet_order <= current_order else 'future'


def _bucket_bonus(bucket: str) -> float:
    if bucket == 'past':
        return PAST_BONUS
    if bucket == 'near':
        return NEAR_BONUS
    if bucket == 'future':
        return FUTURE_PENALTY
    return 0.0


class RetrievalIndex:
    """Cached corpus + hybrid search for one database file."""

    def __init__(self, db_path: str | Path):
        self._db_path = db_path
        self._lock = threading.RLock()
        # Dedicated connection kept only for data_version polling; it never
        # holds a transaction, so it always sees other connections' commits.
        self._poll_conn = storage.connect(db_path)
        self._loaded_version: int | None = None
        self._matrix: np.ndarray | None = None
        self._rows: list[dict] = []
        self.lectures: dict[str, dict] = {}

    def invalidate(self) -> None:
        """Force a reload on next use (same-process immediacy after ingest)."""
        with self._lock:
            self._loaded_version = None

    def _data_version(self) -> int:
        return int(self._poll_conn.execute('PRAGMA data_version').fetchone()[0])

    def _ensure_fresh(self) -> None:
        with self._lock:
            version = self._data_version()
            if self._matrix is not None and version == self._loaded_version:
                return
            self._reload()
            self._loaded_version = self._data_version()

    def _reload(self) -> None:
        conn = storage.connect(self._db_path)
        try:
            self.lectures = {
                r['id']: dict(r) for r in conn.execute('SELECT * FROM lectures')
            }
            rows = conn.execute(
                'SELECT id, lecture_id, start_ms, end_ms, text, embedding, embed_model'
                ' FROM snippets WHERE embedding IS NOT NULL'
            ).fetchall()
        finally:
            conn.close()

        current_model = llm.embed_model_name()
        kept, vectors, skipped = [], [], 0
        for r in rows:
            if r['embed_model'] != current_model:
                skipped += 1
                continue
            lecture = self.lectures.get(r['lecture_id'], {})
            kept.append({
                'snippet_id': r['id'],
                'lecture_id': r['lecture_id'],
                'start_ms': r['start_ms'],
                'end_ms': r['end_ms'],
                'text': r['text'],
                'lecture_title': lecture.get('title'),
                'module_name': lecture.get('module_name'),
                'module_index': lecture.get('module_index'),
                'session_index': lecture.get('session_index'),
                'source_type': lecture.get('source_type'),
            })
            vectors.append(storage.unpack_vector(r['embedding']))
        if skipped:
            log.warning(
                f'{skipped} snippets embedded with a different model than {current_model!r} '
                'were excluded from retrieval - re-ingest that content to restore it.'
            )
        self._rows = kept
        if kept:
            matrix = np.vstack(vectors).astype(np.float32)
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            self._matrix = matrix / norms
        else:
            self._matrix = np.zeros((0, 1), dtype=np.float32)
        log.info(f'Retrieval corpus loaded: {len(kept)} snippets, {len(self.lectures)} lectures')

    def _fts_boosts(self, query: str) -> dict[int, float]:
        """Keyword-recall boosts by snippet id, from FTS5 bm25 ranks.

        Student text is tokenized and OR-joined because raw punctuation
        ("what's this?") is a syntax error in FTS5 MATCH queries. Degrades to
        no boost on any FTS failure.
        """
        tokens = re.findall(r'\w+', query)
        if not tokens:
            return {}
        match_query = ' OR '.join(tokens)
        conn = storage.connect(self._db_path)
        try:
            rows = conn.execute(
                'SELECT rowid, bm25(snippets_fts) AS rank FROM snippets_fts'
                ' WHERE snippets_fts MATCH ? ORDER BY rank LIMIT 50',
                (match_query,),
            ).fetchall()
        except sqlite3.OperationalError as e:
            log.warning(f'FTS query failed ({e}); falling back to vector-only ranking')
            return {}
        finally:
            conn.close()
        if not rows:
            return {}
        # bm25 is <= 0 with more-negative = better; normalize so the best
        # match gets the full weight and weaker matches decay toward zero.
        best = min(r['rank'] for r in rows) or -1.0
        return {r['rowid']: FTS_WEIGHT * (r['rank'] / best) for r in rows}

    def get_lecture(self, lecture_id: str | None) -> dict | None:
        """Lecture metadata (including its ingest-time summary), fresh."""
        if not lecture_id:
            return None
        self._ensure_fresh()
        return self.lectures.get(lecture_id)

    def search(
        self,
        query: str,
        *,
        current_lecture_id: str | None = None,
        current_ms: int | None = None,
        top_k: int | None = None,
    ) -> list[dict]:
        """Hybrid search returning scored, temporally-bucketed snippets.

        Returns up to top_k dicts sorted by blended score, each carrying
        snippet/lecture metadata, `score_raw` (cosine), `score` (blended),
        and `bucket` (past/near/future/unknown relative to the playhead).
        """
        self._ensure_fresh()
        with self._lock:
            matrix, rows = self._matrix, self._rows
        if matrix is None or not rows:
            return []

        query_vec = np.asarray(llm.embed_texts([query])[0], dtype=np.float32)
        if query_vec.shape[0] != matrix.shape[1]:
            log.error(
                f'Query embedding dim {query_vec.shape[0]} != corpus dim {matrix.shape[1]} '
                '- embedding model changed without re-ingest; returning no evidence.'
            )
            return []
        norm = np.linalg.norm(query_vec) or 1.0
        cosines = matrix @ (query_vec / norm)

        boosts = self._fts_boosts(query)

        current_order = None
        current = self.lectures.get(current_lecture_id) if current_lecture_id else None
        if current and current.get('module_index') is not None:
            current_order = (current['module_index'], current.get('session_index') or 0)

        scored = []
        for cosine, row in zip(cosines, rows):
            bucket = _bucket(row, current_lecture_id, current_order, current_ms)
            score = float(cosine) + _bucket_bonus(bucket) + boosts.get(row['snippet_id'], 0.0)
            scored.append({**row, 'score_raw': round(float(cosine), 4),
                           'score': round(score, 4), 'bucket': bucket})
        scored.sort(key=lambda s: s['score'], reverse=True)
        return scored[:top_k or TOP_K]
