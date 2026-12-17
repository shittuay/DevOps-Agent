"""The requester is told when a confirmed action has finished.

2026-12-14: an owner confirmed a workflow's create_ec2_instance from the chat card.
The instance was created, but a self-confirmed run sent no notification at all
(only someone else's approval did), so the owner found out by running the
workflow again.
"""
import secrets

import pytest

from tests.test_approval_self_confirm import people, _request_for  # noqa: F401 (fixture)


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    from services import push_service
    monkeypatch.setattr(push_service, 'send_async',
                        lambda ids, payload: sent.append((list(ids), payload)))
    return sent


def _finish_pushes(sent):
    """Pushes about a finished run (creating a request also pushes "Confirm an action")."""
    return [p for p in sent if p[1]['aps']['alert']['title'] != 'Confirm an action']


def _chat_request(user):
    from models import db, Conversation
    conv = Conversation(id=secrets.token_hex(8), user_id=user.id, title='Workflow: Web server')
    db.session.add(conv)
    db.session.commit()
    req = _request_for(user)
    req.conversation_id = conv.id
    db.session.commit()
    return req, conv


def _cleanup(conv):
    from models import db, ChatMessage, Conversation
    ChatMessage.query.filter_by(conversation_id=conv.id).delete(synchronize_session=False)
    db.session.commit()
    db.session.delete(Conversation.query.get(conv.id))
    db.session.commit()


def _finish_notes(user_id):
    from models import AppNotification
    return AppNotification.query.filter(
        AppNotification.user_id == user_id,
        AppNotification.link != '/approvals/mine',  # the "confirm this" reminder
    ).all()


def test_chat_confirmation_notifies_when_it_finishes(people, pushes, monkeypatch):
    from services import approval_service
    monkeypatch.setattr(approval_service, '_execute_tool',
                        lambda req: {'success': True, 'message': 'Created i-0abc'})
    solo = people['solo']
    req, conv = _chat_request(solo)
    try:
        out = approval_service.confirm_own(req.id, solo.id)
        assert out['success']

        notes = _finish_notes(solo.id)
        assert len(notes) == 1
        assert notes[0].title == 'Terminate ec2 instance finished'
        assert notes[0].category == 'success'
        assert notes[0].link == f'/chat?cid={conv.id}'
        assert 'Created i-0abc' in notes[0].body

        finished = _finish_pushes(pushes)
        assert len(finished) == 1
        ids, payload = finished[0]
        assert ids == [solo.id]
        assert payload['aps']['alert']['title'] == 'Terminate ec2 instance finished'
        assert payload['link'] == f'/chat?cid={conv.id}'
        assert 'i-0abc' not in str(payload), 'push carries no resource details'
    finally:
        _cleanup(conv)


def test_failed_run_says_it_failed(people, pushes, monkeypatch):
    from services import approval_service
    monkeypatch.setattr(approval_service, '_execute_tool',
                        lambda req: {'success': False, 'error': 'UnauthorizedOperation'})
    solo = people['solo']
    req, conv = _chat_request(solo)
    try:
        approval_service.confirm_own(req.id, solo.id)
        note = _finish_notes(solo.id)[0]
        assert note.title == 'Terminate ec2 instance failed'
        assert note.category == 'warning'
        assert 'UnauthorizedOperation' in note.body
    finally:
        _cleanup(conv)


def test_developer_api_confirmation_is_not_notified(people, pushes, monkeypatch):
    # No conversation: the API caller gets the result in its own reply.
    from services import approval_service
    monkeypatch.setattr(approval_service, '_execute_tool', lambda req: {'success': True})
    solo = people['solo']
    req = _request_for(solo)
    approval_service.confirm_own(req.id, solo.id)
    assert _finish_notes(solo.id) == []
    assert _finish_pushes(pushes) == []


def test_a_failing_push_does_not_break_the_run(people, monkeypatch):
    from services import approval_service, push_service
    from models import ApprovalRequest
    monkeypatch.setattr(approval_service, '_execute_tool', lambda req: {'success': True})

    def boom(*a, **k):
        raise RuntimeError('APNs down')
    monkeypatch.setattr(push_service, 'send_async', boom)
    solo = people['solo']
    req, conv = _chat_request(solo)
    try:
        assert approval_service.confirm_own(req.id, solo.id)['success']
        assert ApprovalRequest.query.get(req.id).status == 'executed'
        assert len(_finish_notes(solo.id)) == 1
    finally:
        _cleanup(conv)
