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


class ClarificationReceiptTests(unittest.TestCase):
    def setUp(self):
        cases = json.loads((evaluation.HERE / 'cases.json').read_bytes())
        self.case = next(case for case in cases if case['id'] == 'missing')
        self.turn, = self.case['turns']
        self.ident = self.turn['id']
        self.want = json.loads((evaluation.HERE / 'oracle.json').read_bytes())[self.ident]
        self.source = dict(editor='schematic', document='/owned/clarification.kicad_sch', instance='unit',
                           revision_sha256='a' * 64, offered=[intent.INDICATOR], selection=None)
        files = {'cases.json': [self.case], 'oracle.json': {self.ident: self.want}}
        self.bound = SimpleNamespace(intent=intent, identity={}, engineering=SimpleNamespace(
            read=lambda p: files[p.name], write=write))
        self.inputs = SimpleNamespace(runtime=self.bound, context=Mock(return_value=self.source), read_tracks=None)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.lane = Path(temp.name) / 'controlled'
        self.folder = self.lane / self.ident

    def record(self):
        with patch.object(evaluation, 'Inputs', return_value=self.inputs):
            result = evaluation.run_lane(self.bound, 'gpt-6.1-sol', self.lane, decide=None, fresh=False)
        self.assertEqual((result['mode'], result['attempts']), ('controlled-replay', 0))
        row, = result['rows']
        self.assertEqual(row, json.loads((self.folder / 'outcome.json').read_bytes()))
        return row

    def test_record_preserves_actual_pending_reason_and_verifies_a_question_without_a_preview(self):
        row = self.record()
        answer = row['application']
        self.assertTrue(row['replay_outcome'])
        self.assertFalse(row['completed'])
        self.assertEqual(answer['summary'], 'What is the maximum steady-state LED current?')
        self.assertEqual(answer['requirements'], {'min_mv': 4800, 'max_mv': 5200})
        self.assertEqual(answer['conversation'], {'pending_reason': 'current_limit'})
        self.assertIsNone(answer['command'])
        self.assertNotIn('fresh_preview', row)
        self.assertNotIn('retained_preview', row)
        self.assertEqual([p.name for p in self.folder.iterdir()], ['outcome.json'])
        self.assertTrue(evaluation.intended_result(answer, self.want, self.inputs))
        for changed in (
                {'conversation': {}}, {'conversation': {'pending_reason': 'supply_range'}},
                {'summary': 'What colour should the LED be?'}, {'summary': answer['summary'] + ' Which part?'},
                {'requirements': dict(answer['requirements'], max_ua=2000)},
                {'command': 'Indicator 4800 5200 2000'}, {'parameters': {'resistance_ohms': 2700}},
                {'requires_editor_approval': False}):
            with self.subTest(changed=changed):
                self.assertFalse(evaluation.intended_result(dict(answer, **changed), self.want, self.inputs))

    def test_a_question_with_an_unexpected_preview_workspace_cannot_pass(self):
        receive = intent.receive

        def extra_workspace(*args, **kwargs):
            (self.folder / 'native-jobs').mkdir()
            return receive(*args, **kwargs)

        with patch.object(intent, 'receive', extra_workspace):
            row = self.record()
        self.assertTrue(row['correct_disposition'])
        self.assertIn('unexpected files', row['error'])
        self.assertFalse(row.get('replay_outcome'))

    def test_the_expected_reason_cannot_supply_a_missing_observation(self):
        self.want['pending_reason'] = 'supply_range'  # Deliberately wrong expectation on the test's private copy.
        row = self.record()
        self.assertEqual(row['application']['conversation'], {'pending_reason': 'current_limit'})
        self.assertFalse(row['correct_disposition'])
        self.assertFalse(row['replay_outcome'])

    def test_the_sheet_must_remain_current_through_the_clarification(self):
        self.inputs.context.side_effect = [self.source, self.source, dict(self.source, revision_sha256='b' * 64)]
        row = self.record()
        self.assertIn('source or selection changed', row['error'])
        self.assertFalse(row.get('replay_outcome'))
