"""Claude Opus 5.5 / Sonnet 5.5 request shape (anthropic SDK 2.x, API 2026-10-21).

What breaks if this regresses:
- temperature on any Claude request is a 400 on API version 2026-10-21;
- the agent edits its own history (tool-result compaction, trimming, search_tools),
  which would 400 on replayed thinking blocks without prefix_mismatch_behavior;
- a classifier refusal with no fallback opt-in becomes an outage, and running the
  declined model's tool calls after a fallback would execute a call it never finished.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from src.agent import claude_request
from src.agent.claude_request import build_request, echoable_content, open_stream


MESSAGES = [{'role': 'user', 'content': 'list my ec2 instances'}]
TOOLS = [{'name': 'list_ec2_instances', 'description': 'd', 'input_schema': {'type': 'object'}}]


@pytest.mark.parametrize('model', ['claude-opus-5-5', 'claude-sonnet-5-5'])
def test_thinking_model_request(model):
    params = build_request(model, 4096, TOOLS, MESSAGES)
    assert params['thinking'] == {
        'type': 'adaptive',
        'block_binding': {'prefix_mismatch_behavior': 'drop_block'},
    }
    assert params['output_config'] == {'effort': 'medium'}
    assert params['fallbacks'] == 'default'
    assert set(params['betas']) == {
        'thinking-binding-controls-2026-08-01',
        'server-side-fallback-2026-07-01',
    }
    assert params['max_tokens'] >= 32000
    for key in ('temperature', 'top_p', 'top_k', 'tool_choice'):
        assert key not in params


def test_older_model_gets_plain_request():
    params = build_request('claude-haiku-4-5-20251001', 4096, TOOLS, MESSAGES)
    assert set(params) == {'model', 'max_tokens', 'tools', 'messages'}
    assert params['max_tokens'] == 4096


def test_effort_and_budget_are_configurable():
    params = build_request('claude-opus-5-5', 4096, None, MESSAGES, effort='high', thinking_max_tokens=64000)
    assert params['output_config'] == {'effort': 'high'}
    assert params['max_tokens'] == 64000
    assert params['tools'] is None


def test_open_stream_uses_beta_endpoint_only_with_betas():
    client = MagicMock()
    open_stream(client, build_request('claude-opus-5-5', 4096, None, MESSAGES))
    client.beta.messages.stream.assert_called_once()
    client.messages.stream.assert_not_called()

    client = MagicMock()
    open_stream(client, build_request('claude-haiku-4-5-20251001', 4096, None, MESSAGES))
    client.messages.stream.assert_called_once()
    client.beta.messages.stream.assert_not_called()


def _b(type_, **kw):
    block = MagicMock()
    block.type = type_
    for k, v in kw.items():
        setattr(block, k, v)
    return block


def test_echoable_content_without_fallback_is_unchanged():
    content = [_b('thinking'), _b('text', text='hi'), _b('tool_use', id='t1')]
    assert echoable_content(content) == content


def test_echoable_content_drops_declined_partial_before_fallback():
    declined_thinking = _b('thinking')
    declined_text = _b('text', text='partial')
    declined_call = _b('tool_use', id='declined')
    fallback = _b('fallback')
    after_thinking = _b('thinking')
    after_call = _b('tool_use', id='served')
    out = echoable_content([declined_thinking, declined_text, declined_call, fallback, after_thinking, after_call])
    assert out == [declined_text, fallback, after_thinking, after_call]


def test_echoable_content_handles_dict_blocks():
    out = echoable_content([{'type': 'tool_use'}, {'type': 'fallback'}, {'type': 'text', 'text': 'x'}])
    assert out == [{'type': 'fallback'}, {'type': 'text', 'text': 'x'}]


# --- The real SDK accepts these params and sends what the API expects ---------

def _capture_request(params):
    import anthropic
    import httpx2

    seen = {}

    def handler(request):
        seen['headers'] = dict(request.headers)
        seen['body'] = json.loads(request.content)
        return httpx2.Response(400, json={'type': 'error', 'error': {'type': 'invalid_request_error', 'message': 'stop'}})

    client = anthropic.Anthropic(
        api_key='sk-test',
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    with pytest.raises(anthropic.BadRequestError):
        with open_stream(client, params) as stream:
            stream.get_final_message()
    return seen


def test_sdk_sends_thinking_request_on_new_api_version():
    params = build_request('claude-sonnet-5-5', 4096, TOOLS, MESSAGES)
    params['system'] = 'You are a DevOps agent.'
    seen = _capture_request(params)

    assert seen['headers']['anthropic-version'] == '2026-10-21'
    betas = seen['headers']['anthropic-beta']
    assert 'thinking-binding-controls-2026-08-01' in betas
    assert 'server-side-fallback-2026-07-01' in betas
    body = seen['body']
    assert body['model'] == 'claude-sonnet-5-5'
    assert body['fallbacks'] == 'default'
    assert body['thinking']['block_binding'] == {'prefix_mismatch_behavior': 'drop_block'}
    assert body['output_config'] == {'effort': 'medium'}
    assert 'temperature' not in body


def test_sdk_sends_plain_request_for_haiku():
    seen = _capture_request(build_request('claude-haiku-4-5-20251001', 4096, None, MESSAGES))
    assert seen['headers']['anthropic-version'] == '2026-10-21'
    assert 'anthropic-beta' not in seen['headers']
    assert 'temperature' not in seen['body']
    assert 'thinking' not in seen['body']


# --- The agent loop ------------------------------------------------------------

def _make_agent(model):
    from src.agent.core import DevOpsAgent

    cfg = MagicMock()
    cfg.get.side_effect = lambda key, default=None: False if key == 'prompt_cache.enabled' else default
    cfg.claude_model = model
    cfg.claude_max_tokens = 4096
    cfg.claude_temperature = 0.7
    with patch('src.agent.core.anthropic.Anthropic'):
        agent = DevOpsAgent(cfg)
    return agent


def _final(stop_reason, content):
    resp = MagicMock()
    resp.stop_reason = stop_reason
    resp.content = content
    resp.usage = None
    return resp


def _stub_stream(stream_fn, response):
    cm = MagicMock()
    cm.__enter__.return_value.get_final_message.return_value = response
    cm.__enter__.return_value.__iter__.return_value = iter([])
    stream_fn.return_value = cm


def test_agent_sends_no_temperature_and_uses_beta_for_5_5():
    agent = _make_agent('claude-opus-5-5')
    _stub_stream(agent.client.beta.messages.stream, _final('end_turn', [_b('thinking'), _b('text', text='done')]))
    agent.conversation.add_user_message('hello')

    assert agent._call_claude_api() == 'done'
    kwargs = agent.client.beta.messages.stream.call_args.kwargs
    assert kwargs['model'] == 'claude-opus-5-5'
    assert 'temperature' not in kwargs
    assert kwargs['fallbacks'] == 'default'
    agent.client.messages.stream.assert_not_called()


def test_agent_reports_refusal_and_runs_no_tools():
    agent = _make_agent('claude-sonnet-5-5')
    _stub_stream(
        agent.client.beta.messages.stream,
        _final('refusal', [_b('tool_use', id='t1', name='list_ec2_instances', input={})]),
    )
    agent.conversation.add_user_message('hello')
    with patch.object(agent, '_handle_tool_uses') as handle:
        assert agent._call_claude_api() == claude_request.REFUSAL_MESSAGE
        handle.assert_not_called()


def test_streaming_refusal_message():
    agent = _make_agent('claude-sonnet-5-5')
    _stub_stream(agent.client.beta.messages.stream, _final('refusal', []))
    agent.conversation.add_user_message('hello')

    with patch.object(agent, '_maybe_select_tools'), \
         patch.object(agent, '_set_cloud_user_context'), \
         patch.object(agent, '_clear_cloud_user_context'):
        out = ''.join(agent.process_message_streaming('hello', [], model_override='claude-sonnet-5-5'))
    assert claude_request.REFUSAL_MESSAGE in out


def test_agent_runs_only_the_served_tool_calls_after_fallback():
    agent = _make_agent('claude-opus-5-5')
    declined = _b('tool_use', id='declined', name='x', input={})
    served = _b('tool_use', id='served', name='y', input={})
    _stub_stream(
        agent.client.beta.messages.stream,
        _final('tool_use', [declined, _b('fallback'), served]),
    )
    agent.conversation.add_user_message('hello')
    ran = []

    def fake_handle(content):
        ran.extend(b.id for b in content if b.type == 'tool_use')
        raise StopIteration  # end the loop after one iteration

    with patch.object(agent, '_handle_tool_uses', side_effect=fake_handle):
        try:
            agent._call_claude_api()
        except StopIteration:
            pass
    assert ran == ['served']
