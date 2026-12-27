"""Offline responses using real native decision checks and the existing board tools."""
import unittest

from autorouter import native_action
from experiments.native_editor_v1 import native_intent as native
from tests.test_native_editor_intent import editor


class SharedPcbScope(unittest.TestCase):
    def setUp(self):
        self.ctx = editor('pcb', native.GAP, {'kind': 'net', 'name': '/SENSE'})
        self.ctx['offered'] += [native.NET_INFO, native.BOARD_WORK, native.AUTO_ROUTE, native.PLACEMENT, native.FABRICATION_REVIEW]
        self.ctx['board_work'] = dict(open_pad_connections=4, footprint_mode='available')
        self.measurement = dict(net='/SENSE', pads=3, segments=2, arcs=0, vias=0,
                                widths=[dict(layer='F.Cu', count=2, width_nm=300_000)])

    def decide(self, op, message, read=None):
        return native.receive(self.ctx, message, native.TOOLS[op], {'net': '/SENSE'}, inspect_net=read)

    def test_placement_on_populated_boards_requires_the_extension_handoff(self):
        self.ctx['board_work']['footprint_mode'] = 'extend'
        msg = 'Place the missing footprints from the schematic and keep my existing routing, then finish the remaining connections'
        def proposal(text, **args):
            return native.receive(self.ctx, text, native.TOOLS[native.PLACEMENT], args)

        for profile in (native.hosted_profiles.SOL, native.hosted_profiles.HAIKU):
            packet = native.prepare(self.ctx, msg, model=profile)
            self.assertIn('extend: review missing parts', str(packet))
            self.assertNotIn('On a populated PCB only', str(packet))
        self.assertIn('On a populated PCB only', str(native.contract(self.ctx['offered'], version=10)))
        for text in (msg, 'Keep the original parts in place and add all the new components then route all open connections'):
            decision = proposal(text)
            self.assertTrue(decision['requires_editor_approval'])
            self.assertEqual(decision['parameters'], dict(after_scope='all_missing'))
            self.assertEqual(decision['command'], 'Review footprints')
            self.assertIn('separate approval', decision['summary'])
            self.assertIn('existing nets', decision['summary'])
            self.assertIsNone(native.receive(self.ctx, text, native.TOOLS[native.AUTO_ROUTE],
                                             dict(scope='all_missing'))['command'])
        with self.assertRaises(native.IntentError):
            proposal(msg, requires_extension=True)
        for unsafe in ('Place new parts except R1', 'Do not add missing parts', 'Place new parts and move U1',
                       'Place missing parts only if they fit', 'Add all new components and use 90 ohm pairs',
                       'Add new parts then route the selected net', 'Place new parts then route all nets and add vias'):
            self.assertIsNone(proposal(unsafe)['command'], unsafe)
        for mode in ('available', 'prepare', 'repair'):
            self.ctx['board_work']['footprint_mode'] = mode
            self.assertIsNone(proposal(msg)['command'])
            self.assertEqual(proposal('Place new parts')['status'], 'unsupported')

    def test_proximity_proposals_use_only_the_users_complete_quantity_and_current_handoff(self):
        self.ctx['board_work']['footprint_mode'] = 'extend'
        pair = dict(a=['C18','2'], b=['U5','3'], max_nm=2300000)
        def ask(message, params=None):
            return native.receive(self.ctx, message, native.TOOLS[native.PLACEMENT], params or {})
        for text in ('Keep C18.2 within 2.30 mm of U5.3',
                     'Could you position pad c18.2 within 2.3mm of pad u5.3?',
                     'Set the maximum pad distance between C18.2 and U5.3 to 2.300000 mm'):
            local = native.board_step(self.ctx, native_action.board_task(text))
            decision = ask(text)
            self.assertEqual(decision['parameters'],dict(pad_limit=pair,revise_limit=False))
            self.assertEqual(local['parameters'],decision['parameters'])
            self.assertEqual(local['command'],'Review footprints')
            self.assertIn('C18.2 to U5.3 ≤ 2.3 mm',local['summary'])
            self.assertTrue(decision['requires_editor_approval'])
        update = 'Change the max distance from U5.3 to C18.2 to 2.200001 mm then route the remaining connections'
        self.ctx['board_work']['footprint_mode'] = 'prepare'
        answer = ask(update)
        self.assertEqual(answer['parameters'],dict(revise_limit=True,after_scope='all_missing',
                pad_limit=dict(a=pair['b'],b=pair['a'],max_nm=2200001)))
        self.assertIn('separate approval',answer['summary'])
        with self.assertRaises(native.IntentError):
            ask(update,dict(pad_limit=pair))
        for short in ('Place C18 near U5', 'Position C18.2 close to U5.3'):
            step = native.board_step(self.ctx, native_action.board_task(short))
            self.assertEqual((step['status'],step['command']),('clarification',None))
            self.assertIn('maximum centre distance', step['summary'])
        for text in ('Do not place C18.2 within 2 mm of U5.3', 'Place C18.2 within 1 mm of U5.3 except at startup',
                     'Place C18 within 2 mm of U5', 'Place C18.2 within 0.0000005 mm of U5.3',
                     'Keep C18.2 at least 2 mm from U5.3', 'Keep C18.2 within 2 mil of U5.3',
                     'Keep ß18.2 within 1 mm of U5.3 then route all connections',
                     'Keep C18.2 within -1 mm of U5.3', 'Keep C18.2 within 1 mm of C18.2',
                     'Place C18.2 within 1 mm of U5.3 then route the selected net'):
            with self.subTest(text=text):
                self.assertIsNone(ask(text)['command'])
        for mode in ('repair','available'):
            self.ctx['board_work']['footprint_mode'] = mode
            refused = ask(update)
            self.assertIsNone(refused['command'])
            self.assertEqual((refused['status'], refused['parameters']), ('unsupported', {}))
            self.assertTrue(refused['requires_editor_approval'])

        self.ctx['board_work']['footprint_mode'] = 'unavailable'
        with self.assertRaises(native.IntentError):
            ask(update)  # Mismatched capability and board state.
        self.ctx['offered'].remove(native.PLACEMENT)
        blocked = native.board_step(self.ctx, native_action.board_task(update))
        self.assertEqual((blocked['status'],blocked['command']),('unsupported',None))

    def test_extension_and_constraints_cannot_discard_an_extra_instruction(self):
        self.ctx['board_work']['footprint_mode'] = 'extend'
        base = 'Add missing parts, use placement region -4, 9 to 12.05, 21 mm and keep C2.1 within 3 mm of U1.4'
        def receive(text):
            return native.receive(self.ctx, text, native.TOOLS[native.PLACEMENT], {})
        plan = receive(base + ' then connect all open nets')
        self.assertTrue(plan['requires_editor_approval'])
        for separator in (' , ', ' ; '):
            conditional = base.replace('parts, ', 'parts' + separator) + ' then if there are open connections, then connect them'
            self.assertEqual(receive(conditional)['parameters'], plan['parameters'])
        self.assertEqual(plan['parameters'], dict(
            region_nm=[-4000000,9000000,12050000,21000000], after_scope='all_missing',
            revise_limit=False, pad_limit=dict(a=['C2','1'], b=['U1','4'], max_nm=3000000)))
        for extra in (' and keep C2.1 within 4 mm of U1.4', ', set placement region 0,0 to 5,5 mm',
                      '; bring in all new parts', ', except C3', ' only if power is off', ' or move U1',
                      '0.1', ' and', ', and move other parts', ' then route the selected net',
                      ' then if there are shorts, connect all open nets', ' then route all open nets on B.Cu'):
            with self.subTest(extra=extra):
                self.assertIsNone(receive(base + extra)['command'])
        self.assertEqual(receive(base.replace('within 3 mm of', 'near'))['status'], 'clarification')

    def test_shared_limit_on_a_group_resolves_only_complete_lists(self):
        self.ctx['board_work']['footprint_mode'] = 'prepare'
        def ask(text):
            return native.receive(self.ctx, text, native.TOOLS[native.PLACEMENT], {})
        rule = 'Keep R3.1 and R4.1 each within 1.22 mm of C2.1'
        task = native_action.board_task(rule)
        rows = [dict(a=[ref,'1'],b=['C2','1'],max_nm=1220000) for ref in ('R3','R4')]
        self.assertEqual(task,dict(operation=native.PLACEMENT,
                                  pad_limits=[dict(pad_limit=r,revise_limit=False) for r in rows]))
        for equivalent in ('Position both pads R3.1 and R4.1 within 1.22mm of pad C2.1',
                           'Keep C2.1 within 1.22 mm of both R3.1 and R4.1',
                           'Place each of R3.1 and R4.1 within 1.22 mm of C2.1'):
            self.assertEqual(native_action.board_task(equivalent),task)
            self.assertEqual(native.placement_check('Check placement: '+equivalent),rows)
        three = 'Place C21.2, C22.2, and C23.2 within 1.700001 mm of IC4.18'
        step = ask(three + ' then route all open connections')
        self.assertEqual(len(step['parameters']['pad_limits']),3)
        self.assertEqual(step['parameters']['after_scope'],'all_missing')
        self.assertIn('C23.2 to IC4.18 ≤ 1.700001 mm',step['summary'])
        self.assertTrue(step['requires_editor_approval'])
        for ambiguous in ('Keep R3 and R4 within 1.22 mm of C2.1', 'Keep R3.1 and R4.1 near C2.1',
                          rule.replace('R3.1','C2.1'), rule.replace('R3.1','R4.1'),
                          rule+' and keep C2.1 within 2 mm of R4.1',three.replace('Place','Place both')):
            self.assertIn('question',native_action.board_task(ambiguous))
        for bad in ('Do not '+rule, rule+' unless it changes power', rule+' then route this net',
                    rule+' and remove copper',rule.replace('and','or'),rule.replace('mm','mil'),
                    rule.replace('R3.1','R3.1 or C3.1'),rule.replace('1.22','1.2200001')):
            self.assertIsNone(native_action.board_task(bad),bad)
        self.assertIsNone(native.placement_check('Check placement: '+rule+' then route the board'))

    def test_multiple_pad_limits_preserve_endpoint_order_and_revision_intent(self):
        self.ctx['board_work']['footprint_mode'] = 'extend'
        def ask(text):
            return native.receive(self.ctx, text, native.TOOLS[native.PLACEMENT], {})
        start = 'Add new parts and keep C14.1 within 2.4 mm of U9.20'
        text = start + '; revise the maximum distance between U9.50 and C30.1 to 1.600001 mm'
        step = ask(text + ' then route open gaps')
        self.assertEqual(step['parameters'], dict(after_scope='all_missing', pad_limits=[
            dict(pad_limit=dict(a=['C14','1'], b=['U9','20'], max_nm=2400000), revise_limit=False),
            dict(pad_limit=dict(a=['U9','50'], b=['C30','1'], max_nm=1600001), revise_limit=True)]))
        self.assertIn('Revise U9.50 to C30.1 ≤ 1.600001 mm', step['summary'])
        for tail in (' and keep U9.20 within 3 mm of C14.1', ' and move R3', ' then route this net',
                     ' and keep C14 near U9', ' and preserve only some copper'):
            self.assertIsNone(ask(text + tail)['command'], tail)
        many = '; '.join(f'Keep C{i}.1 within 3mm of U9.{i}' for i in range(1,17))
        self.assertEqual(len(ask(many)['parameters']['pad_limits']), 16)
        self.assertIsNone(ask(many + '; keep C17.1 within 1 mm of U9.17')['command'])

    def test_one_placement_brief_requires_both_complete_clauses(self):
        self.ctx['board_work']['footprint_mode'] = 'extend'
        area = 'Use placement region -4, 9 to 12.05, 21 mm'
        pair = 'Revise the maximum distance between R12.2 and U1.3 to 1.999999 mm'
        route = ' then route the remaining connections'
        def answer(text):
            return native.receive(self.ctx, text, native.TOOLS[native.PLACEMENT], {})
        for text in (area + ' and ' + pair, pair + '; ' + area, pair + ', and ' + area):
            plan = answer(text + route)
            self.assertEqual(plan['parameters'], dict(region_nm=[-4000000,9000000,12050000,21000000],
                             pad_limit=dict(a=['R12','2'],b=['U1','3'],max_nm=1999999),
                             revise_limit=True, after_scope='all_missing'))
            self.assertEqual(plan['command'], 'Review footprints')
            self.assertTrue(plan['requires_editor_approval'])
            for note in ('(-4, 9) to (12.05, 21) mm', 'R12.2 to U1.3 ≤ 1.999999 mm',
                         'separate approval', 'no vias added', 'existing parts'):
                self.assertIn(note, plan['summary'])
        for text in ('Do not ' + area + ' and ' + pair, pair + ' or ' + area, area + ' and ' + area,
                     area + ' and ' + pair + ' and ' + pair, area + ' and ' + pair + ' unless locked',
                     area + ' and ' + pair.replace('R12', 'K12') + route, pair + ' and ' + area + ' then route this net'):
            with self.subTest(text=text):
                self.assertIsNone(answer(text)['command'])
        for text in (area + ' and place R12 near U1', pair + ' and ' + area.replace('12.05','-8')):
            self.assertEqual(set(native_action.board_task(text + route)), {'question'})

    def test_contextual_questions_keep_indicator_requirements_out_of_board_work(self):
        def reasons(contract):
            tool, = [t['function'] for t in contract['tools'] if t['function']['name']=='clarify_native_request']
            return tool['parameters']['properties']['reason']['enum']
        offered = self.ctx['offered']
        self.assertIn('current_limit', reasons(native.contract(offered, version=9)))
        current = native.contract(offered, version=native.EDITOR_CONTRACT_VERSION)
        self.assertNotIn('indicator', str(current).lower())
        self.assertEqual(reasons(current),['conflicting_requirements','selection','intent'])
        for reason in ('current_limit','supply_range','move'):
            with self.assertRaises(native.UnavailableOption):
                native.receive(self.ctx,'How wide?', 'clarify_native_request', dict(reason=reason))
        for op in (native.INDICATOR,native.RESISTOR_INFO):
            self.assertEqual(native.contract([op], version=9), native.contract([op], version=10))

    def test_inspection_compares_only_one_explicit_minimum_on_the_selected_net(self):
        for text, found in (('Do all the traces on the selected net meet a 290 um minimum?', '0 of 2'),
                            ('Any segments under 0.301 mm here?', '2 of 2')):
            answer = self.decide(native.NET_INFO,text,lambda:self.measurement)
            self.assertEqual(answer['status'],'answered')
            self.assertIn(found,answer['summary'])
            self.assertEqual(answer['requirements'],{})
            self.assertIsNone(answer['command'])
            self.assertFalse(answer['requires_editor_approval'])
            wrong = self.decide(native.GAP,text,lambda:self.measurement)
            self.assertIsNone(wrong['command'])
        for text in ('Any tracks under 200 um here on B.Cu?', 'Do not flag traces below 200 µm here.',
                     'Show traces under 290 um on /OTHER','Show tracks under 0.2 mm here then reroute them.',
                     'Show traces under 0.2 mm or 0.4 mm here','Any traces below 3 A here?',
                     'Are any tracks on this net under 0 mm?', 'Any segments under 0.301 here?'):
            result = self.decide(native.NET_INFO,text,lambda:self.fail('No scope to compare'))
            self.assertEqual(result['status'],'clarification')
            self.assertIsNone(result['command'])

    def test_fabrication_tool_is_versioned_and_has_no_delivery_parameters(self):
        old = [op for op in self.ctx['offered'] if op != native.FABRICATION_REVIEW]
        name = native.TOOLS[native.FABRICATION_REVIEW]
        self.assertEqual(native.contract(old, version=8), native.contract(old, version=9))
        with self.assertRaises(native.IntentError):
            native.contract(self.ctx['offered'], version=8)
        tools = native.contract(self.ctx['offered'], version=9)['tools']
        tool, = [item['function'] for item in tools if item['function']['name'] == name]
        self.assertEqual(tool['parameters'], dict(type='object', properties={}, required=[], additionalProperties=False))
        self.assertTrue(tool['strict'])
        command = native_action.FABRICATION_REVIEW_COMMAND
        for extra in ({'approved': True}, {'output_directory': '/somewhere'}, {'send_to': 'manufacturer'}):
            with self.subTest(extra=extra), self.assertRaises(native.IntentError):
                native.receive(self.ctx, command, name, extra)
        with self.assertRaises(native.IntentError):
            native.board_step(self.ctx, dict(operation=native.FABRICATION_REVIEW, approved=True))
        self.assertEqual(native_action.pcb_request_kind(command), native.FABRICATION_REVIEW)
        unsupported = native.board_step(dict(self.ctx, offered=old), native_action.board_task(command))
        self.assertEqual((unsupported['status'], unsupported['command']), ('unsupported', None))
        with self.assertRaises(native.IntentError):
            native.prepare(editor('pcb', native.FABRICATION_REVIEW), command)
        with self.assertRaises(native.IntentError):
            native.prepare(editor('schematic', native.FABRICATION_REVIEW), command)
        with self.assertRaises(native.IntentError):
            native.receive(editor('schematic'), command, name, {})

    def test_local_and_interpreted_fabrication_requests_propose_the_same_review(self):
        facts, _ = native._snapshot(self.ctx)
        for message in ('Review fabrication files', 'Could you please inspect the manufacturing package for this PCB?',
                        'Prepare the fabrication outputs for local review.',
                        'Can we review this saved PCB’s fabrication files?', 'I’d like to preview the fab package.',
                        'Show me the Gerbers, drill files and bill of materials.'):
            with self.subTest(message=message):
                task = native_action.board_task(message)
                self.assertEqual(task, {'operation': native.FABRICATION_REVIEW})
                ordinary = native.board_step(facts, task)
                decision = native.receive(self.ctx, message, native.TOOLS[native.FABRICATION_REVIEW], {})
                self.assertEqual(ordinary, {key:decision[key] for key in ordinary})
                self.assertEqual((ordinary['status'], ordinary['command'], ordinary['parameters']),
                                 ('proposed', 'Review fabrication files', {}))
                self.assertTrue(decision['requires_editor_approval'])

    def test_fabrication_review_cannot_be_chosen_for_other_or_conditional_work(self):
        name = native.TOOLS[native.FABRICATION_REVIEW]
        for message in ('Manufacture the board.', 'Review fabrication files and order ten boards.',
                        'Send the manufacturing package to a supplier.', 'Do not review fabrication files.',
                        'Review the fabrication files if DRC is clean.', 'Prepare the fabrication package and publish it.',
                        'Inspect the manufacturing package except its bill of materials.', 'Review fabrication files for a different PCB.',
                        'Could we see the files the board shop needs and send them?', 'Could we see the files the board shop needs if the board is ready?',
                        'Help me finish this board.', 'Use the working directory from the schematic.'):
            with self.subTest(message=message):
                task = native_action.board_task(message)
                self.assertNotEqual((task or {}).get('operation'), native.FABRICATION_REVIEW)
                result = native.receive(self.ctx, message, name, {})
                self.assertEqual((result['status'], result['command'], result['parameters']), ('clarification', None, {}))
        self.assertIsNone(native_action.board_task('Bridge the gap on /Gerbers with a 0.25 mm track.'))
        guided = native.receive(self.ctx, 'Could we see the files a board house would use?', native.TOOLS[native.BOARD_WORK],
                                {'purpose': 'suggest_next'})
        self.assertEqual(guided['parameters'], {'suggested_task': {'operation': native.FABRICATION_REVIEW}})
        self.assertEqual((guided['status'], guided['command']), ('answered', None))
        previous = native.receive(self.ctx, 'Route the remaining connections', native.TOOLS[native.AUTO_ROUTE],
                                  {'scope': 'all_missing'})['conversation']
        review = native.receive(self.ctx, 'Review fabrication files', name, {}, previous)
        self.assertEqual((review['status'], review['command'], review['requirements']),
                         ('clarification', None, previous['requirements']))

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
