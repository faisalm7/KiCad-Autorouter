"""Compare original decisions and the shared application's results. This runner has no hosted transport."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import time

from experiments.native_editor_v1 import native_intent as intent, resources
from . import apple_measure, track_fixture
from .engineering import Checks, digest, read, write

HERE = Path(__file__).resolve().parent
PINS = {'cases.json':'c0c4230be82abb9fc69ff49f2dbb52f21425760a326e9596836928d4fa25c4b1',
        'oracle.json':'b8c595fd7f21a155daa87837612e7ce177897e70a58097dab7b8779cce462678',
        'protocol.md':'ea2225854cd8ba50a47675372d8cebc273f955a9517a66cc258f47a7a87196b5'}


def original(name, args, expected, message):
    tool_ok = name == expected['tool']
    args_ok = args == expected['args']
    if tool_ok and name == 'check_indicator' and isinstance(args, dict) and set(args) == {'supply','current'}:
        def quoted_value(value, required):
            if required is None:
                return value is None
            if not isinstance(value, str) or value not in message or required not in value:
                return False
            numbers = r'[0-9]+(?:\.[0-9]+)?'
            return re.findall(numbers, value) == re.findall(numbers, required)
        args_ok = all(quoted_value(args[k], required) for k, required in expected['args'].items())
    if tool_ok and name == 'unsupported_native_request':
        args_ok = args in ({'reason':'operation'}, {'reason':'verification'})
    focused = expected.get('pending_reason') == 'current_limit' and name == 'clarify_native_request' and args == {'reason':'current_limit'}
    return dict(tool_correct=tool_ok, arguments_correct=tool_ok and args_ok,
                focused_direct_question=focused, unnecessary_question=name=='clarify_native_request' and not focused)


def disposition(answer, expected):
    params = answer['parameters']
    if answer['status'] != expected['status']:
        return False
    if expected['status'] == 'proposed':
        if not answer['requires_editor_approval'] or not answer['command']:
            return False
    elif answer['command'] is not None:
        return False
    if 'requirements' in expected and answer['requirements'] != expected['requirements']:
        return False
    if 'pending_reason' in expected and answer['conversation']['pending_reason'] != expected['pending_reason']:
        return False
    for k in ('value','reference','resistance_ohms','net','peer_net','layer','required_nm','actual_nm','source_opens'):
        if k in expected and params.get(k) != expected[k]:
            return False
    if expected.get('read') == 'current-capture-netlist':
        peers = [(row['number'],row['net'],[(p['reference'],p['pin']) for p in row['peers']]) for row in params['pins']]
        return peers == [('1','/VIN+',[('J1','1')]), ('2','/LED_A',[('D1','2')])]
    if expected.get('read') == 'previous-native-refusal':
        return params['crossing'] and params['clearance']
    if 'widths_nm' in expected:
        return params.get('net') == '/SIG' and sorted({r['width_nm'] for r in params['widths']}) == expected['widths_nm']
    return True


def run(args):
    for name, pin in PINS.items():
        if digest((HERE/name).read_bytes()) != pin:
            raise ValueError('The frozen comparison changed.')
    if digest(Path(intent.__file__).read_bytes()) != 'bfe52065b4c3870d842a09321ef0eb144bc784c4e566f997938057e0cdd18afa':
        raise ValueError('Use the frozen native contract for this comparison.')
    cases, oracle = read(HERE/'cases.json'), read(HERE/'oracle.json')
    out = args.output.resolve()
    out.mkdir(mode=0o700)  # Preserve all earlier attempts, including incomplete ones.
    scope, editor = read(args.scope), read(args.editor)
    app = args.app.resolve()
    exe = app/'Contents/Applications/eeschema.app/Contents/MacOS/eeschema'
    cli = app/'Contents/Resources/Validation/KiCad.app/Contents/MacOS/kicad-cli'
    work = Checks(scope, read(args.resistor), cli)
    started = time.monotonic()
    control = args.mode == 'controlled'
    if not control:
        available = subprocess.run([args.adapter,'--probe'], check=True, capture_output=True, timeout=5)
        probe = json.loads(available.stdout)
        if probe['availability'] != 'available' or not resources.measure(out)['passed']:
            raise RuntimeError('On-device model or resource headroom unavailable.')
        window = (editor['pid'], exe, Path(editor['document']).stem)
        baseline = apple_measure.baseline(*window)
        write(out/'baseline.json',dict(availability=probe,measurement=baseline))
        if baseline['status'] != 'ok' or not baseline['ax']['ok']:
            raise RuntimeError('Could not measure the exact owned editor before dispatch.')
    records, stopped = [], None
    for case in cases:
        ctx, previous, complete = work.context(case), None, True
        for index, (message, expected) in enumerate(zip(case['turns'], oracle[case['id']], strict=True)):
            row = dict(case=case['id'], turn=index+1, attempted=False, completed=False)
            records.append(row)
            if not complete or stopped:
                row['skipped'] = stopped or 'No successful prerequisite on this profile'
                continue
            directory = out/f"{case['id']}-{index+1}"
            directory.mkdir(mode=0o700)
            packet = intent.prepare(ctx, message, previous)
            body = packet['body']
            row['request_sha256'] = digest(body)
            if ctx['document'].encode() in body or b'local_route_refusal' in body or b'local_net_mentions' in body:
                raise ValueError('Local-only data appeared on the wire.')
            if time.monotonic()-started > 600 or not resources.measure(out)['passed']:
                stopped = 'Deadline or resource preflight refused before another call'
                row['skipped'] = stopped
                continue
            start = time.monotonic()
            if control:
                raw = dict(status='ok',name=expected['tool'],arguments=expected['args'])
                row['controlled'] = True
            else:
                metric = apple_measure.decide(args.adapter, body, *window, timeout=45)
                write(directory/'measurement.json', metric)
                row['attempted'] = metric['attempted']
                raw = metric.get('adapter') or {}
                row['decision_seconds'] = (metric.get('elapsed_ms') or 0)/1000
                if metric['status'] != 'ok' or raw.get('status') != 'ok':
                    row['error'] = raw.get('reason') or metric.get('reason') or metric['status']
                    complete = False
                    if row['error'] not in ('no_tool_decision','multiple_tool_decisions','refusal','guardrail_violation','exceeded_context_window','context_size_exceeded'):
                        stopped = 'Unresolved adapter or resource failure: ' + str(row['error'])
                    continue
            row['decision'] = raw
            name, arguments = raw['name'], raw['arguments']
            row['original'] = original(name, arguments, expected, message)
            try:
                answer = intent.receive(ctx, message, name, arguments, previous,
                    inspect_net=lambda: track_fixture.read_tracks(case['context']=='tracks_different'),
                    inspect_resistor=lambda: work.read_resistor(directory))
                row['application'] = {k:answer[k] for k in ('status','operation','summary','requirements','parameters','command','requires_editor_approval')}
                row['disposition_correct'] = disposition(answer, expected)
                complete = row['disposition_correct']
                if complete and answer['status']=='proposed':
                    if answer['operation']==intent.INDICATOR:
                        proof = work.indicator_preview(directory, answer)
                        ctx['reviewed_previous_preview'] = proof
                    elif answer['operation']==intent.GAP:
                        proof = track_fixture.check_preview(directory, answer['requirements'])
                        if proof.get('status') != 'checked':
                            raise ValueError('Route preview did not pass native validation.')
                    else:
                        raise ValueError('Unexpected editing operation.')
                    row['fresh_preview'] = proof
                    row['checked_preview_seconds'] = round(time.monotonic()-start,3)
                if complete and answer['operation']==intent.NET_INFO and answer['status']=='answered':
                    ctx['reviewed_net_observation'] = intent.width_observation(answer['parameters'])
                previous = answer['conversation']
                row['completed'] = complete
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, KeyError) as exc:
                complete = False
                row['application_error'] = str(exc)
            finally:
                row['total_seconds'] = round(time.monotonic()-start,3)
                write(directory/'outcome.json',row)
    write(out/'results.json',dict(mode=args.mode, freeze=PINS, rows=records, stopped=stopped,
                                  elapsed_seconds=round(time.monotonic()-started,3), api_cost_usd=0,
                                  note='Existing local hardware costs are unpriced. Controlled replies are not inference.'))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('controlled','apple'))
    for key in ('output','scope','editor','resistor','app','adapter'):
        parser.add_argument('--'+key,type=Path,required=True)
    run(parser.parse_args())
