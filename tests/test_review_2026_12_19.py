"""2026-12-19 scheduled review: the MCP connector fails closed when its safety check breaks.

`_handle_tools_call` caught any exception from SafetyValidator and ran the tool anyway,
with no risk check and no approval. /api-gateway/v1/execute already refused (503) in the
same situation; MCP now refuses too.
"""
from routes import mcp


def test_mcp_refuses_when_safety_validator_raises(app, monkeypatch):
    from src.agent import safety

    def _boom(self, *a, **k):
        raise RuntimeError('validator down')

    monkeypatch.setattr(safety.SafetyValidator, 'validate_tool_call', _boom)
    ran = []
    monkeypatch.setattr(mcp, '_get_all_tools', lambda: ([], {
        'terminate_ec2_instance': {'handler': lambda **kw: ran.append(kw) or {'success': True}},
    }))

    with app.app_context():
        resp = mcp._handle_tools_call(1, {
            'name': 'terminate_ec2_instance',
            'arguments': {'instance_id': 'i-0validatordown'},
        }, 1)

    assert ran == [], "a tool must not run when the safety check could not classify it"
    assert resp['result']['isError'] is True
    assert 'safety check failed' in resp['result']['content'][0]['text']
