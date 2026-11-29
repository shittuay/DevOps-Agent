"""2026-11-29 scheduled review.

1. An organization's only owner could demote or remove themselves (listed as open in CLAUDE.md
   since 2026-11-18), leaving a team nobody can transfer ownership of, invite owners to, or
   delete. Both the routes and MultiTenancyService now refuse it.
2. core.py's Kimi rate-limit retry called client.chat.completions.create directly, so a retry
   after a 429 skipped the model-id fallback every other Kimi call has.
"""
from pathlib import Path

import pytest

PASSWORD = 'TestPassword123!'
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def org(app, test_user, db_session):
    from models import db, User, Organization, OrganizationMember

    admin = User(email='lo-admin@example.com', username='loadmin', full_name='LO Admin')
    admin.set_password(PASSWORD)
    db.session.add(admin)
    db.session.commit()
    o = Organization(name='Last Owner Org', slug='last-owner-org-test', owner_id=test_user.id)
    db.session.add(o)
    db.session.commit()
    db.session.add_all([
        OrganizationMember(organization_id=o.id, user_id=test_user.id, role='owner', is_active=True),
        OrganizationMember(organization_id=o.id, user_id=admin.id, role='admin', is_active=True),
    ])
    db.session.commit()

    yield o, test_user, admin

    db.session.rollback()
    OrganizationMember.query.filter_by(organization_id=o.id).delete()
    Organization.query.filter_by(id=o.id).delete()
    User.query.filter_by(id=admin.id).delete()
    db.session.commit()


def _login(client, email):
    resp = client.post('/login', data={'email': email, 'password': PASSWORD})
    assert resp.status_code == 302
    return client


def _role(org_id, user_id):
    from models import OrganizationMember
    m = OrganizationMember.query.filter_by(organization_id=org_id, user_id=user_id).one()
    return m.role, m.is_active


def test_only_owner_cannot_demote_self(client, org):
    o, owner, _ = org
    _login(client, owner.email)
    resp = client.post(f'/organizations/{o.id}/members/{owner.id}/role', data={'role': 'admin'})
    assert resp.status_code == 302
    assert _role(o.id, owner.id) == ('owner', True)


def test_only_owner_cannot_remove_self(client, org):
    o, owner, _ = org
    _login(client, owner.email)
    resp = client.post(f'/organizations/{o.id}/members/{owner.id}/remove')
    assert resp.status_code == 302
    assert _role(o.id, owner.id) == ('owner', True)


def test_owner_can_step_down_after_naming_another_owner(client, org):
    o, owner, admin = org
    _login(client, owner.email)
    client.post(f'/organizations/{o.id}/members/{admin.id}/role', data={'role': 'owner'})
    assert _role(o.id, admin.id) == ('owner', True)
    client.post(f'/organizations/{o.id}/members/{owner.id}/role', data={'role': 'member'})
    assert _role(o.id, owner.id) == ('member', True)


def test_service_refuses_last_owner_directly(org):
    from services.multi_tenancy import MultiTenancyService
    o, owner, admin = org
    svc = MultiTenancyService()
    assert svc.is_last_owner(o.id, owner.id)
    assert not svc.is_last_owner(o.id, admin.id)
    assert svc.update_member_role(o.id, owner.id, 'viewer') is None
    assert svc.remove_member(o.id, owner.id) is False
    assert _role(o.id, owner.id) == ('owner', True)
    # Non-owners are unaffected.
    assert svc.update_member_role(o.id, admin.id, 'member') is not None


def test_kimi_rate_limit_retry_keeps_model_fallback():
    core = (ROOT / 'src/agent/core.py').read_text()
    assert 'client.chat.completions.create' not in core
