"""POST /chat endpoint tests: isolation, logging, and failure behavior."""

from __future__ import annotations

import json

import pytest

import storage
from shared import llm
from tutor import TutorReply


@pytest.fixture()
def chat_db(tmp_path, monkeypatch):
    data_dir = tmp_path / 'data'
    monkeypatch.setenv('VITAL_DATA_DIR', str(data_dir))
    path = data_dir / 'vital.db'
    storage.bootstrap(path)
    conn = storage.connect(path)
    conn.execute(
        "INSERT INTO lectures (id, title, module_index, session_index, source_type)"
        " VALUES ('lec1', 'Cells', 1, 1, 'video')"
    )
    conn.commit()
    conn.close()
    return path


@pytest.fixture()
def fresh_store(monkeypatch):
    from tutor.conversations import ConversationStore

    store = ConversationStore()
    monkeypatch.setattr('viewer_routes.conversation_store', store)
    return store


@pytest.fixture()
def echo_llm(monkeypatch):
    """Tutor model stub: replies with a digest of the conversation context."""
    from types import SimpleNamespace

    def fake(messages, **kwargs):
        # History arrives as real dialogue turns now, so the digest spans every
        # message rather than only the system block.
        digest = ' | '.join(f"{m['role']}:{m.get('content') or ''}" for m in messages)
        reply = TutorReply(
            learner_state='attempting', move='direct_answer', text=f'CTX::{digest[-2500:]}'
        )
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(tool_calls=None, parsed=reply, content=None)
        )])

    monkeypatch.setattr(llm, 'chat_raw', fake)


def _csrf(client) -> str:
    client.get('/dashboard')  # any GET mints the session token
    with client.session_transaction() as sess:
        return sess['csrf_token']


def _post(client, message, lecture_id='lec1', t_seconds=12.5):
    return client.post(
        '/chat',
        data=json.dumps({'message': message, 'session_id': lecture_id, 't_seconds': t_seconds}),
        content_type='application/json',
        headers={'X-CSRF-Token': _csrf(client)},
    )


def test_chat_without_csrf_token_is_403_and_unlogged(app_client, chat_db, fresh_store):
    resp = app_client.post(
        '/chat',
        data=json.dumps({'message': 'hi', 'session_id': 'lec1'}),
        content_type='application/json',
    )
    assert resp.status_code == 403
    conn = storage.connect(chat_db)
    assert conn.execute('SELECT COUNT(*) AS n FROM chat_turns').fetchone()['n'] == 0
    conn.close()


def test_empty_message_is_400_and_never_logged(app_client, chat_db, fresh_store):
    # Empty or placeholder messages are rejected and never logged, so player
    # page loads cannot add phantom lecture cards to the instructor insights.
    for message in (None, '', '  ', 'null', 'undefined'):
        resp = _post(app_client, message)
        assert resp.status_code == 400
    conn = storage.connect(chat_db)
    assert conn.execute('SELECT COUNT(*) AS n FROM chat_turns').fetchone()['n'] == 0
    conn.close()


def test_turn_is_logged_with_move_and_metadata(app_client, chat_db, fresh_store, echo_llm):
    resp = _post(app_client, 'what is a cell?')
    assert resp.status_code == 200
    conn = storage.connect(chat_db)
    row = conn.execute('SELECT * FROM chat_turns').fetchone()
    conversations = conn.execute('SELECT * FROM conversations').fetchall()
    conn.close()
    assert row['move'] == 'direct_answer'
    assert row['hint_level'] == 0
    # Guards the whole logging path for a new field: engine -> route row ->
    # _CHAT_TURN_COLUMNS whitelist -> migrated column. A typo anywhere in that
    # chain drops the value silently rather than raising.
    assert row['learner_state'] == 'attempting'
    assert row['lecture_title'] == 'Cells'
    assert row['paused_seconds'] == 12.5
    assert row['request_text'] == 'what is a cell?'
    assert row['error'] is None
    assert row['latency_ms'] is not None
    assert len(conversations) == 1
    assert row['conversation_id'] == conversations[0]['id']


