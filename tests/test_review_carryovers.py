"""Fixes carried over from closed scheduled-review PRs #339 and #343 (2026-12-18)."""
from pathlib import Path

from tests.test_change_approvals_unified import _login, team  # noqa: F401  (fixture)
from tests.test_change_execute_once import _approved

ROOT = Path(__file__).resolve().parent.parent
SSO_TEXT = 'requires single sign-on'


def _sso_everyone(monkeypatch):
    from services import sso_service
    monkeypatch.setattr(sso_service, 'sso_login_required', lambda user: object())


def test_sso_notice_needs_the_right_password(app, client, test_user, monkeypatch):
    # #339: shown before the password check, it confirmed the account exists.
    _sso_everyone(monkeypatch)
    wrong = client.post('/login', data={'email': test_user.email, 'password': 'not-it-at-all'})
    assert SSO_TEXT not in wrong.get_data(as_text=True)
    assert 'Invalid email/username or password' in wrong.get_data(as_text=True)


def test_sso_notice_shown_after_the_right_password(app, client, test_user, monkeypatch):
    _sso_everyone(monkeypatch)
    right = client.post('/login', data={'email': test_user.email, 'password': 'TestPassword123!'})
    assert SSO_TEXT in right.get_data(as_text=True)


def test_failed_rollback_does_not_echo_the_exception(app, team, monkeypatch):
    # #343: the error text can carry ARNs, account ids or SDK internals.
    import routes.changes as rc

    def boom(change):
        raise RuntimeError('arn:aws:secretsmanager:us-east-1:123456789012:secret:prod-db')
    monkeypatch.setattr(rc, '_execute_rollback', boom)
    c = _approved(team['solo'], 'stop', status='executed',
                  rollback_data={'resource_type': 'ec2', 'instance_id': 'i-0123456789abcdef0',
                                 'previous_state': 'running'})
    resp = _login(app, team['solo'].email).post(f'/api/changes/{c.id}/rollback')
    assert resp.status_code == 500
    body = resp.get_data(as_text=True)
    assert '123456789012' not in body and 'secretsmanager' not in body
    assert 'Rollback failed' in resp.get_json()['error']


def test_map_node_type_cannot_break_out_of_its_class():
    # #339: n.type went into a class attribute in an HTML string unescaped.
    html = (ROOT / 'templates' / 'infrastructure' / 'map.html').read_text()
    assert "const iClass = 'i-'+n.type;" not in html
    assert "String(n.type||'').replace(/[^a-z0-9_-]/gi,'')" in html
