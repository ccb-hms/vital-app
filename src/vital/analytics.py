"""Instructor-facing analysis of student chat turns.

Pure functions over chat_turns rows (dicts): no database access, no side
effects. compute_stats is instant math safe for every page load; summarize
is an LLM call made only on demand. unique_sessions counts distinct
per-student conversations - the metric the insights UI has always claimed
to show.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime

from pydantic import BaseModel

from shared import llm

log = logging.getLogger(__name__)

TRANSCRIPT_CHAR_CAP = 24_000


class LectureSummary(BaseModel):
    """Structured pedagogical summary of student chat activity for one lecture."""

    top_concepts_asked: list[str]
    common_confusions: list[str]
    off_topic_themes: str
    instructor_action_items: list[str]


class LectureStats(BaseModel):
    """Engagement statistics computed instantly from raw rows - no LLM needed."""

    lecture_title: str
    total_questions: int
    unique_sessions: int          # distinct student conversations
    on_topic_count: int
    off_topic_count: int
    on_topic_pct: float           # 0-100
    avg_hint_level: float         # 0-3; higher = students needed more scaffolding
    rag_success_rate: float       # % of on-topic turns where retrieval was used
    dialogue_state_counts: dict[str, int]


def _fmt_seconds(seconds: float | None) -> str:
    if seconds is None:
        return ''
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, sec = divmod(rem, 60)
    return f'{h}:{m:02d}:{sec:02d}' if h else f'{m}:{sec:02d}'


def _fmt_local(iso_timestamp: str | None) -> str:
    """Render a stored ISO timestamp for the drill-down UI.

    chat_turns stores ISO strings (SQLite has no datetime type); templates
    must never receive raw values expecting strftime. Degrades to the raw
    string rather than hiding a turn's time.
    """
    if not iso_timestamp:
        return ''
    try:
        return datetime.fromisoformat(iso_timestamp).strftime('%b %d, %Y %I:%M %p')
    except ValueError:
        return iso_timestamp


def compute_stats(turns: list[dict], lecture_title: str = '') -> LectureStats:
    """Derive engagement stats from chat_turns rows.

    Error turns are excluded from averages but counted in totals so nothing
    is silently dropped.
    """
    total = len(turns)
    on_topic = sum(1 for t in turns if not t.get('is_offtopic'))
    conversations = {t.get('conversation_id') or f'__anon_{i}__' for i, t in enumerate(turns)}

    hint_turns = [
        t for t in turns
        if not t.get('is_offtopic') and t.get('hint_level') is not None and not t.get('error')
    ]
    avg_hint = (
        round(sum(t['hint_level'] for t in hint_turns) / len(hint_turns), 2)
        if hint_turns else 0.0
    )

    on_topic_turns = [t for t in turns if not t.get('is_offtopic')]
    rag_success = (
        round(sum(1 for t in on_topic_turns if t.get('used_rag')) / len(on_topic_turns) * 100, 1)
        if on_topic_turns else 0.0
    )

    state_counts = Counter(
        t.get('move') or 'unknown' for t in turns if not t.get('error')
    )

    return LectureStats(
        lecture_title=lecture_title,
        total_questions=total,
        unique_sessions=len(conversations),
        on_topic_count=on_topic,
        off_topic_count=total - on_topic,
        on_topic_pct=round(on_topic / total * 100, 1) if total else 0.0,
        avg_hint_level=avg_hint,
        rag_success_rate=rag_success,
        dialogue_state_counts=dict(state_counts),
    )


def summarize(turns: list[dict]) -> LectureSummary:
    """Generate a structured pedagogical summary via the LLM.

    The context block includes the tutor's move, hint level, and video
    timestamp so the model can make time-aware observations. Degrades to an
    empty summary on LLM failure - the stats above still render.
    """
    if not turns:
        return _empty_summary()

    lines = []
    for t in turns:
        ts = _fmt_seconds(t.get('paused_seconds'))
        ts_note = f' [at {ts}]' if ts else ''
        scope = ' [outside lecture scope]' if t.get('is_offtopic') else ''
        hint = t.get('hint_level')
        hint_note = f' [hints needed: {hint}]' if hint else ''
        lines.append(f"Student{ts_note}: {t.get('request_text', '')}{scope}")
        lines.append(f"Tutor [{t.get('move') or 'unknown'}{hint_note}]: {t.get('response_text', '')}")
    transcript = '\n'.join(lines)
    if len(transcript) > TRANSCRIPT_CHAR_CAP:
        transcript = transcript[:TRANSCRIPT_CHAR_CAP] + '\n[transcript truncated]'

    messages = [
        {
            'role': 'system',
            'content': (
                'You are an experienced teaching assistant helping an instructor understand '
                'how students are engaging with a lecture via an AI tutoring chatbot. '
                'Each tutor turn is labelled with the pedagogical move chosen '
                '(e.g. socratic_probe, hint, explanation, redirect) and how many hints were '
                'needed. Video timestamps show where in the lecture each question arose. '
                'Analyse the transcript and respond with a structured JSON summary. '
                "Be concise and concrete. Frame everything from the instructor's perspective."
            ),
        },
        {
            'role': 'user',
            'content': (
                f'Conversation transcript:\n\n{transcript}\n\n'
                'Identify:\n'
                '1. The main concepts students asked about (top_concepts_asked)\n'
                '2. Where students consistently struggled or needed multiple hints (common_confusions)\n'
                '3. Recurring themes in questions outside the lecture scope (off_topic_themes)\n'
                '4. Concrete actions the instructor could take: re-record a segment, add a resource, '
                'clarify a concept in class (instructor_action_items)\n'
                'If timestamps are present, note which parts of the lecture generated the most questions.'
            ),
        },
    ]
    try:
        response = llm.chat_raw(messages, response_format=LectureSummary)
        parsed = response.choices[0].message.parsed
        return parsed or _empty_summary()
    except llm.LLMError as e:
        log.warning(f'Lecture summary generation failed: {e}')
        return _empty_summary()


def _empty_summary() -> LectureSummary:
    return LectureSummary(
        top_concepts_asked=[],
        common_confusions=[],
        off_topic_themes='Could not generate summary.',
        instructor_action_items=[],
    )


def label_sessions(turns: list[dict]) -> list[dict]:
    """Replace conversation ids with anonymous labels (Session A, B, C...).

    Adds 'session_label' and 'paused_fmt' keys for the drill-down template;
    no stored data is modified.
    """
    label_map: dict[str, str] = {}
    labelled = []
    for i, t in enumerate(turns):
        key = str(t.get('conversation_id') or f'__anon_{i}__')
        if key not in label_map:
            label_map[key] = _index_to_label(len(label_map))
        row = dict(t)
        row['session_label'] = label_map[key]
        row['paused_fmt'] = _fmt_seconds(t.get('paused_seconds'))
        row['created_at_fmt'] = _fmt_local(t.get('created_at_local'))
        labelled.append(row)
    return labelled


def _index_to_label(n: int) -> str:
    """Zero-based index to a spreadsheet-style label: A, B, ..., Z, AA..."""
    label = ''
    n += 1
    while n > 0:
        n, remainder = divmod(n - 1, 26)
        label = chr(65 + remainder) + label
    return f'Session {label}'
