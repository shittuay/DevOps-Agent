"""The approval flow as the owner uses it, in a real browser.

Ask for a risky action -> the approval card appears -> Confirm -> the action runs
once in the background -> the card shows the result -> the chat continues on its
own -> asking "did you delete it?" gets a true answer -> the owner was notified.

Faked: only the model and the cloud.
  - The model: kimi_create_with_fallback, the one call the agent makes to Kimi,
    returns scripted OpenAI responses. The agent loop, the safety check that
    decides an approval is needed, and the filing of the request are all real.
  - The cloud: approval_service._execute_tool returns what AWS would.
Real: the chat page's JavaScript, /api/chat, the approval card, /api/approvals/*,
the approval service and its background thread, the saved result, the
fabricated-claim guard and the notifications.

Each check below is a bug that reached production (2026-12-11..14).
"""
import pytest

# A high-risk action, so it always needs confirmation (a create runs directly).
TOOL = 'delete_security_group'
GROUP = 'sg-0e2e0000000000001'
TOOL_INPUT = {'group_id': GROUP, 'region': 'us-east-1'}
ASK = f'Delete the security group {GROUP} in us-east-1'
CONTINUED = 'E2E: the group is gone, moving on to step 2.'
QUESTION = 'did you delete the security group?'
ANSWER = f'Yes. I deleted the security group {GROUP}.'


def _completion(content=None, tool_call=None):
    import json
    from openai.types.chat import ChatCompletion
    message = {'role': 'assistant', 'content': content}
    if tool_call:
        message['tool_calls'] = [{'id': 'call_e2e_1', 'type': 'function', 'function': {
            'name': tool_call[0], 'arguments': json.dumps(tool_call[1])}}]
    return ChatCompletion.model_validate({
        'id': 'e2e', 'object': 'chat.completion', 'created': 0, 'model': 'kimi-e2e',
        'choices': [{'index': 0, 'finish_reason': 'tool_calls' if tool_call else 'stop',
                     'message': message}],
    })


@pytest.fixture
def scripted_kimi(monkeypatch):
    """A Kimi that asks to delete one security group, then reacts to what the app tells it."""
    from services import model_router
    from src.agent import guardrails
    monkeypatch.setenv('MOONSHOT_API_KEY', 'e2e-dummy')
    # The input screen is a model call too (Claude Haiku): allow everything.
    monkeypatch.setattr(guardrails, 'screen_message',
                        lambda *a, **k: guardrails.GuardrailResult(False, '', ''))
    seen = []

    def fake_create(client, params):
        msgs = params['messages']
        last = msgs[-1]
        last_user = next(m['content'] for m in reversed(msgs) if m['role'] == 'user')
        seen.append(last_user)
        if last['role'] == 'tool':
            return _completion('Deleting the group needs your confirmation on the card.')
        if last_user.startswith('The approved action has finished'):
            return _completion(CONTINUED)
        if last_user == QUESTION:
            return _completion(ANSWER)
        return _completion(tool_call=(TOOL, TOOL_INPUT))

    monkeypatch.setattr(model_router, 'kimi_create_with_fallback', fake_create)
    return seen


@pytest.fixture
def fake_cloud(monkeypatch):
    """The approved tool call: record it and return what AWS would."""
    from services import approval_service
    runs = []

    def fake_execute(req):
        runs.append((req.tool_name, dict(req.tool_input or {})))
        return {'success': True, 'message': f'Deleted security group {GROUP}'}

    monkeypatch.setattr(approval_service, '_execute_tool', fake_execute)
    return runs


def _reply(page, text):
    """A chat bubble with exactly this text (the screen-reader announcer repeats it)."""
    return page.locator('.message-text', has_text=text).last


def _send(page, text):
    page.fill('#messageInput', text)
    page.keyboard.press('Enter')


@pytest.fixture(params=['web-thread', 'worker'])
def runner(request, live_app, tmp_path, monkeypatch):
    """Who runs the confirmed action: a thread in the web process (no worker
    installed, or it is down), or the worker service (services/approval_worker.py)."""
    import threading
    from services.approval_worker import Worker
    monkeypatch.setenv('APPROVAL_WORKER_HEARTBEAT', str(tmp_path / 'worker.heartbeat'))
    if request.param == 'web-thread':
        yield request.param
        return
    worker = Worker(live_app)
    thread = threading.Thread(target=worker.serve, daemon=True)
    thread.start()
    from services import approval_service
    for _ in range(50):
        if approval_service.worker_alive():
            break
        threading.Event().wait(0.1)
    assert approval_service.worker_alive(), 'worker never wrote its heartbeat'
    yield request.param
    worker.stop()
    thread.join(timeout=30)


def test_confirm_runs_once_shows_the_result_and_continues(
        runner, logged_in_page, base_url, owner, scripted_kimi, fake_cloud, live_app):
    page = logged_in_page
    page.goto(f'{base_url}/chat')
    _send(page, ASK)

    # 1. The card appears with Confirm, and nothing has run yet.
    card = page.locator('[id^="approval-card-"]')
    card.wait_for(timeout=20000)
    assert TOOL in card.inner_text()
    confirm = card.locator('button[data-act="confirm"]')
    confirm.wait_for(timeout=10000)
    assert fake_cloud == [], 'nothing may run before the owner confirms'

    # 2. Confirm: the run finishes in the background and the card shows the result.
    confirm.click()
    card.get_by_text('Confirmed and run').wait_for(timeout=30000)
    assert GROUP in card.inner_text()

    # 3. The chat picks the task back up by itself.
    _reply(page, CONTINUED).wait_for(timeout=30000)

    # 4. Asking about it gets the true answer, not "nothing was ... changed" (2026-12-14).
    _send(page, QUESTION)
    _reply(page, ANSWER).wait_for(timeout=30000)
    assert 'no tool actually ran' not in page.inner_text('body')

    # 5. It ran exactly once, is recorded once, belongs to this chat, and the owner
    #    was notified.
    assert fake_cloud == [(TOOL, TOOL_INPUT)]
    from models import ApprovalRequest, AppNotification, ChatMessage
    with live_app.app_context():
        reqs = ApprovalRequest.query.filter_by(requester_id=owner['id']).all()
        assert [r.status for r in reqs] == ['executed']
        # Handed over through the queue only when the worker is up; started once either way.
        assert (reqs[0].run_queued_at is not None) == (runner == 'worker')
        assert reqs[0].run_started_at is not None
        assert reqs[0].conversation_id, 'the approval must belong to the chat it came from'
        assert ChatMessage.query.filter(
            ChatMessage.conversation_id == reqs[0].conversation_id,
            ChatMessage.content.like('**Confirmed by you.**%'),
        ).count() == 1
        assert AppNotification.query.filter_by(
            user_id=owner['id'], title='Delete security group finished').count() == 1
