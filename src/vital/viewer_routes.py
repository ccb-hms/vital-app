# viewer_routes.py — Viewer blueprint for students
import json
import logging
import os
import re
import time
import uuid
from dotenv import load_dotenv
from pathlib import Path
from collections import defaultdict
from urllib.parse import quote, urlencode

from flask import Blueprint, render_template, request, jsonify, session as flask_session

# Sibling imports follow load_dotenv so their module-level env reads see .env.
load_dotenv(Path(__file__).resolve().parent / '.env')

import retrieval
import storage
from shared import llm
from shared.panopto import extract_panopto_session_id
from shared.security import csrf_valid
from tutor import TutorEngine, store as conversation_store

log = logging.getLogger(__name__)

viewer_bp = Blueprint("viewer", __name__)

PANOPTO_SERVER = os.getenv("PANOPTO_SERVER", "harvard.hosted.panopto.com")

# A Panopto in-video quiz parks the playhead at its anchor while displayed;
# a paused position within this window of an anchor means the quiz is (very
# likely) on screen. Mirrored client-side in app.js - keep the values equal.
QUIZ_LOCK_WINDOW_MS = 5000
QUIZ_LOCK_MESSAGE = (
    'Chat is unavailable while a quiz is on screen - give it your best try first! '
    'After you answer, I am happy to go over the concepts with you.'
)


def _quiz_times_ms(lecture: dict | None) -> list[int]:
    if not lecture or not lecture.get('quiz_times_ms'):
        return []
    try:
        return [int(t) for t in json.loads(lecture['quiz_times_ms'])]
    except (ValueError, TypeError):
        log.warning(f"Unreadable quiz_times_ms on lecture {lecture.get('id')!r}")
        return []


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────


def normalize_server(host: str) -> str:
    """Normalize server hostname."""
    host = (host or "").strip()
    host = re.sub(r"^\s*https?://", "", host, flags=re.I)
    return host.strip("/ ")


def load_lectures_from_db():
    """Load all video lectures (not documents) from the database."""
    conn = storage.connect(storage.resolve_db_path())
    try:
        return [dict(row) for row in storage.list_lectures(conn, source_type='video')]
    finally:
        conn.close()


def group_lectures_by_module(lectures):
    """Group lectures into modules for dashboard display."""
    modules = defaultdict(list)

    for lecture in lectures:
        mod_index = lecture.get("module_index") or 0
        mod_name = lecture.get("module_name") or f"Module {mod_index}"
        modules[(mod_index, mod_name)].append(lecture)

    # Sort modules by index
    ordered = []
    for (mod_index, mod_name), lectures_in_mod in sorted(modules.items()):
        # Sort lectures within module
        lectures_in_mod = sorted(
            lectures_in_mod,
            key=lambda x: (x.get("session_index") or 0, x.get("title") or ""),
        )
        ordered.append(
            {"module_index": mod_index, "module_name": mod_name, "lectures": lectures_in_mod}
        )

    return ordered


def _survey_url(base: str, lecture_id: str, title: str) -> str:
    """The per-video Qualtrics link with the lecture attached, or '' if unset.

    Qualtrics captures query parameters into same-named Embedded Data fields,
    which is how a response records which video it credits. An empty base
    keeps the end-of-video pop-up off entirely.
    """
    if not base:
        return ''
    sep = '&' if '?' in base else '?'
    # quote_via=quote writes spaces as %20: '+' is only a space in form
    # encoding, and a title arriving as 'Lecture+1' would garble the export.
    params = urlencode({'lecture_id': lecture_id, 'lecture_title': title}, quote_via=quote)
    return base + sep + params


# ──────────────────────────────────────────────────────────────────────────────
# Routes
# ──────────────────────────────────────────────────────────────────────────────


@viewer_bp.route("/dashboard")
def dashboard():
    """Lecture dashboard listing all available videos."""
    server_host = normalize_server(PANOPTO_SERVER)
    lectures = load_lectures_from_db()
    modules = group_lectures_by_module(lectures)

    return render_template(
        "dashboard.html", server=f"https://{server_host}", modules=modules
    )


