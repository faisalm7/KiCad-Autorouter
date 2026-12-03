import unittest

from experiments.native_editor_v1 import native_intent as intent
from . import hosted_packets as hosted
from .engineering import Checks, read
from .study import HERE, original


class ComparisonTest(unittest.TestCase):
    def test_decision_cannot_receive_a_second_quantity_or_the_answer_key(self):
        case = read(HERE / 'cases.json')[0]
        expected = read(HERE / 'oracle.json')['indicator'][0]
        self.assertTrue(original(expected['tool'], expected['args'], expected, case['turns'][0])['arguments_correct'])
        polluted = dict(expected['args'], current=case['turns'][0])
        self.assertFalse(original(expected['tool'], polluted, expected, case['turns'][0])['arguments_correct'])
        checker = Checks({}, {}, None)
        packet = intent.prepare(checker.context(case), case['turns'][0])
        translated = hosted.messages_packet(packet['body'])
        self.assertEqual(translated['model'], 'claude-haiku-5-5')
        self.assertEqual(translated['messages'][0]['content'].count(case['turns'][0]), 1)
        self.assertNotIn('resistance_ohms', translated['messages'][0]['content'])
        self.assertEqual(translated['tool_choice'], {'type':'any','disable_parallel_tool_use':True})
        self.assertTrue(all(t['strict'] and t['input_schema']['additionalProperties'] is False for t in translated['tools']))
        combined = sum(hosted.reserved_nano_usd(model) for model in hosted.RATES) * hosted.ATTEMPTS_PER_PROFILE
        self.assertEqual(combined, 436_224_000)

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
