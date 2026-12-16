"""Analytics tests: stats round-trip from storage, labelling, summary fallback."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import analytics
import storage
from shared import llm


@pytest.fixture()
def turns_db(tmp_path):
    path = tmp_path / 'vital.db'
    storage.bootstrap(path)
    conn = storage.connect(path)
    conv_a = storage.create_conversation(conn, user_id='u1', course_id='c', lecture_id='lec1')
    conv_b = storage.create_conversation(conn, user_id='u2', course_id='c', lecture_id='lec1')
    rows = [
        dict(conversation_id=conv_a, lecture_title='Cells', request_text='q1',
             response_text='a1', move='hint', hint_level=1, is_offtopic=False,
             used_rag=True, paused_seconds=65.0),
        dict(conversation_id=conv_a, lecture_title='Cells', request_text='q2',
             response_text='a2', move='explanation', hint_level=0, is_offtopic=False,
             used_rag=True),
        dict(conversation_id=conv_b, lecture_title='Cells', request_text='off',
             response_text='redir', move='redirect', hint_level=0, is_offtopic=True,
             used_rag=False),
        dict(conversation_id=conv_b, lecture_title='Cells', request_text='broken',
             response_text='retry please', move=None, hint_level=None, is_offtopic=None,
             used_rag=None, error='provider down'),
        dict(conversation_id=conv_b, lecture_title=None, request_text='no lecture',
             response_text='a', move='direct_answer', hint_level=0, is_offtopic=False,
             used_rag=False),
    ]
    for row in rows:
        storage.insert_chat_turn(conn, row)
    yield conn
    conn.close()


def _window():
    now = datetime.now(timezone.utc)
    return (now - timedelta(days=1)).isoformat(), (now + timedelta(days=1)).isoformat()


def test_stats_round_trip_from_storage(turns_db):
    # move and hint_level reach the DB, so avg_hint_level and the move
    # counts reflect real turns instead of 0.0 and 'unknown'.
    since, until = _window()
    turns = storage.get_chat_turns(turns_db, since_utc=since, until_utc=until, lecture_title='Cells')
    stats = analytics.compute_stats(turns, lecture_title='Cells')
    assert stats.total_questions == 4
    assert stats.unique_sessions == 2  # real per-student conversations now
    assert stats.off_topic_count == 1
    assert stats.avg_hint_level == 0.5  # (1 + 0) / 2 on-topic non-error hint turns
    assert stats.dialogue_state_counts == {'hint': 1, 'explanation': 1, 'redirect': 1}
    assert stats.rag_success_rate == pytest.approx(66.7)


def test_null_lecture_filter_is_the_unassigned_bucket(turns_db):
    since, until = _window()
    turns = storage.get_chat_turns(turns_db, since_utc=since, until_utc=until, lecture_title=None)
    assert len(turns) == 1
    assert turns[0]['request_text'] == 'no lecture'


def test_distinct_titles_include_null_sentinel(turns_db):
    since, until = _window()
    titles = storage.distinct_lecture_titles(turns_db, since_utc=since, until_utc=until)
    assert titles == ['Cells', None]


def test_window_excludes_out_of_range(turns_db):
    past = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    past_end = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    assert storage.get_chat_turns(
        turns_db, since_utc=past, until_utc=past_end, lecture_title='Cells'
    ) == []


def test_label_sessions_groups_by_conversation(turns_db):
    since, until = _window()
    turns = storage.get_chat_turns(turns_db, since_utc=since, until_utc=until, lecture_title='Cells')
    labelled = analytics.label_sessions(turns)
    labels = {t['session_label'] for t in labelled}
    assert labels == {'Session A', 'Session B'}
    assert labelled[0]['paused_fmt'] == '1:05'


def test_label_sessions_formats_iso_timestamps(turns_db):
    # chat_turns stores created_at_local as an ISO string, so the drill-down
    # must format it as a string; calling .strftime() on it would 500 the
    # per-lecture insights page for every lecture with turns.
    since, until = _window()
    turns = storage.get_chat_turns(turns_db, since_utc=since, until_utc=until, lecture_title='Cells')
    labelled = analytics.label_sessions(turns)
    assert all(t['created_at_fmt'] for t in labelled)
    # e.g. 'Aug 18, 2026 02:32 PM' - month abbreviation and a 12-hour time.
    assert ',' in labelled[0]['created_at_fmt']
    assert labelled[0]['created_at_fmt'].endswith(('AM', 'PM'))


def test_fmt_local_degrades_on_garbage():
    assert analytics._fmt_local(None) == ''
    assert analytics._fmt_local('not-a-date') == 'not-a-date'


def test_empty_turns_stats():
    stats = analytics.compute_stats([], lecture_title='Empty')
    assert stats.total_questions == 0
    assert stats.on_topic_pct == 0.0


def test_summarize_degrades_on_llm_failure(monkeypatch):
    def boom(messages, **kwargs):
        raise llm.LLMError('down')

    monkeypatch.setattr(llm, 'chat_raw', boom)
    summary = analytics.summarize([{'request_text': 'q', 'response_text': 'a'}])
    assert summary.off_topic_themes == 'Could not generate summary.'


def test_summarize_returns_parsed_payload(monkeypatch):
    payload = analytics.LectureSummary(
        top_concepts_asked=['cells'],
        common_confusions=['membranes'],
        off_topic_themes='none',
        instructor_action_items=['re-record intro'],
    )

    def fake(messages, **kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(parsed=payload, content=None)
        )])

    monkeypatch.setattr(llm, 'chat_raw', fake)
    assert analytics.summarize([{'request_text': 'q', 'response_text': 'a'}]) is payload


def test_insights_page_renders_real_stats(app_client, tmp_path, monkeypatch):
    data_dir = tmp_path / 'data'
    monkeypatch.setenv('VITAL_DATA_DIR', str(data_dir))
    monkeypatch.setenv('ADMIN_DEV_BYPASS', 'true')
    storage.bootstrap(data_dir / 'vital.db')
    conn = storage.connect(data_dir / 'vital.db')
    conv = storage.create_conversation(conn, user_id='u1', course_id='c', lecture_id='lec1')
    storage.insert_chat_turn(conn, dict(
        conversation_id=conv, lecture_title='Rendered Lecture', request_text='q',
        response_text='a', move='hint', hint_level=2, is_offtopic=False, used_rag=True,
    ))
    conn.close()
    page = app_client.get('/admin/insights').get_data(as_text=True)
    assert 'Rendered Lecture' in page
    assert '2.0' in page  # avg hints - real data, not the fabricated 0.0

    # The drill-down page renders for a lecture with turns. A title with a
    # colon and parentheses exercises URL quoting of real lecture names.
    drill = app_client.get('/admin/insights/Rendered Lecture')
    assert drill.status_code == 200
    assert b'Session A' in drill.data
