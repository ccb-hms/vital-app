"""watch() route tests: the Panopto id/viewer_url fallback and the survey link."""

from __future__ import annotations

import pytest

import storage

GUID = 'a1b2c3d4-e5f6-7890-abcd-ef1234567890'
VIEWER_URL = f'https://harvard.hosted.panopto.com/Panopto/Pages/Viewer.aspx?id={GUID}'


@pytest.fixture()
def watch_db(tmp_path, monkeypatch):
    data_dir = tmp_path / 'data'
    monkeypatch.setenv('VITAL_DATA_DIR', str(data_dir))
    path = data_dir / 'vital.db'
    storage.bootstrap(path)
    conn = storage.connect(path)
    rows = [
        ('both', 'Both Fields', VIEWER_URL, GUID),
        ('url-only', 'URL Only', VIEWER_URL, None),
        ('guid-only', 'GUID Only', None, GUID),
        ('url-no-guid', 'Unparseable URL', 'https://example.org/legacy-share-link', None),
        ('neither', 'Neither', None, None),
    ]
    for lecture_id, title, url, guid in rows:
        conn.execute(
            "INSERT INTO lectures (id, title, viewer_url, panopto_session_id, source_type)"
            " VALUES (?, ?, ?, ?, 'video')",
            (lecture_id, title, url, guid),
        )
    conn.commit()
    conn.close()
    return path


def test_watch_with_both_fields(app_client, watch_db):
    page = app_client.get('/watch/both')
    assert page.status_code == 200
    assert GUID in page.get_data(as_text=True)


def test_watch_injects_quiz_times(app_client, watch_db):
    conn = storage.connect(watch_db)
    conn.execute("UPDATE lectures SET quiz_times_ms = '[750000, 1510000]' WHERE id = 'both'")
    conn.commit()
    conn.close()
    text = app_client.get('/watch/both').get_data(as_text=True)
    assert 'window.QUIZ_TIMES_MS = [750000, 1510000]' in text


def test_watch_without_quiz_times_injects_empty_list(app_client, watch_db):
    text = app_client.get('/watch/both').get_data(as_text=True)
    assert 'window.QUIZ_TIMES_MS = []' in text


def test_watch_derives_guid_from_viewer_url(app_client, watch_db):
    # A lecture registered with only a viewer_url stays watchable: the GUID
    # is derived from the URL instead of failing with a 400.
    page = app_client.get('/watch/url-only')
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert f'window.PANOPTO_SESSION = "{GUID}"' in text


def test_watch_synthesizes_viewer_url_from_guid(app_client, watch_db):
    page = app_client.get('/watch/guid-only')
    assert page.status_code == 200
    assert 'Viewer.aspx?id=' in page.get_data(as_text=True)


def test_watch_unparseable_url_still_renders_with_fallback(app_client, watch_db):
    # No GUID derivable: the page renders with a null embed session so the
    # frontend shows the open-in-Panopto banner instead of a dead end.
    page = app_client.get('/watch/url-no-guid')
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert 'window.PANOPTO_SESSION = null' in text
    assert 'legacy-share-link' in text


def test_watch_with_no_source_is_404(app_client, watch_db):
    page = app_client.get('/watch/neither')
    assert page.status_code == 404


def test_watch_unknown_lecture_is_404(app_client, watch_db):
    assert app_client.get('/watch/nope').status_code == 404


SURVEY = 'https://example.qualtrics.com/jfe/form/SV_testsurvey'


@pytest.mark.parametrize(('base', 'lecture_id', 'title', 'expected'), [
    ('', 'abc', 'Lecture 1', ''),
    (SURVEY, 'abc', 'Lecture 1', f'{SURVEY}?lecture_id=abc&lecture_title=Lecture%201'),
    (f'{SURVEY}?src=vital', 'abc', 'A&B', f'{SURVEY}?src=vital&lecture_id=abc&lecture_title=A%26B'),
])
def test_survey_url(base, lecture_id, title, expected):
    from viewer_routes import _survey_url
    assert _survey_url(base=base, lecture_id=lecture_id, title=title) == expected


def test_watch_without_survey_url_renders_no_prompt(app_client, watch_db, monkeypatch):
    monkeypatch.delenv('VITAL_SURVEY_URL', raising=False)
    text = app_client.get('/watch/both').get_data(as_text=True)
    assert 'window.SURVEY_URL = ""' in text
    assert 'surveyDialog' not in text


def test_watch_with_survey_url_injects_lecture(app_client, watch_db, monkeypatch):
    monkeypatch.setenv('VITAL_SURVEY_URL', SURVEY)
    text = app_client.get('/watch/both').get_data(as_text=True)
    # tojson escapes '&' as & inside the <script> block
    injected = f'{SURVEY}?lecture_id=both\\u0026lecture_title=Both%20Fields'
    assert f'window.SURVEY_URL = "{injected}"' in text
    assert 'id="surveyDialog"' in text


def test_report_button_hidden_without_report_url(app_client, watch_db, monkeypatch):
    monkeypatch.delenv('VITAL_REPORT_URL', raising=False)
    for path in ('/dashboard', '/watch/both'):
        assert 'Report a Problem' not in app_client.get(path).get_data(as_text=True)


def test_report_button_links_report_url(app_client, watch_db, monkeypatch):
    monkeypatch.setenv('VITAL_REPORT_URL', 'https://example.test/feedback')
    for path in ('/dashboard', '/watch/both'):
        text = app_client.get(path).get_data(as_text=True)
        assert 'href="https://example.test/feedback"' in text
        assert 'Report a Problem' in text
