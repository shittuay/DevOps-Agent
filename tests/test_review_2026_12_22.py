"""Scheduled review 2026-12-22: billing grants, preferences, feedback, SSO redirect."""
import time
from datetime import timedelta
from unittest.mock import patch

import pytest

from models import (ChatMessage, Conversation, PaymentWebhookEvent, ResponseFeedback,
                    SubscriptionTier, User, UserPreferences, UserSubscription, db)
from src.utils.timeutils import utcnow


@pytest.fixture
def tiers(db_session):
    out, added = {}, []
    for name, credits in (('free', 20), ('business', 3000)):
        tier = SubscriptionTier.query.filter_by(name=name).first()
        if not tier:
            tier = SubscriptionTier(name=name, display_name=name, monthly_credits=credits,
                                    monthly_price=0)
            db.session.add(tier)
            added.append(tier)
        out[name] = tier
    db.session.commit()
    yield out
    # The suite shares one database; other tests create these tiers themselves.
    db.session.rollback()
    for tier in added:
        db.session.delete(tier)
    db.session.commit()


@pytest.fixture
def sub(test_user, tiers):
    UserSubscription.query.filter_by(user_id=test_user.id).delete()
    row = UserSubscription(user_id=test_user.id, tier_id=tiers['free'].id, credits_remaining=1,
                           current_period_end=utcnow() + timedelta(days=9))
    db.session.add(row)
    db.session.commit()
    yield row
    db.session.rollback()
    UserSubscription.query.filter_by(user_id=test_user.id).delete()
    PaymentWebhookEvent.query.delete()
    db.session.commit()


@pytest.fixture
def other_user(db_session):
    user = User(username='review1222', email='review1222@example.com', email_verified=True)
    user.set_password('Test1234!')
    db.session.add(user)
    db.session.commit()
    uid = user.id
    yield user
    db.session.rollback()
    UserPreferences.query.filter_by(user_id=uid).delete()
    User.query.filter_by(id=uid).delete()
    db.session.commit()


def _checkout(user_id, session_id='cs_1', tier='business', **extra):
    return {'id': session_id, 'created': time.time(), 'payment_status': 'paid',
            'status': 'complete', 'customer': 'cus_r', 'subscription': f'sub_{session_id}',
            'metadata': {'user_id': str(user_id), 'product_type': 'subscription',
                         'tier_name': tier}, **extra}


def _event(event_type, obj, event_id='evt_r'):
    return {'id': event_id, 'type': event_type, 'data': {'object': obj}}


def _post_event(client, event):
    with patch('routes.billing.StripePaymentService.construct_webhook_event', return_value=event):
        return client.post('/api/stripe/webhook', data=b'{}')


def _visit_success(client, session):
    with patch('routes.billing.StripePaymentService.retrieve_session',
               return_value={'success': True, 'session': session}):
        return client.get('/billing/success?session_id=x')


# ---- webhook failures ----

def test_failed_grant_is_a_500_and_the_retry_works(client, sub, test_user, tiers):
    event = _event('checkout.session.completed', _checkout(test_user.id))
    with patch('dateutil.relativedelta.relativedelta', side_effect=RuntimeError('db down')):
        assert _post_event(client, event).status_code == 500
    db.session.refresh(sub)
    assert sub.tier_id == tiers['free'].id

    assert _post_event(client, event).status_code == 200
    db.session.refresh(sub)
    assert (sub.tier_id, sub.credits_remaining) == (tiers['business'].id, 3000)


def test_invoice_for_unknown_subscription_is_not_retried(client, db_session):
    invoice = {'customer': 'cus_nobody', 'subscription': 'sub_nobody'}
    event = _event('invoice.payment_succeeded', invoice, 'evt_unknown')
    assert _post_event(client, event).status_code == 200


# ---- success page ----

def test_success_page_then_webhook_grants_once(authenticated_client, sub, test_user):
    session = _checkout(test_user.id)
    _visit_success(authenticated_client, session)
    db.session.refresh(sub)
    assert sub.credits_remaining == 3000
    sub.credits_remaining = 100
    db.session.commit()

    event = _event('checkout.session.completed', session)
    assert _post_event(authenticated_client, event).status_code == 200
    db.session.refresh(sub)
    assert sub.credits_remaining == 100
    assert _post_event(authenticated_client, event).get_json().get('duplicate') is True


@pytest.mark.parametrize('change', [
    {'created': time.time() - 40 * 86400},
    {'metadata': {'user_id': '999999', 'product_type': 'subscription', 'tier_name': 'business'}},
])
def test_old_or_foreign_checkout_grants_nothing(authenticated_client, sub, test_user, tiers, change):
    _visit_success(authenticated_client, {**_checkout(test_user.id), **change})
    db.session.refresh(sub)
    assert (sub.tier_id, sub.credits_remaining) == (tiers['free'].id, 1)


