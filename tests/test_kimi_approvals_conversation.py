"""Approvals filed on the /api/chat path belong to the chat they came from.

2026-12-14: process_message_isolated (the /api/chat path, used by the Kimi model,
the default in the picker) never set _current_conversation_id, so every approval
filed there had conversation_id=None. The approved result was never saved to the
chat, the "nothing was created" guard couldn't see it, and the finish notification
(only sent for chat runs) was skipped. The streaming (Claude) path was fine.
"""
from unittest.mock import MagicMock, patch


def _make_agent():
    from src.agent.core import DevOpsAgent
    cfg = MagicMock()
    cfg.get.return_value = None
    cfg.claude_model = 'claude-sonnet-4-6'
    cfg.claude_max_tokens = 4096
    cfg.claude_temperature = 0.0
    with patch('src.agent.core.anthropic.Anthropic'):
        return DevOpsAgent(cfg)


def _seen_conversation(agent, **kwargs):
    seen = {}

    def fake_kimi(self_inner, *a, **k):
        seen['conv'] = self_inner._current_conversation_id
        return 'ok'

    with patch.object(type(agent), '_call_kimi_api', fake_kimi), \
            patch.object(type(agent), '_set_cloud_user_context'), \
            patch.object(type(agent), '_clear_cloud_user_context'):
        agent.process_message_isolated(user_message='hi', conversation_history=[],
                                       user_id=1, provider='kimi', **kwargs)
    return seen.get('conv')


def test_isolated_turn_knows_its_conversation():
    assert _seen_conversation(_make_agent(), conversation_id='abc123') == 'abc123'


def test_a_stale_conversation_is_never_carried_over():
    agent = _make_agent()
    agent._current_conversation_id = 'someone-elses'
    assert _seen_conversation(agent) is None


def test_api_chat_passes_the_conversation():
    """Every process_message_isolated call in /api/chat passes the session's conversation.

    Checked on the source, like tests/test_stream_detached_prefs.py: the route needs the
    whole subscription stack to run. tests_e2e/ drives it for real in a browser.
    """
    import ast
    with open('app.py', encoding='utf-8') as f:
        tree = ast.parse(f.read())
    view = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'api_chat')
    calls = [n for n in ast.walk(view) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == 'process_message_isolated']
    assert len(calls) == 2
    for call in calls:
        kw = {k.arg: k.value for k in call.keywords}
        assert 'conversation_id' in kw, f'line {call.lineno} omits conversation_id'
        assert isinstance(kw['conversation_id'], ast.Name) and kw['conversation_id'].id == 'conversation_id'
