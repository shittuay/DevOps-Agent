"""2026-12-01 scheduled review.

- An organization's only owner could demote or remove themselves, leaving a team nobody can
  administer (owner-only actions, ownership transfer). Both the route and the service refuse now.
- /api/stripe/status (platform billing configuration) was open to every signed-in user; it is
  admin-only, like /doctor.
- Billing API handlers and the global 500 handler echoed raw exception text to the browser.
"""
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture
def solo_owner_org(app, test_user, db_session):
    from models import db, User, Organization, OrganizationMember

    member = User(email='rev1201-member@example.com', username='rev1201member', full_name='M')
    member.set_password('TestPassword123!')
    db.session.add(member)
    db.session.commit()
    org = Organization(name='Rev Org', slug='rev-1201-org', owner_id=test_user.id)
    db.session.add(org)
    db.session.commit()
    db.session.add_all([
        OrganizationMember(organization_id=org.id, user_id=test_user.id, role='owner', is_active=True),
        OrganizationMember(organization_id=org.id, user_id=member.id, role='member', is_active=True),
    ])
    db.session.commit()
    yield org, test_user, member
    try:
        OrganizationMember.query.filter_by(organization_id=org.id).delete()
        Organization.query.filter_by(id=org.id).delete()
        User.query.filter_by(id=member.id).delete()
        db.session.commit()
    except Exception:
        db.session.rollback()


def _login(client, email='test@example.com'):
    r = client.post('/login', data={'email': email, 'password': 'TestPassword123!'})
    assert r.status_code == 302


def _role(org_id, user_id):
    from models import OrganizationMember
    m = OrganizationMember.query.filter_by(organization_id=org_id, user_id=user_id).first()
    return m.role, m.is_active


def test_only_owner_cannot_demote_self(client, solo_owner_org):
    org, owner, _ = solo_owner_org
    _login(client)
    client.post(f'/organizations/{org.id}/members/{owner.id}/role', data={'role': 'member'})
    assert _role(org.id, owner.id) == ('owner', True)


def test_only_owner_cannot_remove_self(client, solo_owner_org):
    org, owner, _ = solo_owner_org
    _login(client)
    client.post(f'/organizations/{org.id}/members/{owner.id}/remove')
    assert _role(org.id, owner.id) == ('owner', True)


def test_owner_can_step_down_after_promoting_another(client, solo_owner_org):
    org, owner, member = solo_owner_org
    _login(client)
    client.post(f'/organizations/{org.id}/members/{member.id}/role', data={'role': 'owner'})
    client.post(f'/organizations/{org.id}/members/{owner.id}/role', data={'role': 'admin'})
    assert _role(org.id, member.id) == ('owner', True)
    assert _role(org.id, owner.id) == ('admin', True)


def test_service_refuses_last_owner_changes(solo_owner_org):
    from services.multi_tenancy import MultiTenancyService
    org, owner, _ = solo_owner_org
    svc = MultiTenancyService()
    assert svc.update_member_role(org.id, owner.id, 'member') is None
    assert svc.remove_member(org.id, owner.id) is False
    assert _role(org.id, owner.id) == ('owner', True)


def test_stripe_status_is_admin_only(client, test_user):
    _login(client)
    r = client.get('/api/stripe/status')
    assert r.status_code in (302, 403)
    assert b'api_key_prefix' not in r.data


def test_billing_handlers_do_not_echo_exceptions():
    src = (ROOT / 'routes' / 'billing.py').read_text()
    assert "jsonify({'error': str(e)}), 500" not in src
    app_src = (ROOT / 'app.py').read_text()
    assert "jsonify({'error': str(e), 'path': request.path})" not in app_src
