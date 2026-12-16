"""Table tests for shared.env helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from shared.env import env_flag, resolve_data_dir, resolve_secret_key


@pytest.mark.parametrize(
    ('raw', 'default', 'expected'),
    [
        ('1', False, True),
        ('true', False, True),
        ('True', False, True),
        ('YES', False, True),
        ('on', False, True),
        # The string 'false' is truthy in Python, so a bare
        # `if os.getenv("FLASK_DEBUG"):` check would turn .env.example's
        # FLASK_DEBUG=false into an admin auth bypass.
        ('false', False, False),
        ('false', True, False),
        ('0', True, False),
        ('no', True, False),
        ('garbage', True, False),
        ('', True, True),  # empty means unset, keep the default
        ('   ', False, False),
        (None, True, True),
        (None, False, False),
    ],
)
def test_env_flag(monkeypatch, raw, default, expected):
    if raw is None:
        monkeypatch.delenv('X_TEST_FLAG', raising=False)
    else:
        monkeypatch.setenv('X_TEST_FLAG', raw)
    assert env_flag('X_TEST_FLAG', default=default) is expected


def test_data_dir_prefers_env(monkeypatch, tmp_path):
    monkeypatch.setenv('VITAL_DATA_DIR', str(tmp_path / 'persist'))
    assert resolve_data_dir() == tmp_path / 'persist'


def test_data_dir_missing_on_posit_connect_raises(monkeypatch):
    monkeypatch.delenv('VITAL_DATA_DIR', raising=False)
    monkeypatch.setenv('RSTUDIO_PRODUCT', 'CONNECT')
    with pytest.raises(RuntimeError, match='VITAL_DATA_DIR'):
        resolve_data_dir()


def test_relative_data_dir_on_posit_connect_raises(monkeypatch):
    # A relative VITAL_DATA_DIR resolves against the app directory, so the
    # database would silently land where the next redeploy destroys it - and
    # nowhere the operator is looking.
    monkeypatch.setenv('VITAL_DATA_DIR', 'vital-data')
    monkeypatch.setenv('RSTUDIO_PRODUCT', 'CONNECT')
    with pytest.raises(RuntimeError, match='absolute'):
        resolve_data_dir()


def test_relative_data_dir_allowed_locally(monkeypatch):
    monkeypatch.setenv('VITAL_DATA_DIR', 'vital-data')
    monkeypatch.delenv('RSTUDIO_PRODUCT', raising=False)
    monkeypatch.delenv('POSIT_PRODUCT', raising=False)
    assert resolve_data_dir() == Path('vital-data')


def test_posit_product_also_detects_connect(monkeypatch):
    # Connect deprecated RSTUDIO_PRODUCT in favor of POSIT_PRODUCT.
    monkeypatch.delenv('VITAL_DATA_DIR', raising=False)
    monkeypatch.delenv('RSTUDIO_PRODUCT', raising=False)
    monkeypatch.setenv('POSIT_PRODUCT', 'CONNECT')
    with pytest.raises(RuntimeError, match='VITAL_DATA_DIR'):
        resolve_data_dir()


def test_data_dir_local_fallback(monkeypatch):
    monkeypatch.delenv('VITAL_DATA_DIR', raising=False)
    monkeypatch.delenv('RSTUDIO_PRODUCT', raising=False)
    assert resolve_data_dir().name == 'data'


def test_secret_key_prefers_env(monkeypatch):
    monkeypatch.setenv('FLASK_SECRET', 'sekrit')
    assert resolve_secret_key() == 'sekrit'


def test_secret_key_missing_on_posit_connect_raises(monkeypatch):
    monkeypatch.delenv('FLASK_SECRET', raising=False)
    monkeypatch.setenv('RSTUDIO_PRODUCT', 'CONNECT')
    with pytest.raises(RuntimeError, match='FLASK_SECRET'):
        resolve_secret_key()


def test_secret_key_ephemeral_locally(monkeypatch):
    monkeypatch.delenv('FLASK_SECRET', raising=False)
    monkeypatch.delenv('RSTUDIO_PRODUCT', raising=False)
    key = resolve_secret_key()
    assert len(key) == 64


def test_production_flag_requires_data_dir_on_any_host(monkeypatch):
    monkeypatch.delenv('VITAL_DATA_DIR', raising=False)
    monkeypatch.delenv('RSTUDIO_PRODUCT', raising=False)
    monkeypatch.delenv('POSIT_PRODUCT', raising=False)
    monkeypatch.setenv('VITAL_PRODUCTION', 'true')
    with pytest.raises(RuntimeError, match='VITAL_DATA_DIR'):
        resolve_data_dir()


def test_production_flag_requires_secret_on_any_host(monkeypatch):
    monkeypatch.delenv('FLASK_SECRET', raising=False)
    monkeypatch.delenv('RSTUDIO_PRODUCT', raising=False)
    monkeypatch.delenv('POSIT_PRODUCT', raising=False)
    monkeypatch.setenv('VITAL_PRODUCTION', 'true')
    with pytest.raises(RuntimeError, match='FLASK_SECRET'):
        resolve_secret_key()


def test_production_flag_false_keeps_local_defaults(monkeypatch):
    monkeypatch.delenv('FLASK_SECRET', raising=False)
    monkeypatch.delenv('RSTUDIO_PRODUCT', raising=False)
    monkeypatch.delenv('POSIT_PRODUCT', raising=False)
    monkeypatch.setenv('VITAL_PRODUCTION', 'false')
    assert len(resolve_secret_key()) == 64
