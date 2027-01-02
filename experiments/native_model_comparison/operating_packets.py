"""Offline preflight only. Does not enable a profile, accept credentials or send anything."""
import itertools
import json
import time

from autorouter import hosted_intent as client, hosted_profiles as profiles
from experiments.native_model_comparison.remote_input import CASES, REQUEST

PROFILES = (profiles.profile(profiles.HAIKU),
            profiles.Profile('claude-sonnet-5-6','Anthropic','medium',2000,100,10000),
            profiles.Profile('gpt-6-luna','OpenAI','medium',100,10,500))
ATTEMPTS = 5
LIMIT = 970_000_000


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
