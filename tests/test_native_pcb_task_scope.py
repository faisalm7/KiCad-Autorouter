"""Offline responses using real native decision checks and the existing board tools."""
import unittest

from experiments.native_editor_v1 import native_intent as native
from tests.test_native_editor_intent import editor


class SharedPcbScope(unittest.TestCase):
    def setUp(self):
        self.ctx = editor('pcb', native.GAP, {'kind': 'net', 'name': '/SENSE'})
        self.ctx['offered'] += [native.NET_INFO, native.BOARD_WORK, native.AUTO_ROUTE, native.PLACEMENT]
        self.ctx['board_work'] = dict(open_pad_connections=4, footprint_mode='available')
        self.measurement = dict(net='/SENSE', pads=3, segments=2, arcs=0, vias=0,
                                widths=[dict(layer='F.Cu', count=2, width_nm=300_000)])

    def decide(self, op, message, read=None):
        return native.receive(self.ctx, message, native.TOOLS[op], {'net': '/SENSE'}, inspect_net=read)

    def test_legacy_route_cannot_drop_a_second_action_or_narrow_scope(self):
        for message in ('Route the remaining connections and add a test point.',
                        'Repair the gap on /SENSE then fit a capacitor.',
                        'Add a test point on /SENSE.',
                        'Close that gap with a 0.30 mm track, then move the connector.',
                        'Bridge the selected gap unless the connector is reversed.',
                        'Route the remaining connections on the board.',
                        'Route the selected net.'):
            with self.subTest(message=message):
                result = self.decide(native.GAP, message)
                self.assertEqual((result['status'], result['command'], result['parameters']), ('clarification', None, {}))

    def test_net_inspection_cannot_answer_a_repair_or_discard_another_task(self):
        for message in ('Route the remaining connections and add a test point.',
                        'What width is drawn here and route this net?',
                        'Inspect the tracks. Move the connector afterward.',
                        'Show the tracks if the widths match.',
                        'What widths and operating currents does this design need?'):
            with self.subTest(message=message):
                result = self.decide(native.NET_INFO, message, lambda: self.fail('no measurement was authorized'))
                self.assertEqual((result['status'], result['parameters'], result['command']), ('clarification', {}, None))

    def test_explicit_repair_or_inspection_retains_its_measured_scope(self):
        read = self.decide(native.NET_INFO, 'List the track widths on /SENSE.', lambda: self.measurement)
        self.assertEqual((read['status'], read['parameters'], read['command']), ('answered', self.measurement, None))
        repair = self.decide(native.GAP, 'Close the remaining break on /SENSE using the existing width. '
                                         'Preserve the original copper.', lambda: self.measurement)
        self.assertEqual((repair['status'], repair['parameters']), ('proposed', {'net': '/SENSE', 'width_nm': 300000}))
        named = self.decide(native.GAP, 'Bridge that gap on /SENSE with a 0.25 mm trace on F.Cu.')
        self.assertEqual(named['parameters'], {'net': '/SENSE', 'width_nm': 250000, 'layer': 'F.Cu'})


if __name__ == '__main__':
    unittest.main()
