"""Electrical evidence used by the native editor, independent of provider transport."""
import unittest

from experiments.native_editor_v1 import native_intent as intent
from tests.test_native_editor_intent import editor


class IndicatorGrounding(unittest.TestCase):
    def setUp(self):
        self.sheet = dict(editor(), object_counts={'symbols': 0, 'wires': 0})
        self.request = 'Add a red indicator on a 5 V ±5% rail. Keep its steady current at most 2.0 mA.'
        self.fields = {'supply': '5 V ±5%', 'current': '2.0 mA'}
        self.previous = intent.receive(self.sheet, self.request, 'check_indicator', self.fields)['conversation']
        self.checked = dict(self.sheet, reviewed_previous_preview=dict(
            status='checked_preview', operation=intent.INDICATOR, resistance_ohms=2700, worst_current_ua=1965,
            source_terminals=0, candidate_terminals=6, erc_errors=0, erc_warnings=0, erc_exclusions=0,
            ignored_erc_checks=4))

    def test_exact_units_are_grounded_in_the_users_words(self):
        for rail, ceiling in [('4750 to 5250 mV', '0.002 A'), ('4.750–5.250 V', '2000 µA'),
                              ('5.0 volts ±5.0%', '2e3 microamps')]:
            with self.subTest(rail=rail, ceiling=ceiling):
                result = intent.receive(self.sheet, self.request, 'check_indicator', dict(supply=rail, current=ceiling))
                self.assertEqual(result['requirements'], dict(min_mv=4750, max_mv=5250, max_ua=2000))
                self.assertEqual(result['command'], 'Indicator 4750 5250 2000')
                self.assertTrue(result['requires_editor_approval'])

    def test_duplicate_rail_can_only_confirm_the_explicitly_retained_checked_range(self):
        change = 'Leave that voltage range alone. Bring the ceiling down to 1.8 mA.'
        fields = dict(supply='4750 mV to 5250 mV', current='1800 µA')
        for request in (change, 'Keep the rail as it is. Lower the current limit to 1.8 mA.',
                        'Preserve the existing rail. Set the new maximum to 1800 µA.'):
            with self.subTest(request=request):
                result = intent.receive(self.checked, request, 'check_indicator', fields, self.previous)
                self.assertEqual(result['requirements'], dict(min_mv=4750, max_mv=5250, max_ua=1800))
                self.assertIn('Keep the checked', result['summary'])
                self.assertTrue(result['requires_editor_approval'])
        self.assertEqual(self.previous['requirements']['max_ua'], 2000)
        for sheet, message, supply in (
                (self.checked, change, '4.80 to 5.25 V'), (self.checked, change, 'Red Kingbright APT1608SURCK'),
                (self.checked, 'Bring the ceiling down to 1.8 mA.', fields['supply']),
                (self.sheet, change, fields['supply']),
                (dict(self.checked, reviewed_previous_preview={'status': 'stale'}), change, fields['supply']),
                (dict(self.checked, instance='another editor'), change, fields['supply'])):
            with self.subTest(message=message, supply=supply, preview=sheet.get('reviewed_previous_preview')):
                with self.assertRaises(intent.IntentError):
                    intent.receive(sheet, message, 'check_indicator', dict(fields, supply=supply), self.previous)

    def test_checked_pin_assignments_and_courtesy_do_not_request_new_requirements(self):
        for request in ('Tighten the ceiling to 1.8 mA, please.',
                        'Same rail and pinout. Tighten the ceiling to 1.8 mA.',
                        'Same rail and pinout. Tighten the ceiling to 1.8 mA, please.',
                        'Leave the connector pin assignments and rail as they are and cap the current at 1.8 mA.',
                        'Lower the limit to 1.8 mA but retain the pin mapping, thank you.',
                        'Do not change the rail or pinout. Set the current limit to 1.8 mA.'):
            for tool, args in ((intent.REVISE_CURRENT, {'current':'1.8 mA'}),
                               ('check_indicator', {'supply':None, 'current':'1800 µA'})):
                with self.subTest(request=request, tool=tool):
                    result = intent.receive(self.checked, request, tool, args, self.previous)
                    self.assertEqual(result['requirements'], dict(min_mv=4750, max_mv=5250, max_ua=1800))
                    self.assertEqual((result['status'], result['command'], result['parameters']['resistance_ohms']),
                                     ('proposed', 'Indicator 4750 5250 1800', 3300))
                    self.assertTrue(result['requires_editor_approval'])
        self.assertEqual(self.previous['requirements']['max_ua'], 2000)

    def test_unchanged_pinout_cannot_hide_another_instruction(self):
        for request in ('Same rail and pinout. Do not lower the ceiling to 1.8 mA, please.',
                        'Same rail and pinout? Tighten the ceiling to 1.8 mA.',
                        'Keep the original pinout except for the connector. Lower the maximum to 1.8 mA.',
                        'Keep the pinout and ceiling unchanged. Lower the ceiling to 1.8 mA.',
                        'Keep the pinout if the diode is reversed. Lower the ceiling to 1.8 mA.',
                        'Same rail and pinout. Tighten the ceiling to 1.8 mA, please reverse the LED polarity.',
                        'Lower the ceiling to 1.8 mA. Swap connector pins, please.',
                        'Lower the ceiling to 1.8 mA and keep pin 1 on ground.',
                        'Change the rail to 4.8 to 5.2 V. Same rail and pinout. Tighten the ceiling to 1.8 mA.'):
            for tool, args in ((intent.REVISE_CURRENT, {'current':'1.8 mA'}),
                               ('check_indicator', dict(supply='4.8 to 5.2 V' if '4.8' in request else None,
                                                        current='1.8 mA'))):
                with self.subTest(request=request, tool=tool):
                    result = intent.receive(self.checked, request, tool, args, self.previous)
                    self.assertIsNone(result['command'])
                    self.assertEqual(result['requirements'], self.previous['requirements'])
        pin_change = intent.receive(self.checked, 'Lower the ceiling to 1.8 mA and swap the pins.',
                                    intent.REVISE_CURRENT, {'current':'1.8 mA'}, self.previous)
        self.assertIn('review the wiring in KiCad', pin_change['summary'])

    def test_quantity_equality_cannot_authorize_a_target_negated_change_or_component_rating(self):
        args = dict(supply='4750 to 5250 mV', current='2000 µA')
        for requirement in ('The LED forward voltage is 4.75 to 5.25 V.',
                            'For example, use a 4.75 to 5.25 V supply.',
                            'Hypothetically, the supply is 4.75 to 5.25 V.'):
            text = 'Add a red indicator. ' + requirement + ' Keep the steady current below 2 mA.'
            for source in ('4.75 to 5.25 V', args['supply']):
                with self.subTest(text=text, source=source):
                    held = intent.receive(self.sheet, text, 'check_indicator', dict(args, supply=source))
                    self.assertEqual((held['status'], held['command'], held['conversation']['pending_reason']),
                                     ('clarification', None, 'supply_range'))
                    self.assertNotIn('max_mv', held['requirements'])
        for qualifier in ('at least 2 mA', '2 mA nominal', 'a target of 2 mA', 'a pulsed maximum of 2 mA'):
            with self.subTest(qualifier=qualifier):
                text = 'Add a red indicator on a 4.75 to 5.25 V rail with ' + qualifier + '.'
                held = intent.receive(self.sheet, text, 'check_indicator', args)
                self.assertIsNone(held['command'])
                self.assertNotIn('max_ua', held['requirements'])
        held = intent.receive(self.checked, 'Do not lower the current ceiling to 1.8 mA.',
                              intent.REVISE_CURRENT, {'current': '0.0018 A'}, self.previous)
        self.assertEqual((held['command'], held['requirements']), (None, self.previous['requirements']))

    def test_arguments_must_be_typed_grounded_and_exactly_convertible(self):
        for values in (dict(supply={'min': '4.75 V', 'max': '5.25 V'}), dict(current=2000),
                       dict(supply='4750 to 5250 MV'), dict(current='2 MA'), dict(current='2001 µA'),
                       dict(current='2000.01 µA'), dict(supply='4.75 to 5.26 V'),
                       dict(supply='4.75 to 5.25 V or 12 V'), dict(current='1800 µA or 2000 µA')):
            with self.subTest(values=values), self.assertRaises(intent.IntentError):
                intent.receive(self.sheet, self.request, 'check_indicator', dict(self.fields, **values))
        held = intent.receive(self.sheet, 'Add a red indicator on a 4.75 to 5.25 V rail or a 4.8 to 5.2 V rail. '
                              'Cap it at 2 mA.', 'check_indicator', dict(supply='4750–5250 mV', current='2000 µA'))
        self.assertIsNone(held['command'])

    def test_historical_contracts_remain_available(self):
        def description(version):
            tools = intent.contract([intent.INDICATOR], version=version)['tools']
            return next(t['function']['description'] for t in tools if t['function']['name'] == 'check_indicator')
        self.assertIn('exactly as typed', description(5))
        self.assertIn('Exact unit equivalents', description(intent.EDITOR_CONTRACT_VERSION))
        self.assertNotIn('two-pin power connector', description(6))
        self.assertIn('two-pin power connector', description(intent.EDITOR_CONTRACT_VERSION))

    def test_revision_cannot_repurpose_the_checked_circuits_power_input(self):
        sheet = dict(self.checked, local_net_mentions=['VIN+'])
        message = 'Connect it to net VIN+. Lower the current ceiling to 1.8 mA.'
        with self.assertRaisesRegex(intent.LocalIndicatorLimit, 'own power connector'):
            intent.prepare(sheet, message, self.previous)
        held = intent.receive(sheet, message, intent.REVISE_CURRENT, {'current':'1.8 mA'}, self.previous)
        self.assertEqual((held['status'], held['command'], held['parameters']), ('unsupported', None, {}))
        self.assertEqual(held['requirements'], self.previous['requirements'])

    def test_a_current_bound_for_another_load_never_becomes_the_indicators_limit(self):
        start = 'Add a red DC indicator. The rail is 5 V ±5%. '
        for requirement in ('The sensor draws up to 1.8 mA.', 'The motor can consume at most 1.8 mA.',
                            "The controller’s maximum current is under 1.8 mA.",
                            'Keep the fan current under 1.8 mA.', 'The sensor is limited to 1.8 mA.',
                            'The supply limit is 1.8 mA maximum.', 'Allow a 1.8 mA maximum for the radio.'):
            with self.subTest(requirement=requirement):
                message = start + requirement
                args = dict(supply='5 V ±5%', current='1.8 mA')
                result = intent.receive(self.sheet, message, 'check_indicator', args)
                self.assertEqual((result['status'], result['command'], result['requirements']),
                                 ('clarification', None, {'min_mv':4750, 'max_mv':5250}))
                self.assertIn('indicator itself', result['summary'])
                self.assertIsNone(intent.indicator_form_limits(self.sheet, message, [4250, 5750]))

    def test_asking_whether_the_indicator_is_needed_carries_no_insertion_authority(self):
        for question in ('Do I need a red indicator?', 'Should we add an indicator to this sheet?',
                         'Is an indicator necessary here?', 'I am wondering whether we need a red indicator.'):
            with self.subTest(question=question):
                message = question + ' The rail is 5 V ±5%. Keep the steady LED current under 2.0 mA.'
                result = intent.receive(self.sheet, message, 'check_indicator', self.fields)
                self.assertEqual((result['status'], result['command'], result['requirements']),
                                 ('clarification', None, {}))
                self.assertIn('what', result['summary'].lower())
                self.assertIsNone(intent.indicator_form_limits(self.sheet, message, [4250, 5750]))
        # The model cannot convert a request for advice into a local question that
        # would let a later numeric answer start a circuit check.
        message = 'Do I need a red indicator? The old supply was 5 V ±5%. Keep the steady LED current under 1.8 mA.'
        result = intent.receive(self.sheet, message, 'clarify_native_request', {'reason':'supply_range'})
        self.assertEqual((result['operation'], result['requirements'], result['conversation']['pending_reason']),
                         (None, {}, 'intent'))

    def test_rejected_voltage_can_offer_only_the_users_own_complete_supported_form_fields(self):
        message = ('Add a red DC indicator on this sheet. The supply is 4.8 to 5.2 V. '
                   'Keep the steady LED current under 1.8 mA.')
        expected = {'min_mv':4800, 'max_mv':5200, 'max_ua':1800}
        for wrong in [(4700, 5300), [4750, 5250], [4250, 5750]]:
            with self.subTest(wrong=wrong):
                self.assertEqual(intent.indicator_form_limits(self.sheet, message, wrong), expected)
        for wrong in [(4800, 5200), '4.7 to 5.3 V', (True, 5300), (5300, 4700), None]:
            self.assertIsNone(intent.indicator_form_limits(self.sheet, message, wrong))
        for change in ('Use a 2K7 series resistor.', 'Connect it to net VIN+.', 'Make it flash.',
                       'Do not add anything.', 'Assume the same voltage on this other board.'):
            with self.subTest(change=change):
                self.assertIsNone(intent.indicator_form_limits(self.sheet, message + ' ' + change, [4700, 5300]))
        for text in (message.replace('under', 'at least'), message.replace('1.8 mA', '1.0 mA'),
                     message.replace('The supply is', 'The LED forward voltage is'),
                     message.replace('The supply is', 'The other board uses'),
                     message.replace('Add a red DC indicator', 'Do not add a red indicator')):
            with self.subTest(text=text):
                self.assertIsNone(intent.indicator_form_limits(self.sheet, text, [4700, 5300]))
        self.assertIsNone(intent.indicator_form_limits(self.checked, message, [4700, 5300]))
        self.assertIsNone(intent.indicator_form_limits(editor('pcb'), message, [4700, 5300]))