def test_used_checkout_cannot_be_replayed(authenticated_client, sub, test_user, tiers):
    session = _checkout(test_user.id)
    _visit_success(authenticated_client, session)
    db.session.refresh(sub)
    sub.tier_id, sub.credits_remaining = tiers['free'].id, 0
    db.session.commit()
    _visit_success(authenticated_client, session)
    db.session.refresh(sub)
    assert (sub.tier_id, sub.credits_remaining) == (tiers['free'].id, 0)


# ---- cancelled plans ----

def test_cancelled_plan_ends_with_the_paid_period(sub, tiers):
    sub.tier_id, sub.payment_status, sub.credits_remaining = tiers['business'].id, 'cancelled', 7
    db.session.commit()
    assert sub.refresh_credits_if_due() is False
    assert sub.tier.name == 'business', 'the paid period is honoured'

    sub.current_period_end = utcnow() - timedelta(minutes=1)
    db.session.commit()
    assert sub.refresh_credits_if_due() is True
    assert sub.tier.name == 'free'
    assert sub.credits_remaining == tiers['free'].monthly_credits


# ---- preferences ----

def test_preferences_cannot_be_moved_to_another_user(authenticated_client, test_user, other_user):
    authenticated_client.put('/api/preferences', json={
        'user_id': other_user.id, 'sandbox_mode': True, 'verbose_mode': True})
    assert UserPreferences.query.filter_by(user_id=other_user.id).first() is None
    assert UserPreferences.query.filter_by(user_id=test_user.id).first().verbose_mode is True


@pytest.mark.parametrize('body', [
    {'sandbox_mode': 'yes'}, {'k8s_default_replicas': 'x'}, {'aws_default_region': 'r' * 21},
    {'preferred_cloud_provider': None}, ['sandbox_mode'],
])
def test_bad_preference_values_are_a_400(authenticated_client, api_headers, body):
    assert authenticated_client.put('/api/preferences', json=body).status_code == 400


def test_second_favorite_and_shortcut_are_saved(authenticated_client, test_user):
    for command in ('one', 'two'):
        authenticated_client.post('/api/preferences/favorites', json={'command': command})
        authenticated_client.post('/api/preferences/shortcuts',
                                  json={'shortcut': command, 'command': command})
    db.session.expire_all()
    prefs = UserPreferences.query.filter_by(user_id=test_user.id).first()
    assert prefs.favorite_commands[-2:] == ['one', 'two']
    assert {'one', 'two'} <= set(prefs.custom_shortcuts)


# ---- feedback ----

def _message(user_id, conversation_id):
    db.session.add(Conversation(id=conversation_id, user_id=user_id, title='t'))
    message = ChatMessage(user_id=user_id, conversation_id=conversation_id, role='assistant',
                          content='hi')
    db.session.add(message)
    db.session.commit()
    return message.id


def test_feedback_only_on_own_messages(authenticated_client, test_user, other_user):
    theirs = _message(other_user.id, 'conv-theirs')
    try:
        r = authenticated_client.post('/api/feedback', json={'message_id': theirs, 'rating': 1})
        assert r.status_code == 404
        assert ResponseFeedback.query.filter_by(message_id=theirs).count() == 0
    finally:
        ChatMessage.query.filter_by(id=theirs).delete()
        Conversation.query.filter_by(id='conv-theirs').delete()
        db.session.commit()


def test_deleting_a_conversation_removes_its_feedback(authenticated_client, test_user):
    mine = _message(test_user.id, 'conv-mine')
    r = authenticated_client.post('/api/feedback', json={'message_id': mine, 'rating': 5})
    assert r.status_code == 200
    assert authenticated_client.delete('/api/conversations/conv-mine').status_code == 200
    assert ResponseFeedback.query.filter_by(message_id=mine).count() == 0


# ---- provider health, SSO redirect ----

def test_provider_health_is_admin_only(authenticated_client):
    assert authenticated_client.post('/api/model/health/reset').status_code in (302, 403)
    assert authenticated_client.get('/api/model/health').status_code in (302, 403)


@pytest.mark.parametrize('target,ok', [
    ('/chat?cid=1', True), ('///evil.com', False), ('//evil.com', False),
    ('/\\evil.com', False), ('/\t/evil.com', False), ('https://evil.com', False), ('', False),
])
def test_sso_next_stays_on_this_site(app, target, ok):
    from routes.sso_auth import _safe_next
    with app.test_request_context('/'):
        assert _safe_next(target) is ok
