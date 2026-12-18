"""Request shaping for the agent's Claude (Anthropic) tool loop.

Claude Opus 5.5 and Sonnet 5.5 differ from the 4.x models this loop was written for:

- Thinking is always on (adaptive). ``temperature``/``top_p``/``top_k`` are rejected,
  and API version 2026-10-21 (anthropic SDK 2.x) rejects them on every model, so this
  module never sends them.
- Thinking blocks are bound to the conversation prefix. This loop edits its own
  history (``ConversationManager._compact_old_tool_results`` shrinks old tool results,
  ``_trim_history`` drops old messages, ``search_tools`` widens the tool list mid-turn),
  so a replayed thinking block can fail the check. ``drop_block`` tells the API to drop
  such a block instead of returning a 400.
- Their safety classifiers can decline a request (``stop_reason == 'refusal'``).
  ``fallbacks: 'default'`` retries a declined request on Anthropic's recommended
  model inside the same call.

Older models (the Haiku 4.5 Starter override) get the plain request with none of
these fields, since they reject ``output_config.effort`` and adaptive thinking.
"""
from typing import Any, Dict, List, Optional

THINKING_MODELS = frozenset({'claude-opus-5-5', 'claude-sonnet-5-5'})

THINKING_BETAS = (
    'thinking-binding-controls-2026-08-01',
    'server-side-fallback-2026-07-01',
)

DEFAULT_EFFORT = 'medium'

# Thinking counts toward max_tokens, so the 4096 sized for no-thinking replies
# would cut answers off. Both call sites stream, so a large value can't time out.
DEFAULT_THINKING_MAX_TOKENS = 32000

REFUSAL_MESSAGE = (
    "The model declined to answer this request (its safety checks flagged it), "
    "and the fallback model declined too. Nothing was run. Try rephrasing the "
    "request with more context about what you're trying to do."
)

# Before the last fallback boundary, only these block types may be sent back.
_ECHO_BEFORE_FALLBACK = frozenset({'text', 'fallback'})


def is_thinking_model(model: Optional[str]) -> bool:
    return model in THINKING_MODELS


def build_request(
    model: str,
    max_tokens: int,
    tools: Optional[List[Dict[str, Any]]],
    messages: List[Dict[str, Any]],
    effort: Optional[str] = None,
    thinking_max_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    """Return the keyword arguments for one Claude streaming request (no system)."""
    params: Dict[str, Any] = {
        'model': model,
        'max_tokens': max_tokens,
        'tools': tools if tools else None,
        'messages': messages,
    }
    if not is_thinking_model(model):
        return params

    params['max_tokens'] = max(max_tokens, thinking_max_tokens or DEFAULT_THINKING_MAX_TOKENS)
    params['thinking'] = {
        'type': 'adaptive',
        'block_binding': {'prefix_mismatch_behavior': 'drop_block'},
    }
    params['output_config'] = {'effort': effort or DEFAULT_EFFORT}
    params['fallbacks'] = 'default'
    params['betas'] = list(THINKING_BETAS)
    return params


def open_stream(client, params: Dict[str, Any]):
    """Open the stream on the beta endpoint when the request carries betas."""
    if params.get('betas'):
        return client.beta.messages.stream(**params)
    return client.messages.stream(**params)


def _block_type(block: Any) -> Optional[str]:
    if isinstance(block, dict):
        return block.get('type')
    return getattr(block, 'type', None)


def echoable_content(content: List[Any]) -> List[Any]:
    """Content safe to send back as the assistant turn and to execute tools from.

    After a mid-output fallback, the declined model's thinking and tool_use blocks
    before the last ``fallback`` block must not be echoed (the API rejects them), and
    its tool calls must not run. The fallback block stays where it was. With no
    fallback block the content is returned unchanged.
    """
    content = list(content or [])
    boundary = None
    for i, block in enumerate(content):
        if _block_type(block) == 'fallback':
            boundary = i
    if boundary is None:
        return content
    before = [b for b in content[:boundary] if _block_type(b) in _ECHO_BEFORE_FALLBACK]
    return before + content[boundary:]