@viewer_bp.route("/watch/<lecture_id>")
def watch(lecture_id):
    """Watch a lecture with embedded player and chatbot."""
    server_host = normalize_server(PANOPTO_SERVER)

    conn = storage.connect(storage.resolve_db_path())
    try:
        lecture = storage.get_lecture(conn, lecture_id)
    finally:
        conn.close()

    if not lecture or lecture['source_type'] != 'video':
        return render_template("error.html", code=404, message="Lecture not found"), 404

    lecture = dict(lecture)
    title = lecture.get("title") or lecture_id

    # Symmetric fallback: either identifier can recover the other, so a
    # lecture registered with only a viewer_url or only a GUID still plays.
    panopto_session_id = lecture.get("panopto_session_id")
    viewer_url = lecture.get("viewer_url")
    if not panopto_session_id and viewer_url:
        panopto_session_id = extract_panopto_session_id(viewer_url)
    if not viewer_url and panopto_session_id:
        viewer_url = f"https://{server_host}/Panopto/Pages/Viewer.aspx?id={panopto_session_id}"
    if not (panopto_session_id or viewer_url):
        return render_template(
            "error.html", code=404, message="This lecture has no playable video source"
        ), 404
    # With a viewer_url but no derivable GUID, the page still renders: the
    # frontend shows the open-in-Panopto fallback instead of the embed.

    return render_template(
        "player.html",
        server=f"https://{server_host}",
        vital_session_id=lecture_id,
        panopto_session_id=panopto_session_id,
        viewer_url=viewer_url,
        title=title,
        quiz_times_ms=_quiz_times_ms(lecture),
        survey_url=_survey_url(
            base=os.environ.get('VITAL_SURVEY_URL', '').strip(),
            lecture_id=lecture_id,
            title=title,
        ),
    )



# ──────────────────────────────────────────────────────────────────────────────
# Chat Endpoint
# ──────────────────────────────────────────────────────────────────────────────


RETRY_MESSAGE = (
    'Sorry - I hit a temporary problem answering that. Please try again in a moment.'
)


def _viewer_identity() -> tuple[str, str | None]:
    """The user identity for conversation keying and logging.

    LTI launches write a flat user_id into the session; anonymous visitors get
    a stable per-browser id so their conversation still coheres across turns
    and is never shared with another visitor.
    """
    user_id = flask_session.get('user_id')
    if not user_id:
        user_id = flask_session.setdefault('viewer_uid', f'anon-{uuid.uuid4().hex[:12]}')
    return user_id, flask_session.get('course_id')


