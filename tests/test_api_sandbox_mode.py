"""Sandbox mode applies on the developer APIs, not just the web chat.

Before 2026-12-09 /api-gateway/v1/agent(+/stream) never passed sandbox_mode, and
/api/v1's two chat routes applied it only when Learning mode was also on. A user
with Sandbox on got real tool calls against their cloud account through either API.
"""
import ast
from pathlib import Path
from types import SimpleNamespace

from services.agent_preferences import agent_preferences

ROOT = Path(__file__).resolve().parent.parent


def _prefs(learning=False, sandbox=False):
    return SimpleNamespace(learning_mode=learning, sandbox_mode=sandbox,
                           get_context_for_prompt=lambda: 'base')


def test_sandbox_on_without_learning_is_active(app):
    from app import SANDBOX_MODE_ADDENDUM, LEARNING_MODE_CONTEXT
    ctx, sandbox = agent_preferences(_prefs(sandbox=True))
    assert sandbox is True
    assert SANDBOX_MODE_ADDENDUM in ctx and LEARNING_MODE_CONTEXT not in ctx


def test_learning_alone_is_not_sandbox(app):
    from app import LEARNING_MODE_CONTEXT
    ctx, sandbox = agent_preferences(_prefs(learning=True))
    assert sandbox is False and LEARNING_MODE_CONTEXT in ctx


def test_no_prefs(app):
    assert agent_preferences(None) == (None, False)


def _agent_calls(path):
    tree = ast.parse((ROOT / path).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ('process_message_isolated', 'process_message_streaming'):
            yield node


def test_every_api_agent_call_passes_sandbox_mode():
    for path in ('routes/api_gateway.py', 'api/v1/conversations.py'):
        calls = list(_agent_calls(path))
        assert calls, path
        for call in calls:
            assert any(k.arg == 'sandbox_mode' for k in call.keywords), (path, call.lineno)
