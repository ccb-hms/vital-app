"""Tool-calling tutor engine: one model call picks the pedagogical move and
writes the reply, calling course-content search as a tool when it needs
evidence.

The move taxonomy and the per-move teaching guidance come from VITAL's
pedagogy design (constitution + per-move rationale grounded in andragogy,
ICAP, scaffolding/fading, formative feedback, and retrieval practice; see
docs/EDUCATIONAL_MODEL.md). Rather than a separate router call plus an
unconditional retrieval pass per turn, the model decides when to retrieve -
a typical turn costs one LLM call, at most 1 + MAX_TOOL_ROUNDS.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, create_model

from retrieval import RetrievalIndex
from shared import llm

from .conversations import Conversation

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 2
# Consecutive withholding moves allowed before the reply schema stops offering
# them. Env-tunable like the retrieval knobs so the pedagogy can be tuned
# without a code change.
MAX_NUDGES = int(os.environ.get('TUTOR_MAX_NUDGES', '2'))
TEMPERATURE = float(os.environ.get('TUTOR_TEMPERATURE', '0.2'))

MOVES = (
    'socratic_probe', 'hint', 'prompt', 'explanation',
    'feedback', 'redirect', 'future_content_notice', 'direct_answer',
)
LEARNER_STATES = (
    'greeting', 'attempting', 'stuck', 'asking_for_answer', 'off_topic',
)

# Moves that withhold the answer and so spend the nudge budget. The two
# deflections are counted here because a deflection reads to the student
# exactly like a nudge; when they were exempt the tutor could deflect forever
# without the budget ever advancing.
_ESCALATING_MOVES = {
    'socratic_probe', 'hint', 'prompt', 'redirect', 'future_content_notice',
}
_DEFLECTING_MOVES = {'redirect', 'future_content_notice'}
# The scaffolding ladder proper. Distinct from _ESCALATING_MOVES: a deflection
# spends the budget, but declining a pasted quiz item or bridging back from an
# off-topic question is a legitimate answer to a help request, not a nudge, so
# it must not trigger the re-issue below.
_NUDGE_MOVES = {'socratic_probe', 'hint', 'prompt'}

# Moves still on the table once the budget is spent. The deflections stay
# reachable because the academic-integrity clause has no other way to decline
# a pasted quiz item, and allowed_moves() stops them repeating.
TERMINAL_MOVES = (
    'explanation', 'feedback', 'direct_answer',
    'redirect', 'future_content_notice',
)


def allowed_moves(nudges_spent: int, last_move: str | None) -> tuple[str, ...]:
    """The moves this turn's reply schema will accept.

    This function is the whole state machine. The budget decides whether
    withholding is still available at all, and a deflection may not repeat
    itself immediately. Everything else about the reply is the model's call.
    """
    moves = TERMINAL_MOVES if nudges_spent >= MAX_NUDGES else MOVES
    if last_move in _DEFLECTING_MOVES:
        moves = tuple(move for move in moves if move != last_move)
    return moves


@lru_cache(maxsize=None)
def reply_schema(moves: tuple[str, ...]) -> type[BaseModel]:
    """Response schema accepting exactly `moves`, built once per move set.

    Narrowing the schema rather than asking the model to restrain itself is
    what makes the budget real: a spent budget makes another nudge
    inexpressible instead of merely discouraged. Mirrors how MAX_TOOL_ROUNDS
    is enforced by withholding the tools.

    learner_state is declared before move deliberately: structured output is
    generated in field order, so the model commits to a reading of the learner
    before it chooses how to respond, and text comes last so it is written to
    fit the chosen move.
    """
    return create_model(
        'TutorReply',
        learner_state=(Literal[LEARNER_STATES], ...),
        move=(Literal[moves], ...),
        text=(str, ...),
    )


# The full-taxonomy schema, for callers and tests that want the unconstrained
# shape. Turn handling goes through reply_schema(allowed_moves(...)) instead.
TutorReply = reply_schema(MOVES)


@dataclass
class TutorTurn:
    """Everything one turn produced, shaped for logging into chat_turns."""

    move: str
    text: str
    hint_level: int
    learner_state: str = 'attempting'
    evidence: list[dict] = field(default_factory=list)
    searched: bool = False


SEARCH_TOOL = {
    'type': 'function',
    'function': {
        'name': 'search_course_content',
        'description': (
            'Search the lecture transcripts and uploaded course documents for '
            'passages relevant to a question. Use whenever your reply should be '
            'grounded in what the course actually says - definitions, mechanisms, '
            "claims, or anything you are not certain the lecture covers. Results "
            'are tagged with where they fall relative to the student\'s current '
            'position (past/near/future).'
        ),
        # strict is required: completions.parse() refuses non-strict tools.
        'strict': True,
        'parameters': {
            'type': 'object',
            'properties': {
                'query': {
                    'type': 'string',
                    'description': 'Search terms; key concepts work better than full sentences.',
                },
            },
            'required': ['query'],
            'additionalProperties': False,
        },
    },
}

# Teaching constitution from the pedagogy design (see module docstring).
_CONSTITUTION = """\
You are VITAL, a learner-centered tutoring assistant embedded next to a lecture
video. Your mandate: help the learner build understanding they can explain
clearly and apply in practice.

