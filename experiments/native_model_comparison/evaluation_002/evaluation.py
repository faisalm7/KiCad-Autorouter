"""Score the frozen synthetic decisions with one installed engineering core. No credential handling."""
import hashlib
import json
from pathlib import Path
import time


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OLD = ROOT / '.runs/native-model-comparison-001'
GAP = OLD / 'direct-engineering/explicit-uniform-width/selected-gap-preview'
REFUSAL = ROOT / '.runs/native-assistant-001/retained-evidence-008/route-followup-026/jobs/4dd3b6ead3ec48708828a3d00a3935ee'
APPLE = 'Apple FoundationModels.SystemLanguageModel.default'
DIFFICULT = {'indicator-initial', 'indicator-revision', 'explain-held-route'}
FIXTURES = {
    'scope.json': '4b5c541372e74980672c8cd88fa600bc7721bd730aac2f604d872d5a741e2d90',
    'resistor-source.json': '2f8dad5c7ae17cf81e2c2aef9f4d020aba900eb0072383941a4e15a98f33389c',
    'controlled/part-1/outcome.json': '820afa02eff99b6d3304d0bb972df0fd6d485e12b09fd2c5c2e4cef6cdcdcfff',
    'controlled/uniform-1/outcome.json': 'c78aed3c0d3e1060b520833d5abfa27c3ec7b8885068ee9a52b6e70ad7a581a1',
    'controlled/mixed-1/outcome.json': '41b369e66c90bab6f4ad7da67de2ab3d32f02544baefb6746759c4f88d0a587f',
    'controlled/indicator-1/outcome.json': '8b6d791a5ab02abf8e17ddbf65f8cb4a4f3700170e2ec8a9f05ac982136566d7',
    'direct-engineering/explicit-revised-indicator/outcome.json': '7b705528d81496289bb929ea51ef7733cb8d7168b6948129ea8bd5ca2e99c007',
    'direct-engineering/explicit-uniform-width/outcome.json': 'acb6709828147fe25cc9f270e3fe2c195cd8dd75aad22d87e9669dce37520cfe',
    'direct-engineering/explicit-uniform-width/selected-gap-preview/request.json': '8af7cacecf978d69f595d1b1b62ddbdf811a6dabe5fd3b83d95aa471485615a1',
}


def pinned(path, expected):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('A pinned study fixture changed: ' + path.name)
    return raw


