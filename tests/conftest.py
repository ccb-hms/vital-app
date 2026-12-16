"""Shared pytest scaffolding for VITAL.

The app is a flat module set (no installable package) served with src/vital
as the working directory, so tests import it exactly the way the WSGI server
does: with src/vital on sys.path.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src' / 'vital'
sys.path.insert(0, str(SRC_DIR))

# Import-time isolation: several modules read env at import, and load_dotenv
# never overrides existing values - so pinning these BEFORE the first app
# import keeps a developer's real .env out of the test run.
_DATA_TMP = tempfile.TemporaryDirectory(prefix='vital-test-data-')
os.environ['VITAL_DATA_DIR'] = _DATA_TMP.name
os.environ['RAG_DB_PATH'] = str(Path(_DATA_TMP.name) / 'rag.db')
os.environ.setdefault('FLASK_SECRET', 'test-secret')

# A real tool_conf.json references absolute server key paths that
# don't exist locally (pylti1p3 opens the key file at construction), so tests
# run against a self-contained conf with a placeholder key file.
_key_path = Path(_DATA_TMP.name) / 'test_lti_key.pem'
_key_path.write_text('placeholder - launch validation is monkeypatched in tests')
_conf_path = Path(_DATA_TMP.name) / 'tool_conf.json'
_conf_path.write_text(json.dumps({
    'https://canvas.test': [{
        'default': True,
        'client_id': 'test-client',
        'auth_login_url': 'https://canvas.test/api/lti/authorize_redirect',
        'auth_token_url': 'https://canvas.test/login/oauth2/token',
        'key_set_url': 'https://canvas.test/api/lti/security/jwks',
        'private_key_file': str(_key_path),
        'deployment_ids': ['test-deployment'],
    }],
}))
os.environ['LTI_TOOL_CONF'] = str(_conf_path)
# No real credentials may leak into tests; every LLM call is monkeypatched.
# LTI_REGISTRATION_JSON and LTI_LAUNCH_URL are scrubbed for a different
# reason: both override the tool_conf path pinned just above, so a developer's
# .env would otherwise decide which code path the LTI tests exercise.
for _var in (
    'OPENAI_API_KEY',
    'RSTUDIO_PRODUCT',
    'POSIT_PRODUCT',
    'VITAL_PRODUCTION',
    'FLASK_DEBUG',
    'ADMIN_PASSWORD',
    'AZURE_OPENAI_ENDPOINT',
    'AZURE_OPENAI_API_KEY',
    'LTI_REGISTRATION_JSON',
    'LTI_LAUNCH_URL',
    'LTI_PRIVATE_KEY_PEM',
):
    os.environ.pop(_var, None)


@pytest.fixture()
def app_client():
    """Flask test client, importing the app lazily so the env pins above apply."""
    from app import app

    app.config.update(TESTING=True)
    with app.test_client() as client:
        yield client


def keyword_vector(text: str, dim: int = 64) -> list[float]:
    """Deterministic embedding: word counts md5-hashed into dim buckets.

    Texts sharing words get high cosine similarity, so retrieval tests can
    assert ranking semantics without a real embedding model. md5 (not hash())
    keeps buckets stable across processes and runs.
    """
    import hashlib
    import math
    import re

    vec = [0.0] * dim
    for word in re.findall(r'\w+', text.lower()):
        bucket = int(hashlib.md5(word.encode()).hexdigest(), 16) % dim
        vec[bucket] += 1.0
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


@pytest.fixture()
def fake_embed(monkeypatch):
    """Replace shared.llm.embed_texts with the keyword embedding."""
    from shared import llm

    def _embed(texts):
        return [keyword_vector(t) for t in texts]

    monkeypatch.setattr(llm, 'embed_texts', _embed)
    return _embed


@pytest.fixture()
def fake_chat(monkeypatch):
    """Replace shared.llm.chat_text with a canned reply; returns the call log."""
    from shared import llm

    calls: list[dict] = []

    def _chat(messages, **kwargs):
        calls.append({'messages': messages, **kwargs})
        return 'canned summary'

    monkeypatch.setattr(llm, 'chat_text', _chat)
    return calls
