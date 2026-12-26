"""2026-12-26 scheduled review: sessions after a password reset, replacing 2FA,
key rotation, new-user resend, and number checks."""
import hashlib
from datetime import timedelta

import pytest

from models import APIKey, BudgetAlert, User, db
from src.utils.timeutils import utcnow

PASSWORD = 'TestPassword123!'
NEW_PASSWORD = 'BrandNewPass456!'


def _forget_cached_user():
    from flask import g
    g.pop('_login_user', None)


def _signed_in(client):
    _forget_cached_user()
    return client.get('/api/notifications').status_code == 200


def _reset_password(app, user):
    user.password_reset_token = hashlib.sha256(b'tok').hexdigest()
    user.password_reset_expires = utcnow() + timedelta(hours=1)
    db.session.commit()
    _forget_cached_user()
    resp = app.test_client().post(f'/reset-password?token=tok&user_id={user.id}', data={
        'password': NEW_PASSWORD, 'confirm_password': NEW_PASSWORD})
    assert b'reset successfully' in resp.data


# --- password reset ends existing sessions ---

def test_password_reset_signs_out_existing_sessions(app, authenticated_client, test_user):
    assert _signed_in(authenticated_client)
    _reset_password(app, test_user)
    assert not _signed_in(authenticated_client)


def test_password_reset_ends_remember_me_cookies(app, client, test_user):
    client.post('/login', data={'email': test_user.email, 'password': PASSWORD, 'remember': 'on'})
    with client.session_transaction() as sess:
        sess.clear()  # browser restart: only the remember-me cookie is left
    assert _signed_in(client)
    with client.session_transaction() as sess:
        sess.clear()
    _reset_password(app, test_user)
    assert not _signed_in(client)


def test_signing_in_after_a_reset_works(app, client, test_user):
    _reset_password(app, test_user)
    _forget_cached_user()
    client.post('/login', data={'email': test_user.email, 'password': NEW_PASSWORD})
    assert _signed_in(client)


def test_sessions_from_before_the_epoch_column_stay_valid(test_user):
    assert test_user.get_id() == str(test_user.id)
    test_user.session_epoch = None  # row that predates the column
    assert User.from_session_id(str(test_user.id)) is test_user
    for bad in ('', 'x', f'{test_user.id}.x', f'{test_user.id}.1', '999999'):
        assert User.from_session_id(bad) is None


# --- replacing a second factor needs the password ---

def _enable_email_mfa(user):
    user.mfa_method, user.two_factor_enabled = 'email', True
    db.session.commit()


@pytest.mark.parametrize('body', [None, {}, {'password': 'wrong'}, {'password': 5}])
def test_replacing_2fa_without_the_password_is_refused(authenticated_client, test_user, body):
    _enable_email_mfa(test_user)
    resp = authenticated_client.post('/api/2fa/setup', json=body)
    assert resp.status_code == 403
    assert resp.get_json()['password_required'] is True
    db.session.refresh(test_user)
    assert not test_user.two_factor_secret


def test_replacing_2fa_with_the_password_works(authenticated_client, test_user):
    _enable_email_mfa(test_user)
    resp = authenticated_client.post('/api/2fa/setup', json={'password': PASSWORD})
    assert resp.status_code == 200 and resp.get_json()['secret']


def test_first_time_setup_needs_no_password(authenticated_client):
    assert authenticated_client.post('/api/2fa/setup').status_code == 200


# --- a brand-new user can resend the setup code ---

def test_new_user_can_resend_the_setup_code(app, authenticated_client, test_user, monkeypatch):
    """The 2FA and email gates are off under TESTING, which hid this 403."""
    monkeypatch.setattr('services.email_service.email_service.send_otp_email', lambda *a: True)
    test_user.email_verified = False
    db.session.commit()
    monkeypatch.setitem(app.config, 'TESTING', False)
    resp = authenticated_client.post('/api/mfa/resend-setup-code')
    assert resp.status_code == 200, resp.get_json()


def test_gate_exemptions_name_real_endpoints(app):
    import app as app_module
    names = app_module._2FA_EXEMPT_ROUTES | app_module._EMAIL_VERIFY_EXEMPT_ROUTES
    stale = {n for n in names if n.startswith('auth.') and n not in app.view_functions}
    assert not stale


# --- rotating an API key ---

def _key(user, **kwargs):
    from services.api_key_service import api_key_service
    return api_key_service, api_key_service.create_key(user.id, scopes=['read'], **kwargs)[0]


def test_rotation_keeps_expiry_and_allow_list(test_user):
    service, old = _key(test_user, name='ci', expires_days=30, allowed_ips=['203.0.113.7/32'])
    old_id, expires = old.id, old.expires_at
    new, plain = service.rotate_key(old_id, test_user.id)
    assert plain.startswith('doa_')
    assert new.expires_at == expires
    assert new.allowed_ips == ['203.0.113.7/32']
    assert db.session.get(APIKey, old_id).is_active is False


def test_rotation_name_fits_the_column(test_user):
    service, key = _key(test_user, name='n' * 100)
    for _ in range(2):
        key, _plain = service.rotate_key(key.id, test_user.id)
        assert len(key.name) == 100 and key.name.count('(rotated)') == 1


def test_an_expired_key_cannot_be_rotated(test_user):
    service, key = _key(test_user, name='old', expires_at=utcnow() - timedelta(days=1))
    assert service.rotate_key(key.id, test_user.id)[0] is None


# --- numbers from requests ---

@pytest.mark.parametrize('amount', ['nan', 'inf', -5, 0, 'abc', None, True])
def test_budget_alert_threshold_must_be_a_real_amount(authenticated_client, test_user, amount):
    body = {'name': 'b', 'threshold_amount': amount}
    assert authenticated_client.post('/api/budget-alerts', json=body).status_code == 400

    alert = BudgetAlert(user_id=test_user.id, name='b', threshold_amount=10)
    db.session.add(alert)
    db.session.commit()
    url = f'/api/budget-alerts/{alert.id}'
    resp = authenticated_client.put(url, json={'name': 'changed', 'threshold_amount': amount})
    assert resp.status_code == 400
    db.session.refresh(alert)
    assert (alert.name, alert.threshold_amount) == ('b', 10)
    assert authenticated_client.put(url, json={'is_active': False}).get_json()['alert']['is_active'] is False


def test_resource_page_limit_is_bounded(app):
    from api.v1.resources import _page_limit
    for query, expected in (('', 50), ('?limit=-1', 1), ('?limit=9999', 200), ('?limit=x', 50)):
        with app.test_request_context('/' + query):
            assert _page_limit() == expected
