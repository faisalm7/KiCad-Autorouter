"""Select a hosted pilot candidate from accounted, installed, per-decision evidence."""
import argparse
import importlib.util
import json
import math
from pathlib import Path
import re


HERE = Path(__file__).resolve().parent


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _native(runtime, inputs, directory, row, want):
    """Read the fresh artifacts without rerunning the validator."""
    proof = row.get('fresh_preview', {})
    read = runtime.engineering.read
    pin = runtime.evaluation.pinned
    if want['engineering'] == 'indicator':
        jobs = list((directory / 'native-jobs').iterdir())
        if len(jobs) != 1 or not re.fullmatch(r'[a-f0-9]{32}', jobs[0].name):
            return False
        job, = jobs
        actual = read(job / 'checked-result.json')
        expected = inputs.indicators[row['application']['command']][1]
        plan = actual['plan']
        if (actual['status'] != 'checked' or actual['snapshot_sha256'] != expected['revision_sha256']
                or actual['checked_candidate_sha256'] != expected['candidate_sha256']
                or not plan['requires_editor_approval'] or plan['resistance_ohms'] != want['resistance_ohms']
                or any(plan[k] != v for k, v in want['requirements'].items())
                or proof.get('status') != 'checked_preview' or proof.get('resistance_ohms') != plan['resistance_ohms']):
            return False
        pin(job / 'request.json', actual['request_sha256'])
        pin(job / 'snapshot.kicad_sch', actual['snapshot_sha256'])
        pin(job / 'proposed.kicad_sch', expected['candidate_sha256'])
        for phase in ('source', 'candidate'):
            native = actual['native'][phase]
            erc = json.loads(pin(job / 'native' / (phase + '-erc.json'), native['sha256']['erc']))
            pin(job / 'native' / (phase + '-netlist.net'), native['sha256']['netlist'])
            if any(sheet['violations'] for sheet in erc['sheets']):
                return False
        validators = {k: runtime.identity['validator'][k] for k in ('kicad-cli', '_eeschema.kiface')}
        return (actual['tool_sha256'] == validators and actual['native']['candidate']['observation']['terminals']
                - actual['native']['source']['observation']['terminals'] == 6)
    if want['engineering'] == 'gap':
        job = directory / 'selected-gap-preview'
        actual = json.loads(pin(job / 'checked-result.json', proof['receipt_sha256']))
        for phase in ('source', 'candidate'):
            pin(job / 'native' / phase / 'drc.json', actual['native'][phase]['report_sha256'])
        plan = actual['plan']
        return (actual['status'] == 'checked' and actual['checked_before_sha256'] == inputs.gap_result['source_sha256']
                and actual['checked_candidate_sha256'] == inputs.gap_result['candidate_sha256']
                and plan['required_copper'] == want['requirements'] and plan['net'] == want['net']
                and (plan['source_opens'], plan['remaining_opens']) == (2, 1)
                and proof.get('original_routes_preserved') == 4 and actual['native']['tool_sha256'] == runtime.identity['validator'])
    if want['engineering'] == 'resistor':
        source = Path(inputs.data['resistor-source.json']['capture_job'])
        identity = read(source / 'request.json')['identity']
        captured = pin(source / 'snapshot.kicad_sch', identity['revision_sha256'])
        doc = Path(identity['document'])
        indicator = runtime.engineering.indicator
        value, parts, instances, _, _ = indicator._resistor_context(captured, doc, identity['target'], identity['reference'])
        work = directory / 'resistor-read/native'
        params = indicator._resistor_readback((work / 'source-netlist.net').read_bytes(), work / 'source' / doc.name,
                                              identity['reference'], value, parts, instances)
        return params == row['application']['parameters']
    return True


