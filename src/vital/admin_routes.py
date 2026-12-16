"""Admin blueprint: instructor content management and student insights.

Auth model: password login (disabled entirely until ADMIN_PASSWORD is set),
or, on Posit Connect only, trust of Connect's authenticated-user header. That
header trust must be explicitly enabled (TRUST_POSIT_CONNECT_AUTH) because
the header is client-suppliable anywhere Connect's proxy isn't stripping it. All POSTs require a CSRF token - the Canvas iframe
forces SameSite=None cookies, so browsers will attach the session cookie to
cross-site form posts.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from hmac import compare_digest
from pathlib import Path

from dotenv import load_dotenv
from flask import (
    Blueprint, abort, jsonify, redirect, render_template, request, session, url_for,
)
from werkzeug.utils import secure_filename

# Sibling imports follow load_dotenv so their module-level env reads see .env.
load_dotenv(Path(__file__).resolve().parent / '.env')

import analytics
import ingest
import storage
from shared import llm
from shared.env import env_flag
from shared.panopto import extract_panopto_session_id
from shared.security import csrf_valid

log = logging.getLogger(__name__)

admin_bp = Blueprint('admin', __name__)

_HERE = Path(__file__).resolve().parent
UPLOAD_FOLDER = Path(os.getenv('UPLOAD_FOLDER', str(_HERE / 'uploads')))
TRANSCRIPT_EXTENSIONS = {'txt', 'vtt', 'srt'}
DOCUMENT_EXTENSIONS = {'pdf', 'docx', 'txt'}

UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)


def _db_path() -> str | Path:
    # Resolved per request (not at import) so tests and reconfiguration see
    # the current environment.
    return storage.resolve_db_path()


def _allowed(filename: str, extensions: set[str]) -> bool:
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in extensions


# ── auth ───────────────────────────────────────────────────────────────────

@admin_bp.before_request
def check_admin_auth():
    """Gate every admin endpoint; CSRF-check every admin POST."""
    if env_flag('ADMIN_DEV_BYPASS'):
        return None
    header_trusted = (
        env_flag('TRUST_POSIT_CONNECT_AUTH')
        and request.headers.get('RStudio-Connect-Credentials')
    )
    if not (header_trusted or session.get('admin_auth')):
        if request.endpoint == 'admin.login':
            if request.method == 'POST' and not csrf_valid():
                abort(403)
            return None
        return redirect(url_for('admin.login'))
    if request.method == 'POST' and not csrf_valid():
        abort(403)
    return None


@admin_bp.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        configured = os.environ.get('ADMIN_PASSWORD', '')
        if not configured:
            return render_template(
                'admin/login.html',
                error='Password login is disabled: ADMIN_PASSWORD is not set on the server.',
            )
        if compare_digest(request.form.get('password', ''), configured):
            session['admin_auth'] = True
            session.permanent = True
            return redirect(url_for('admin.dashboard'))
        return render_template('admin/login.html', error='Incorrect password')
    return render_template('admin/login.html')


@admin_bp.route('/logout')
def logout():
    session.pop('admin_auth', None)
    return redirect(url_for('admin.login'))


# ── dashboard ──────────────────────────────────────────────────────────────

@admin_bp.route('/')
def dashboard():
    conn = storage.connect(_db_path())
    try:
        videos = [dict(r) for r in storage.list_lectures(conn, source_type='video')]
        documents = [dict(r) for r in storage.list_lectures(conn, source_type='document')]
    finally:
        conn.close()
    health = storage.db_health(_db_path())
    if health['size_bytes'] is not None:
        health['size_human'] = f"{health['size_bytes'] / 1_048_576:.1f} MB"
    else:
        health['size_human'] = 'n/a'
    return render_template(
        'admin/dashboard.html',
        videos=videos,
        documents=documents,
        health=health,
    )


# ── content ingestion ──────────────────────────────────────────────────────

def _ingest_replacing_title(title: str, **kwargs) -> tuple[int, bool]:
    """Ingest a source; if a lecture with this title already exists, replace it.

    New content is ingested first and the old row deleted only afterwards, so
    a failed ingest never destroys the existing lecture.
    """
    conn = storage.connect(_db_path())
    try:
        existing = storage.find_lecture_by_title(conn, title)
    finally:
        conn.close()
    lecture_id, count = ingest.ingest_source(_db_path(), title=title, **kwargs)
    replaced = False
    if existing and existing['id'] != lecture_id:
        conn = storage.connect(_db_path())
        try:
            storage.delete_lecture(conn, existing['id'])
        finally:
            conn.close()
        replaced = True
    return count, replaced


@admin_bp.route('/add-video', methods=['GET', 'POST'])
def add_video():
    if request.method != 'POST':
        return render_template('admin/add_video.html', form={})

    form = request.form
    title = form.get('title', '').strip()
    module_name = form.get('module_name', '').strip() or None
    viewer_url = form.get('viewer_url', '').strip()

    def fail(message: str):
        return render_template('admin/add_video.html', error=message, form=form)

    if not title or not viewer_url:
        return fail('Title and Viewer URL are required')
    panopto_session_id = extract_panopto_session_id(viewer_url)
    if not panopto_session_id:
        return fail('Invalid Panopto viewer URL. It must contain ?id=<session uuid> - '
                    'copy the full address from the Panopto viewer page.')
    try:
        module_index = int(form.get('module_index')) if form.get('module_index', '').strip() else None
        session_index = int(form.get('session_index')) if form.get('session_index', '').strip() else None
    except ValueError:
        return fail('Module and lecture indices must be whole numbers')

    try:
        quiz_times_ms = ingest.parse_clock_times(form.get('quiz_times', ''))
    except ValueError as e:
        return fail(f'Quiz times: {e}')

    transcript = request.files.get('transcript')
    if transcript is None or not transcript.filename:
        return fail('Transcript file is required')
    if not _allowed(transcript.filename, TRANSCRIPT_EXTENSIONS):
        return fail('Transcript must be a .txt, .vtt, or .srt file')

    ext = secure_filename(transcript.filename).rsplit('.', 1)[1].lower()
    temp_path = UPLOAD_FOLDER / f'{uuid.uuid4()}.{ext}'
    try:
        transcript.save(str(temp_path))
        count, replaced = _ingest_replacing_title(
            title,
            file_path=temp_path,
            module_name=module_name,
            module_index=module_index,
            session_index=session_index,
            viewer_url=viewer_url,
            panopto_session_id=panopto_session_id,
            source_type='video',
            quiz_times_ms=quiz_times_ms or None,
        )
    except (ValueError, llm.LLMError) as e:
        log.warning(f'Video ingest failed for {title!r}: {e}')
        return fail(f'Could not ingest the transcript: {e}')
    finally:
        temp_path.unlink(missing_ok=True)

    verb = 'replaced' if replaced else 'added'
    return render_template(
        'admin/add_video.html',
        success=f'Video {verb} successfully with {count} snippets!',
        form={},
    )


@admin_bp.route('/add-document', methods=['GET', 'POST'])
def add_document():
    if request.method != 'POST':
        return render_template('admin/add_document.html', form={})

    form = request.form
    title = form.get('title', '').strip()
    module_name = form.get('module_name', '').strip() or None

    def fail(message: str):
        return render_template('admin/add_document.html', error=message, form=form)

    if not title:
        return fail('Document title is required')
    document = request.files.get('document')
    if document is None or not document.filename:
        return fail('Document file is required')
    if not _allowed(document.filename, DOCUMENT_EXTENSIONS):
        return fail('Document must be a .pdf, .docx, or .txt file')

    ext = secure_filename(document.filename).rsplit('.', 1)[1].lower()
    temp_path = UPLOAD_FOLDER / f'{uuid.uuid4()}.{ext}'
    try:
        document.save(str(temp_path))
        count, replaced = _ingest_replacing_title(
            title,
            file_path=temp_path,
            module_name=module_name,
            source_type='document',
        )
    except (ValueError, llm.LLMError, ImportError) as e:
        log.warning(f'Document ingest failed for {title!r}: {e}')
        return fail(f'Could not ingest the document: {e}')
    finally:
        temp_path.unlink(missing_ok=True)

    verb = 'replaced' if replaced else 'added'
    return render_template(
        'admin/add_document.html',
        success=f'Document {verb} successfully with {count} snippets!',
        form={},
    )


@admin_bp.route('/delete-source/<lecture_id>', methods=['POST'])
def delete_source(lecture_id: str):
    conn = storage.connect(_db_path())
    try:
        if storage.get_lecture(conn, lecture_id) is None:
            return jsonify({'success': False, 'message': 'Source not found'}), 404
        storage.delete_lecture(conn, lecture_id)
    finally:
        conn.close()
    return jsonify({'success': True, 'message': 'Source deleted successfully'})


@admin_bp.route('/api/snippet-count/<lecture_id>', methods=['GET'])
def snippet_count(lecture_id: str):
    conn = storage.connect(_db_path())
    try:
        count = storage.snippet_count(conn, lecture_id)
    finally:
        conn.close()
    return jsonify({'lecture_id': lecture_id, 'snippet_count': count})


# ── student insights ────────────────────────────────────────────────────────

_UNASSIGNED_LABEL = 'No Lecture Context'


def _parse_since(since_str: str | None) -> datetime:
    """Parse a YYYY-MM-DD since parameter, defaulting to 30 days ago (UTC)."""
    if since_str:
        try:
            return datetime.strptime(since_str, '%Y-%m-%d').replace(tzinfo=timezone.utc)
        except ValueError:
            log.warning(f'Ignoring malformed since parameter: {since_str!r}')
    return datetime.now(tz=timezone.utc) - timedelta(days=30)


def _db_lecture_title(lecture_title: str) -> str | None:
    """Translate the UI sentinel back to None for DB queries.

    Null-titled turns are stored as NULL; the UI represents them as
    _UNASSIGNED_LABEL so they can be routed and linked.
    """
    return None if lecture_title == _UNASSIGNED_LABEL else lecture_title


def _turns_in_window(since: datetime, until: datetime, lecture_title: str | None) -> list[dict]:
    conn = storage.connect(_db_path())
    try:
        return storage.get_chat_turns(
            conn,
            since_utc=since.isoformat(),
            until_utc=until.isoformat(),
            lecture_title=lecture_title,
        )
    finally:
        conn.close()


@admin_bp.route('/insights')
def insights():
    """Overview: per-lecture engagement stats for the selected date window."""
    since = _parse_since(request.args.get('since'))
    until = datetime.now(tz=timezone.utc)

    conn = storage.connect(_db_path())
    try:
        titles = storage.distinct_lecture_titles(
            conn, since_utc=since.isoformat(), until_utc=until.isoformat()
        )
    finally:
        conn.close()

    lecture_cards = []
    for title in titles:
        display_title = title if title is not None else _UNASSIGNED_LABEL
        turns = _turns_in_window(since, until, title)
        lecture_cards.append(analytics.compute_stats(turns, lecture_title=display_title))
    lecture_cards.sort(key=lambda s: s.off_topic_count, reverse=True)

    return render_template(
        'admin/insights.html',
        lecture_cards=lecture_cards,
        since=since.strftime('%Y-%m-%d'),
        until=until.strftime('%Y-%m-%d'),
        error=None,
    )


@admin_bp.route('/insights/<path:lecture_title>')
def insights_lecture(lecture_title: str):
    """Drill-down: all turns for one lecture with stats and labelled transcript."""
    since = _parse_since(request.args.get('since'))
    until = datetime.now(tz=timezone.utc)

    turns = _turns_in_window(since, until, _db_lecture_title(lecture_title))
    stats = analytics.compute_stats(turns, lecture_title=lecture_title)

    return render_template(
        'admin/insights_lecture.html',
        lecture_title=lecture_title,
        stats=stats,
        turns=analytics.label_sessions(turns),
        since=since.strftime('%Y-%m-%d'),
        until=until.strftime('%Y-%m-%d'),
    )


@admin_bp.route('/insights/<path:lecture_title>/summarize', methods=['POST'])
def insights_summarize(lecture_title: str):
    """AJAX: generate and return an LLM pedagogical summary for one lecture."""
    since = _parse_since((request.get_json(silent=True) or {}).get('since'))
    until = datetime.now(tz=timezone.utc)

    turns = _turns_in_window(since, until, _db_lecture_title(lecture_title))
    if not turns:
        return jsonify({'error': 'No chat data found for this lecture in the selected window.'}), 404
    return jsonify(analytics.summarize(turns).model_dump())
