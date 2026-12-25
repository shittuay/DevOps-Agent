"""2026-12-25 scheduled review: access ends when it is supposed to.

- A password reset or an admin lock ends sessions that are already signed in, and
  disconnects MCP connectors.
- Expired or revoked MCP access tokens are refused, and auth codes are single-use
  across workers (both used to be answered from a per-process cache).
- Rotating an API key keeps its expiry date.
- Editing a budget alert applies the same rules as creating one.
"""
import hashlib
from datetime import timedelta

import pytest
from flask import g

from src.utils.timeutils import utcnow

NEW_PASSWORD = 'AnotherPass456!'


@pytest.fixture
def signed_in(app, client, test_user):
    """A browser with a real session cookie (goes through get_id / the user loader)."""
    from flask_login import login_user
    with app.test_request_context():
        login_user(test_user)
        from flask import session
        cookie = dict(session)
    g.pop('_login_user', None)
    with client.session_transaction() as sess:
        sess.update(cookie)
    assert _is_signed_in(client)
    yield client
    g.pop('_login_user', None)  # cached on the shared app context; don't leak it
    from models import MCPOAuthCode, MCPOAuthToken, db
    MCPOAuthToken.query.delete()
    MCPOAuthCode.query.delete()
    db.session.commit()


def _is_signed_in(client):
    g.pop('_login_user', None)
    resp = client.get('/api/notifications')
    g.pop('_login_user', None)
    return resp.status_code == 200


def _reset(app, user):
    from models import db
    user.password_reset_token = hashlib.sha256(b'reset-token').hexdigest()
    user.password_reset_expires = utcnow() + timedelta(hours=1)
    db.session.commit()
    g.pop('_login_user', None)
    resp = app.test_client().post(
        f'/reset-password?token=reset-token&user_id={user.id}',
        data={'password': NEW_PASSWORD, 'confirm_password': NEW_PASSWORD})
    assert b'has been reset successfully' in resp.data


def _issue_tokens(user_id):
    from routes.mcp import _store_token_db
    _store_token_db('access-tok', user_id, kind='access')
    _store_token_db('refresh-tok', user_id, kind='refresh', client_id='c')


def test_reset_ends_existing_sessions(app, signed_in, test_user):
    _reset(app, test_user)
    assert not _is_signed_in(signed_in)


def test_reset_disconnects_mcp(app, signed_in, test_user):
    from routes.mcp import _consume_refresh_token_db, _lookup_token_db
    _issue_tokens(test_user.id)
    assert _lookup_token_db('access-tok') == test_user.id
    _reset(app, test_user)
    assert _lookup_token_db('access-tok') is None
    assert _consume_refresh_token_db('refresh-tok', 'c') is None


def test_admin_lock_ends_existing_sessions(app, signed_in, test_user):
    from models import User, db
    admin = User(email='lock-admin@example.com', username='lockadmin', role='admin',
                 password_hash='x')
    db.session.add(admin)
    db.session.commit()
    try:
        admin_client = app.test_client()
        with admin_client.session_transaction() as sess:
            sess['_user_id'] = str(admin.id)
        g.pop('_login_user', None)
        resp = admin_client.post(f'/admin/users/{test_user.id}/lock', json={'duration': 1})
        assert resp.status_code == 200
        assert not _is_signed_in(signed_in)
    finally:
        g.pop('_login_user', None)
        db.session.delete(admin)
        db.session.commit()


def test_sessions_from_before_the_upgrade_still_work(client, test_user):
    """Cookies issued before session_epoch existed hold only the user id."""
    with client.session_transaction() as sess:
        sess['_user_id'] = str(test_user.id)
    assert _is_signed_in(client)


@pytest.mark.parametrize('bad', ['abc', '1:x', ':', '', '1:2:3'])
def test_malformed_session_ids_are_signed_out(app, bad):
    from app import load_user
    assert load_user(bad) is None


def test_expired_access_token_is_refused_after_use(signed_in, test_user):
    from models import MCPOAuthToken, db
    from routes.mcp import _lookup_token_db
    _issue_tokens(test_user.id)
    assert _lookup_token_db('access-tok') == test_user.id
    MCPOAuthToken.query.filter_by(token='access-tok').update(
        {'expires_at': utcnow() - timedelta(seconds=1)})
    db.session.commit()
    assert _lookup_token_db('access-tok') is None


def test_auth_code_used_on_another_worker_cannot_be_replayed(signed_in, test_user):
    from models import MCPOAuthCode, db
    from routes.mcp import _consume_code_db, _store_code_db
    _store_code_db('one-time', test_user.id, 'https://claude.ai/cb', 'c' * 43)
    MCPOAuthCode.query.filter_by(code='one-time').delete()  # another worker redeemed it
    db.session.commit()
    assert _consume_code_db('one-time') is None


def test_rotated_key_keeps_its_limits(app, test_user):
    from services.api_key_service import api_key_service
    old, _ = api_key_service.create_key(test_user.id, 'ci', ['read'], expires_days=7,
                                        allowed_ips=['203.0.113.0/24'], rate_limit=50)
    expires = old.expires_at
    new, _ = api_key_service.rotate_key(old.id, test_user.id)
    assert (new.expires_at, new.allowed_ips, new.rate_limit) == (expires, ['203.0.113.0/24'], 50)


@pytest.mark.parametrize('body', [
    {'threshold_amount': -5}, {'threshold_amount': 'abc'}, {'threshold_amount': 'nan'},
    {'threshold_amount': 'inf'}, {'name': '  '}, {'is_active': 'yes'},
])
def test_budget_edit_is_validated_like_create(signed_in, test_user, body):
    from models import BudgetAlert, db
    alert = BudgetAlert(user_id=test_user.id, name='b', threshold_amount=10, period='monthly')
    db.session.add(alert)
    db.session.commit()
    resp = signed_in.put(f'/api/budget-alerts/{alert.id}', json=body)
    assert resp.status_code == 400
    assert alert.threshold_amount == 10 and alert.name == 'b' and alert.is_active is True


@pytest.mark.parametrize('amount', ['nan', 'inf'])
def test_budget_create_refuses_non_finite(signed_in, amount):
    resp = signed_in.post('/api/budget-alerts', json={'name': 'b', 'threshold_amount': amount})
    assert resp.status_code == 400