def test_two_clients_have_isolated_conversations(chat_db, fresh_store, echo_llm):
    # Each student has their own conversation memory: student A's questions
    # must never reach student B's prompts.
    from app import app

    app.config.update(TESTING=True)
    client_a = app.test_client()
    client_b = app.test_client()

    _post(client_a, 'my secret question about mitochondria')
    reply_b = _post(client_b, 'unrelated question').get_json()['response']
    assert 'mitochondria' not in reply_b

    # And the same client's second turn DOES see its own history.
    reply_a2 = _post(client_a, 'follow-up').get_json()['response']
    assert 'mitochondria' in reply_a2

    conn = storage.connect(chat_db)
    conversations = conn.execute('SELECT * FROM conversations').fetchall()
    conn.close()
    assert len(conversations) == 2
    assert conversations[0]['user_id'] != conversations[1]['user_id']


def test_anonymous_identity_is_stable_per_browser(app_client, chat_db, fresh_store, echo_llm):
    _post(app_client, 'first')
    _post(app_client, 'second')
    conn = storage.connect(chat_db)
    users = {r['user_id'] for r in conn.execute('SELECT user_id FROM chat_turns')}
    conn.close()
    assert len(users) == 1
    assert users.pop().startswith('anon-')


@pytest.fixture()
def quiz_lecture(chat_db):
    # Quiz anchor at 12:30 (750,000 ms) on lec1.
    conn = storage.connect(chat_db)
    conn.execute("UPDATE lectures SET quiz_times_ms = '[750000]' WHERE id = 'lec1'")
    conn.commit()
    conn.close()


@pytest.fixture()
def llm_must_not_be_called(monkeypatch):
    def boom(messages, **kwargs):
        raise AssertionError('LLM was called during a quiz lockout')

    monkeypatch.setattr(llm, 'chat_raw', boom)


def test_chat_inside_quiz_window_is_blocked_without_llm(
    app_client, chat_db, fresh_store, quiz_lecture, llm_must_not_be_called
):
    # Students pausing on the quiz can't get the tutor to answer it - even if
    # they re-enable the input client-side, the server refuses.
    resp = _post(app_client, 'Which of the following is correct? A) ... B) ...',
                 t_seconds=751.2)
    assert resp.status_code == 200
    assert 'unavailable while a quiz' in resp.get_json()['response']
    conn = storage.connect(chat_db)
    row = conn.execute('SELECT * FROM chat_turns').fetchone()
    conn.close()
    assert row['move'] == 'quiz_lockout'
    assert row['request_text'].startswith('Which of the following')


def test_chat_outside_quiz_window_proceeds(
    app_client, chat_db, fresh_store, quiz_lecture, echo_llm
):
    resp = _post(app_client, 'what did the lecture say earlier?', t_seconds=700.0)
    assert resp.status_code == 200
    assert 'unavailable while a quiz' not in resp.get_json()['response']


def test_chat_without_position_is_not_quiz_blocked(
    app_client, chat_db, fresh_store, quiz_lecture, echo_llm
):
    # No playhead report (e.g. the embed failed to load): the window can't be
    # checked; the tutor's integrity policy is the remaining layer.
    resp = _post(app_client, 'hello', t_seconds=None)
    assert resp.status_code == 200
    assert 'unavailable while a quiz' not in resp.get_json()['response']


def test_llm_failure_returns_friendly_text_and_logs_error(
    app_client, chat_db, fresh_store, monkeypatch
):
    # An LLM failure returns a friendly retry message and is logged with its
    # error, never as a blank reply recorded as a successful turn.
    def boom(messages, **kwargs):
        raise llm.LLMError('provider down')

    monkeypatch.setattr(llm, 'chat_raw', boom)
    resp = _post(app_client, 'hello?')
    assert resp.status_code == 200
    assert 'try again' in resp.get_json()['response']
    conn = storage.connect(chat_db)
    row = conn.execute('SELECT * FROM chat_turns').fetchone()
    conn.close()
    assert row['error'] == 'provider down'
    assert row['move'] is None
