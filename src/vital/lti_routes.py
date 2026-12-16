"""LTI 1.3 (Canvas) blueprint: OIDC initiation, launch validation, JWKS.

Security posture: a launch that fails validation gets a 403 error page and
never a session, so a forged or expired launch cannot reach the viewer. Nonce validation always runs unless an issuer is
explicitly allowlisted via LTI_NONCE_SKIP_ISS (an operational escape hatch
for Canvas-iframe cookie partitioning breaking pylti1p3's session-backed
nonce storage; default empty).
"""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path

import pylti1p3
from dotenv import load_dotenv
from flask import Blueprint, abort, jsonify, redirect, render_template, request, session, url_for
from pylti1p3.contrib.flask import FlaskMessageLaunch, FlaskOIDCLogin, FlaskRequest
from pylti1p3.tool_config import ToolConfDict, ToolConfJsonFile
from werkzeug.exceptions import HTTPException

from cryptography.hazmat.primitives.serialization import load_pem_private_key
from jwt.algorithms import RSAAlgorithm

load_dotenv(Path(__file__).resolve().parent / '.env')

log = logging.getLogger(__name__)

lti_bp = Blueprint('lti', __name__)

_HERE = Path(__file__).resolve().parent
TOOL_CONF_PATH = os.getenv('LTI_TOOL_CONF', str(_HERE / 'tool_conf.json'))

_CLAIM = 'https://purl.imsglobal.org/spec/lti/claim'


def _toolconf() -> ToolConfDict | ToolConfJsonFile:
    """Build the platform registration pylti1p3 validates launches against.

    LTI_REGISTRATION_JSON (the tool_conf.json content as one env var) is
    preferred: adding a course's deployment id then means editing a server
    environment variable and restarting, with no redeploy - deployment ids arrive one per
    course installation, and a redeploy to add one is a heavy, error-prone
    ritual. The tool's signing key comes from LTI_PRIVATE_KEY_PEM in that
    mode, so no key files ship with the app and the key the tool signs with
    is by construction the key its JWKS endpoint publishes.

    Falls back to the tool_conf.json file (copied from tool_conf.example.json;
    it references key files by absolute path) when the variable is unset.
    """
    raw = os.environ.get('LTI_REGISTRATION_JSON', '').strip()
    if not raw:
        return ToolConfJsonFile(TOOL_CONF_PATH)

    try:
        registrations = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f'LTI_REGISTRATION_JSON is not valid JSON ({e}). It must hold the same '
            'structure as tool_conf.json.'
        ) from e

    # File-based key references are meaningless in this mode; drop them so
    # pylti1p3 never tries to open a path that is not in the bundle.
    for blocks in registrations.values():
        for block in blocks if isinstance(blocks, list) else [blocks]:
            block.pop('private_key_file', None)
            block.pop('public_key_file', None)

    config = ToolConfDict(registrations)
    pem = private_key_pem()
    if pem:
        for iss, blocks in registrations.items():
            for block in blocks if isinstance(blocks, list) else [blocks]:
                config.set_private_key(iss, pem, client_id=block.get('client_id'))
    return config


def private_key_pem() -> str:
    """Read the tool's signing key, tolerating single-line env formatting.

    Many hosting panels (Posit Connect's Vars tab among them) take one-line
    values, so a PEM is often pasted either with literal \\n escapes or
    base64-encoded whole; a genuine
    multi-line value passes through untouched. Returns '' when unset.
    """
    raw = os.environ.get('LTI_PRIVATE_KEY_PEM', '').strip().strip('"').strip("'")
    if not raw:
        return ''
    if '-----BEGIN' not in raw:
        try:
            raw = base64.b64decode(raw, validate=True).decode('utf-8')
        except (ValueError, UnicodeDecodeError) as e:
            raise RuntimeError(
                'LTI_PRIVATE_KEY_PEM is neither a PEM block nor base64 of one. '
                'Regenerate it with scripts/generate_lti_key.py.'
            ) from e
    return raw.replace('\\n', '\n')


def _nonce_skip_allowed(iss: str) -> bool:
    allowlist = {
        entry.strip()
        for entry in os.environ.get('LTI_NONCE_SKIP_ISS', '').split(',')
        if entry.strip()
    }
    return iss in allowlist


def _launch_url() -> str:
    """The redirect_uri Canvas must see, byte-identical to the Developer Key.

    Canvas matches redirect_uri against the Redirect URIs registered on the
    Developer Key and refuses the launch on its own side, leaving nothing in
    this app's log. LTI_LAUNCH_URL therefore pins the literal registered
    value rather than deriving it. The url_for fallback is only correct when
    the reverse proxy supplies X-Forwarded-Prefix/-Proto/-Host (or sets
    SCRIPT_NAME), which is the deployment assumption most likely to be
    quietly wrong.
    """
    return (
        os.environ.get('LTI_LAUNCH_URL', '').strip()
        or url_for('lti.lti_launch', _external=True)
    )


class ExtendedLaunch(FlaskMessageLaunch):
    def validate_nonce(self):
        iss = self.get_iss()
        if _nonce_skip_allowed(iss):
            log.warning(f'Nonce validation SKIPPED for issuer {iss} (LTI_NONCE_SKIP_ISS)')
            return self
        return super().validate_nonce()


