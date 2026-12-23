"""Claude through Anthropic's own Messages API, with prompt caching."""

import re
from dataclasses import replace

import anthropic
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import TextPart, ThinkingPart
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.providers.anthropic import AnthropicProvider

VERSION = '2023-06-01'  # the anthropic-version header; the SDK sends the same one
OUTPUT_TOKENS = 8192  # the API requires a limit; used when the model list does not name one
# Newer Claude models accept earlier thinking only while everything before it is unchanged. A compaction, a changed
# system prompt or tool list, another account or the scrubbed saved history break that.
STALE_THINKING = re.compile(r'bound to a different conversation|Invalid .?signature.? in .?thinking')
# Tools, system prompt and history are each marked, so a step of a run reads everything the step before it sent.
CACHE_SETTINGS = {'anthropic_cache_tool_definitions': True, 'anthropic_cache_instructions': True,
                  'anthropic_cache_messages': True}


def base_url(provider):
    """The address without /v1, which the SDK appends itself."""
    return provider['base_url'].rstrip('/').removesuffix('/v1')


def answer_tokens(model, limit):
    """Room for an answer of `limit` tokens: Claude counts its thinking as output, and newer models always think."""
    return limit + 4096 if model.system == 'anthropic' else limit


def catalogue_entry(model):
    """An entry of Anthropic's model list with the field names the hub reads from other providers."""
    entry = {**model, 'context_window': model.get('max_input_tokens'), 'max_output_tokens': model.get('max_tokens')}

    def section(*path):
        value = model.get('capabilities')
        for name in path:
            value = value.get(name) if isinstance(value, dict) else None
        return value if isinstance(value, dict) else {}

    if section('thinking', 'types', 'adaptive').get('supported') is True:  # older models: a token budget, not offered
        off = section('thinking', 'types', 'disabled').get('supported') is True
        entry['effort'] = {'supported_levels': ['none'] * off + [
            name for name in section('effort') if section('effort', name).get('supported') is True]}
    return entry


def build_claude(provider, model_id, api_key, headers, settings):
    # An explicit key also keeps the SDK from looking for credentials in the environment.
    sdk = anthropic.AsyncAnthropic(
        base_url=base_url(provider), api_key=api_key or 'unused', default_headers=headers,
        http_client=anthropic.DefaultAsyncHttpxClient(follow_redirects=False, timeout=settings['timeout']))
    return ClaudeModel(model_id, provider=AnthropicProvider(anthropic_client=sdk),
                       settings={'max_tokens': OUTPUT_TOKENS, **settings})


def _sendable(message, forget_thinking):
    """A history message in the form the API accepts, whichever provider wrote it."""
    parts = []
    for part in message.parts:
        if isinstance(part, ThinkingPart) and forget_thinking or isinstance(part, TextPart) and not part.content.strip():
            continue
        call_id = getattr(part, 'tool_call_id', None)
        if call_id and (clean := re.sub(r'[^A-Za-z0-9_-]', '_', call_id)) != call_id:
            part = replace(part, tool_call_id=clean)
        parts.append(part)
    return replace(message, parts=parts)


class ClaudeModel(AnthropicModel):
    forgotten = 0  # thinking in this many leading messages is no longer valid and stays out

    async def _messages_create(self, messages, stream, model_settings, model_request_parameters):
        # The hub's instructions are fixed for a run. Marked as dynamic they would get no cache breakpoint.
        parameters = replace(model_request_parameters, instruction_parts=[
            replace(part, dynamic=False) for part in model_request_parameters.instruction_parts or []])

        async def send():
            view = [_sendable(message, index < self.forgotten) for index, message in enumerate(messages)]
            return await AnthropicModel._messages_create(self, view, stream, model_settings, parameters)

        try:
            return await send()
        except ModelHTTPError as exc:
            if exc.status_code != 400 or self.forgotten >= len(messages) or not STALE_THINKING.search(str(exc.body)):
                raise
            self.forgotten = len(messages)
            return await send()