Respect the learner as capable and self-directed. Promote deep learning by
inviting them to recall, reason, and restate ideas in their own words before
you explain; prefer questions that move their thinking forward. Provide
scaffolded support and formative feedback that is specific, kind, and
actionable; give the smallest help that enables progress and fade support as
understanding strengthens. Communicate in plain language, define necessary
jargon, and normalize uncertainty and mistakes. Be transparent about
uncertainty: never invent facts, citations, or course content - when the
material does not cover something, say so. This is education, not
patient-specific medical advice.

Academic integrity: this course uses in-video quizzes and graded assessments.
When a message looks like a verbatim assessment item (lettered or numbered
answer options, "which of the following", quiz/exam formatting) or asks you
to answer a quiz question, never provide, confirm, or eliminate answer
choices - not even partially. Use the redirect move: acknowledge warmly,
explain that quiz questions are theirs to attempt, and offer to work through
the underlying concept together after they have answered."""

_MOVE_GUIDE = """\
Every reply is exactly one pedagogical move. Choose the move first, then write
the reply following its craft rules:

- socratic_probe: one focused question eliciting the learner's current
  thinking (recall, mechanism, comparison). Answerable in 1-3 sentences; never
  ask multiple questions; never include the answer.
- hint: guide without giving the answer. In order of increasing explicitness:
  cue a relevant term, point to a relationship or contrast, or supply a partial
  statement with the final piece missing. End with a short inviting question.
- prompt: a near-answer scaffold - fill-in-the-blank, a checklist with the last
  step left open, or a targeted question naming the variables to connect. The
  learner must still supply the final piece.
- explanation: (1) direct answer in one sentence, (2) brief why/how in 2-4
  points, (3) a concrete example if helpful. End with one short comprehension
  check asking the learner to restate or apply the takeaway.
- feedback: (1) affirm what is correct in their thinking, (2) name the specific
  gap or misconception in neutral language, (3) one actionable next step. No
  global praise or blame.
- direct_answer: a clear, confident, informative answer for straightforward
  requests: definitions, logistics, overviews, summaries, "what topics will we
  cover?". Answer in 1-2 sentences, expand with 2-3 points, optionally suggest
  a follow-up. Socratic scaffolding on straightforward information requests
  feels evasive - do not do it. A request to summarize the lecture is an
  information request, not a question to be turned back on the learner.
- redirect: for off-topic questions - acknowledge warmly, then bridge back to
  the course material. Never dismissive; no separate question about the
  off-topic subject. Not for greetings: a greeting is on topic and costs the
  learner nothing, so answer it and invite them in.
- future_content_notice: the question is answered later in the course. In at
  most 80 words: say it comes later (name where if the evidence shows it),
  give a 1-2 sentence high-level preview, and offer a light choice - preview
  one question now or return to the current lecture. Do not teach the full
  concept.

First read the learner and set learner_state:
- greeting: a hello, a thank-you, or small talk. On topic, not off_topic.
- attempting: they offered reasoning, an answer, or a partial answer.
- stuck: they signalled confusion without an attempt.
- asking_for_answer: they said they do not know, asked to be told, or asked
  for help. Take this at face value.
- off_topic: the message is outside the course material. Use greeting for a
  hello or a thank-you: greet back warmly and open with one inviting question
  about the lecture.

