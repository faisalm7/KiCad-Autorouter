"""Offline preflight only. Does not enable a profile, accept credentials or send anything."""
import itertools
import json
import time
from types import SimpleNamespace

from autorouter import hosted_intent as client, hosted_profiles as profiles
from experiments.revision_agent import Investigation
from experiments.native_model_comparison.remote_input import CASES, REQUEST

PROFILES = (profiles.profile(profiles.HAIKU),
            profiles.Profile('claude-sonnet-5-6','Anthropic','medium',2000,100,10000),
            profiles.Profile('gpt-6-luna','OpenAI','medium',100,10,500))
ATTEMPTS = 5
LIMIT = 970_000_000
DIAGNOSTIC_SHA256 = '84e2dd018a60d03f38b64c8d14e561e42084a2b3ade26654adba639c6052e464'


def diagnostic_packet():
    """No project or historical fixture is required to construct the isolated request."""
    question = 'Resolve the synthetic selection.'
    identity = dict(study='offline_diagnostic',step=1)
    # Only the three initial tool descriptions. No read or edit implementation.
    blank = SimpleNamespace(identity=lambda:identity,current=lambda:True)
    task = Investigation(blank, question, cancelled=lambda:False, deadline=time.monotonic()+2)
    instructions = ('For this synthetic protocol check, call trace_selection exactly once '
                    'with an empty object. Never change the design.')
    result = client._request_packet(dict(tools=task.tools(),instructions=instructions),
                                    dict(request=question),identity,model=profiles.HAIKU,native_choice=True)
    if (result['request_sha256'] != DIAGNOSTIC_SHA256 or result['conservative_input_tokens'] != 2094
            or result['consent_summary']['reserved_nano_usd'] != 2_928_640):
        raise ValueError('The proposed diagnostic has changed.')
    return result


def verify_diagnostic(name, fields):
    """Recognize a call without invoking it or supplying a second turn."""
    if name != 'trace_selection' or type(fields) is not dict or fields:
        raise client.HostedError('The synthetic tool decision was not verified.')
    return None,dict(status='selected')


def reserve(profile):
    if profile not in PROFILES:
        raise ValueError('Profile outside comparison.')
    # Include a possible regional premium even for Responses.
    return profile.reservation if profile.messages else (profile.reservation*11+9)//10


def equivalent(local, p):
    """Adapt the same conversation and strict local functions to either wire format."""
    reserve(p)
    source = json.loads(local)
    if (source['tool_choice'] != 'required' or source['parallel_tool_calls'] is not False
            or len(source['input']) != 1 or source['input'][0]['role']!='user'
            or any(tool['type'] != 'function' for tool in source['tools'])):
        raise ValueError('Changed decision structure.')
    tools = [{k:v for k,v in tool.items() if k!='type'} for tool in source['tools']]
    instruction = source['instructions'] + ' Select exactly one client tool, with no prose.'
    if p.messages:
        wire = profiles.messages_packet(p,instruction,source['input'],tools)
    else:
        wire = dict(model=p.model, instructions=instruction, input=source['input'], tools=source['tools'],
                    tool_choice='auto', parallel_tool_calls=False, max_output_tokens=profiles.OUTPUT_LIMIT,
                    reasoning=dict(effort=p.effort), service_tier='default', store=False, stream=False,
                    background=False, truncation='disabled', prompt_cache_options=dict(ttl='30m'))
    bound = len(client._encoded(wire))+client.INPUT_OVERHEAD_TOKENS
    if bound>profiles.INPUT_LIMIT:
        raise ValueError('Compact input limit exceeded.')
    return wire,bound


def read_decision(local, profile, response):
    """Offline grading boundary. No transport, ledger, engineering action or model selection.

    Return known charges even when a response failed its contract. Unknown
    billing raises and must retain the full reservation. Never return provider
    prose, identifiers or arguments outside the supplied finite vocabulary.
    """
    wire,bound=equivalent(local,profile)
    if type(response) is not dict or response.get('model') != profile.model:
        raise ValueError('Unknown response identity.')
    if profile.messages:
        usage,cost=profiles.messages_account(profile,response)
    else:
        usage=client._usage(response)
        details = response.get('usage')
        if (not usage or not usage['input_tokens'] or response.get('service_tier')!='default'
                or details.keys() - {'input_tokens','output_tokens','total_tokens',
                                     'input_tokens_details','output_tokens_details'}
                or details['input_tokens_details'].keys() - {'cached_tokens','cache_write_tokens','cache_write_tokens_details'}
                or details['input_tokens_details'].get('cache_write_tokens_details',{}).keys() - {'ttl_30m_tokens','ttl_12h_tokens'}
                or details['output_tokens_details'].keys() - {'reasoning_tokens'}
                or usage['cache_write_12h_tokens'] or response.get('billing',{'payer':'developer'})!={'payer':'developer'}):
            raise ValueError('Unknown Responses price or usage.')
        cost=client._cost(usage,profile=profile)
    if usage['input_tokens']>bound or usage['output_tokens']>profiles.OUTPUT_LIMIT or cost>reserve(profile):
        raise ValueError('Outside the proposed reservation or token limits.')
    result=dict(usage=usage,nano_usd=cost,packet=client._digest(wire),decision=None)
    offered={t['name']:t['parameters'] for t in json.loads(local)['tools']}
    try:
        if profile.messages:
            name,fields,identity=profiles.messages_decision(response,offered)
        else:
            name,fields=client._function(response,offered,native_choice=True,profile=profile)
            identity=next(c['call_id'] for c in response['output'] if c['type']=='function_call')
    except ValueError:
        return dict(result,refusal='unverified_tool_call')
    properties=offered[name]['properties']
    if set(fields)!=set(properties) or any(
            type(value) is not str or value not in properties[key]['enum'] for key,value in fields.items()):
        return dict(result,refusal='unsupported_fields')
    return dict(result,decision=dict(tool=name,arguments=fields),call_digest=client._digest(identity))


def preflight():
    """Hash every reachable prefix including suboptimal probe sequences. No verdict in inputs."""
    cases=[]
    for feed in CASES:
        study=feed.study()
        if len(study.probes)+1!=ATTEMPTS:
            raise ValueError('Changed tool or attempt budget.')
        packets={}
        for n in range(ATTEMPTS):
            for path in itertools.permutations(study.probes,n):
                task=study.inquiry(REQUEST, cancelled=lambda:False,deadline=time.monotonic()+3)
                for probe in path:
                    task.decide(probe,{})
                local,_=task.local_packet(approved={task.binding})
                choices={}
                for p in PROFILES:
                    wire,bound=equivalent(local,p)
                    choices[p.model]=dict(pin=client._digest(wire),bound=bound)
                packets['/'.join(path)]=choices
        cases.append(packets)
    total=len(cases)*ATTEMPTS*sum(map(reserve,PROFILES))
    if total>LIMIT or any(row['']!=cases[0][''] for row in cases):
        raise ValueError('Check profile costs and uniform opening.')
    return dict(ordered_packets_sha256=client._digest(cases), prefixes=sum(map(len,cases)),
                largest_bound=max(item['bound'] for case in cases for options in case.values()
                                  for item in options.values()),
                attempts=len(cases)*ATTEMPTS*len(PROFILES),nano_usd=total,network_requests=0)


if __name__=='__main__':
    print(json.dumps(preflight(),sort_keys=True))
