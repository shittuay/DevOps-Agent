"""2026-11-30 scheduled review: Sandbox Mode applies on the developer APIs.

- /api-gateway/v1/agent and /v1/agent/stream never passed sandbox_mode, so a user with
  Sandbox on ran real tools against their cloud account through an API key.
- /api/v1 conversations honoured sandbox only when Learning mode was also on; sandbox
  has stood alone on the web chat since 2026-10-16.
- Those routes no longer echo exception text to the caller.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest


class _RecordingAgent:
    def __init__(self):
        self.calls = []
        self.last_tools_used = []

    def process_message_isolated(self, **kw):
        self.calls.append(kw)
        return 'ok'

    def process_message_streaming(self, **kw):
        self.calls.append(kw)
        yield 'ok'


class _BrokenAgent(_RecordingAgent):
    def process_message_isolated(self, **kw):
        raise RuntimeError('db password=hunter2 leaked')

    def process_message_streaming(self, **kw):
        raise RuntimeError('db password=hunter2 leaked')
        yield  # pragma: no cover


@pytest.fixture
def api_user(app, db_session, monkeypatch):
    from models import (db, User, APIKey, UserSubscription, SubscriptionTier,
                        UserPreferences, ChatMessage, UsageLog)
    from src.utils.timeutils import utcnow
    import src.agent.guardrails as guardrails

    monkeypatch.setattr(guardrails, 'screen_message',
                        lambda m: SimpleNamespace(blocked=False))
    user = User(email='rev1130@example.com', username='rev1130', full_name='r',
                email_verified=True)
    user.set_password('TestPassword123!')
    db.session.add(user)
    db.session.commit()
    tier = SubscriptionTier.query.filter_by(name='professional').first()
    if not tier:
        tier = SubscriptionTier(name='professional', display_name='Professional',
                                monthly_price=99, monthly_credits=1000)
        db.session.add(tier)
        db.session.commit()
    db.session.add(UserSubscription(user_id=user.id, tier_id=tier.id, credits_remaining=50,
                                    current_period_end=utcnow() + timedelta(days=20)))
    db.session.add(UserPreferences(user_id=user.id, sandbox_mode=True, learning_mode=False))
    key, plain = APIKey.create_for_user(user.id, 'rev', ['agent'])
    db.session.add(key)
    db.session.commit()
    prev = app.config.get('DEVOPS_AGENT')
    yield user, plain
    app.config['DEVOPS_AGENT'] = prev
    db.session.rollback()
    from models import Conversation
    for model in (ChatMessage, UsageLog, Conversation, APIKey, UserSubscription, UserPreferences):
        model.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    db.session.delete(User.query.get(user.id))
    db.session.commit()


def test_v1_agent_runs_in_sandbox(app, api_user):
    user, key = api_user
    agent = _RecordingAgent()
    app.config['DEVOPS_AGENT'] = agent
    r = app.test_client().post('/api-gateway/v1/agent', json={'message': 'list my ec2 instances'},
                               headers={'X-API-Key': key})
    assert r.status_code == 200, r.get_data(as_text=True)
    assert agent.calls[0]['sandbox_mode'] is True
    assert 'SANDBOX MODE' in (agent.calls[0]['user_preferences_context'] or '')


def test_v1_agent_stream_runs_in_sandbox(app, api_user):
    user, key = api_user
    agent = _RecordingAgent()
    app.config['DEVOPS_AGENT'] = agent
    r = app.test_client().post('/api-gateway/v1/agent/stream',
                               json={'message': 'list my ec2 instances'},
                               headers={'X-API-Key': key})
    r.get_data()
    assert agent.calls and agent.calls[0]['sandbox_mode'] is True


def test_v1_agent_errors_do_not_echo_exception_text(app, api_user):
    user, key = api_user
    app.config['DEVOPS_AGENT'] = _BrokenAgent()
    c = app.test_client()
    r = c.post('/api-gateway/v1/agent', json={'message': 'hi there'}, headers={'X-API-Key': key})
    assert r.status_code == 500
    assert 'hunter2' not in r.get_data(as_text=True)
    s = c.post('/api-gateway/v1/agent/stream', json={'message': 'hi there'},
               headers={'X-API-Key': key})
    assert 'hunter2' not in s.get_data(as_text=True)


def test_api_v1_sandbox_does_not_need_learning_mode(app):
    # api/v1 uses the shared services.agent_preferences (same rules as the web chat).
    from services.agent_preferences import agent_preferences
    import inspect
    from api.v1 import conversations
    assert inspect.getsource(conversations).count('agent_preferences(prefs)') == 2
    prefs = lambda **kw: SimpleNamespace(get_context_for_prompt=lambda: 'base', **kw)
    with app.app_context():
        ctx, active = agent_preferences(prefs(sandbox_mode=True, learning_mode=False))
        assert active is True and 'SANDBOX MODE' in ctx
        ctx, active = agent_preferences(prefs(sandbox_mode=False, learning_mode=True))
        assert active is False and ctx.startswith('base')
        assert agent_preferences(None) == (None, False)


def test_api_v1_does_not_echo_exception_text():
    import inspect
    from api.v1 import conversations
    src = inspect.getsource(conversations)
    assert "Error processing request: {str(e)}" not in src
    assert "'content': str(e)" not in src


def test_v1_agent_saves_the_turn_and_keeps_history(app, api_user):
    """/v1/agent crashed on ChatMessage.created_at (the column is timestamp) and saved
    messages under a conversation id with no Conversation row."""
    from models import Conversation, ChatMessage
    user, key = api_user
    agent = _RecordingAgent()
    app.config['DEVOPS_AGENT'] = agent
    c = app.test_client()
    for msg in ('first message', 'second message'):
        r = c.post('/api-gateway/v1/agent', json={'message': msg, 'conversation_id': 'proj-1'},
                   headers={'X-API-Key': key})
        assert r.status_code == 200, r.get_data(as_text=True)
    conv = Conversation.query.get('api-proj-1')
    assert conv is not None and conv.user_id == user.id
    assert ChatMessage.query.filter_by(conversation_id='api-proj-1').count() == 4
    assert [m['content'] for m in agent.calls[1]['conversation_history']] == ['first message', 'ok']


def test_v1_agent_refuses_another_users_conversation_id(app, api_user):
    from models import db, Conversation, User
    user, key = api_user
    other = User(email='rev1130-other@example.com', username='rev1130_other', full_name='o',
                 email_verified=True)
    other.set_password('TestPassword123!')
    db.session.add(other)
    db.session.commit()
    db.session.add(Conversation(id='api-taken', user_id=other.id))
    db.session.commit()
    try:
        app.config['DEVOPS_AGENT'] = _RecordingAgent()
        r = app.test_client().post('/api-gateway/v1/agent',
                                   json={'message': 'hello', 'conversation_id': 'taken'},
                                   headers={'X-API-Key': key})
        assert r.status_code == 400
    finally:
        Conversation.query.filter_by(id='api-taken').delete()
        db.session.delete(other)
        db.session.commit()


def test_api_v1_conversation_id_length_fits_the_column(app):
    from routes.api_gateway import _api_conversation
    with app.app_context():
        _, err = _api_conversation(1, 1, 'x' * 47)
        assert err


def test_v1_conversations_lists_api_conversations(app, api_user):
    """GET /v1/conversations filtered on Conversation.conversation_id, which doesn't exist."""
    user, key = api_user
    app.config['DEVOPS_AGENT'] = _RecordingAgent()
    c = app.test_client()
    c.post('/api-gateway/v1/agent', json={'message': 'hello there', 'conversation_id': 'list-me'},
           headers={'X-API-Key': key})
    r = c.get('/api-gateway/v1/conversations', headers={'X-API-Key': key})
    assert r.status_code == 200, r.get_data(as_text=True)
    rows = r.get_json()['conversations']
    assert [(x['id'], x['message_count']) for x in rows] == [('api-list-me', 2)]