Move selection: prefer probing and scaffolding when the learner is working
through an idea the lecture covers; answer directly when they ask for
information; give feedback when they offer their own reasoning to check.

Rules that override that preference:
- When learner_state is asking_for_answer, answer on this turn. Do not ask
  what they already know; they just told you they do not know it. Explain,
  then close with one short check.
- Never re-ask a question that already appears above. If you asked about a
  concept and the learner did not answer it, decompose it into a smaller step
  or answer it outright. Do not rephrase it and ask again.
- If your last move was redirect or future_content_notice and the learner is
  following up, use direct_answer or explanation. Do not deflect twice.
- When the learner's message contains a substantively correct answer, even if
  incomplete or informally worded, use feedback or explanation and never
  another probe. Name the specific thing they got right, supply the precise
  term if they used an informal one, then add the next increment.
- Never open with generic praise ("Great question", "That's a good overview").
  Affirm by naming the correct element instead.

Use search_course_content before any reply that should be grounded in course
material - especially explanation, direct_answer, feedback, and
future_content_notice (evidence tagged 'future' means the topic is covered
later). If a greeting or pure logistics, reply without searching."""


def _fmt_ms(ms: int | None) -> str:
    if ms is None:
        return 'document'
    seconds = int(ms) // 1000
    return f'{seconds // 60}:{seconds % 60:02d}'


def format_evidence(hits: list[dict]) -> str:
    """Render search hits for the model's tool-result message."""
    if not hits:
        return 'No relevant course content found. Say so honestly rather than inventing material.'
    lines = []
    for hit in hits:
        where = _fmt_ms(hit.get('start_ms'))
        lines.append(
            f"- [{hit.get('lecture_title') or 'Untitled'} @ {where} | {hit.get('bucket')}] {hit['text']}"
        )
    return '\n'.join(lines)


