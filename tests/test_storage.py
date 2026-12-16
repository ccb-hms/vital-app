"""Storage layer tests: bootstrap, URIs, cascade delete, FTS, chat turns."""

from __future__ import annotations

import json

import pytest

import storage


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / 'nested' / 'dir' / 'vital.db'
    storage.bootstrap(path)
    conn = storage.connect(path)
    yield conn
    conn.close()


def _insert_sample_lecture(conn, lecture_id='lec1', n_snippets=3):
    snippets = [
        {'start_ms': i * 1000, 'end_ms': i * 1000 + 900, 'text': f'snippet {i} about photosynthesis'}
        for i in range(n_snippets)
    ]
    vectors = [[float(i), 1.0, 0.5] for i in range(n_snippets)]
    storage.insert_lecture_with_snippets(
        conn,
        lecture_id=lecture_id,
        title='Lecture One',
        module_name='Module 1',
        module_index=1,
        session_index=1,
        viewer_url='https://example.org/v',
        panopto_session_id='abc-123',
        source_type='video',
        snippets=snippets,
        vectors=vectors,
        embed_model='test-embed',
    )


def test_bootstrap_creates_missing_directories_and_schema(db):
    # A fresh deployment creates the database instead of failing.
    tables = {r['name'] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'lectures', 'snippets', 'conversations', 'chat_turns'} <= tables


def test_bootstrap_is_idempotent(tmp_path):
    path = tmp_path / 'vital.db'
    storage.bootstrap(path)
    storage.bootstrap(path)
    conn = storage.connect(path)
    assert conn.execute('SELECT COUNT(*) AS n FROM lectures').fetchone()['n'] == 0
    conn.close()


def test_sqlite_uri_round_trip(tmp_path):
    # Some hosts hand out storage locations as sqlite: URIs; they must open
    # like plain paths rather than being treated as filesystem paths.
    path = tmp_path / 'vital.db'
    storage.bootstrap(path)
    uri = f'sqlite:///{path}'
    conn = storage.connect(uri)
    _insert_sample_lecture(conn)
    assert storage.snippet_count(conn, 'lec1') == 3
    conn.close()


def test_delete_lecture_leaves_no_orphans(db):
    # foreign_keys is enabled per connection, so deleting a lecture removes
    # its snippets and embeddings instead of orphaning them.
    _insert_sample_lecture(db)
    assert storage.snippet_count(db, 'lec1') == 3
    storage.delete_lecture(db, 'lec1')
    assert storage.snippet_count(db, 'lec1') == 0
    assert db.execute('SELECT COUNT(*) AS n FROM snippets').fetchone()['n'] == 0
    fts_hits = db.execute(
        "SELECT COUNT(*) AS n FROM snippets_fts WHERE snippets_fts MATCH 'photosynthesis'"
    ).fetchone()['n']
    assert fts_hits == 0


def test_fts_matches_ingested_text(db):
    _insert_sample_lecture(db)
    hits = db.execute(
        "SELECT rowid FROM snippets_fts WHERE snippets_fts MATCH 'photosynthesis'"
    ).fetchall()
    assert len(hits) == 3


def test_snippet_vector_mismatch_raises_and_writes_nothing(db):
    with pytest.raises(ValueError, match='vectors'):
        storage.insert_lecture_with_snippets(
            db,
            lecture_id='bad',
            title='Bad',
            module_name=None,
            module_index=None,
            session_index=None,
            viewer_url=None,
            panopto_session_id=None,
            source_type='video',
            snippets=[{'start_ms': None, 'end_ms': None, 'text': 'a'}],
            vectors=[],
            embed_model='test-embed',
        )
    assert storage.get_lecture(db, 'bad') is None


def test_bootstrap_migrates_missing_columns(tmp_path):
    # Deployments bootstrapped before quiz_times_ms existed must gain it on
    # the next boot (CREATE IF NOT EXISTS skips existing tables).
    path = tmp_path / 'vital.db'
    storage.bootstrap(path)
    conn = storage.connect(path)
    conn.execute('ALTER TABLE lectures DROP COLUMN quiz_times_ms')
    conn.commit()
    conn.close()
    storage.bootstrap(path)
    conn = storage.connect(path)
    columns = {r['name'] for r in conn.execute('PRAGMA table_info(lectures)')}
    conn.close()
    assert 'quiz_times_ms' in columns


def test_quiz_times_round_trip(db):
    storage.insert_lecture_with_snippets(
        db,
        lecture_id='ql',
        title='Quizzed',
        module_name=None,
        module_index=None,
        session_index=None,
        viewer_url=None,
        panopto_session_id=None,
        source_type='video',
        snippets=[{'start_ms': 0, 'end_ms': 1, 'text': 'x'}],
        vectors=[[1.0, 0.0]],
        embed_model='test-embed',
        quiz_times_ms=[750_000, 1_510_000],
    )
    row = storage.get_lecture(db, 'ql')
    assert json.loads(row['quiz_times_ms']) == [750_000, 1_510_000]


def test_relative_db_path_override_in_production_raises(monkeypatch):
    # Same trap as a relative VITAL_DATA_DIR: the database would land inside
    # the app directory, which a redeploy replaces.
    monkeypatch.setenv('VITAL_DB_PATH', 'n/data1/somewhere/vital.db')
    monkeypatch.setenv('RSTUDIO_PRODUCT', 'CONNECT')
    with pytest.raises(RuntimeError, match='absolute'):
        storage.resolve_db_path()


def test_uri_db_path_override_passes_through(monkeypatch):
    monkeypatch.setenv('VITAL_DB_PATH', 'sqlite:////mnt/nfs/somewhere/vital.db')
    monkeypatch.setenv('RSTUDIO_PRODUCT', 'CONNECT')
    assert storage.resolve_db_path() == 'sqlite:////mnt/nfs/somewhere/vital.db'


def test_vector_pack_round_trip():
    vec = [0.25, -1.5, 3.0]
    unpacked = storage.unpack_vector(storage.pack_vector(vec))
    assert list(unpacked) == vec


def test_chat_turn_round_trip_with_filtering(db):
    conversation_id = storage.create_conversation(
        db, user_id='u1', course_id='c1', lecture_id='lec1'
    )
    storage.insert_chat_turn(db, {
        'conversation_id': conversation_id,
        'user_id': 'u1',
        'request_text': 'what is photosynthesis?',
        'response_text': 'a hint',
        'move': 'hint',
        'hint_level': 2,
        'rag_snippet_ids': [1, 2, 3],
        'bogus_future_field': 'dropped silently',
    })
    row = db.execute('SELECT * FROM chat_turns').fetchone()
    assert row['move'] == 'hint'
    assert row['hint_level'] == 2
    assert json.loads(row['rag_snippet_ids']) == [1, 2, 3]
    assert row['created_at_utc']


def test_lectures_ordered_by_module_then_session(db):
    for lec_id, mod_idx, sess_idx in [('b', 2, 1), ('a', 1, 2), ('c', 1, 1)]:
        db.execute(
            'INSERT INTO lectures (id, title, module_index, session_index) VALUES (?, ?, ?, ?)',
            (lec_id, f'L-{lec_id}', mod_idx, sess_idx),
        )
    db.commit()
    assert [r['id'] for r in storage.list_lectures(db)] == ['c', 'a', 'b']
