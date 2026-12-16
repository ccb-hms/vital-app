"""Admin auth matrix, CSRF enforcement, and content-management flow."""

from __future__ import annotations

import io
import re

import pytest

import storage

# The two cues sit 10 minutes apart so merge_small_cues keeps them separate.
VTT = (
    'WEBVTT\n\n'
    '00:00:01.000 --> 00:00:03.000\nMitochondria are the powerhouse of the cell.\n\n'
    '00:10:00.000 --> 00:10:05.000\nThe cell membrane controls transport.\n'
)
PANOPTO_URL = 'https://harvard.hosted.panopto.com/Panopto/Pages/Viewer.aspx?id=a1b2c3d4-e5f6-7890-abcd-ef1234567890'


@pytest.fixture()
def fresh_db(tmp_path, monkeypatch):
    """Point the app at a per-test database (routes resolve the path per request)."""
    data_dir = tmp_path / 'data'
    monkeypatch.setenv('VITAL_DATA_DIR', str(data_dir))
    storage.bootstrap(data_dir / 'vital.db')
    return data_dir / 'vital.db'


def _login(client, monkeypatch, password='hunter2'):
    monkeypatch.setenv('ADMIN_PASSWORD', password)
    page = client.get('/admin/login').get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    resp = client.post('/admin/login', data={'password': password, 'csrf_token': token})
    assert resp.status_code == 302
    return token


# ── auth matrix ────────────────────────────────────────────────────────────

def test_unauthenticated_redirects_to_login(app_client):
    resp = app_client.get('/admin/')
    assert resp.status_code == 302
    assert '/admin/login' in resp.headers['Location']


def test_forged_connect_header_is_ignored_without_trust_env(app_client):
    # This header is client-suppliable, so it grants nothing unless header
    # trust is explicitly enabled.
    resp = app_client.get('/admin/', headers={'RStudio-Connect-Credentials': 'x'})
    assert resp.status_code == 302


def test_connect_header_honored_when_trust_enabled(app_client, monkeypatch, fresh_db):
    monkeypatch.setenv('TRUST_POSIT_CONNECT_AUTH', 'true')
    resp = app_client.get('/admin/', headers={'RStudio-Connect-Credentials': 'x'})
    assert resp.status_code == 200


def test_flask_debug_false_string_does_not_bypass_auth(app_client, monkeypatch):
    # A bare `if os.getenv("FLASK_DEBUG"):` would treat the string 'false'
    # (shipped in .env.example) as truthy and open the admin dashboard.
    monkeypatch.setenv('FLASK_DEBUG', 'false')
    resp = app_client.get('/admin/')
    assert resp.status_code == 302


def test_dev_bypass_flag(app_client, monkeypatch, fresh_db):
    monkeypatch.setenv('ADMIN_DEV_BYPASS', 'true')
    assert app_client.get('/admin/').status_code == 200


def test_login_disabled_without_configured_password(app_client, monkeypatch):
    # There is no default password: with ADMIN_PASSWORD unset, a common
    # guess must not log in.
    monkeypatch.delenv('ADMIN_PASSWORD', raising=False)
    page = app_client.get('/admin/login').get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    resp = app_client.post('/admin/login', data={'password': 'changeme', 'csrf_token': token})
    assert b'disabled' in resp.data
    assert app_client.get('/admin/').status_code == 302


def test_login_post_without_csrf_token_rejected(app_client, monkeypatch):
    monkeypatch.setenv('ADMIN_PASSWORD', 'hunter2')
    app_client.get('/admin/login')  # mints the session token
    resp = app_client.post('/admin/login', data={'password': 'hunter2'})
    assert resp.status_code == 403


def test_wrong_password_rejected(app_client, monkeypatch):
    monkeypatch.setenv('ADMIN_PASSWORD', 'hunter2')
    page = app_client.get('/admin/login').get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    resp = app_client.post('/admin/login', data={'password': 'nope', 'csrf_token': token})
    assert b'Incorrect password' in resp.data


# ── CSRF on authenticated POSTs ────────────────────────────────────────────

def test_delete_without_csrf_token_is_403(app_client, monkeypatch, fresh_db):
    _login(app_client, monkeypatch)
    resp = app_client.post('/admin/delete-source/nonexistent')
    assert resp.status_code == 403


def test_delete_with_csrf_header_passes_auth(app_client, monkeypatch, fresh_db):
    token = _login(app_client, monkeypatch)
    resp = app_client.post(
        '/admin/delete-source/nonexistent', headers={'X-CSRF-Token': token}
    )
    assert resp.status_code == 404  # auth+CSRF passed; the id simply doesn't exist


# ── content flow ───────────────────────────────────────────────────────────

def _post_video(client, token, title='Cell Biology', vtt=VTT):
    return client.post(
        '/admin/add-video',
        data={
            'title': title,
            'module_name': 'Module 1',
            'module_index': '1',
            'session_index': '1',
            'viewer_url': PANOPTO_URL,
            'transcript': (io.BytesIO(vtt.encode()), 'lecture.vtt'),
            'csrf_token': token,
        },
        content_type='multipart/form-data',
    )


