# app.py — Unified VITAL app with admin and viewer blueprints
import logging
import os
import sqlite3
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, redirect, url_for, session
from werkzeug.middleware.proxy_fix import ProxyFix

# Load .env FIRST, package-relative so it is found whatever the working
# directory.
load_dotenv(Path(__file__).resolve().parent / '.env')

from shared.env import resolve_secret_key

# Without this the app configures no logging at all, so every log.info is
# dropped and the LTI diagnostics (the redirect_uri we hand Canvas, the
# 'launch validated' line) are invisible in production.
#
# basicConfig alone is NOT enough, and the reason is worth stating: it
# returns early when the root logger already has handlers, which is the
# case under hosts that configure logging before importing this module
# (Posit Connect does). Root then keeps its WARNING level, log.error and
# log.warning get through, and log.info silently does not. So set the level
# on the root logger and its handlers explicitly, and do not call
# basicConfig(force=True), which would tear out the host's own handler and
# with it the host's log capture.
_LOG_LEVEL = logging.getLevelName(os.getenv('LOG_LEVEL', 'INFO').upper())
if not isinstance(_LOG_LEVEL, int):  # getLevelName returns a str for junk input
    _LOG_LEVEL = logging.INFO
logging.basicConfig(level=_LOG_LEVEL, format='%(levelname)s %(name)s: %(message)s')
_root_logger = logging.getLogger()
_root_logger.setLevel(_LOG_LEVEL)
for _handler in _root_logger.handlers:
    if _handler.level > _LOG_LEVEL:
        _handler.setLevel(_LOG_LEVEL)

log = logging.getLogger(__name__)

# ── Flask app setup ────────────────────────────────────────────────────────────
BASE_DIR = os.path.dirname(__file__)
app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static"),
)
# Raises in production when FLASK_SECRET is unset - a random per-process
# fallback there gives each worker its own key and breaks LTI sessions.
app.secret_key = resolve_secret_key()

# Make cookies work in the Canvas iframe and honor the reverse proxy's
# forwarded headers. Sessions marked permanent (at LTI launch / admin login)
# live 7 days.
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="None",
    SESSION_COOKIE_HTTPONLY=True,
    PREFERRED_URL_SCHEME="https",
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

# ── Database bootstrap (before any blueprint touches it) ──────────────────────
import storage

_db_location = None
try:
    _db_location = storage.resolve_db_path()
    # Stated plainly in the startup log so 'where is my database?' is always
    # one log-read away (the admin health card shows the same path). Printed
    # BEFORE bootstrap on purpose: when bootstrap fails it is almost always
    # the path itself (wrong location, or not writable by the RunAs user),
    # and printing afterwards meant the one fact needed to diagnose it was
    # the one fact never logged.
    print(f'VITAL database: {_db_location}', flush=True)
    storage.bootstrap(_db_location)
except (OSError, sqlite3.Error) as e:
    # Keep booting so the failure also surfaces in request logs, not only in
    # the startup log nobody reads. A misconfigured VITAL_DATA_DIR in
    # production raises RuntimeError above this and fails the deploy loudly,
    # on purpose.
    log.error(f'Database bootstrap failed for {_db_location}: {e}')

# ── CSRF token plumbing (validated per-blueprint on POSTs) ─────────────────────
from shared.security import csrf_token


@app.before_request
def _ensure_csrf_token():
    csrf_token()


@app.context_processor
def _inject_csrf_token():
    return {'csrf_token': csrf_token}


@app.context_processor
def _inject_report_url():
    # Optional feedback link; templates hide the button when it is empty.
    return {'report_url': os.environ.get('VITAL_REPORT_URL', '').strip()}


# ── Admin Blueprint (optional; behind password) ────────────────────────────────
from admin_routes import admin_bp

app.register_blueprint(admin_bp, url_prefix="/admin")

# ── Viewer Blueprint (student-facing) ────────────────────────────────────────────
from viewer_routes import viewer_bp

app.register_blueprint(viewer_bp)


# ── LTI Routes (optional; gracefully disabled if env vars missing) ────────────
try:
    from lti_routes import lti_bp

    app.register_blueprint(lti_bp)
except Exception as e:
    print(f"LTI routes disabled: {e}")

# ── Root redirect with LTI/direct routing ────────────────────────────────
@app.route("/")
def index():
    """
    Route to appropriate dashboard based on entry point:
    - LTI launch from Canvas → viewer dashboard
    - Direct access → admin dashboard
    """
    if session.get("lti_launch"):
        return redirect(url_for("viewer.dashboard"))
    return redirect(url_for("admin.dashboard"))


# ── Content Security Policy for Canvas iframe ────────────────────────────────
@app.after_request
def set_csp(response):
    """Allow Canvas to embed the viewer in an iframe."""
    response.headers["Content-Security-Policy"] = (
        "frame-ancestors 'self' https://*.canvas.harvard.edu https://canvas.harvard.edu https://*.instructure.com"
    )
    response.headers.pop("X-Frame-Options", None)
    return response


if __name__ == '__main__':
    # Local development only - production serves app:app through a WSGI
    # server (gunicorn, Posit Connect, ...), which never runs this block.
    from shared.env import env_flag

    app.run(host='127.0.0.1', port=int(os.getenv('PORT', '5000')), debug=env_flag('FLASK_DEBUG'))