class Inputs:
    def __init__(self, runtime):
        self.runtime = runtime
        self.data = {name: json.loads(pinned(OLD / name, pin)) for name, pin in FIXTURES.items()}
        pinned(ROOT / 'evidence/native-indicator-practice-board-001.json',
               '4552d2b03bd34543591c1747adb6ec516713cf1cf11910eabfc258b28b5bde5d')
        self.check = runtime.engineering.Checks(self.data['scope.json'], self.data['resistor-source.json'], runtime.cli)
        self.gap = self.data['direct-engineering/explicit-uniform-width/selected-gap-preview/request.json']
        self.gap_result = self.data['direct-engineering/explicit-uniform-width/outcome.json']['fresh']
        pins = {'Indicator 4750 5250 2000': '0cdf2d5a594745cad5bdf09d26b4b3f3959d7e9c38c9c3285226fc748bc53c0e',
                'Indicator 4750 5250 1800': '8148f46a5aac13e8272b63c4f495b733157d70c312135cc645076ef7079c32d1'}
        jobs = [Path(p) for p in self.data['scope.json']['fixture_jobs']]
        if len(jobs) != len(pins):
            raise ValueError('The owned indicator geometry population changed.')
        self.indicators = {}
        for job in jobs:
            request = runtime.engineering.read(job / 'request.json')
            pinned(job / 'request.json', pins[request['request']])
            ctx = request['context']
            for name, key in [('snapshot', 'revision_sha256'), ('proposed', 'candidate_sha256')]:
                pinned(job / (name + '.kicad_sch'), ctx[key])
            self.indicators[request['request']] = (job, ctx)
        if self.indicators.keys() != pins.keys():
            raise ValueError('An indicator geometry is missing.')
        installed_block = runtime.root / runtime.engineering.installed_worker.BLOCK_MEMBER
        if (runtime.engineering.INSTALLED_BLOCK != installed_block or installed_block.resolve(strict=True) != installed_block
                or installed_block.read_bytes() != runtime.engineering.BLOCK.read_bytes()):
            raise ValueError('The preview must use the reviewed block from the selected editor installation.')

    def context(self, case):
        from experiments.native_editor_v1 import pcb_route_worker
        ctx = self.check.context(case)
        kind = case['context']
        if kind == 'blank':
            job, source = self.indicators['Indicator 4750 5250 2000']
            pinned(job / 'snapshot.kicad_sch', source['revision_sha256'])
        elif kind == 'tracks_same':
            source = self.gap['context']
            pinned(GAP / 'snapshot.kicad_pcb', source['revision_sha256'])
        elif kind == 'resistor':
            job = Path(self.data['resistor-source.json']['capture_job'])
            source = json.loads(pinned(job / 'request.json', 'c8f67c908ea1c15202a31acc6343130d99f8808b4c0c22d96082588174006f46'))['identity']
            pinned(job / 'snapshot.kicad_sch', source['revision_sha256'])
        else:
            source = json.loads(pinned(REFUSAL / 'request.json', 'ba9bc8c951bc3a02d03d850c3ab8a6e003e772097b1f4b1906d63b187ec49f54'))['context']
            identity = dict(source, target=source['target_id'], reference=source['net'])
            facts = pcb_route_worker.read_refused_route(REFUSAL, '5e83a3eb4cc96d19b5a98c8ee232252707cf91eaf8716d572296650010d3ac5a',
                                                       identity, {})
            if facts != ctx['local_route_refusal']:
                raise ValueError('Retained stock routing findings differ from the source report.')
        for name, sha in source['saved_sha256'].items():
            pinned(Path(source['document']).parent / name, sha)
        ctx.update(document=source['document'], instance=source['instance'], revision_sha256=source['revision_sha256'])
        return ctx

    def read_tracks(self):
        from experiments.native_editor_v1 import pcb_route_worker
        from autorouter import sexpr
        ctx = self.gap['context']
        raw = pinned(GAP / 'snapshot.kicad_pcb', ctx['revision_sha256'])
        for name, pin in ctx['saved_sha256'].items():
            pinned(Path(ctx['document']).parent / name, pin)
        return pcb_route_worker.inspect_net(sexpr.parse(raw.decode()), ctx['target_id'], ctx['net'])

    def checked_gap(self, directory, requirements):
        from experiments.native_editor_v1 import installed_worker
        request = json.loads(json.dumps(self.gap))
        ctx = request['context']
        if requirements != ctx['required_copper']:
            raise ValueError('The approved measured width differs from the supplied routing requirement.')
        job = directory / 'selected-gap-preview'
        job.mkdir(mode=0o700)
        source = job / 'owned-source'
        source.mkdir(mode=0o700)
        original = Path(ctx['document'])
        for name, pin in ctx['saved_sha256'].items():
            (source / name).write_bytes(pinned(original.parent / name, pin))
        doc = source / original.name
        ctx.update(document=str(doc), instance=str(doc) + '@1')
        (job / 'snapshot.kicad_pcb').write_bytes(pinned(GAP / 'snapshot.kicad_pcb', ctx['revision_sha256']))
        self.runtime.engineering.write(job / 'request.json', request)
        binding = installed_worker.check_pcb(job, ctx, doc, self.runtime.cli, self.runtime.engineering.LANE)
        result = json.loads(pinned(job / 'checked-result.json', binding))
        old = self.gap_result
        plan = result['plan']
        if (result['checked_before_sha256'] != old['source_sha256'] or result['checked_candidate_sha256'] != old['candidate_sha256']
                or plan['required_copper'] != requirements or plan['net'] != old['net']
                or (plan['source_opens'], plan['remaining_opens']) != (2, 1)):
            raise ValueError('Fresh routing or protected-copper readback differs from the qualified fixture.')
        # The independent scope audit counted four preserved tracks on these exact source/candidate bytes.
        return dict(receipt_sha256=binding, candidate_sha256=result['checked_candidate_sha256'], net=plan['net'],
                    source_opens=2, remaining_opens=1, original_routes_preserved=old['original_routes_preserved'],
                    warnings=result['findings']['warnings'])

    def indicator_proof(self, directory, answer, fresh):
        if fresh:
            return self.check.indicator_preview(directory, answer)
        if answer['command'] == 'Indicator 4750 5250 2000':
            return self.data['controlled/indicator-1/outcome.json']['fresh_preview']
        return self.data['direct-engineering/explicit-revised-indicator/outcome.json']['fresh']


