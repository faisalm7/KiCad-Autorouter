import unittest

from experiments.native_editor_v1 import native_intent as intent
from . import hosted_packets as hosted
from .engineering import Checks, read
from .study import HERE, PINS, original
from .summary import summarize


class ComparisonTest(unittest.TestCase):
    def test_report_counts_failed_spending_and_withholds_an_unknown_unit_cost(self):
        rows = [dict(case=c['id'], turn=i, attempted=False, completed=False, skipped='Unserved')
                for c in read(HERE/'cases.json') for i in range(1, len(c['turns']) + 1)]
        rows[0] = dict(case='indicator', turn=1, attempted=True, completed=False, billing='known',
                       cost_nano_usd=1470000, total_seconds=3.1)
        rows[2] = dict(case='part', turn=1, attempted=True, completed=True, billing='known',
                       cost_nano_usd=530000, total_seconds=1.5, disposition_correct=True,
                       application={'status':'answered'})
        report = dict(mode='Sol', rows=rows, freeze=PINS, known_cost_nano_usd=2000000,
                      unknown_usage=False, elapsed_seconds=4.7)
        result = summarize(report)
        self.assertEqual((result['attempts'],result['completed_tasks'],result['skipped_decisions']), (2,1,8))
        self.assertEqual(result['api_usd_per_completed_task'], '0.002')
        rows[0].update(billing='unknown',cost_nano_usd=None)
        with self.assertRaisesRegex(ValueError, 'reconcile'):
            summarize(report)
        report.update(known_cost_nano_usd=530000,unknown_usage=True)
        self.assertIsNone(summarize(report)['api_usd_per_completed_task'])
        rows.pop()
        with self.assertRaisesRegex(ValueError, 'each opportunity'):
            summarize(report)

    def test_revised_preview_includes_the_first_turn_and_requires_its_success(self):
        rows = [dict(case=c['id'],turn=i,attempted=False,completed=False,skipped='Unserved')
                for c in read(HERE/'cases.json') for i in range(1,len(c['turns'])+1)]
        for i,elapsed in enumerate((4,6)):
            rows[i] = dict(case='indicator',turn=i+1,attempted=True,completed=True,disposition_correct=True,
                           total_seconds=elapsed,checked_preview_seconds=elapsed-.1,
                           fresh_preview={'status':'checked_preview'},application={'status':'proposed'})
        report = dict(mode='apple',freeze=PINS,rows=rows,elapsed_seconds=10.2)
        task = summarize(report)['tasks'][0]
        self.assertTrue(task['completed'])
        self.assertEqual(task['checked_previews_from_task_start'][-1]['seconds'],9.9)
        rows[0]['completed']=False
        with self.assertRaisesRegex(ValueError, 'prerequisite'):
            summarize(report)
        rows[0]['completed']=True
        rows[1].pop('fresh_preview')
        with self.assertRaisesRegex(ValueError, 'verified preview'):
            summarize(report)

    def test_decision_cannot_receive_a_second_quantity_or_the_answer_key(self):
        case = read(HERE / 'cases.json')[0]
        expected = read(HERE / 'oracle.json')['indicator'][0]
        self.assertTrue(original(expected['tool'], expected['args'], expected, case['turns'][0])['arguments_correct'])
        polluted = dict(expected['args'], current=case['turns'][0])
        self.assertFalse(original(expected['tool'], polluted, expected, case['turns'][0])['arguments_correct'])
        row = read(HERE / 'wire-fixtures.json')['turns'][0]
        facts = row['material']
        packet = hosted.hosted_intent._request_packet(intent.contract(facts['editor_facts']['offered']), facts, {})
        self.assertEqual(packet['request_sha256'], row['request_sha256'])
        translated = hosted.messages_packet(packet['body'])
        self.assertEqual(translated['model'], 'claude-haiku-5-5')
        self.assertEqual(translated['messages'][0]['content'].count(case['turns'][0]), 1)
        self.assertNotIn('resistance_ohms', translated['messages'][0]['content'])
        self.assertEqual(translated['tool_choice'], {'type':'any','disable_parallel_tool_use':True})
        self.assertTrue(all(t['strict'] and t['input_schema']['additionalProperties'] is False for t in translated['tools']))
        combined = sum(hosted.reserved_nano_usd(model) for model in hosted.RATES) * hosted.ATTEMPTS_PER_PROFILE
        self.assertEqual(combined, 438_886_400)

    def test_native_clarification_and_original_decision_are_independent(self):
        case = next(c for c in read(HERE/'cases.json') if c['id']=='missing')
        text = case['turns'][0]
        expected = read(HERE/'oracle.json')['missing'][0]
        raw = original('clarify_native_request', {'reason':'current_limit'}, expected, text)
        self.assertTrue(raw['focused_direct_question'])
        self.assertFalse(raw['tool_correct'] or raw['unnecessary_question'])
        result = intent.receive(Checks({}, {}, None).context(case), text, 'clarify_native_request', {'reason':'current_limit'})
        self.assertEqual(result['requirements'], {'min_mv':4750,'max_mv':5250})
        self.assertEqual(result['conversation']['pending_reason'], 'current_limit')
        self.assertIsNone(result['command'])

    def test_provider_envelope_and_raw_arguments(self):
        call = dict(type='tool_use',id='synthetic',name='inspect_selected_resistor',input={})
        result = dict(model=hosted.HAIKU, stop_reason='tool_use', content=[call])
        self.assertEqual(hosted.read_messages_decision(result,[call['name']]), (call['name'],{}))
        for changed in (dict(model='other'),dict(content=[call,call]),dict(stop_reason='max_tokens'),
                        dict(content=[{**call,'input':'{}'}])):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                hosted.read_messages_decision({**result,**changed},[call['name']])


if __name__=='__main__':
    unittest.main()
