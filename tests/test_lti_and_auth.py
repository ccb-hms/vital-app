"""LTI validation behavior and the /chat auth-mode ladder."""

from __future__ import annotations

import json

import pytest
from pylti1p3.exception import LtiException

import lti_routes
import storage
from lti_routes import ExtendedLaunch, _nonce_skip_allowed

LAUNCH_DATA = {
    'sub': 'lti-sub-123',
    'https://purl.imsglobal.org/spec/lti/claim/roles': ['Learner'],
    'https://purl.imsglobal.org/spec/lti/claim/context': {'id': 'ctx1', 'title': 'Bio 101'},
    'https://purl.imsglobal.org/spec/lti/claim/custom': {},
}

# Text unique to the catch-all page, so a test can tell it apart from both the
# 403 rejection page and Werkzeug's default 500.
DIAGNOSTIC = 'not fully configured for Canvas yet'


def _post_id_token(client, path='/lti/login'):
    return client.post(path, data={'id_token': 'x', 'state': 'y'})


def _stub_launch(monkeypatch, launch_data):
    """Stub a launch the way pylti1p3 behaves: validate() returns self.

    The route calls validate() for its side effect and then get_launch_data()
    on the same instance, so patching only validate (returning a stand-in)
    would let the real _get_jwt_body run and attempt network validation.
    """
    monkeypatch.setattr(ExtendedLaunch, 'validate', lambda self: self)
    monkeypatch.setattr(ExtendedLaunch, 'get_launch_data', lambda self: launch_data)


class _RecordingOIDCLogin:
    """Captures the redirect_uri handed to Canvas, which is what matters."""

    recorded: list[str] = []

    def __init__(self, request, tool_conf):
        pass

    def redirect(self, launch_url):
        _RecordingOIDCLogin.recorded.append(launch_url)
        return 'stubbed-redirect', 302


@pytest.fixture()
def recorded_redirect_uri(monkeypatch):
    _RecordingOIDCLogin.recorded = []
    monkeypatch.setattr(lti_routes, 'FlaskOIDCLogin', _RecordingOIDCLogin)
    return _RecordingOIDCLogin.recorded


def test_failed_validation_is_403_not_a_login(app_client, monkeypatch):
    # A forged or expired id_token must never redirect into the viewer the
    # way a valid launch does.
    def boom(self):
        raise LtiException('bad token')

    monkeypatch.setattr(ExtendedLaunch, 'validate', boom)
    resp = _post_id_token(app_client)
    assert resp.status_code == 403
    with app_client.session_transaction() as sess:
        assert 'lti_launch' not in sess


def test_valid_launch_establishes_session(app_client, monkeypatch):
    _stub_launch(monkeypatch, LAUNCH_DATA)
    resp = _post_id_token(app_client)
    assert resp.status_code == 302
    assert '/dashboard' in resp.headers['Location']
    with app_client.session_transaction() as sess:
        assert sess['lti_launch'] is True
        # Without the Canvas custom variable, user_id falls back to the
        # standard sub claim rather than 'anonymous'.
        assert sess['user_id'] == 'lti-sub-123'
        assert sess['course_id'] == 'ctx1'


def test_custom_user_id_wins_over_sub(app_client, monkeypatch):
    data = dict(LAUNCH_DATA)
    data['https://purl.imsglobal.org/spec/lti/claim/custom'] = {'user_id': 'canvas-42'}

    _stub_launch(monkeypatch, data)
    _post_id_token(app_client)
    with app_client.session_transaction() as sess:
        assert sess['user_id'] == 'canvas-42'


def test_launch_endpoint_accepts_the_callback(app_client, monkeypatch):
    # /lti/launch is what the Canvas Developer Key's Redirect URI points at,
    # and it had no test coverage at all before this.
    _stub_launch(monkeypatch, LAUNCH_DATA)
    resp = _post_id_token(app_client, '/lti/launch')
    assert resp.status_code == 302
    with app_client.session_transaction() as sess:
        assert sess['lti_launch'] is True


def test_launch_redirects_to_the_viewer_not_the_root(app_client, monkeypatch):
    # /lti/launch must go straight to the viewer, not via url_for('index'),
    # which routes on session['lti_launch']. In the Canvas iframe our cookie
    # is third-party, so a dropped cookie on that hop would show the student
    # the admin password page.
    _stub_launch(monkeypatch, LAUNCH_DATA)
    location = _post_id_token(app_client, '/lti/launch').headers['Location']
    assert '/dashboard' in location
    assert location.rstrip('/') != ''


def test_oidc_initiation_points_at_the_launch_route(app_client, recorded_redirect_uri):
    # Canvas matches redirect_uri against the Developer Key, whose Redirect
    # URI is .../lti/launch. Sending /lti/login is rejected on Canvas's side
    # with nothing in our log.
    app_client.get('/lti/login?iss=https://canvas.test&login_hint=probe')
    assert len(recorded_redirect_uri) == 1
    assert recorded_redirect_uri[0].endswith('/lti/launch')


