"""CSRF helpers shared by the admin and viewer blueprints.

Needed because the Canvas iframe forces SESSION_COOKIE_SAMESITE=None, which
re-enables classic cross-site request forgery on every authenticated POST.
Homegrown double-submit check: token in the session cookie, echoed back via
form field or X-CSRF-Token header.
"""

from __future__ import annotations

import hmac
import secrets

from flask import request, session


def csrf_token() -> str:
    """Return the session's CSRF token, minting one if absent."""
    token = session.get('csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['csrf_token'] = token
    return token


def csrf_valid() -> bool:
    """Check the current request's CSRF token against the session's."""
    expected = session.get('csrf_token', '')
    supplied = request.headers.get('X-CSRF-Token') or request.form.get('csrf_token', '')
    return bool(expected) and hmac.compare_digest(supplied, expected)
