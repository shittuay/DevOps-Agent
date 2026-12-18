"""Every tool run outside the chat loop goes through DevOpsAgent.run_tool_direct.

The approve-and-run path, the MCP connector and both developer APIs each used to
call the tool handler themselves. Whatever one of them forgot (cache invalidation,
read-back verification, the audit row that also sends resource.* webhooks) was
missing for that entry point only; see CLAUDE.md's "four tool-execution paths
bypass DevOpsAgent._invoke_tool" note. These tests pin the single path.
"""
import ast
from pathlib import Path
from types import MethodType
from unittest.mock import MagicMock

import pytest

from src.agent.core import DevOpsAgent

ROOT = Path(__file__).resolve().parent.parent
SCANNED = ['src', 'services', 'routes', 'api']
ALLOWED = {'src/agent/core.py'}


def _direct_handler_calls(source: str):
    """Calls shaped ``x['handler'](...)`` or ``x.tools[name](...)``."""
    hits = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Subscript)):
            continue
        sub = node.func
        is_handler_key = isinstance(sub.slice, ast.Constant) and sub.slice.value == 'handler'
        is_tools_lookup = isinstance(sub.value, ast.Attribute) and sub.value.attr == 'tools'
        if is_handler_key or is_tools_lookup:
            hits.append(node.lineno)
    return hits


def test_scanner_finds_both_shapes():
    src = "r = tool['handler'](**a)\nr = agent.tools[name](**a)\nr = agent.run_tool_direct(1, n, a)\n"
    assert _direct_handler_calls(src) == [1, 2]


def test_no_tool_handler_is_called_outside_run_tool_direct():
    files = [ROOT / 'app.py', ROOT / 'main.py']
    for d in SCANNED:
        files.extend((ROOT / d).rglob('*.py'))
    offenders = []
    for f in files:
        rel = f.relative_to(ROOT).as_posix()
        if rel in ALLOWED:
            continue
        for line in _direct_handler_calls(f.read_text(encoding='utf-8')):
            offenders.append(f'{rel}:{line}')
    assert not offenders, (
        'Tool handlers called directly; use agent.run_tool_direct(...) so the call '
        f'is recorded, verified and audited: {offenders}')


def _agent(tools):
    fake = MagicMock()
    fake.config = {}
    fake.tools = tools
    for name in ('run_tool_direct', '_invoke_tool_cached', '_invalidate_user_read_cache'):
        setattr(fake, name, MethodType(getattr(DevOpsAgent, name), fake))
    fake._verify_and_annotate.side_effect = lambda n, ti, r: {**r, '_verification': {'status': 'confirmed'}}
    return fake


def test_run_tool_direct_records_verifies_audits_and_clears_cache():
    from services.tool_cache import READ_CACHE
    READ_CACHE.put(501, 'list_vpcs::{}', {'success': True})
    agent = _agent({'create_vpc': lambda **kw: {'success': True, 'vpc_id': 'vpc-0a1b2c3d4e5f60718'}})

    result = agent.run_tool_direct(501, 'create_vpc', {'cidr_block': '10.0.0.0/16'}, conversation_id=9)

    assert result['_verification'] == {'status': 'confirmed'}
    agent._set_cloud_user_context.assert_called_once_with(501)
    agent._clear_cloud_user_context.assert_called_once()
    agent._record_tool_call.assert_called_once()
    agent._audit_infrastructure_change.assert_called_once_with(
        'create_vpc', {'cidr_block': '10.0.0.0/16'}, result)
    assert READ_CACHE.get(501, 'list_vpcs::{}') is None
    assert agent._current_user_id is None and agent._current_conversation_id is None


def test_run_tool_direct_reraises_and_still_cleans_up():
    def _bad(**kw):
        raise TypeError('unexpected keyword')
    agent = _agent({'create_vpc': _bad})

    with pytest.raises(TypeError):
        agent.run_tool_direct(502, 'create_vpc', {'nope': 1})

    agent._record_tool_call.assert_called_once()
    assert agent._record_tool_call.call_args.kwargs == {'outcome': 'raised'}
    agent._audit_infrastructure_change.assert_not_called()
    agent._clear_cloud_user_context.assert_called_once()


def test_run_tool_direct_uses_the_callers_handler():
    ran = []
    agent = _agent({})
    agent.run_tool_direct(503, 'list_vpcs', {}, handler=lambda **kw: ran.append(kw) or {'success': True})
    assert ran == [{}]


def test_mcp_low_risk_call_is_audited(app, monkeypatch):
    from routes import mcp
    import app as app_module

    agent = _agent({})
    monkeypatch.setattr(app_module, 'agent', agent)
    monkeypatch.setattr(mcp, '_get_all_tools', lambda: ([], {
        'create_vpc': {'handler': lambda **kw: {'success': True, 'vpc_id': 'vpc-0a1b2c3d4e5f60719'}},
    }))
    with app.app_context():
        resp = mcp._handle_tools_call(1, {'name': 'create_vpc',
                                          'arguments': {'cidr_block': '10.1.0.0/16'}}, 504)

    assert resp['result']['isError'] is False
    assert '_verification' in resp['result']['content'][0]['text']
    agent._audit_infrastructure_change.assert_called_once()