def test_launch_url_env_var_is_used_verbatim(app_client, recorded_redirect_uri, monkeypatch):
    # Canvas requires a byte-exact match, and url_for(_external=True) only
    # produces the right value if the proxy sends X-Forwarded-Prefix.
    pinned = 'https://connect.example.edu/vital/lti/launch'
    monkeypatch.setenv('LTI_LAUNCH_URL', pinned)
    app_client.get('/lti/login?iss=https://canvas.test&login_hint=probe')
    assert recorded_redirect_uri == [pinned]


def test_unknown_issuer_renders_a_diagnostic_page(app_client, monkeypatch):
    # pylti1p3's real message, raised as a plain Exception from
    # ToolConfDict.get_iss_config via validate_registration - a sibling of
    # LtiException, so the route's except clause cannot see it.
    def unknown_iss(self):
        raise Exception('iss https://canvas.harvard.edu not found in settings')

    monkeypatch.setattr(ExtendedLaunch, 'validate', unknown_iss)
    resp = _post_id_token(app_client, '/lti/launch')
    assert resp.status_code == 500
    assert DIAGNOSTIC in resp.get_data(as_text=True)


def test_malformed_registration_json_renders_diagnostic_page(app_client, monkeypatch):
    # Drives the real RuntimeError out of _toolconf, no monkeypatching of it.
    monkeypatch.setenv('LTI_REGISTRATION_JSON', '{ not json')
    resp = app_client.get('/lti/login?iss=https://canvas.test&login_hint=probe')
    assert resp.status_code == 500
    assert DIAGNOSTIC in resp.get_data(as_text=True)


def test_http_aborts_are_not_swallowed(app_client, monkeypatch):
    # The catch-all must pass HTTPException through, or abort(500, ...) and
    # every 404/405 would be rewritten as a config error.
    monkeypatch.delenv('LTI_PRIVATE_KEY_PEM', raising=False)
    resp = app_client.get('/.well-known/jwks.json')
    assert resp.status_code == 500
    assert DIAGNOSTIC not in resp.get_data(as_text=True)


@pytest.mark.parametrize(
    ('env_value', 'iss', 'expected'),
    [
        (None, 'https://canvas.instructure.com', False),  # default: always validate
        ('', 'https://canvas.instructure.com', False),
        ('https://canvas.instructure.com', 'https://canvas.instructure.com', True),
        ('https://a.example, https://b.example', 'https://b.example', True),
        ('https://a.example', 'https://b.example', False),
    ],
)
def test_nonce_skip_allowlist(monkeypatch, env_value, iss, expected):
    if env_value is None:
        monkeypatch.delenv('LTI_NONCE_SKIP_ISS', raising=False)
    else:
        monkeypatch.setenv('LTI_NONCE_SKIP_ISS', env_value)
    assert _nonce_skip_allowed(iss) is expected


# ── /chat auth-mode ladder ─────────────────────────────────────────────────

@pytest.fixture()
def chat_db(tmp_path, monkeypatch):
    data_dir = tmp_path / 'data'
    monkeypatch.setenv('VITAL_DATA_DIR', str(data_dir))
    storage.bootstrap(data_dir / 'vital.db')
    return data_dir / 'vital.db'


@pytest.fixture()
def canned_llm(monkeypatch):
    from types import SimpleNamespace

    from shared import llm
    from tutor import TutorReply

    def fake(messages, **kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            tool_calls=None,
            parsed=TutorReply(learner_state='attempting', move='direct_answer', text='ok'),
            content=None,
        ))])

    monkeypatch.setattr(llm, 'chat_raw', fake)


def _chat(client, with_lti=False):
    client.get('/dashboard')
    with client.session_transaction() as sess:
        token = sess['csrf_token']
        if with_lti:
            sess['lti_launch'] = True
            sess['user_id'] = 'student-1'
    return client.post(
        '/chat',
        data=json.dumps({'message': 'hi', 'lecture_id': None}),
        content_type='application/json',
        headers={'X-CSRF-Token': token},
    )


def test_chat_auth_enforce_rejects_anonymous(app_client, chat_db, canned_llm, monkeypatch):
    monkeypatch.setenv('CHAT_AUTH_MODE', 'enforce')
    assert _chat(app_client).status_code == 401


def test_chat_auth_enforce_allows_lti_session(app_client, chat_db, canned_llm, monkeypatch):
    monkeypatch.setenv('CHAT_AUTH_MODE', 'enforce')
    resp = _chat(app_client, with_lti=True)
    assert resp.status_code == 200
    assert resp.get_json()['response'] == 'ok'


