"""Score raw argument meaning before any local correction. All inputs here are synthetic."""
import unittest
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from experiments.native_editor_v1 import native_intent as intent
from experiments.native_model_comparison.engineering import write
from . import evaluation, runtime


class EvaluationTests(unittest.TestCase):
    def test_semantic_quantity_and_argument_contract_are_independent(self):
        want = dict(kind='design', tools=['check_indicator'], arguments=dict(current='2 mA'),
                    requirements=dict(min_mv=4800, max_mv=5200, max_ua=2000))
        text = 'Keep the original rail. Cap the LED current at 2 mA.'
        for args, semantic, contract in (
                (dict(supply=None, current='2000 µA'), True, True),
                (dict(supply=None, current='at most 2000 µA'), True, True),
                (dict(supply='4800 through 5200 mV', current='2 mA'), True, False),
                (dict(supply='{"min": "4.8 V", "max": "5.2 V"}', current='2 mA'), True, False),
                (dict(supply='LED part number', current='2 mA'), False, False),
                (dict(supply=None, current='2 mA minimum'), False, False),
                (dict(supply=None, current='0.1 A'), False, True),
                (dict(supply=None, current=2000), False, False)):
            with self.subTest(args=args):
                grade = evaluation.score_decision(intent, 'check_indicator', args, want, text)
                self.assertEqual((grade['semantic'], grade['argument_contract']), (semantic, contract))

    def test_noninstalled_python_cannot_execute_study(self):
        with self.assertRaisesRegex(ValueError, 'WorkerPython'):
            runtime.bind(Path('/not-an-edition'), '0' * 64)

    def test_stale_or_ambiguous_dispatch_cannot_send_the_next_request(self):
        cases = [dict(id=i, context='blank', turns=[dict(id=i, request='Synthetic request')]) for i in ('one', 'two')]
        oracle = {i: dict(kind='inspection') for i in ('one', 'two')}
        engineering = SimpleNamespace(read=lambda path: cases if path.name == 'cases.json' else oracle, write=write,
                                      resources=SimpleNamespace(measure=lambda _: {'passed': True}))
        ctx = {'document': '/owned/fixture.kicad_sch'}
        packet = dict(body=b'{}', request_sha256='a' * 64)
        bound = SimpleNamespace(engineering=engineering, intent=SimpleNamespace(prepare=lambda *args, **kw: packet), identity={})
        with TemporaryDirectory() as directory, patch.object(evaluation, 'Inputs') as imported:
            imported.return_value.context.return_value = ctx
            decide = Mock(side_effect=ValueError('private callback detail'))
            held = evaluation.run_lane(bound, 'gpt-6.1-sol', Path(directory) / 'held', decide=decide,
                                       frozen_packets={})
            self.assertEqual([r['unserved'] for r in held['rows']], ['installed_context_differs_from_frozen_packet'] * 2)
            decide.assert_not_called()
            ambiguous = evaluation.run_lane(bound, 'gpt-6.1-sol', Path(directory) / 'ambiguous', decide=decide,
                                            frozen_packets={i: packet['request_sha256'] for i in ('one', 'two')})
            self.assertEqual((decide.call_count, ambiguous['attempts_to_reconcile'], ambiguous['unknown_billing']), (1, 1, True))
            self.assertEqual(ambiguous['rows'][1]['unserved'], 'reconcile_dispatch_ledger')
            self.assertNotIn('private callback detail', json.dumps(ambiguous))
