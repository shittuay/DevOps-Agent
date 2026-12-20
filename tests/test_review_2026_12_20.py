"""2026-12-20 scheduled review.

1. /admin/audit-log shows every user's email, tool calls and error text across all
   organizations. It was gated on VIEW_AUDIT_LOGS, which the platform 'approver' role
   also held, so an approver (no tenant boundary) could read other teams' activity.
2. /api/skills/<id>/activate stored any string as a skill id (unknown ids, and ids
   longer than the 100-char column, which 500s on Postgres).
"""
import uuid

import pytest


def _login(app, role):
    from flask import g
    from models import User, db
    tag = uuid.uuid4().hex[:8]
    user = User(email=f'r1220-{tag}@example.com', username=f'r1220_{tag}', role=role,
                email_verified=True)
    user.set_password('Password123!x')
    db.session.add(user)
    db.session.commit()
    client = app.test_client()
    g.pop('_login_user', None)
    assert client.post('/login', data={'email': user.email, 'password': 'Password123!x'}).status_code == 302
    g.pop('_login_user', None)
    return user, client


def _cleanup(user):
    from flask import g
    from models import UserSkillActivation, db
    g.pop('_login_user', None)
    UserSkillActivation.query.filter_by(user_id=user.id).delete()
    db.session.delete(user)
    db.session.commit()


@pytest.mark.parametrize('role,allowed', [('admin', True), ('approver', False), ('user', False)])
def test_audit_log_is_admin_only(app, db_session, role, allowed):
    user, client = _login(app, role)
    try:
        resp = client.get('/admin/audit-log')
        if allowed:
            assert resp.status_code == 200
        else:
            assert resp.status_code in (302, 403)
            assert b'Audit' not in resp.data or resp.status_code == 302
    finally:
        _cleanup(user)


def test_approver_role_has_no_audit_permission():
    from services.rbac import ROLE_PERMISSIONS, Permission
    assert Permission.VIEW_AUDIT_LOGS not in ROLE_PERMISSIONS['approver']
    assert Permission.VIEW_AUDIT_LOGS in ROLE_PERMISSIONS['admin']


def test_skill_activation_rejects_unknown_ids(app, db_session):
    from models import UserSkillActivation
    user, client = _login(app, 'user')
    try:
        for bad in ('not-a-skill', 'x' * 300):
            assert client.post(f'/api/skills/{bad}/activate').status_code == 404
            assert client.delete(f'/api/skills/{bad}/activate').status_code == 404
        assert UserSkillActivation.query.filter_by(user_id=user.id).count() == 0

        off = client.delete('/api/skills/kubernetes-troubleshooting/activate')
        assert off.status_code == 200 and off.get_json()['is_active'] is False
        on = client.post('/api/skills/kubernetes-troubleshooting/activate')
        assert on.status_code == 200 and on.get_json()['is_active'] is True
        rows = UserSkillActivation.query.filter_by(user_id=user.id).all()
        assert len(rows) == 1 and rows[0].is_active is True
    finally:
        _cleanup(user)
