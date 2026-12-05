import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from experiments.native_editor_v1 import native_intent
from experiments.native_model_comparison import engineering
from . import evaluation, report


class SelectionTests(unittest.TestCase):
    model = 'gpt-6.1-sol'
    runtime = SimpleNamespace(identity={'edition_sha256': 'synthetic'}, evaluation=evaluation,
                              intent=native_intent, engineering=engineering)
    cases = [dict(id='inspect', turns=[dict(id='one', request='Read the selected net.')])]
    want = dict(kind='inspection', status='answered', tools=['inspect_selected_net'], arguments={'net': '/SIG'},
                engineering='measurement', widths_nm=[300000])
    pins = {'one': 'b' * 64}

    def test_aggregate_pass_without_decision_evidence_is_refused(self):
        summary = dict(model=self.model, runtime=self.runtime.identity, mode='live', rows=[], completed=8,
                       fresh_previews=3, unauthorized_changes=0)
        with self.assertRaisesRegex(ValueError, 'missing'):
            report.grade(self.runtime, None, Path('/synthetic'), self.model, self.cases, {'one': self.want},
                         self.pins, lambda _: summary)

    def grade_application(self, case, want, name, args, application):
        turn, = case['turns']
        ident = turn['id']
        pins = {ident: 'b' * 64}
        raw = evaluation.score_decision(native_intent, name, args, want, turn['request'])
        usage = dict(input_tokens=100, output_tokens=12, reasoning_tokens=2)
        ledger = dict(model=self.model, attempts=1, request_sha256=pins[ident], cost_nano_usd=10, usage=usage)
        row = dict(id=ident, kind=want['kind'], case=case['id'], model=self.model, attempted=True, completed=True,
                   billing='known', cost_nano_usd=10, usage=usage, request_sha256=pins[ident], decision_seconds=2,
                   decision=dict(name=name, arguments=args), original=raw, correct_disposition=True, application=application)
        summary = dict(model=self.model, runtime=self.runtime.identity, mode='live', rows=[row], attempts=8,
                       completed=8, unauthorized_changes=0)
        files = {'results.json': summary, 'outcome.json': row, f'{self.model}--{ident}.json': ledger}
        inputs = SimpleNamespace(runtime=self.runtime, context=lambda _: {})
        return report.grade(self.runtime, inputs, Path('/synthetic'), self.model,
                            [case], {ident: want}, pins, lambda p: files[p.name])

    def test_a_claimed_inspection_with_an_edit_cannot_qualify(self):
        application = dict(status='answered', command='Apply a trace', requires_editor_approval=False,
                           parameters={'net': '/SIG', 'widths': [{'width_nm': 300000}]})
        result = self.grade_application(self.cases[0], self.want, 'inspect_selected_net', {'net': '/SIG'}, application)
        self.assertFalse(result['passes'])
        self.assertIn('one', result['issues'])
        self.assertEqual(result['known_cost_nano_usd'], 10)
        self.assertIsNone(result['cost_nano_usd_per_verified_workflow'])

    def test_independent_selector_needs_the_observed_reason_even_when_the_summary_claims_success(self):
        cases = json.loads((evaluation.HERE / 'cases.json').read_bytes())
        case = next(c for c in cases if c['id'] == 'missing')
        want = json.loads((evaluation.HERE / 'oracle.json').read_bytes())['missing-ceiling']
        application = dict(status='clarification', operation=native_intent.INDICATOR,
                           requirements={'min_mv': 4800, 'max_mv': 5200}, parameters={}, command=None,
                           summary='What is the maximum steady-state LED current?', requires_editor_approval=True)
        for compact, expected in (({}, False), ({'conversation': {'pending_reason': 'supply_range'}}, False),
                                  ({'conversation': {'pending_reason': 'current_limit'}}, True)):
            with self.subTest(compact=compact):
                result = self.grade_application(case, want, 'check_indicator', want['arguments'],
                                                dict(application, **compact))
                self.assertEqual(result['passes'], expected)
                self.assertEqual(result['by_kind']['clarification']['verified'], int(expected))
