"""Environment helpers shared by every VITAL module.

Centralizes the three env reads that are easy to get wrong: boolean flags
(string truthiness treats 'false' as on), the persistent data directory
(most hosts replace the app directory on redeploy), and the Flask session
secret (a per-process random fallback breaks LTI sessions across workers).
"""

from __future__ import annotations

import logging
import os
import secrets
from pathlib import Path

log = logging.getLogger(__name__)

_TRUTHY = {'1', 'true', 'yes', 'on'}


def on_posit_connect() -> bool:
    # Connect sets RSTUDIO_PRODUCT=CONNECT in every content process
    # (deprecated in favor of POSIT_PRODUCT; check both across versions).
    return 'CONNECT' in (
        os.environ.get('POSIT_PRODUCT', ''),
        os.environ.get('RSTUDIO_PRODUCT', ''),
    )


def is_production() -> bool:
    """True when the app must refuse unsafe defaults.

    Set VITAL_PRODUCTION=true on any server. Posit Connect is detected
    automatically, so the flag is optional there.
    """
    return env_flag('VITAL_PRODUCTION') or on_posit_connect()


def env_flag(name: str, default: bool = False) -> bool:
    """Read a boolean environment variable.

    Bare truthiness on env strings is a bug class (the string 'false' is
    truthy, which would turn an auth bypass on), so values are matched
    against an explicit truthy set. Empty/whitespace values are
    treated as unset.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUTHY


def resolve_data_dir() -> Path:
    """Locate the persistent data directory (not yet created).

    Most hosts replace the app directory on redeploy, so anything written
    inside it is lost; persistent data must live at an absolute path outside
    it, supplied via VITAL_DATA_DIR. The package-local fallback exists for
    local development only.
    """
    raw = os.environ.get('VITAL_DATA_DIR')
    if raw:
        path = Path(raw).expanduser()
        if is_production() and not path.is_absolute():
            # A relative path resolves against the process CWD - the app
            # directory - so the database would silently land where the next
            # redeploy destroys it.
            raise RuntimeError(
                f'VITAL_DATA_DIR must be an absolute server path in production, '
                f'got {raw!r}. Note that the path shown in an SFTP client may be '
                'relative to a chroot, not the real filesystem root - confirm the '
                'absolute path with the server admin.'
            )
        return path
    if is_production():
        raise RuntimeError(
            'VITAL_DATA_DIR is not set. In production set it to a persistent '
            'absolute path outside the app directory (e.g. /var/lib/vital) '
            'writable by the user the app runs as.'
        )
    return Path(__file__).resolve().parent.parent / 'data'


def resolve_secret_key() -> str:
    """Return the Flask session secret.

    A missing secret in production would give every worker process its own
    random key, invalidating session cookies (and therefore LTI launches)
    whenever a request lands on a different worker - fail loudly instead.
    """
    secret = os.environ.get('FLASK_SECRET')
    if secret:
        return secret
    if is_production():
        raise RuntimeError(
            'FLASK_SECRET is not set. Set it in the server environment; without '
            'it each worker generates its own key and sessions break randomly.'
        )
    log.warning('FLASK_SECRET is not set - using an ephemeral key (sessions reset on restart)')
    return secrets.token_hex(32)
