"""Bounded first-party assistant profiles. No discovery, credentials, retries or CAD authority."""
from __future__ import annotations

from dataclasses import dataclass
import re

INPUT_LIMIT = 8192
OUTPUT_LIMIT = 2048
SOL = 'gpt-6.1-sol'
HAIKU = 'claude-haiku-5-5'
SONNET = 'claude-sonnet-5-5'
OPUS = 'claude-opus-5-5'


@dataclass(frozen=True)
class Profile:
    model: str
    provider: str
    effort: str
    input_rate: int
    read_rate: int
    output_rate: int

    @property
    def messages(self):
        return self.provider == 'Anthropic'

    @property
    def host(self):
        return 'api.anthropic.com' if self.messages else 'api.openai.com'

    @property
    def route(self):
        return '/v1/messages' if self.messages else '/v1/responses'

    @property
    def endpoint(self):
        return 'https://' + self.host + self.route

    @property
    def reservation(self):
        # Include the most expensive possible allowed cache write and regional request.
        if self.messages:
            amount = INPUT_LIMIT * 2 * self.input_rate + OUTPUT_LIMIT * self.output_rate
            return (amount * 11 + 9) // 10
        return INPUT_LIMIT * self.input_rate * 5 // 4 + OUTPUT_LIMIT * self.output_rate

    @property
    def cap(self):
        # The original Sol product consent and its old receipts keep their $0.05 ceiling.
        return self.reservation if self.messages else 50_000_000


PROFILES = {p.model: p for p in (
    Profile(SOL, 'OpenAI', 'medium', 2000, 100, 10000),
    Profile(HAIKU, 'Anthropic', 'medium', 100, 10, 500),
    Profile(SONNET, 'Anthropic', 'high', 2000, 100, 10000),
    Profile(OPUS, 'Anthropic', 'medium', 4000, 200, 20000),
)}


def profile(model):
    if not isinstance(model, str) or model not in PROFILES:
        raise ValueError('Choose a supported assistant profile before sharing this request.')
    return PROFILES[model]


def accepts_credential(p, value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,4096}', value):
        return False
    if value.startswith('sk-ant-'):
        return p.messages
    if value.startswith('sk-'):
        return not p.messages
    # Messages is a new opt-in path. Require its first-party credential convention.
    return not p.messages


def messages_packet(p, instructions, user_input, definitions):
    if not p.messages:
        raise ValueError('This profile does not use Messages.')
    tools = []
    for tool in definitions:
        if tool.get('strict') is not True or tool['parameters'].get('additionalProperties') is not False:
            raise ValueError('Only strict local client tools are supported.')
        tools.append(dict(name=tool['name'], description=tool['description'], input_schema=tool['parameters'], strict=True))
    return dict(model=p.model, system=instructions, messages=user_input, tools=tools,
                max_tokens=OUTPUT_LIMIT, service_tier='standard_only',
                thinking={'type': 'adaptive', 'display': 'omitted'}, output_config={'effort': p.effort},
                tool_choice={'type': 'auto', 'disable_parallel_tool_use': True})


class MessagesDecisionError(ValueError):
    """A complete Messages reply selected no usable client action."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def messages_decision(data, offered):
    stop = data.get('stop_reason')
    if stop not in ('tool_use', 'end_turn') or data.get('stop_sequence') is not None:
        raise ValueError('No complete Messages tool decision.')
    blocks = data.get('content')
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 8:
        raise ValueError('Invalid Messages content.')
    call = None
    has_text = False
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError('Invalid Messages block.')
        kind = block.get('type')
        if kind == 'thinking' and set(block) <= {'type', 'thinking', 'signature'} and block.get('thinking') == '':
            continue
        if kind == 'redacted_thinking' and set(block) == {'type', 'data'} and isinstance(block['data'], str):
            continue
        if kind == 'text' and set(block) <= {'type', 'text', 'citations'} and isinstance(block.get('text'), str):
            # Never show provider prose or interpret it as an engineering instruction.
            has_text = has_text or bool(block['text'].strip())
            continue
        if (kind != 'tool_use' or call is not None or set(block) - {'type', 'id', 'name', 'input', 'caller'}
                or block.get('caller') not in (None, {'type': 'direct'})
                or not isinstance(block.get('id'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', block['id'])
                or not isinstance(block.get('name'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', block['name'])
                or not isinstance(block.get('input'), dict)):
            raise ValueError('Expected exactly one offered client tool.')
        call = block
    if stop == 'end_turn' and call is None and has_text:
        raise MessagesDecisionError('tool_call_missing', 'The reply ended without a client tool.')
    if call is None or stop != 'tool_use':
        raise ValueError('The response and its tool stop do not agree.')
    if call['name'] not in offered:
        raise MessagesDecisionError('tool_not_offered', 'The requested action is unavailable for this selection.')
    return call['name'], call['input'], call['id']


def _count(value):
    if type(value) is not int or not 0 <= value <= 2_000_000:
        raise ValueError('Unknown token count.')
    return value


def messages_account(p, data):
    if (not p.messages or not isinstance(data, dict) or data.get('model') != p.model
            or data.get('type') != 'message' or data.get('role') != 'assistant'):
        raise ValueError('Unverified Messages response identity.')
    usage = data.get('usage')
    required = {'input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens', 'output_tokens', 'inference_geo'}
    optional = {'cache_creation', 'output_tokens_details', 'service_tier', 'speed', 'server_tool_use', 'iterations'}
    if (not isinstance(usage, dict) or not required <= usage.keys() <= required | optional
            or usage['inference_geo'] not in ('us', 'global') or usage.get('service_tier', 'standard') != 'standard'
            or usage.get('speed') not in (None, 'standard') or usage.get('iterations') not in (None, [])):
        raise ValueError('Unknown Messages price or usage.')
    regular, writes, reads, out = (_count(usage[key]) for key in
            ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens', 'output_tokens'))
    split = usage.get('cache_creation')
    short = long = 0
    if split is not None or writes:
        if not isinstance(split, dict) or set(split) != {'ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens'}:
            raise ValueError('Unknown cache write price.')
        short, long = (_count(split[k]) for k in ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens'))
        if short + long != writes:
            raise ValueError('Inconsistent cache usage.')
    extra = usage.get('server_tool_use')
    if extra is not None and (not isinstance(extra, dict) or extra.keys() - {'web_search_requests', 'web_fetch_requests'}
                              or any(_count(n) for n in extra.values())):
        raise ValueError('Unknown server tool charge.')
    detail = usage.get('output_tokens_details')
    thinking = None
    if detail is not None:
        if not isinstance(detail, dict) or set(detail) != {'thinking_tokens'} or _count(detail['thinking_tokens']) > out:
            raise ValueError('Unknown thinking-token usage.')
        thinking = detail['thinking_tokens']
    total_in = regular + writes + reads
    if not total_in:
        raise ValueError('Missing input usage.')
    cost = p.input_rate * regular + p.read_rate * reads + p.input_rate * 5 // 4 * short + 2 * p.input_rate * long + p.output_rate * out
    if p.model == HAIKU and total_in > 100_000:
        cost *= 5
    if usage['inference_geo'] == 'us':
        cost = (11 * cost + 9) // 10
    # Output already includes thinking. An unavailable breakdown is different from zero.
    return (dict(input_tokens=total_in, ordinary_input_tokens=regular, output_tokens=out, total_tokens=total_in + out,
                 reasoning_tokens=thinking, cached_tokens=reads, cache_creation_5m_input_tokens=short,
                 cache_creation_1h_input_tokens=long, inference_geo=usage['inference_geo']), cost)