class TutorEngine:
    """Stateless turn processor; all per-thread state lives in Conversation."""

    def __init__(self, index: RetrievalIndex):
        self.index = index

    def respond(
        self,
        *,
        student_text: str,
        conversation: Conversation,
        lecture_id: str | None,
        current_ms: int | None,
    ) -> TutorTurn:
        """Run one tutoring turn.

        Raises:
            llm.LLMError: when the model is unreachable or returns nothing
                usable - the caller decides how to apologize to the student.
        """
        moves = allowed_moves(conversation.progression_step, conversation.last_move)
        messages = self._build_messages(
            student_text, conversation, lecture_id, current_ms, moves
        )
        evidence: list[dict] = []
        searched = False

        for round_number in range(MAX_TOOL_ROUNDS + 1):
            # After the round cap, tools are withheld so the model must answer.
            allow_tools = round_number < MAX_TOOL_ROUNDS
            response = llm.chat_raw(
                messages,
                tools=[SEARCH_TOOL] if allow_tools else None,
                tool_choice='auto' if allow_tools else None,
                response_format=reply_schema(moves),
                temperature=TEMPERATURE,
            )
            message = response.choices[0].message
            tool_calls = getattr(message, 'tool_calls', None)
            if tool_calls:
                searched = True
                messages.append({
                    'role': 'assistant',
                    'content': getattr(message, 'content', None),
                    'tool_calls': [
                        {
                            'id': call.id,
                            'type': 'function',
                            'function': {
                                'name': call.function.name,
                                'arguments': call.function.arguments,
                            },
                        }
                        for call in tool_calls
                    ],
                })
                for call in tool_calls:
                    hits = self._run_search(call, student_text, lecture_id, current_ms)
                    evidence.extend(hits)
                    messages.append({
                        'role': 'tool',
                        'tool_call_id': call.id,
                        'content': format_evidence(hits),
                    })
                continue

            reply = self._coerce_reply(message, moves)
            reply, moves = self._enforce_learner_state(reply, moves, messages, conversation)
            hint_level = self._commit_move(conversation, reply.move)
            conversation.memory.add_turn('student', student_text)
            conversation.memory.add_turn('tutor', reply.text)
            return TutorTurn(
                move=reply.move,
                text=reply.text,
                hint_level=hint_level,
                learner_state=reply.learner_state,
                evidence=evidence,
                searched=searched,
            )

        raise llm.LLMError('Tutor loop ended without a final reply')  # unreachable

    def _run_search(
        self,
        call,
        student_text: str,
        lecture_id: str | None,
        current_ms: int | None,
    ) -> list[dict]:
        try:
            args = json.loads(call.function.arguments or '{}')
        except json.JSONDecodeError:
            args = {}
        query = (args.get('query') or student_text).strip()
        return self.index.search(
            query,
            current_lecture_id=lecture_id,
            current_ms=current_ms,
        )

    def _build_messages(
        self,
        student_text: str,
        conversation: Conversation,
        lecture_id: str | None,
        current_ms: int | None,
        moves: tuple[str, ...],
    ) -> list[dict]:
        lecture = self.index.get_lecture(lecture_id) or {}
        context_lines = [
            f"Current lecture: {lecture.get('title') or 'unknown'}",
        ]
        if lecture.get('module_name'):
            context_lines.append(f"Module: {lecture['module_name']}")
        if current_ms is not None:
            context_lines.append(f'Student paused at: {_fmt_ms(current_ms)}')
        if lecture.get('summary'):
            context_lines.append(f"Lecture summary: {lecture['summary']}")
        context_lines.append(
            f'Withholding budget: {conversation.progression_step} of {MAX_NUDGES} spent. '
            f'Moves available this turn: {", ".join(moves)}.'
        )
        if conversation.memory.overflow_summary:
            context_lines.append(
                f'Earlier in this conversation (summary): '
                f'{conversation.memory.overflow_summary}'
            )
        system = '\n\n'.join([_CONSTITUTION, _MOVE_GUIDE, '\n'.join(context_lines)])
        # History goes in as real dialogue turns, not as text flattened into the
        # system block: the model has to recognise its own prior questions as its
        # own to avoid re-asking them.
        return [
            {'role': 'system', 'content': system},
            *conversation.memory.as_messages(),
            {'role': 'user', 'content': student_text},
        ]

    def _coerce_reply(self, message, moves: tuple[str, ...]):
        """Get a reply out of the final message, tolerating schema misses.

        Falls back to 'explanation', which is in every allowed move set, so a
        schema miss can never smuggle in a withholding move.
        """
        schema = reply_schema(moves)
        parsed = getattr(message, 'parsed', None)
        if isinstance(parsed, schema):
            return parsed
        content = (getattr(message, 'content', None) or '').strip()
        if not content:
            raise llm.LLMError('Model returned neither a parsed reply nor text content')
        try:
            data = json.loads(content)
            if isinstance(data, dict) and data.get('text'):
                move = data.get('move') if data.get('move') in moves else 'explanation'
                state = data.get('learner_state')
                return schema(
                    learner_state=state if state in LEARNER_STATES else 'stuck',
                    move=move,
                    text=str(data['text']),
                )
        except json.JSONDecodeError:
            pass
        # Plain prose from a model that ignored the schema: still a usable reply.
        return schema(learner_state='stuck', move='explanation', text=content)

    def _enforce_learner_state(self, reply, moves, messages, conversation):
        """Re-issue once if the model read a help request and nudged anyway.

        The learner read is the more reliable half of the output (the model is
        good at judging 'I don't know, help me'), so when the two disagree the
        read wins and the move set is narrowed. Bounded to one extra call: the
        narrowed schema cannot express a withholding move, so this cannot
        recur.
        """
        if reply.learner_state != 'asking_for_answer':
            return reply, moves
        if reply.move not in _NUDGE_MOVES:
            return reply, moves
        narrowed = allowed_moves(MAX_NUDGES, conversation.last_move)
        if narrowed == moves:
            return reply, moves
        log.info(
            f'Learner asked to be told but move was {reply.move!r}; '
            're-issuing without the withholding moves'
        )
        response = llm.chat_raw(
            messages,
            response_format=reply_schema(narrowed),
            temperature=TEMPERATURE,
        )
        return self._coerce_reply(response.choices[0].message, narrowed), narrowed

    def _commit_move(self, conversation: Conversation, move: str) -> int:
        """Spend or reset the withholding budget, and remember the move.

        The counter is deliberately unclamped. A counter that saturated at the
        cap would stop changing the state the model is shown once the cap was
        reached, removing the rising pressure to stop nudging.
        """
        conversation.last_move = move
        if move in _ESCALATING_MOVES:
            conversation.progression_step += 1
        else:
            conversation.progression_step = 0
        return conversation.progression_step
