import unittest
from pathlib import Path
from types import SimpleNamespace

from experiments.native_editor_v1 import native_intent
from . import evaluation, report


class SelectionTests(unittest.TestCase):
    model = 'gpt-6.1-sol'
    runtime = SimpleNamespace(identity={'edition_sha256': 'synthetic'}, evaluation=evaluation, intent=native_intent)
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

    def test_a_claimed_inspection_with_an_edit_cannot_qualify(self):
        name, args = 'inspect_selected_net', {'net': '/SIG'}
        raw = evaluation.score_decision(native_intent, name, args, self.want, 'Read the selected net.')
        usage = dict(input_tokens=100, output_tokens=12, reasoning_tokens=2)
        ledger = dict(model=self.model, attempts=1, request_sha256=self.pins['one'], cost_nano_usd=10, usage=usage)
        row = dict(id='one', kind='inspection', case='inspect', model=self.model, attempted=True, completed=True,
                   billing='known', cost_nano_usd=10, usage=usage, request_sha256=self.pins['one'], decision_seconds=2,
                   decision=dict(name=name, arguments=args), original=raw, correct_disposition=True,
                   application=dict(status='answered', command='Apply a trace', requires_editor_approval=False,
                                    parameters={'net': '/SIG', 'widths': [{'width_nm': 300000}]}))
        summary = dict(model=self.model, runtime=self.runtime.identity, mode='live', rows=[row], attempts=8,
                       completed=8, unauthorized_changes=0)
        files = {'results.json': summary, 'outcome.json': row, self.model + '--one.json': ledger}
        result = report.grade(self.runtime, SimpleNamespace(context=lambda _: {}), Path('/synthetic'), self.model,
                              self.cases, {'one': self.want}, self.pins, lambda p: files[p.name])
        self.assertFalse(result['passes'])
        self.assertIn('one', result['issues'])
        self.assertEqual(result['known_cost_nano_usd'], 10)
        self.assertIsNone(result['cost_nano_usd_per_verified_workflow'])