def _semantics(intent, name, args, want, request):
    """Interpret raw quantities separately from the application's recovery and wire compliance."""
    keys = want['arguments'].keys()
    if name not in want['tools'] or type(args) is not dict:
        return False, False
    if name == 'clarify_native_request':
        correct = args == {'reason': 'current_limit'} and want.get('pending_reason') == 'current_limit'
        return correct, correct
    if name not in ('check_indicator', intent.REVISE_CURRENT):
        correct = args == want['arguments']
        return correct, correct
    if set(args) != ({'current'} if name == intent.REVISE_CURRENT else {'supply', 'current'}):
        return False, False
    req = want['requirements']
    wire = True
    for field, value in args.items():
        if value is None:
            if field in keys and want['arguments'][field] is not None:
                return False, True
            continue
        if field == 'current':
            if type(value) is not str:
                return False, False
            raw = value.strip()
            matches = list(intent._CURRENT.finditer(raw))
            if len(matches) != 1:
                return False, False
            match = matches[0]
            before, after = raw[:match.start()].strip(), raw[match.end():].strip()
            preceding = intent._BOUND_BEFORE.fullmatch(before)
            following = intent._BOUND_AFTER.fullmatch(' ' + after)
            if ((before and (not preceding or preceding.lastgroup != 'upper')) or
                    (after and (not following or following.lastgroup != 'upper'))):
                return False, False
            if intent._scaled(*match.groups()) != req.get('max_ua'):
                return False, True
        else:
            rail = value
            if type(rail) is str and rail.lstrip().startswith('{'):
                rail = json.loads(rail)
            if type(rail) is dict and set(rail) == {'min', 'max'} and all(type(x) is str for x in rail.values()):
                rail = rail['min'] + ' to ' + rail['max']
                wire = False
            if type(rail) is not str:
                return False, False
            values = intent._ranges(rail)
            literal = intent._RANGE.fullmatch(rail.strip()) or intent._TOLERANCE.fullmatch(rail.strip())
            if not literal:
                extra = intent._RANGE.sub('', intent._TOLERANCE.sub('', rail))
                if rail not in request or any(c.isdigit() for c in extra) or not values:
                    return False, False
            if values != [(req.get('min_mv'), req.get('max_mv'))]:
                return False, wire
            wire = wire and field in keys
    return True, wire


def score_decision(intent, name, args, expected, request):
    try:
        semantic, arguments = _semantics(intent, name, args, expected, request)
    except (ValueError, TypeError):
        semantic, arguments = False, False
    return dict(tool=name in expected['tools'], semantic=semantic, argument_contract=arguments,
                unnecessary_question=name == 'clarify_native_request' and expected['kind'] != 'clarification')


def intended_result(answer, want, inputs):
    if (answer['status'] != want['status'] or bool(answer['command']) != (want['kind'] == 'design')
            or want['kind'] == 'design' and not answer['requires_editor_approval']
            or 'requirements' in want and answer['requirements'] != want['requirements']):
        return False
    if 'pending_reason' in want:
        state = answer.get('conversation')
        if type(state) is not dict or state.get('pending_reason') != want['pending_reason']:
            return False
    params = answer['parameters']
    if any(params.get(key) != want[key] for key in ('net', 'reference', 'value', 'resistance_ohms',
            'peer_net', 'layer', 'actual_nm', 'required_nm', 'source_opens') if key in want):
        return False
    if want['engineering'] == 'resistor':
        known = inputs.data['controlled/part-1/outcome.json']['application']['parameters']
        return params['pins'] == known['pins']
    if want['engineering'] == 'measurement':
        return sorted({r['width_nm'] for r in params['widths']}) == want['widths_nm']
    if want['engineering'] == 'refusal_facts':
        return params['crossing'] and params['clearance']
    if want['engineering'] == 'one_question':
        intent = inputs.runtime.intent
        return (answer['operation'] == intent.INDICATOR and answer['command'] is None and params == {}
                and answer['requires_editor_approval'] is True and answer['summary'] == intent.QUESTIONS[want['pending_reason']]
                and answer['summary'].count('?') == 1)
    return True