def test_add_video_ingests_and_dashboard_lists_it(
    app_client, monkeypatch, fresh_db, fake_embed, fake_chat
):
    token = _login(app_client, monkeypatch)
    resp = _post_video(app_client, token)
    assert b'added successfully with 2 snippets' in resp.data
    dashboard = app_client.get('/admin/').get_data(as_text=True)
    assert 'Cell Biology' in dashboard
    assert 'Database Health' in dashboard


def test_reupload_same_title_replaces_not_duplicates(
    app_client, monkeypatch, fresh_db, fake_embed, fake_chat
):
    # Re-uploading a corrected transcript replaces the lecture instead of
    # adding a second one with duplicate snippets.
    token = _login(app_client, monkeypatch)
    _post_video(app_client, token)
    resp = _post_video(app_client, token)
    assert b'replaced successfully' in resp.data
    conn = storage.connect(fresh_db)
    lectures = conn.execute("SELECT COUNT(*) AS n FROM lectures WHERE title='Cell Biology'").fetchone()
    snippets = conn.execute('SELECT COUNT(*) AS n FROM snippets').fetchone()
    conn.close()
    assert lectures['n'] == 1
    assert snippets['n'] == 2


def test_add_video_rejects_pdf_as_transcript(app_client, monkeypatch, fresh_db):
    # Transcripts and documents have separate extension allowlists, so a
    # .pdf cannot pass as a transcript and be indexed with no timestamps.
    token = _login(app_client, monkeypatch)
    resp = app_client.post(
        '/admin/add-video',
        data={
            'title': 'T', 'viewer_url': PANOPTO_URL,
            'transcript': (io.BytesIO(b'%PDF'), 'notes.pdf'),
            'csrf_token': token,
        },
        content_type='multipart/form-data',
    )
    assert b'.txt, .vtt, or .srt' in resp.data


def test_add_video_stores_quiz_times(app_client, monkeypatch, fresh_db, fake_embed, fake_chat):
    token = _login(app_client, monkeypatch)
    resp = app_client.post(
        '/admin/add-video',
        data={
            'title': 'Quizzed Lecture', 'viewer_url': PANOPTO_URL,
            'quiz_times': '12:30, 25:10',
            'transcript': (io.BytesIO(VTT.encode()), 'lecture.vtt'),
            'csrf_token': token,
        },
        content_type='multipart/form-data',
    )
    assert b'added successfully' in resp.data
    conn = storage.connect(fresh_db)
    row = conn.execute("SELECT quiz_times_ms FROM lectures WHERE title='Quizzed Lecture'").fetchone()
    conn.close()
    assert row['quiz_times_ms'] == '[750000, 1510000]'


def test_add_video_rejects_malformed_quiz_times(app_client, monkeypatch, fresh_db):
    token = _login(app_client, monkeypatch)
    resp = app_client.post(
        '/admin/add-video',
        data={
            'title': 'T', 'viewer_url': PANOPTO_URL,
            'quiz_times': '12:99',
            'transcript': (io.BytesIO(VTT.encode()), 'lecture.vtt'),
            'csrf_token': token,
        },
        content_type='multipart/form-data',
    )
    assert b'Could not read time' in resp.data
    assert b'value="12:99"' in resp.data  # field preserved for correction


def test_add_video_error_preserves_form_fields(app_client, monkeypatch, fresh_db):
    token = _login(app_client, monkeypatch)
    resp = app_client.post(
        '/admin/add-video',
        data={
            'title': 'Kept Title', 'module_name': 'Kept Module',
            'viewer_url': 'https://example.org/not-panopto',
            'transcript': (io.BytesIO(VTT.encode()), 'lecture.vtt'),
            'csrf_token': token,
        },
        content_type='multipart/form-data',
    )
    assert b'Invalid Panopto viewer URL' in resp.data
    assert b'value="Kept Title"' in resp.data
    assert b'value="Kept Module"' in resp.data


def test_delete_source_removes_lecture(app_client, monkeypatch, fresh_db, fake_embed, fake_chat):
    token = _login(app_client, monkeypatch)
    _post_video(app_client, token)
    conn = storage.connect(fresh_db)
    lecture_id = conn.execute('SELECT id FROM lectures').fetchone()['id']
    conn.close()
    resp = app_client.post(
        f'/admin/delete-source/{lecture_id}', headers={'X-CSRF-Token': token}
    )
    assert resp.get_json()['success'] is True
    conn = storage.connect(fresh_db)
    assert conn.execute('SELECT COUNT(*) AS n FROM lectures').fetchone()['n'] == 0
    conn.close()


def test_viewer_dashboard_lists_ingested_video(
    app_client, monkeypatch, fresh_db, fake_embed, fake_chat
):
    token = _login(app_client, monkeypatch)
    _post_video(app_client, token)
    page = app_client.get('/dashboard').get_data(as_text=True)
    assert 'Cell Biology' in page
    assert '/watch/' in page