def test_chat_auth_log_mode_allows_but_serves(app_client, chat_db, canned_llm, monkeypatch):
    monkeypatch.setenv('CHAT_AUTH_MODE', 'log')
    assert _chat(app_client).status_code == 200


def test_chat_auth_defaults_to_log(app_client, chat_db, canned_llm, monkeypatch):
    monkeypatch.delenv('CHAT_AUTH_MODE', raising=False)
    assert _chat(app_client).status_code == 200


# ── registration source (file vs env var) ──────────────────────────────────

_REGISTRATION = {
    'https://canvas.instructure.com': [{
        'default': True,
        'client_id': 'client-abc',
        'auth_login_url': 'https://canvas.instructure.com/api/lti/authorize_redirect',
        'auth_token_url': 'https://canvas.instructure.com/login/oauth2/token',
        'key_set_url': 'https://canvas.instructure.com/api/lti/security/jwks',
        'deployment_ids': ['12345:abcdef'],
        # Present on purpose: the env-var path must ignore file references.
        'private_key_file': '/path/to/tool_private_key.pem',
    }],
}


def test_registration_from_env_var_needs_no_key_files(monkeypatch):
    # Deployment ids can then be added by editing a server environment
    # variable instead of redeploying - and no .pem has to ship with the app.
    from lti_routes import _toolconf

    monkeypatch.setenv('LTI_REGISTRATION_JSON', json.dumps(_REGISTRATION))
    monkeypatch.setenv('LTI_PRIVATE_KEY_PEM', _sample_pem())
    config = _toolconf()
    registration = config.find_registration_by_params(
        'https://canvas.instructure.com', 'client-abc'
    )
    assert registration.get_client_id() == 'client-abc'
    assert config.find_deployment('https://canvas.instructure.com', '12345:abcdef')
    assert config.get_private_key(
        'https://canvas.instructure.com', client_id='client-abc'
    ).strip() == _sample_pem().strip()


def test_unknown_deployment_id_is_not_accepted(monkeypatch):
    from lti_routes import _toolconf

    monkeypatch.setenv('LTI_REGISTRATION_JSON', json.dumps(_REGISTRATION))
    config = _toolconf()
    assert config.find_deployment('https://canvas.instructure.com', 'not-installed') is None


def test_malformed_registration_json_raises_actionable_error(monkeypatch):
    from lti_routes import _toolconf

    monkeypatch.setenv('LTI_REGISTRATION_JSON', '{ not json')
    with pytest.raises(RuntimeError, match='valid JSON'):
        _toolconf()


def test_falls_back_to_tool_conf_file(monkeypatch):
    from pylti1p3.tool_config import ToolConfJsonFile

    from lti_routes import _toolconf

    monkeypatch.delenv('LTI_REGISTRATION_JSON', raising=False)
    assert isinstance(_toolconf(), ToolConfJsonFile)


# ── signing key formatting ─────────────────────────────────────────────────

_REAL_PEM = None


def _sample_pem() -> str:
    global _REAL_PEM
    if _REAL_PEM is None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        _REAL_PEM = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        ).private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
    return _REAL_PEM


def test_pem_accepts_escaped_newlines(monkeypatch):
    # One-line env fields (common in hosting panels) force the PEM to be
    # pasted with literal \n - passing that straight to the crypto loader
    # fails, which is how LTI silently breaks after configuration.
    import base64

    from lti_routes import private_key_pem

    monkeypatch.setenv('LTI_PRIVATE_KEY_PEM', _sample_pem().strip().replace('\n', '\\n'))
    assert private_key_pem() == _sample_pem().strip()

    monkeypatch.setenv('LTI_PRIVATE_KEY_PEM', _sample_pem())
    assert private_key_pem().strip() == _sample_pem().strip()

    encoded = base64.b64encode(_sample_pem().encode()).decode()
    monkeypatch.setenv('LTI_PRIVATE_KEY_PEM', encoded)
    assert private_key_pem().strip() == _sample_pem().strip()

    monkeypatch.delenv('LTI_PRIVATE_KEY_PEM', raising=False)
    assert private_key_pem() == ''


def test_jwks_endpoint_serves_a_key_from_a_single_line_pem(app_client, monkeypatch):
    monkeypatch.setenv('LTI_PRIVATE_KEY_PEM', _sample_pem().strip().replace('\n', '\\n'))
    monkeypatch.setenv('LTI_KID', 'vital-test-kid')
    body = app_client.get('/.well-known/jwks.json').get_json()
    assert body['keys'][0]['kid'] == 'vital-test-kid'
    assert body['keys'][0]['kty'] == 'RSA'


def test_garbage_pem_raises_actionable_error(monkeypatch):
    from lti_routes import private_key_pem

    monkeypatch.setenv('LTI_PRIVATE_KEY_PEM', 'not a pem and not base64 !!!')
    with pytest.raises(RuntimeError, match='scripts/generate_lti_key.py'):
        private_key_pem()
