"""Retrieval tests: ranking, temporal buckets, staleness, degradation."""

from __future__ import annotations

import pytest
from conftest import keyword_vector

import retrieval
import storage
from retrieval import RetrievalIndex, _bucket
from shared import llm


@pytest.fixture()
def corpus_db(tmp_path, fake_embed):
    """A seeded corpus: two ordered lectures, one document, keyword vectors."""
    path = tmp_path / 'vital.db'
    storage.bootstrap(path)
    conn = storage.connect(path)

    def add(lecture_id, title, module_index, session_index, source_type, snippets):
        storage.insert_lecture_with_snippets(
            conn,
            lecture_id=lecture_id,
            title=title,
            module_name=f'Module {module_index}' if module_index is not None else None,
            module_index=module_index,
            session_index=session_index,
            viewer_url=None,
            panopto_session_id=None,
            source_type=source_type,
            snippets=snippets,
            vectors=[keyword_vector(s['text']) for s in snippets],
            embed_model=llm.embed_model_name(),
        )

    add('lec1', 'Photosynthesis', 1, 1, 'video', [
        {'start_ms': 10_000, 'end_ms': 15_000, 'text': 'photosynthesis converts light into chemical energy'},
        {'start_ms': 600_000, 'end_ms': 605_000, 'text': 'the calvin cycle fixes carbon dioxide'},
    ])
    add('lec2', 'Respiration', 2, 1, 'video', [
        {'start_ms': 5_000, 'end_ms': 9_000, 'text': 'respiration releases energy from glucose'},
    ])
    add('doc1', 'Course Notes', None, None, 'document', [
        {'start_ms': None, 'end_ms': None, 'text': 'photosynthesis notes part one with extra detail'},
        {'start_ms': None, 'end_ms': None, 'text': 'photosynthesis notes part two with more detail'},
        {'start_ms': None, 'end_ms': None, 'text': 'photosynthesis notes part three concluding detail'},
    ])
    conn.close()
    return path


@pytest.fixture()
def index(corpus_db):
    # A fresh index per test: the module-level singleton cache would leak
    # tmp-path state across tests.
    return RetrievalIndex(corpus_db)


def test_ranking_prefers_matching_content(index):
    results = index.search('tell me about photosynthesis', top_k=2)
    assert results
    assert 'photosynthesis' in results[0]['text']


def test_documents_with_null_module_index_do_not_break_retrieval(index):
    # Documents have no module_index; ordering must tolerate None instead of
    # raising, or every query would return zero evidence while any document
    # is indexed.
    results = index.search(
        'photosynthesis', current_lecture_id='lec2', current_ms=6_000
    )
    assert results
    assert any(r['source_type'] == 'document' for r in results)
    assert all(r['bucket'] == 'unknown' for r in results if r['source_type'] == 'document')


def test_all_document_chunks_are_retrievable(index):
    # Untimed document chunks are deduplicated by snippet, not by
    # (lecture, start_ms=None), so they are not collapsed into one.
    results = index.search('photosynthesis notes detail', top_k=5)
    doc_hits = [r for r in results if r['lecture_id'] == 'doc1']
    assert len(doc_hits) == 3


@pytest.mark.parametrize(
    ('snippet', 'current_lecture', 'current_order', 'current_ms', 'expected'),
    [
        # Same lecture: playhead-relative windows.
        ({'lecture_id': 'L', 'start_ms': 1_000, 'module_index': 1, 'session_index': 1},
         'L', (1, 1), 100_000, 'past'),
        ({'lecture_id': 'L', 'start_ms': 90_000, 'module_index': 1, 'session_index': 1},
         'L', (1, 1), 100_000, 'near'),
        ({'lecture_id': 'L', 'start_ms': 500_000, 'module_index': 1, 'session_index': 1},
         'L', (1, 1), 100_000, 'future'),
        # Same lecture, no playhead: near.
        ({'lecture_id': 'L', 'start_ms': 1_000, 'module_index': 1, 'session_index': 1},
         'L', (1, 1), None, 'near'),
        # Cross-lecture by course order.
        ({'lecture_id': 'M', 'start_ms': 0, 'module_index': 1, 'session_index': 1},
         'L', (2, 1), 0, 'past'),
        ({'lecture_id': 'M', 'start_ms': 0, 'module_index': 3, 'session_index': 1},
         'L', (2, 1), 0, 'future'),
        # Documents (no order) are unknown, never future-penalized.
        ({'lecture_id': 'D', 'start_ms': None, 'module_index': None, 'session_index': None},
         'L', (2, 1), 0, 'unknown'),
        # Current lecture itself unordered: cross-lecture bucketing off, deterministically.
        ({'lecture_id': 'M', 'start_ms': 0, 'module_index': 1, 'session_index': 1},
         'L', None, 0, 'unknown'),
    ],
)
def test_bucket_table(snippet, current_lecture, current_order, current_ms, expected):
    assert _bucket(snippet, current_lecture, current_order, current_ms) == expected


def test_new_content_visible_without_restart(index, corpus_db):
    # Content added by the admin is visible to the tutor without a process
    # restart.
    assert not any('mitosis' in r['text'] for r in index.search('mitosis dividing cells'))
    conn = storage.connect(corpus_db)
    storage.insert_lecture_with_snippets(
        conn,
        lecture_id='lec3',
        title='Mitosis',
        module_name='Module 3',
        module_index=3,
        session_index=1,
        viewer_url=None,
        panopto_session_id=None,
        source_type='video',
        snippets=[{'start_ms': 0, 'end_ms': 1000, 'text': 'mitosis is how cells divide'}],
        vectors=[keyword_vector('mitosis is how cells divide')],
        embed_model=llm.embed_model_name(),
    )
    conn.close()
    results = index.search('mitosis dividing cells')
    assert any('mitosis' in r['text'] for r in results)


def test_invalidate_forces_reload(index):
    index._ensure_fresh()
    index.invalidate()
    assert index._loaded_version is None
    assert index.search('photosynthesis')


def test_punctuation_heavy_query_does_not_crash_fts(index):
    # FTS5 MATCH treats ? ( ) ' as syntax; raw student text must not 500.
    results = index.search("what's photosynthesis? (I'm confused!)")
    assert results


def test_empty_corpus_returns_no_results(tmp_path, fake_embed):
    path = tmp_path / 'empty.db'
    storage.bootstrap(path)
    assert RetrievalIndex(path).search('anything') == []


def test_mismatched_embed_model_rows_are_excluded(corpus_db, fake_embed):
    # Guards the silent-garbage failure mode: vectors from a different
    # embedding model must not be cosine-compared against current queries.
    conn = storage.connect(corpus_db)
    storage.insert_lecture_with_snippets(
        conn,
        lecture_id='old-model',
        title='Old Model Lecture',
        module_name=None,
        module_index=None,
        session_index=None,
        viewer_url=None,
        panopto_session_id=None,
        source_type='video',
        snippets=[{'start_ms': 0, 'end_ms': 1, 'text': 'photosynthesis legacy vector'}],
        vectors=[[0.1] * 8],
        embed_model='some-old-model',
    )
    conn.close()
    results = RetrievalIndex(corpus_db).search('photosynthesis')
    assert all(r['lecture_id'] != 'old-model' for r in results)


def test_get_lecture_returns_metadata(index):
    lecture = index.get_lecture('lec1')
    assert lecture['title'] == 'Photosynthesis'
    assert index.get_lecture(None) is None
    assert index.get_lecture('nope') is None


def test_singleton_index_per_path(corpus_db):
    assert retrieval.get_index(corpus_db) is retrieval.get_index(corpus_db)
