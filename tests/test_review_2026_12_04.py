"""Fixes from the 2026-12-04 scheduled review."""
import uuid

import pytest
from flask import g
from sqlalchemy import text

PASSWORD = 'Password123!x'


def _user(db, User, tag):
    u = User(email=f'r1204-{tag}@example.com', username=f'r1204_{tag}', email_verified=True)
    u.set_password(PASSWORD)
    db.session.add(u)
    db.session.commit()
    return u


def _login(app, user):
    c = app.test_client()
    g.pop('_login_user', None)
    assert c.post('/login', data={'email': user.email, 'password': PASSWORD}).status_code == 302
    g.pop('_login_user', None)
    return c


def _conversation_with_message(db, owner):
    from models import ChatMessage, Conversation
    conv = Conversation(id=uuid.uuid4().hex[:16], user_id=owner.id)
    db.session.add(conv)
    db.session.flush()
    msg = ChatMessage(user_id=owner.id, conversation_id=conv.id, role='user', content='hi')
    db.session.add(msg)
    db.session.commit()
    return conv.id, msg.id


@pytest.fixture
def fk_checks(app):
    from models import db
    with app.app_context():
        db.session.commit()
        db.session.execute(text('PRAGMA foreign_keys=ON'))
        yield
        db.session.commit()
        db.session.execute(text('PRAGMA foreign_keys=OFF'))


def test_artifact_cannot_point_at_another_users_message(app, db_session, fk_checks):
    # Message ids are sequential. An artifact pinned to someone else's message made
    # their conversation delete fail: delete_conversation only removes its owner's
    # artifacts, so the FK blocked the message delete.
    from models import User, db
    victim = _user(db, User, uuid.uuid4().hex[:8])
    attacker = _user(db, User, uuid.uuid4().hex[:8])
    conv_id, msg_id = _conversation_with_message(db, victim)
    victim_id = victim.id

    c = _login(app, attacker)
    r = c.post('/api/chat/artifacts', json={'content': 'x', 'message_id': msg_id})
    assert r.status_code == 404
    r = c.post('/api/chat/artifacts', json={'content': 'x', 'conversation_id': conv_id})
    assert r.status_code == 404

    victim = User.query.get(victim_id)
    v = _login(app, victim)
    assert v.delete(f'/api/conversations/{conv_id}').status_code == 200


def test_artifact_links_to_own_conversation_and_message(app, db_session):
    from models import ChatArtifact, User, db
    owner = _user(db, User, uuid.uuid4().hex[:8])
    conv_id, msg_id = _conversation_with_message(db, owner)
    other_conv, other_msg = _conversation_with_message(db, owner)
    c = _login(app, owner)

    r = c.post('/api/chat/artifacts', json={
        'content': 'runbook', 'conversation_id': conv_id, 'message_id': msg_id, 'title': 'T' * 500})
    assert r.status_code == 201
    art = ChatArtifact.query.get(r.get_json()['id'])
    assert art.message_id == msg_id and len(art.title) == 200

    # a message from a different conversation than the one named
    r = c.post('/api/chat/artifacts', json={
        'content': 'x', 'conversation_id': conv_id, 'message_id': other_msg})
    assert r.status_code == 404
    assert c.post('/api/chat/artifacts', json={'content': {'a': 1}}).status_code == 400


@pytest.mark.parametrize('query,expected', [
    ('', 30), ('period=7d', 7), ('period=30', 30), ('period=24h', 1), ('period=25h', 2),
    ('period=abc', 30), ('period=d', 30), ('period=-5d', 1), ('period=99999999d', 365),
])
def test_analytics_period_parser(app, query, expected):
    from routes.analytics import _period_days
    with app.test_request_context(f'/analytics/api/dashboard?{query}'):
        assert _period_days() == expected


def test_analytics_routes_survive_junk_periods(app, db_session, monkeypatch):
    from models import User, db
    import services.cost_explorer as ce

    seen = []

    def fake_costs(user_id, days=30):
        seen.append(days)
        raise RuntimeError('no account')
    monkeypatch.setattr(ce, 'get_actual_costs', fake_costs)

    user = _user(db, User, uuid.uuid4().hex[:8])
    c = _login(app, user)
    for path in ('/analytics/api/dashboard?period=', '/analytics/api/costs/summary?period=abc',
                 '/analytics/api/costs/by-service?period=99999999d',
                 '/analytics/api/costs/forecast?days=10000000',
                 '/analytics/api/resources/trends?period=x', '/analytics/api/deployments/stats?period=x',
                 '/analytics/api/tool-usage?limit=abc'):
        assert c.get(path).status_code == 200, path
    assert seen and max(seen) <= 365


def test_analytics_csv_export_writes_the_trend(app, db_session, monkeypatch):
    from models import User, db
    from services.analytics_service import AnalyticsService
    monkeypatch.setattr(AnalyticsService, '_real_cost_breakdown', lambda self, days: {
        'by_service': {}, 'total': 3.0, 'source': 'cost_explorer',
        'daily_trend': [{'date': '2026-12-01', 'cost': 1.5}, {'date': '2026-12-02', 'cost': 1.5}]})
    user = _user(db, User, uuid.uuid4().hex[:8])
    body = _login(app, user).get('/analytics/api/export?type=costs&format=csv').get_data(as_text=True)
    assert body.splitlines()[:3] == ['date,cost', '2026-12-01,1.5', '2026-12-02,1.5']


def test_approval_history_tolerates_bad_limit(app, db_session):
    from models import User, db
    admin = _user(db, User, uuid.uuid4().hex[:8])
    admin.role = 'admin'
    db.session.commit()
    c = _login(app, admin)
    assert c.get('/api/approvals/history?limit=abc').status_code == 200
    assert c.get('/api/approvals/history?limit=-3').status_code == 200