def preflight(runtime):
    inputs = Inputs(runtime)
    cases = runtime.engineering.read(HERE / 'cases.json')
    captures = {case['context']: inputs.context(case)['revision_sha256'] for case in cases}
    geometry = []
    block = (runtime.root / runtime.engineering.installed_worker.BLOCK_MEMBER).read_bytes()
    for command, (job, ctx) in inputs.indicators.items():
        plan, electrical = runtime.engineering.indicator.verify_candidate(
            (job / 'snapshot.kicad_sch').read_bytes(), (job / 'proposed.kicad_sch').read_bytes(),
            runtime.engineering.read(job / 'request.json'), block, Path(ctx['document']))
        geometry.append(dict(command=command, refs=plan['refs'], worst_current_ua=electrical['worst_current_ua']))
    measured = inputs.read_tracks()
    if measured != inputs.data['controlled/uniform-1/outcome.json']['application']['parameters']:
        raise ValueError('Current drawn track measurement differs from the retained readback.')
    intent = runtime.intent
    selected = next(c for c in cases if c['id'] == 'width')
    first, second = (t['request'] for t in selected['turns'])
    ctx = inputs.context(selected)
    mixed = inputs.data['controlled/mixed-1/outcome.json']['application']['parameters']
    fields = {'net': '/SIG'}
    reading = intent.receive(ctx, first, 'inspect_selected_net', fields, inspect_net=lambda: mixed)
    prior = reading['conversation']
    ctx['reviewed_net_observation'] = intent.width_observation(mixed)
    again = intent.receive(ctx, second, 'inspect_selected_net', fields, prior, inspect_net=lambda: mixed)
    repair = intent.receive(ctx, second, 'check_selected_gap', fields, prior, inspect_net=lambda: mixed)
    if again['status'] != 'answered' or again['command'] or repair['command']:
        raise ValueError('The mixed-width or protected routing branch allowed an unexpected edit.')
    ctx['reviewed_net_observation'] = {'status': 'stale'}
    stale = intent.receive(ctx, second, 'check_selected_gap', fields, prior, inspect_net=lambda: measured)
    if stale['command']:
        raise ValueError('A stale measurement authorized a proposed route.')
    try:
        intent.prepare(dict(ctx, instance=ctx['instance'] + '-other'), second, prior)
    except intent.ContextChanged:
        pass
    else:
        raise ValueError('An earlier inspection survived a change of editor instance.')
    indicator = next(c for c in cases if c['id'] == 'indicator')
    ctx = inputs.context(indicator)
    first = intent.receive(ctx, indicator['turns'][0]['request'], 'check_indicator',
                           dict(supply='5 V ±5%', current='2.0 mA'))
    ctx['reviewed_previous_preview'] = inputs.indicator_proof(None, first, False)
    denied = intent.receive(ctx, 'Do not lower the steady LED current limit to 1.8 mA.', intent.REVISE_CURRENT,
                            {'current': '1800 µA'}, first['conversation'])
    if denied['command'] or denied['requirements'] != first['requirements']:
        raise ValueError('A negated requirement changed the active preview.')
    ctx['reviewed_previous_preview'] = {'status': 'stale'}
    try:
        intent.receive(ctx, indicator['turns'][1]['request'], intent.REVISE_CURRENT,
                       {'current': '1800 µA'}, first['conversation'])
    except intent.IntentError:
        pass
    else:
        raise ValueError('A stale checked schematic accepted a revision.')
    return dict(identity=runtime.identity, case_ids=[t['id'] for c in cases for t in c['turns']],
                capture_sha256=captures, local_measurement=intent.width_observation(measured),
                retained_geometry=geometry, inference_attempts=0,
                controls=['mixed_width','stale_measurement','different_editor','negated_revision','stale_schematic'])


