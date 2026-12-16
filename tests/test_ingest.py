"""Ingest round-trip tests with fake embedding/summary models."""

from __future__ import annotations

import pytest

import storage
from ingest import ingest_source
from shared import llm


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / 'vital.db'
    storage.bootstrap(path)
    return path


def _write_vtt(tmp_path, name='lecture.vtt'):
    f = tmp_path / name
    f.write_text(
        'WEBVTT\n\n'
        '00:00:01.000 --> 00:00:03.000\nPhotosynthesis converts light to energy.\n\n'
        '00:10:00.000 --> 00:10:05.000\nChlorophyll absorbs red and blue light.\n'
    )
    return f


def test_ingest_vtt_round_trip(db_path, tmp_path, fake_embed, fake_chat):
    lecture_id, count = ingest_source(
        db_path,
        title='Photosynthesis 101',
        file_path=_write_vtt(tmp_path),
        module_name='Module 1',
        module_index=1,
        session_index=1,
        viewer_url='https://example.org/viewer',
        panopto_session_id='pan-1',
    )
    assert count == 2
    conn = storage.connect(db_path)
    lecture = storage.get_lecture(conn, lecture_id)
    assert lecture['title'] == 'Photosynthesis 101'
    assert lecture['summary'] == 'canned summary'
    rows = conn.execute('SELECT * FROM snippets ORDER BY start_ms').fetchall()
    assert [r['start_ms'] for r in rows] == [1000, 600_000]
    assert all(r['embedding'] is not None for r in rows)
    assert all(r['embed_model'] == llm.embed_model_name() for r in rows)
    conn.close()


def test_ingest_survives_summary_failure(db_path, tmp_path, fake_embed, monkeypatch):
    # Degrade, don't crash: a lecture without a summary is still usable.
    def _boom(messages, **kwargs):
        raise llm.LLMError('summary model down')

    monkeypatch.setattr(llm, 'chat_text', _boom)
    lecture_id, count = ingest_source(
        db_path, title='No Summary', file_path=_write_vtt(tmp_path)
    )
    assert count == 2
    conn = storage.connect(db_path)
    assert storage.get_lecture(conn, lecture_id)['summary'] is None
    conn.close()


def test_ingest_embedding_failure_writes_nothing(db_path, tmp_path, monkeypatch):
    # Ingest is atomic: an embedding failure must not leave a phantom
    # lecture row with zero snippets.
    def _boom(texts):
        raise llm.LLMError('embedding down')

    monkeypatch.setattr(llm, 'embed_texts', _boom)
    with pytest.raises(llm.LLMError):
        ingest_source(db_path, title='Phantom', file_path=_write_vtt(tmp_path))
    conn = storage.connect(db_path)
    assert conn.execute('SELECT COUNT(*) AS n FROM lectures').fetchone()['n'] == 0
    conn.close()


def test_ingest_empty_file_raises_actionable_error(db_path, tmp_path, fake_embed):
    empty = tmp_path / 'empty.txt'
    empty.write_text('   \n')
    with pytest.raises(ValueError, match='No usable text'):
        ingest_source(db_path, title='Empty', file_path=empty)


def test_ingest_untimed_document(db_path, tmp_path, fake_embed, fake_chat):
    doc = tmp_path / 'notes.txt'
    doc.write_text(' '.join(f'Study fact number {i} about biology.' for i in range(40)))
    lecture_id, count = ingest_source(
        db_path, title='Notes', file_path=doc, source_type='document'
    )
    assert count >= 3
    conn = storage.connect(db_path)
    rows = conn.execute('SELECT start_ms FROM snippets').fetchall()
    assert all(r['start_ms'] is None for r in rows)
    conn.close()
