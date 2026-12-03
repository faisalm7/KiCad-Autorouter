"""Summarize the seven frozen native tasks from a results.json. Performs no inference or CAD."""
import argparse
from decimal import Decimal
import json
import math
from pathlib import Path

from .engineering import read
from .study import HERE, PINS, digest


def summarize(report):
    cases = read(HERE/'cases.json')
    oracle = read(HERE/'oracle.json')
    if report.get('freeze') != PINS or any(digest((HERE/p).read_bytes()) != pin for p, pin in PINS.items()):
        raise ValueError('The result does not use the frozen population.')
    turns = [(c['id'], n) for c in cases for n in range(1, len(c['turns']) + 1)]
    rows = report['rows']
    if [(r['case'], r['turn']) for r in rows] != turns:
        raise ValueError('A complete profile report must include each opportunity in order, including skipped turns.')
    mode = report['mode']
    if mode not in ('apple', 'controlled', 'Sol', 'Haiku'):
        raise ValueError('Choose a live study profile or the separate expected-decision control.')
    hosted = mode in ('Sol', 'Haiku')
    known, unknown = 0, False
    tasks = []
    for case in cases:
        task = [r for r in rows if r['case'] == case['id']]
        elapsed, previews, succeeded = 0.0, [], True
        for row in task:
            if type(row['attempted']) is not bool or type(row['completed']) is not bool:
                raise ValueError('An attempt or completion flag is missing.')
            if hosted:
                billing = row.get('billing')
                charge = row.get('cost_nano_usd')
                if billing == 'known' and row['attempted'] and type(charge) is int and charge >= 0:
                    known += charge
                elif billing == 'unknown' and row['attempted'] and charge is None:
                    unknown = True
                elif (row['attempted'] or billing not in (None, 'none') or charge not in (0, None)
                      or row['completed']):
                    raise ValueError('A hosted attempt has no trustworthy billing result.')
            seconds = row.get('total_seconds', 0)
            if not math.isfinite(seconds) or seconds < 0 or row['attempted'] and 'total_seconds' not in row:
                raise ValueError('An attempted turn needs its measured duration.')
            application = row.get('application', {})
            if row['completed'] and application.get('status') == 'proposed':
                preview = row.get('checked_preview_seconds')
                if not row.get('fresh_preview') or type(preview) not in (int, float) or not 0 <= preview <= seconds:
                    raise ValueError('A successful proposal needs a timed, verified preview.')
                previews.append(dict(turn=row['turn'], seconds=round(elapsed + preview, 3)))
            if row['completed'] and (not succeeded or not row.get('disposition_correct')
                                     or application.get('status') != oracle[row['case']][row['turn']-1]['status']):
                raise ValueError('A turn received credit without the expected outcome or prerequisite.')
            succeeded = succeeded and row['completed']
            elapsed += seconds
        tasks.append(dict(case=case['id'], completed=succeeded, observed_turn_seconds=round(elapsed, 3),
                          checked_previews_from_task_start=previews))
    completed = sum(t['completed'] for t in tasks)
    if hosted and (report.get('known_cost_nano_usd') != known or report.get('unknown_usage') is not unknown):
        raise ValueError('Row usage does not reconcile with the profile ledger summary.')
    def raw_flag(field):
        return sum(r.get('original', {}).get(field) is True for r in rows)
    return dict(profile=mode, tasks=tasks, completed_tasks=completed, task_population=len(cases),
                decision_population=len(rows), attempts=sum(r['attempted'] for r in rows),
                skipped_decisions=sum('skipped' in r for r in rows), stopped=report.get('stopped'),
                correct_original_tool=raw_flag('tool_correct'), correct_original_arguments=raw_flag('arguments_correct'),
                original_unnecessary_questions=raw_flag('unnecessary_question'),
                unnecessary_questions_after_checks=sum(r.get('application', {}).get('status') == 'clarification'
                       and oracle[r['case']][r['turn']-1]['status'] != 'clarification' for r in rows),
                known_cost_nano_usd=known, uncertain_billing=unknown,
                api_usd_per_completed_task=(str(Decimal(known) / (Decimal(10**9) * completed))
                                            if completed and not unknown else None),
                profile_seconds=report['elapsed_seconds'],
                earlier_interrupted_seconds=report.get('earlier_interrupted_seconds', 0))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('results', type=Path, nargs='+')
    print(json.dumps([summarize(read(p)) for p in parser.parse_args().results], indent=2, allow_nan=False))
