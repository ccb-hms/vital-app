"""Tutor engine and conversation-state tests with a stubbed LLM."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import get_args

import pytest

from shared import llm
from tutor import Conversation, ConversationStore, TutorEngine, TutorReply
from tutor.engine import (
    MAX_NUDGES,
    MOVES,
    TERMINAL_MOVES,
    _ESCALATING_MOVES,
    allowed_moves,
    reply_schema,
)
from tutor.memory import ConversationMemory


class FakeIndex:
    """Minimal RetrievalIndex stand-in recording search calls."""

    def __init__(self, hits=None, lecture=None):
        self.hits = hits or []
        self.lecture = lecture
        self.calls: list[dict] = []

    def search(self, query, *, current_lecture_id=None, current_ms=None, top_k=None):
        self.calls.append({'query': query, 'lecture': current_lecture_id, 'ms': current_ms})
        return self.hits

    def get_lecture(self, lecture_id):
        return self.lecture if lecture_id else None


def _reply_message(move='direct_answer', text='The answer.', learner_state='attempting',
                   moves=MOVES):
    """A parsed reply in the schema the engine will have offered for `moves`."""
    parsed = reply_schema(moves)(learner_state=learner_state, move=move, text=text)
    return SimpleNamespace(tool_calls=None, parsed=parsed, content=None)


def _offered_moves(call) -> tuple[str, ...]:
    """The move set a recorded chat_raw call actually put on the table."""
    return get_args(call['response_format'].model_fields['move'].annotation)


def _tool_call_message(query='photosynthesis'):
    call = SimpleNamespace(
        id='call_1',
        function=SimpleNamespace(
            name='search_course_content',
            arguments=json.dumps({'query': query}),
        ),
    )
    return SimpleNamespace(tool_calls=[call], parsed=None, content=None)


def _stub_chat_raw(monkeypatch, script):
    """Replace llm.chat_raw with a scripted sequence; returns the call log."""
    responses = list(script)
    calls: list[dict] = []

    def fake(messages, **kwargs):
        calls.append({'messages': list(messages), **kwargs})
        message = responses.pop(0)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    monkeypatch.setattr(llm, 'chat_raw', fake)
    return calls


@pytest.fixture()
def conversation():
    return Conversation(id='conv1')


def test_direct_reply_single_llm_call(monkeypatch, conversation):
    calls = _stub_chat_raw(monkeypatch, [_reply_message(move='explanation', text='Because.')])
    engine = TutorEngine(FakeIndex(lecture={'title': 'L1', 'summary': 'about cells'}))
    turn = engine.respond(
        student_text='why?', conversation=conversation, lecture_id='lec1', current_ms=5000
    )
    assert turn.move == 'explanation'
    assert turn.text == 'Because.'
    assert turn.searched is False
    assert len(calls) == 1
    # Lecture context and pedagogy reach the model.
    system = calls[0]['messages'][0]['content']
    assert 'about cells' in system
    assert 'socratic_probe' in system
    # Both sides of the turn land in memory.
    assert [t['role'] for t in conversation.memory.turns] == ['student', 'tutor']


def test_tool_call_round_trip_feeds_evidence(monkeypatch, conversation):
    hits = [{'snippet_id': 7, 'lecture_title': 'L1', 'start_ms': 61_000,
             'bucket': 'past', 'text': 'light reactions make ATP', 'score_raw': 0.9}]
    calls = _stub_chat_raw(monkeypatch, [
        _tool_call_message(query='light reactions'),
        _reply_message(move='hint', text='Think about ATP.'),
    ])
    index = FakeIndex(hits=hits)
    engine = TutorEngine(index)
    turn = engine.respond(
        student_text='how does light become energy?',
        conversation=conversation, lecture_id='lec1', current_ms=90_000,
    )
    assert turn.searched is True
    assert turn.evidence == hits
    assert turn.hint_level == 1  # first scaffold on the ladder
    assert index.calls == [{'query': 'light reactions', 'lecture': 'lec1', 'ms': 90_000}]
    # Second call carries the tool result back to the model.
    tool_messages = [m for m in calls[1]['messages'] if m.get('role') == 'tool']
    assert 'light reactions make ATP' in tool_messages[0]['content']


def test_runaway_tool_calls_are_capped(monkeypatch, conversation):
    # The model keeps asking to search; after MAX_TOOL_ROUNDS the engine
    # withholds tools so the next call must answer - bounding latency.
    calls = _stub_chat_raw(monkeypatch, [
        _tool_call_message(),
        _tool_call_message(),
        _reply_message(text='Final.'),
    ])
    engine = TutorEngine(FakeIndex())
    turn = engine.respond(
        student_text='q', conversation=conversation, lecture_id=None, current_ms=None
    )
    assert turn.text == 'Final.'
    assert len(calls) == 3
    assert calls[0]['tools'] and calls[1]['tools']
    assert calls[2]['tools'] is None  # forced answer round


def test_hint_ladder_escalates_and_resets(monkeypatch, conversation):
    engine = TutorEngine(FakeIndex())
    # The counter does not saturate, so each nudge shows the model a
    # different budget rather than the same sentence forever.
    for expected_level, move in [(1, 'socratic_probe'), (2, 'hint')]:
        _stub_chat_raw(monkeypatch, [_reply_message(move=move, text='x')])
        turn = engine.respond(
            student_text='q', conversation=conversation, lecture_id=None, current_ms=None
        )
        assert turn.hint_level == expected_level
    _stub_chat_raw(monkeypatch, [_reply_message(move='explanation', text='x',
                                               moves=TERMINAL_MOVES)])
    turn = engine.respond(
        student_text='q', conversation=conversation, lecture_id=None, current_ms=None
    )
    assert turn.hint_level == 0
    assert conversation.progression_step == 0


def test_budget_spent_withholds_the_nudge_moves_from_the_schema(monkeypatch, conversation):
    """The budget is enforced by narrowing the schema, not by asking nicely.

    The cap lives in the response schema, not in prompt prose ("prefer
    explanation ... instead of another nudge"), which a model that keeps
    choosing socratic_probe would simply ignore.
    """
    engine = TutorEngine(FakeIndex())
    for move in ('socratic_probe', 'hint'):
        _stub_chat_raw(monkeypatch, [_reply_message(move=move, text='x')])
        engine.respond(
            student_text='q', conversation=conversation, lecture_id=None, current_ms=None
        )
    assert conversation.progression_step == MAX_NUDGES

    calls = _stub_chat_raw(
        monkeypatch, [_reply_message(move='explanation', text='x', moves=TERMINAL_MOVES)]
    )
    engine.respond(
        student_text='q', conversation=conversation, lecture_id=None, current_ms=None
    )
    offered = _offered_moves(calls[0])
    assert set(offered) == set(TERMINAL_MOVES)
    for withholding in ('socratic_probe', 'hint', 'prompt'):
        assert withholding not in offered


def test_help_request_is_reissued_without_the_nudge_moves(monkeypatch, conversation):
    """learner_state is the sensor: the model's read of the learner beats its
    own move choice when the two disagree.

    A student who says "well I don't know help me figure it out" gets help,
    not another question about what they already know.
    """
    engine = TutorEngine(FakeIndex())
    calls = _stub_chat_raw(monkeypatch, [
        _reply_message(move='socratic_probe', text='What do you already know?',
                       learner_state='asking_for_answer'),
        _reply_message(move='explanation', text='Transcription, then translation.',
                       learner_state='asking_for_answer', moves=TERMINAL_MOVES),
    ])
    turn = engine.respond(
        student_text="well I don't know help me figure it out",
        conversation=conversation, lecture_id=None, current_ms=None,
    )
    assert len(calls) == 2, 'expected exactly one narrowed re-issue'
    assert turn.move == 'explanation'
    assert turn.learner_state == 'asking_for_answer'
    assert 'socratic_probe' not in _offered_moves(calls[1])


def test_help_request_answered_properly_is_not_reissued(monkeypatch, conversation):
    """The re-issue fires on disagreement only, not on every help request."""
    calls = _stub_chat_raw(monkeypatch, [
        _reply_message(move='explanation', text='Transcription, then translation.',
                       learner_state='asking_for_answer'),
    ])
    turn = TutorEngine(FakeIndex()).respond(
        student_text='just tell me', conversation=conversation,
        lecture_id=None, current_ms=None,
    )
    assert len(calls) == 1
    assert turn.move == 'explanation'


def test_integrity_deflection_on_a_help_request_is_not_reissued(monkeypatch, conversation):
    """A pasted quiz item reads as asking_for_answer, and declining it is the
    correct response. Re-issuing there would burn a call and could pressure the
    model into answering a graded item."""
    calls = _stub_chat_raw(monkeypatch, [
        _reply_message(move='redirect', text='Quiz questions are yours to attempt.',
                       learner_state='asking_for_answer'),
    ])
    turn = TutorEngine(FakeIndex()).respond(
        student_text='Which of the following is correct? A) ... B) ...',
        conversation=conversation, lecture_id=None, current_ms=None,
    )
    assert len(calls) == 1, 'a deflection must not trigger the re-issue'
    assert turn.move == 'redirect'


def test_redirect_stays_reachable_once_the_budget_is_spent():
    """The academic-integrity clause has no other way to decline a quiz item,
    so narrowing the schema must not take redirect off the table."""
    assert 'redirect' in allowed_moves(MAX_NUDGES, 'hint')
    assert 'redirect' in allowed_moves(MAX_NUDGES + 5, 'prompt')


def test_a_deflection_cannot_immediately_repeat():
    """Redirect spends the budget and cannot repeat, so the tutor cannot
    deflect indefinitely."""
    assert 'redirect' in allowed_moves(0, None)
    assert 'redirect' not in allowed_moves(0, 'redirect')
    assert 'future_content_notice' not in allowed_moves(0, 'future_content_notice')
    # Still reachable after some other move, since the academic-integrity
    # clause has no other way to decline a pasted quiz item.
    assert 'redirect' in allowed_moves(MAX_NUDGES, 'explanation')


def test_a_deflection_spends_the_budget(monkeypatch, conversation):
    _stub_chat_raw(monkeypatch, [_reply_message(move='redirect', text='x')])
    turn = TutorEngine(FakeIndex()).respond(
        student_text='who won the game?', conversation=conversation,
        lecture_id=None, current_ms=None,
    )
    assert turn.hint_level == 1
    assert conversation.last_move == 'redirect'


def test_history_reaches_the_model_as_dialogue_turns(monkeypatch, conversation):
    """History is sent as real chat turns, so the model sees its own prior
    questions as its own and does not re-ask them."""
    conversation.memory.add_turn('student', 'what is a peptide bond?')
    conversation.memory.add_turn('tutor', 'It links two amino acids.')
    calls = _stub_chat_raw(monkeypatch, [_reply_message()])
    TutorEngine(FakeIndex()).respond(
        student_text='and then?', conversation=conversation,
        lecture_id=None, current_ms=None,
    )
    messages = calls[0]['messages']
    assert [m['role'] for m in messages] == ['system', 'user', 'assistant', 'user']
    assert messages[2]['content'] == 'It links two amino acids.'
    assert messages[-1]['content'] == 'and then?'
    # A flattened copy of the history must not also be in the system block.
    assert 'tutor: It links two amino acids.' not in messages[0]['content']


def test_a_greedy_model_cannot_nudge_more_than_twice_running(monkeypatch, conversation):
    """Guards against five consecutive questions, three of them the same
    question reworded.

    Simulates the worst case, a model that withholds whenever it is permitted
    to, and asserts the budget still bounds the run length.
    """
    engine = TutorEngine(FakeIndex())
    played = []

    def greedy(messages, **kwargs):
        offered = get_args(kwargs['response_format'].model_fields['move'].annotation)
        move = next((m for m in ('socratic_probe', 'hint', 'prompt') if m in offered),
                    'explanation')
        parsed = reply_schema(offered)(
            learner_state='attempting', move=move, text='What are the main steps?'
        )
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(tool_calls=None, parsed=parsed, content=None)
        )])

    monkeypatch.setattr(llm, 'chat_raw', greedy)
    for _ in range(5):
        turn = engine.respond(
            student_text='q', conversation=conversation, lecture_id=None, current_ms=None
        )
        played.append(turn.move)

    longest_run = run = 0
    for move in played:
        run = run + 1 if move in _ESCALATING_MOVES else 0
        longest_run = max(longest_run, run)
    assert longest_run <= MAX_NUDGES, f'{played} contains a run of {longest_run} nudges'
    assert 'explanation' in played, 'the budget never forced an answer'


def test_prose_fallback_when_model_ignores_schema(monkeypatch, conversation):
    prose = SimpleNamespace(tool_calls=None, parsed=None, content='Just plain prose.')
    _stub_chat_raw(monkeypatch, [prose])
    turn = TutorEngine(FakeIndex()).respond(
        student_text='q', conversation=conversation, lecture_id=None, current_ms=None
    )
    assert turn.move == 'explanation'
    assert turn.text == 'Just plain prose.'


def test_empty_completion_raises_llmerror(monkeypatch, conversation):
    empty = SimpleNamespace(tool_calls=None, parsed=None, content='')
    _stub_chat_raw(monkeypatch, [empty])
    with pytest.raises(llm.LLMError):
        TutorEngine(FakeIndex()).respond(
            student_text='q', conversation=conversation, lecture_id=None, current_ms=None
        )
    # A failed turn must not pollute memory.
    assert conversation.memory.turns == []


def test_search_tool_schema_is_strict():
    # openai's completions.parse() raises ValueError on any non-strict
    # function tool ("`search_course_content` is not strict"), which would
    # 500 every chat turn.
    from tutor.engine import SEARCH_TOOL

    assert SEARCH_TOOL['function']['strict'] is True
    assert SEARCH_TOOL['function']['parameters']['additionalProperties'] is False
    params = SEARCH_TOOL['function']['parameters']
    assert set(params['required']) == set(params['properties'])


# ── memory ─────────────────────────────────────────────────────────────────

def test_memory_compresses_overflow_via_plain_text(monkeypatch):
    memory = ConversationMemory(max_turns=2)
    monkeypatch.setattr(llm, 'chat_text', lambda messages, **kw: 'compressed summary')
    for i in range(4):
        memory.add_turn('student', f'turn {i}')
    assert len(memory.turns) == 2
    assert memory.overflow_summary == 'compressed summary'
    assert 'compressed summary' in memory.context_lines()


def test_memory_eval_payload_is_never_executed(monkeypatch, tmp_path):
    # The compression reply is model-controlled text and must never be
    # evaluated as code. A malicious payload must come back as inert text
    # (or be dropped), never run.
    marker = tmp_path / 'pwned'
    payload = f"__import__('pathlib').Path({str(marker)!r}).write_text('x') or {{}}"
    memory = ConversationMemory(max_turns=1)
    monkeypatch.setattr(llm, 'chat_text', lambda messages, **kw: payload)
    memory.add_turn('student', 'one')
    memory.add_turn('student', 'two')
    assert not marker.exists()
    assert memory.overflow_summary == payload  # stored as inert text


def test_memory_degrades_when_compression_fails(monkeypatch):
    def boom(messages, **kw):
        raise llm.LLMError('down')

    memory = ConversationMemory(max_turns=1)
    monkeypatch.setattr(llm, 'chat_text', boom)
    memory.add_turn('student', 'one')
    memory.add_turn('student', 'two')
    assert len(memory.turns) == 1
    assert memory.overflow_summary == ''


def test_memory_defaults_hold_a_real_conversation():
    # 'The chatbot forgets things too quickly': the window must hold at
    # least a dozen exchanges verbatim, with clips long enough that the
    # tutor's own explanations survive.
    from tutor import memory as memory_module

    default = ConversationMemory()
    assert default.max_turns == memory_module.MAX_TURNS
    assert memory_module.MAX_TURNS >= 20
    assert memory_module.TURN_CLIP_CHARS >= 600


# ── conversation store ─────────────────────────────────────────────────────

def test_store_isolates_conversations():
    store = ConversationStore()
    a = store.get_or_create(('user-a', 'lec1'), lambda: 'conv-a')
    b = store.get_or_create(('user-b', 'lec1'), lambda: 'conv-b')
    a.memory.add_turn('student', 'private to a')
    assert b.memory.turns == []
    assert store.get_or_create(('user-a', 'lec1'), lambda: 'conv-a2') is a


def test_store_ttl_eviction(monkeypatch):
    store = ConversationStore(ttl_seconds=10)
    store.get_or_create(('u', 'l'), lambda: 'c1')
    monkeypatch.setattr('tutor.conversations.time.monotonic', lambda: 1e9)
    fresh = store.get_or_create(('u', 'l'), lambda: 'c2')
    assert fresh.id == 'c2'


def test_store_lru_cap():
    store = ConversationStore(max_size=2)
    store.get_or_create(('u1', 'l'), lambda: 'c1')
    store.get_or_create(('u2', 'l'), lambda: 'c2')
    store.get_or_create(('u3', 'l'), lambda: 'c3')
    assert len(store) == 2
    refetched = store.get_or_create(('u1', 'l'), lambda: 'c1-new')
    assert refetched.id == 'c1-new'  # oldest was evicted
