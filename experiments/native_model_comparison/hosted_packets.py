"""Offline Messages adapter for the proposed comparison. No credential or network access."""
import json
from pathlib import Path

from autorouter import hosted_intent

HAIKU = 'claude-haiku-5-5'
INPUT_LIMIT = 8192
OUTPUT_LIMIT = 2048
ATTEMPTS_PER_PROFILE = 10
# Nano-USD per token. Reserve even the documented one-hour Haiku cache write price.
RATES = {hosted_intent.MODEL: (2500, 10000), HAIKU: (200, 500)}


def reserved_nano_usd(model):
    input_rate, output_rate = RATES[model]
    maximum = INPUT_LIMIT * input_rate + OUTPUT_LIMIT * output_rate
    # Honor a workspace's US-only inference default and its documented 1.1x rate.
    return (maximum * 11 + 9) // 10 if model == HAIKU else maximum


def messages_packet(body):
    native = json.loads(body)
    if (native['model'] != hosted_intent.MODEL or native['reasoning'] != {'effort':'medium'}
            or native['tool_choice'] != 'required' or native['parallel_tool_calls'] is not False
            or native['store'] is not False or native['max_output_tokens'] != OUTPUT_LIMIT
            or len(native['input']) != 1 or native['input'][0]['role'] != 'user'):
        raise ValueError('Expected the frozen, bounded native comparison packet.')
    tools = []
    for definition in native['tools']:
        if (definition['type'] != 'function' or definition['strict'] is not True
                or definition['parameters'].get('additionalProperties') is not False):
            raise ValueError('Expected strict client-side tools.')
        tools.append(dict(name=definition['name'], description=definition['description'],
                          input_schema=definition['parameters'], strict=True))
    result = dict(model=HAIKU, system=native['instructions'], messages=native['input'], tools=tools,
                  tool_choice={'type':'any','disable_parallel_tool_use':True}, max_tokens=OUTPUT_LIMIT)
    if len(json.dumps(result, ensure_ascii=True).encode()) + hosted_intent.INPUT_OVERHEAD_TOKENS > INPUT_LIMIT:
        raise ValueError('The translated request exceeds the conservative input budget.')
    return result


def read_messages_decision(result, offered):
    if not isinstance(result, dict) or result.get('model') != HAIKU or result.get('stop_reason') != 'tool_use':
        raise ValueError('Haiku did not finish with the requested model and tool disposition.')
    content = result.get('content')
    if (not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict)
            or content[0].get('type') != 'tool_use'):
        raise ValueError('Expected exactly one native client tool invocation.')
    tool = content[0]
    if (not isinstance(tool.get('id'), str) or not tool['id'] or tool.get('name') not in offered
            or not isinstance(tool.get('input'), dict)):
        raise ValueError('The returned tool identity or arguments cannot be checked.')
    return tool['name'], tool['input']


def offline_preflight():
    from experiments.native_editor_v1 import native_intent
    packets = json.loads(Path(__file__).with_name('wire-fixtures.json').read_bytes())['turns']
    totals = []
    for row in packets:
        facts = row['material']
        contract = native_intent.contract(facts['editor_facts']['offered'])
        prepared = hosted_intent._request_packet(contract, facts, {})
        if prepared['request_sha256'] != row['request_sha256']:
            raise ValueError('The current wire contract differs from the recorded comparison.')
        translated = messages_packet(prepared['body'])
        totals.append(len(json.dumps(translated, ensure_ascii=True).encode()) + hosted_intent.INPUT_OVERHEAD_TOKENS)
    if len(totals) != ATTEMPTS_PER_PROFILE:
        raise ValueError('The frozen population is incomplete.')
    return dict(verified_decision_packets=len(totals), maximum_messages_input_estimate=max(totals),
                external_requests=0, combined_reservation_nano_usd=ATTEMPTS_PER_PROFILE * sum(
                    reserved_nano_usd(model) for model in RATES))


if __name__ == '__main__':
    print(json.dumps(offline_preflight(), indent=2))