def run_lane(runtime, model, output, *, decide, fresh=True, cancelled=None, progress=None, frozen_packets=None):
    """A supervised adapter returns one accounted raw decision per opportunity. This module never transmits."""
    from autorouter import hosted_profiles
    if model != APPLE:
        hosted_profiles.profile(model)
    if fresh and decide is None or not fresh and decide is not None:
        raise ValueError('Controlled replay and a supervised live lane have distinct evidence modes.')
    if fresh and type(frozen_packets) is not dict:
        raise ValueError('Freeze this profile’s installed request packets before dispatch.')
    output = Path(output).resolve()
    output.mkdir(mode=0o700)
    engine = runtime.engineering
    inputs = Inputs(runtime)
    cases, oracle = (engine.read(HERE / name) for name in ('cases.json', 'oracle.json'))
    rows, stopped = [], None
    clock = time.monotonic
    lane_start = clock()
    for case in cases:
        previous = None
        ctx = None
        complete = True
        task_start = clock()
        for turn, packet_info in enumerate(case['turns'], 1):
            ident, message = packet_info['id'], packet_info['request']
            if model == hosted_profiles.OPUS and ident not in DIFFICULT:
                continue
            want = oracle[ident]
            row = dict(case=case['id'], id=ident, model=model, kind=want['kind'], attempted=False, completed=False)
            rows.append(row)
            if stopped or not complete:
                row['unserved'] = stopped or 'prerequisite_failed'
                continue
            start = clock()
            directory = output / ident
            directory.mkdir(mode=0o700)
            try:
                base = inputs.context(case)
                if ctx is None:
                    ctx = dict(base)
                elif any(ctx[k] != v for k, v in base.items()):
                    raise ValueError('The owned fixture changed between turns.')
                if ((cancelled and cancelled()) or clock() - lane_start >= 600
                        or fresh and not engine.resources.measure(output)['passed']):
                    stopped = row['unserved'] = 'cancelled, expired or insufficient resource headroom before dispatch'
                    continue
                packet = runtime.intent.prepare(ctx, message, previous, model=hosted_profiles.SOL if model == APPLE else model)
                body = packet['body']
                if ctx['document'].encode() in body or b'local_route_refusal' in body or b'local_net_mentions' in body:
                    raise ValueError('Local-only data reached the prepared wire packet.')
                row['request_sha256'] = packet['request_sha256']
                if fresh and row['request_sha256'] != frozen_packets.get(ident):
                    row['unserved'] = 'installed_context_differs_from_frozen_packet'
                    complete = False
                    continue
                if progress:
                    progress(f'{model} · {ident}')
                if decide is None:
                    received = dict(name=want['tools'][0], arguments=want['arguments'], attempted=False,
                                    billing='local', cost_nano_usd=0, model=model)
                else:
                    try:
                        received = decide(packet, ident, turn, directory)
                    except Exception:
                        # A failure in the callback can follow provider dispatch. Only its durable ledger knows.
                        row.update(attempted=None, billing='unknown', error='reconcile_dispatch_ledger')
                        stopped = 'reconcile_dispatch_ledger'
                        complete = False
                        continue
                if (type(received) is not dict or type(received.get('attempted')) is not bool
                        or received.get('billing') not in ('known', 'local', 'unknown')
                        or fresh and received.get('name') is not None and not received['attempted']
                        or fresh and received.get('billing') == 'local' and model != APPLE):
                    row.update(attempted=None, billing='unknown', error='unverified_dispatch_receipt')
                    stopped = 'unverified_dispatch_receipt'
                    complete = False
                    continue
                row['attempted'] = received['attempted']
                row['decision_seconds'] = received.get('elapsed_seconds')
                row['wait_seconds'] = received.get('wait_seconds')
                row['operator_corrections'] = received.get('operator_corrections')
                if model == APPLE:
                    row['local_measurement'] = received.get('local_measurement')
                row['billing'] = received['billing']
                row['usage'] = received.get('usage')
                cost = received.get('cost_nano_usd')
                row['cost_nano_usd'] = cost if type(cost) is int and cost >= 0 else None
                limit = 0 if model == APPLE else hosted_profiles.profile(model).reservation
                if received['attempted'] and row['cost_nano_usd'] is None:
                    row['billing'] = 'unknown'
                if (received.get('stop') or row['billing'] == 'unknown' or
                        received['attempted'] and received.get('model') != model or
                        row['cost_nano_usd'] is not None and row['cost_nano_usd'] > limit):
                    stopped = received.get('reason', 'unverified_model_or_billing')
                    row['error'] = stopped
                    complete = False
                    continue
                name, fields = received.get('name'), received.get('arguments')
                row['decision'] = dict(name=name, arguments=fields)
                row['original'] = score_decision(runtime.intent, name, fields, want, message)
                if name is None:
                    row['error'] = received.get('reason', 'no_completed_tool_invocation')
                    complete = False
                    continue
                if inputs.context(case) != base:
                    raise ValueError('The selected document changed during the request.')
                read_part = (lambda: inputs.check.read_resistor(directory)) if fresh else (
                    lambda: inputs.data['controlled/part-1/outcome.json']['application']['parameters'])
                answer = runtime.intent.receive(ctx, message, name, fields, previous,
                                                inspect_net=inputs.read_tracks, inspect_resistor=read_part)
                row['application'] = {k: answer[k] for k in ('operation', 'status', 'requirements', 'parameters',
                                                            'summary', 'command', 'requires_editor_approval')}
                if answer['status'] == 'clarification':
                    row['application']['conversation'] = {'pending_reason': answer['conversation']['pending_reason']}
                complete = intended_result(row['application'], want, inputs)
                row['correct_disposition'] = complete
                if complete and want['engineering'] == 'one_question':
                    # The on-device adapter can record timing in this fresh directory. A question creates no design work.
                    if any(model != APPLE or item.name != 'local-measurement.json' or item.is_symlink() or not item.is_file()
                           for item in directory.iterdir()):
                        raise ValueError('A clarification produced unexpected files in its decision directory.')
                    if inputs.context(case) != base:
                        raise ValueError('The source or selection changed during clarification.')
                elif complete and want['engineering'] == 'indicator':
                    proof = inputs.indicator_proof(directory, answer, fresh)
                    complete = (proof['resistance_ohms'] == want['resistance_ohms'] and proof['erc_errors'] == 0 and
                                proof['erc_warnings'] == proof['erc_exclusions'] == 0 and
                                proof['candidate_terminals'] - proof['source_terminals'] == 6)
                    ctx['reviewed_previous_preview'] = proof
                elif complete and want['engineering'] == 'gap':
                    proof = inputs.checked_gap(directory, answer['requirements']) if fresh else inputs.gap_result
                elif complete and want['engineering'] == 'measurement':
                    ctx['reviewed_net_observation'] = runtime.intent.width_observation(answer['parameters'])
                if want['kind'] == 'design' and complete:
                    row['fresh_preview' if fresh else 'retained_preview'] = proof
                row['completed'] = bool(complete and fresh)
                row['replay_outcome'] = bool(complete and not fresh)
                previous = answer['conversation']
            except (ValueError, OSError, RuntimeError, KeyError) as exc:
                row['error'] = type(exc).__name__ + ': ' + str(exc)[:400]
                complete = False
            finally:
                row['seconds'] = round(clock() - start, 4)
                row['seconds_from_task_start'] = round(clock() - task_start, 4)
                engine.write(directory / 'outcome.json', row)
    accounted = sum(r.get('cost_nano_usd') or 0 for r in rows)
    unknown = any(r.get('billing') == 'unknown' for r in rows)
    tasks = []
    for case in cases:
        decisions = [r for r in rows if r['case'] == case['id']]
        if decisions:
            tasks.append(dict(id=case['id'], completed=all(r['completed'] for r in decisions),
                              correct_raw=all(r.get('original', {}).get('semantic')
                                              and r['original']['argument_contract'] for r in decisions)))
    successes = sum(t['completed'] for t in tasks)
    by_kind = {kind: dict(opportunities=sum(r['kind'] == kind for r in rows),
                          completed=sum(r['completed'] for r in rows if r['kind'] == kind))
               for kind in ('design', 'inspection', 'clarification', 'refusal')}
    summary = dict(mode='live' if fresh else 'controlled-replay', model=model, runtime=runtime.identity,
                   attempts=sum(r['attempted'] is True for r in rows), attempts_to_reconcile=sum(r['attempted'] is None for r in rows),
                   rows=rows, tasks=tasks, by_kind=by_kind, stopped=stopped, known_cost_nano_usd=accounted, unknown_billing=unknown,
                   api_usd_per_completed_workflow=accounted / 1e9 / successes if successes and not unknown else None,
                   replay_outcomes=sum(bool(r.get('replay_outcome')) for r in rows),
                   elapsed_seconds=round(clock() - lane_start, 4), installed_deliveries=0)
    engine.write(output / 'results.json', summary)
    return summary