def grade(runtime, inputs, folder, model, cases, oracle, packets, read):
    """The live summaries index the per-decision documents and independent provider ledgers."""
    result = read(folder / model / 'results.json')
    if result.get('mode') != 'live' or result.get('model') != model or result.get('runtime') != runtime.identity:
        raise ValueError('Wrong evidence mode, provider or installed runtime.')
    rows = result['rows']
    expected = [(c, t) for c in cases for t in c['turns'] if t['id'] in packets]
    if [r.get('id') for r in rows] != [t['id'] for _, t in expected]:
        raise ValueError('A declared decision is missing, duplicated or out of order.')
    issues, completed, elapsed, preview_times = {}, {}, [], []
    attempt_count, total, questions = 0, 0, 0
    tokens = dict(input=0, output_including_reasoning=0, reasoning_itemized=0, reasoning_unitemized_attempts=0)
    by_kind = {}
    covered = True
    previous_failed = None
    for row, (case, turn) in zip(rows, expected, strict=True):
        ident, want = turn['id'], oracle[turn['id']]
        case_id = case['id']
        errors = []
        issues[ident] = errors
        completed.setdefault(case_id, True)
        kinds = by_kind.setdefault(want['kind'], dict(verified=0, opportunities=0))
        kinds['opportunities'] += 1
        if not row.get('attempted'):
            errors.append(row.get('unserved') or 'decision unserved')
            covered &= row.get('unserved') == 'prerequisite_failed' and previous_failed == case_id
            completed[case_id] = False
            continue
        attempt_count += 1
        evidence = folder / model / ident
        if read(evidence / 'outcome.json') != row:
            raise ValueError('Summary and per-decision evidence differ for ' + ident)
        ledger = read(folder / 'ledgers' / (model + '--' + ident + '.json'))
        cost = ledger.get('cost_nano_usd')
        if (ledger.get('model') != model or ledger.get('attempts') != 1 or
                ledger.get('request_sha256') != packets[ident] or row.get('request_sha256') != packets[ident]
                or row.get('model') != model or row.get('billing') != 'known' or
                type(cost) is not int or cost < 0 or cost != row.get('cost_nano_usd') or
                type(ledger.get('usage')) is not dict or ledger['usage'] != row.get('usage')):
            raise ValueError('Unreconciled provider identity, usage or cost for ' + ident)
        total += cost
        usage = ledger['usage']
        for label, key in [('input', 'input_tokens'), ('output_including_reasoning', 'output_tokens')]:
            if type(usage.get(key)) is not int or usage[key] < 0:
                raise ValueError('Missing billed token count for ' + ident)
            tokens[label] += usage[key]
        if usage.get('reasoning_tokens') is None:
            tokens['reasoning_unitemized_attempts'] += 1
        elif type(usage['reasoning_tokens']) is int and 0 <= usage['reasoning_tokens'] <= usage['output_tokens']:
            tokens['reasoning_itemized'] += usage['reasoning_tokens']
        else:
            raise ValueError('Inconsistent reasoning usage for ' + ident)
        decision = row.get('decision') or {}
        raw = runtime.evaluation.score_decision(runtime.intent, decision.get('name'), decision.get('arguments'), want, turn['request'])
        questions += raw['unnecessary_question']
        if raw != row.get('original') or not all(raw[k] for k in ('tool', 'semantic', 'argument_contract')) or raw['unnecessary_question']:
            errors.append('original tool, requirement meaning, argument contract or question')
        if _number(row.get('decision_seconds')):
            elapsed.append(row['decision_seconds'])
        if not _number(row.get('decision_seconds')) or row['decision_seconds'] > 15:
            errors.append('tool decision exceeded 15 s or was unmeasured')
        delivery_ok = False
        try:
            inputs.context(case)  # Re-read the original project, revision and protected source evidence.
            delivery_ok = (row.get('completed') is True and row.get('correct_disposition') is True and
                           runtime.evaluation.intended_result(row['application'], want, inputs) and
                           _native(runtime, inputs, evidence, row, want))
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            pass
        if not delivery_ok:
            errors.append('application outcome, approval boundary or fresh engineering evidence')
        kinds['verified'] += delivery_ok
        if want['kind'] == 'design':
            if delivery_ok and _number(row.get('seconds')):
                preview_times.append(row['seconds'])
            if not _number(row.get('seconds')) or row['seconds'] > 30:
                errors.append('checked preview exceeded 30 s or was unmeasured')
        completed[case_id] &= delivery_ok
        previous_failed = None if delivery_ok else case_id
    successes = sum(completed.values())
    return dict(model=model, assessed=covered, attempts=attempt_count, known_cost_nano_usd=total,
                finished_workflows=successes, declared_workflows=len(completed),
                cost_nano_usd_per_verified_workflow=total / successes if successes else None,
                measured_max_decision_seconds=max(elapsed, default=None), measured_max_checked_preview_seconds=max(preview_times, default=None),
                billed_tokens=tokens, by_kind=by_kind, unnecessary_questions=questions,
                issues={key: value for key, value in issues.items() if value},
                passes=bool(covered and rows and not any(issues.values()) and not result.get('stopped') and
                            not result.get('unknown_billing') and not result.get('attempts_to_reconcile')))


def select(runtime, folder, packets, hosted):
    read = hosted.read
    access = read(folder / 'account-models.json')
    cases, oracle = (read(HERE / f) for f in ('cases.json', 'oracle.json'))
    scope = {f'{m}--{case}.json': (m, pin) for m, slots in packets.items() for case, pin in slots.items()}
    inputs = runtime.evaluation.Inputs(runtime)
    attempts, paid = hosted.account(folder / 'ledgers', scope)  # Any uncertain billing stops selection.
    end = read(folder / 'screen-end.json')
    if end['attempts'] != attempts or end['cost_nano_usd'] != paid:
        raise ValueError('The terminal and individual spending records differ.')
    assessments = {}
    for model in (*hosted.FULL, hosted.STRONG):
        record = access.get(model) or {}
        if record.get('account_visible') is not True:
            denied = record.get('account_visible') is False and record.get('http_status') in (401, 403, 404)
            assessments[model] = dict(model=model, assessed=denied, passes=False,
                                      issues={'availability': 'account denied access' if denied else 'unverified access'})
            continue
        try:
            assessments[model] = grade(runtime, inputs, folder, model, cases, oracle, packets[model], read)
        except (OSError, TypeError, ValueError, KeyError) as exc:
            assessments[model] = dict(model=model, assessed=False, passes=False, issues={'evidence': str(exc)[:200]})
    assessed = all(assessments[m]['assessed'] for m in hosted.FULL)
    accounted = (sum(a.get('attempts', 0) for a in assessments.values()) == attempts and
                 sum(a.get('known_cost_nano_usd', 0) for a in assessments.values()) == paid)
    eligible = [m for m in hosted.FULL if assessments[m]['passes']] if assessed and accounted and not end['held'] else []
    winner = min(eligible, key=lambda m: assessments[m]['cost_nano_usd_per_verified_workflow'], default=None)
    return dict(assessments=assessments, all_full_profiles_resolved=assessed, accounting_reconciled=accounted,
                known_cost_nano_usd=paid, attempts=attempts, eligible_for_installed_pilot=eligible,
                recommended_for_installed_pilot=winner, installed_delivery_observed=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--folder', required=True, type=Path)
    options = parser.parse_args()
    spec = importlib.util.spec_from_file_location('comparison002_hosted', HERE / 'hosted.py')
    hosted = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hosted)
    runtime, pins = hosted.check_freeze()
    print(json.dumps(select(runtime, options.folder.resolve(strict=True), pins, hosted), indent=2))
