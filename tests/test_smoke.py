"""Smoke tests: the app imports cleanly and routes at the top level."""

from __future__ import annotations


def test_root_redirects_to_admin_without_lti(app_client):
    resp = app_client.get('/')
    assert resp.status_code == 302
    assert '/admin' in resp.headers['Location']


def test_core_blueprints_registered(app_client):
    from app import app

    assert {'admin', 'viewer'} <= set(app.blueprints)