def _establish_session(launch_data: dict) -> None:
    """Write the launch claims into the Flask session.

    user_id prefers the Canvas custom variable but falls back to the standard
    `sub` claim, so placements without the custom variable still record a
    real per-student id instead of 'anonymous'.
    """
    context = launch_data.get(f'{_CLAIM}/context', {}) or {}
    custom = launch_data.get(f'{_CLAIM}/custom', {}) or {}
    session.update({
        'lti_launch': True,
        'user_id': custom.get('user_id') or launch_data.get('sub'),
        'roles': launch_data.get(f'{_CLAIM}/roles', []),
        'course_id': custom.get('canvas_course_id') or context.get('id'),
        'course_title': context.get('title'),
    })
    session.permanent = True


def _rejected(reason: str, error: Exception | None = None, launch=None):
    log.warning(f'LTI launch rejected ({reason}): {error}')
    if launch is not None:
        # 'Unable to find deployment' is the expected first failure for a
        # newly installed course, and the id that has to be registered is
        # only in the token body - log it, or it has to be chased through
        # Canvas's UI. Parsed but NOT validated: diagnostics only.
        body = (getattr(launch, '_jwt', None) or {}).get('body', {}) or {}
        log.warning(
            f'Rejected launch claimed iss={body.get("iss")!r} aud={body.get("aud")!r} '
            f'deployment_id={body.get(f"{_CLAIM}/deployment_id")!r}'
        )
    return render_template(
        'error.html',
        code=403,
        message='This launch could not be validated. Please relaunch the tool from Canvas.',
    ), 403


def _handle_callback(fr: FlaskRequest):
    """Validate an id_token POST and land the student on the viewer.

    Both routes accept the callback: the Developer Key's Redirect URI has
    pointed at /lti/login and at /lti/launch at different times, and a tool
    that answers on only one of them breaks the next time Canvas is edited.
    """
    launch = ExtendedLaunch(fr, _toolconf())
    try:
        launch.validate()
    except pylti1p3.exception.LtiException as e:
        return _rejected('invalid id_token', e, launch=launch)
    _establish_session(launch.get_launch_data())
    log.info('LTI launch validated; redirecting to viewer dashboard')
    # Straight to the viewer, never via url_for('index'): index() routes on
    # session['lti_launch'], and inside the Canvas iframe our cookie is
    # third-party, so a dropped cookie on that extra hop would show the
    # student the ADMIN PASSWORD PAGE.
    return redirect(url_for('viewer.dashboard'))


@lti_bp.route('/lti/login', methods=['GET', 'POST'])
def lti_login():
    """OIDC initiation, and also the id_token callback for older key configs."""
    fr = FlaskRequest()

    if request.form.get('id_token'):
        return _handle_callback(fr)

    launch_url = _launch_url()
    # The one value this app cannot verify itself: Canvas compares it to the
    # Developer Key and fails silently, on its side. Log it on every
    # initiation so the deployed value is never a guess.
    log.info(
        f'LTI OIDC initiation: redirect_uri={launch_url} '
        f'script_root={request.script_root!r} is_secure={request.is_secure} '
        f'x_forwarded_prefix={request.headers.get("X-Forwarded-Prefix")!r} '
        f'x_forwarded_proto={request.headers.get("X-Forwarded-Proto")!r}'
    )
    try:
        return FlaskOIDCLogin(fr, _toolconf()).redirect(launch_url)
    except pylti1p3.exception.OIDCException as e:
        return _rejected('OIDC initiation failed', e)


@lti_bp.route('/lti/launch', methods=['GET', 'POST'])
def lti_launch():
    """Where the Canvas Developer Key currently points its Redirect URI.

    GET is accepted so a stray browser hit renders the 403 'please relaunch'
    page rather than a bare 405.
    """
    return _handle_callback(FlaskRequest())


@lti_bp.route('/.well-known/jwks.json', methods=['GET'])
def jwks():
    """Publish the tool's public key; Canvas fetches this to verify our JWTs."""
    pem = private_key_pem()
    if not pem:
        abort(500, 'Missing LTI_PRIVATE_KEY_PEM')
    private_key = load_pem_private_key(pem.encode('utf-8'), password=None)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk['kid'] = os.getenv('LTI_KID', 'vital-key-1')
    jwk['alg'] = 'RS256'
    jwk['use'] = 'sig'
    return jsonify({'keys': [jwk]})


@lti_bp.errorhandler(Exception)
def _lti_unhandled(error: Exception):
    """Render a diagnostic page for config errors instead of a bare 500.

    pylti1p3 raises plain Exception for an unknown issuer, an unregistered
    client_id and a malformed tool conf, and raises some of those from inside
    launch.validate(). LtiException and OIDCException are its siblings, not
    its parents, so the per-route handlers cannot catch any of them, and
    without this handler every such mistake reaches Canvas as an empty 500.

    Registered for the Exception class, not for 500: Flask's
    handle_user_exception finds a class-keyed handler before
    handle_exception re-raises, so this still fires under TESTING=True. A
    500 handler would be bypassed in tests and never exercised.
    """
    if isinstance(error, HTTPException):
        return error  # abort(), 404 and 405 keep their own meanings
    log.error(f'LTI configuration error on {request.path}', exc_info=error)
    return render_template(
        'error.html',
        code=500,
        message='This tool is not fully configured for Canvas yet. The '
                'administrator has the details in the application log.',
    ), 500