@viewer_bp.route("/chat", methods=["POST"])
def chat():
    """One tutoring turn: route to the per-(user, lecture) conversation."""
    # SameSite=None cookies (required for the Canvas iframe) make CSRF real;
    # the player page injects the token and app.js echoes it per request.
    if not csrf_valid():
        return jsonify({'error': 'invalid CSRF token'}), 403

    # Rollout ladder for requiring an LTI session on this open-LLM-spend
    # endpoint: 'log' (default) observes who would be rejected before
    # 'enforce' flips on - a hard cut risks locking out a live course if
    # iframe cookie partitioning drops the session cookie.
    auth_mode = os.environ.get('CHAT_AUTH_MODE', 'log').lower()
    if not (flask_session.get('lti_launch') or flask_session.get('admin_auth')):
        if auth_mode == 'enforce':
            return jsonify({
                'error': 'unauthenticated',
                'response': 'Please open this page through your course in Canvas to use the chat.',
            }), 401
        if auth_mode == 'log':
            log.warning(
                f'/chat without an LTI session (CHAT_AUTH_MODE=log): '
                f'ua={request.user_agent.string[:80]!r}'
            )

    data = request.get_json(silent=True) or {}
    lecture_id = data.get('lecture_id') or data.get('session_id')
    t_seconds = data.get('t_seconds')
    msg_raw = data.get('message')
    msg = (msg_raw if isinstance(msg_raw, str) else '').strip()

    # Empty messages are a client bug, not a conversation turn - never logged.
    if not msg or msg.lower() in ('undefined', 'null'):
        return jsonify({'error': 'empty message'}), 400

    user_id, course_id = _viewer_identity()
    db_path = storage.resolve_db_path()
    index = retrieval.get_index(db_path)
    engine = TutorEngine(index)
    current_ms = int(float(t_seconds) * 1000) if t_seconds is not None else None

    def _new_conversation_id() -> str:
        conn = storage.connect(db_path)
        try:
            return storage.create_conversation(
                conn, user_id=user_id, course_id=course_id, lecture_id=lecture_id
            )
        finally:
            conn.close()

    conversation = conversation_store.get_or_create(
        (user_id, lecture_id or ''), _new_conversation_id
    )
    lecture = index.get_lecture(lecture_id)

    # Server-side twin of the client quiz lockout: re-enabling the input via
    # devtools doesn't get past this, and the turn is logged for the
    # instructor. Only enforceable when the client reports a position;
    # content-level protection lives in the tutor's integrity policy.
    quiz_anchors = _quiz_times_ms(lecture)
    if current_ms is not None and any(
        abs(current_ms - anchor) <= QUIZ_LOCK_WINDOW_MS for anchor in quiz_anchors
    ):
        conn = storage.connect(db_path)
        try:
            storage.insert_chat_turn(conn, {
                'conversation_id': conversation.id,
                'lecture_id': lecture_id,
                'lecture_title': lecture['title'] if lecture else None,
                'user_id': user_id,
                'course_id': course_id,
                'paused_seconds': float(t_seconds),
                'request_text': msg,
                'response_text': QUIZ_LOCK_MESSAGE,
                'move': 'quiz_lockout',
                'is_offtopic': False,
                'used_rag': False,
            })
        finally:
            conn.close()
        return jsonify({'response': QUIZ_LOCK_MESSAGE})

    start = time.perf_counter()
    error = None
    with conversation.lock:
        try:
            turn = engine.respond(
                student_text=msg,
                conversation=conversation,
                lecture_id=lecture_id,
                current_ms=current_ms,
            )
        except llm.LLMError as e:
            log.error(f'Tutor turn failed for conversation {conversation.id}: {e}')
            error = str(e)
            turn = None
    latency_ms = int((time.perf_counter() - start) * 1000)

    scores = [e['score_raw'] for e in turn.evidence] if turn else []
    row = {
        'conversation_id': conversation.id,
        'lecture_id': lecture_id,
        'lecture_title': lecture['title'] if lecture else None,
        'user_id': user_id,
        'course_id': course_id,
        'paused_seconds': float(t_seconds) if t_seconds is not None else None,
        'request_text': msg,
        'response_text': turn.text if turn else RETRY_MESSAGE,
        'move': turn.move if turn else None,
        'hint_level': turn.hint_level if turn else None,
        'learner_state': turn.learner_state if turn else None,
        'is_offtopic': turn.move == 'redirect' if turn else None,
        'used_rag': turn.searched if turn else None,
        'rag_hit_count': len(turn.evidence) if turn and turn.searched else None,
        'rag_top_score': max(scores) if scores else None,
        'rag_snippet_ids': [e['snippet_id'] for e in turn.evidence] if turn else None,
        'rag_context_preview': ' | '.join(e['text'] for e in turn.evidence)[:200] if turn and turn.evidence else None,
        'model': llm.chat_model_name(),
        'latency_ms': latency_ms,
        'error': error,
    }
    conn = storage.connect(db_path)
    try:
        storage.insert_chat_turn(conn, row)
    finally:
        conn.close()

    if turn is None:
        return jsonify({'response': RETRY_MESSAGE})
    return jsonify({'response': turn.text})


# ──────────────────────────────────────────────────────────────────────────────
# API Endpoints
# ──────────────────────────────────────────────────────────────────────────────


@viewer_bp.route("/api/lectures")
def api_lectures():
    """Return all lectures as JSON."""
    lectures = load_lectures_from_db()
    modules = group_lectures_by_module(lectures)
    return jsonify({"modules": modules})

