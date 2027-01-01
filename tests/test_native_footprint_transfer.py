"""Pin the new transfer boundaries independently of GUI event delivery."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from autorouter import sexpr
from experiments.native_editor_v1 import footprint_transfer as transfer
from experiments.native_editor_v1 import installed_entry, pcb_label_validation as validation
from experiments.native_editor_v1 import schematic_check_worker as schematic


PART={'value':'10k','library':'Resistor_SMD:R_0603_1608Metric','path':'/aa','fields':{'Datasheet':'abc'},
      'pads':{'1':{'net':'SIG','function':'','type':'passive'},'2':{'net':'GND','function':'','type':'passive'}}}
BOARD='''(kicad_pcb (footprint "Resistor_SMD:R_0603_1608Metric" (uuid "11")
 (property "Reference" "R1") (property "Value" "10k") (property "Datasheet" "abc")
 (pad "1" smd rect (net "SIG") (pintype "passive")) (pad "2" smd rect (net "GND") (pintype "passive")))
 (segment (start 1 2)(end 1 3)(width 0.4)(layer "F.Cu")(net "SIG")(uuid "22")))'''


class FirstLayoutAreas(unittest.TestCase):
    def test_connected_pad_pair_never_guesses_a_net_or_renumbers_a_pad(self):
        request = transfer.native_action.connected_pad_request('Keep connected pads of R1 and R2 within 1 mm')
        pin = transfer.connected_pad_limit
        assignments = {'R1': {'1':'VCC','2':'R'}, 'R2': {'1':'VCC','2':'Q'}}
        self.assertEqual(pin(request, assignments)['pad_limit'],
                         dict(a=['R1','1'], b=['R2','1'], max_nm=1000000))
        for terminals in ({'1':'VCC', '2':'VCC'}, {'1':'VCC','2':'R'}, {'1':'vcc'}, {'A':'R'}, {}):
            row = pin(request, dict(assignments, R2=terminals))
            self.assertEqual(row.keys(), {'question'})
        self.assertIn('question', pin(request, dict(assignments, r1={'1':'U'})))

    def test_open_board_repeated_pad_or_tie_cannot_imply_one_pair(self):
        from tests.test_native_pcb_route_worker import series_board
        msg = 'Are the connected pads of U1 and R3 within 3 mm?'
        request = transfer.native_action.connected_pad_request(msg)
        raw = series_board()
        for changed in [raw.replace('(pad "2"', '(pad "1"', 1),
                        raw.replace('(property "Reference" "U1")','(property "Reference" "U1")(net_tie_pad_groups "1,2")'),
                        raw.replace('"J2"', '"U1"')]:
            self.assertNotEqual(changed, raw)
            with self.assertRaises(transfer.native_action.SelectionRefusal):
                transfer.check_connected_spacing(sexpr.parse(changed), request)

    def test_open_sheet_stock_numbering_is_literal_and_pins_the_exact_footprint(self):
        with tempfile.TemporaryDirectory() as folder:
            support = Path(folder).resolve()
            fp = support/'test.kicad_mod'
            def review(numbers, extra=''):
                pads = ' '.join(f'(pad "{n}" smd rect)' for n in numbers)
                fp.write_text(f'(footprint "test" {pads} {extra})')
                evidence = {}
                with patch.object(validation, 'shipped_library_resolver', return_value=(b'table',lambda lib:('R',fp))):
                    result = transfer.stock_pad_review({'R17':PART}, support, evidence)
                if result:
                    self.assertEqual(evidence[fp][1], hashlib.sha256(fp.read_bytes()).hexdigest())
                    self.assertIn(support/'template/fp-lib-table', evidence)
                return result
            title, details, targets = review(['2','1'])
            self.assertIn('numbers match', title)
            self.assertIn('manufacturer pinout', details)
            self.assertEqual(targets, [])
            title, details, targets = review(['1','02'])
            self.assertIn('no pad for pin 2',title)
            self.assertIn('no pin for pad 02',title)
            self.assertEqual(targets, [('R17','2')])
            title, details, targets = review(['1','2','3'])
            self.assertIn('no pin for pad 3',title)
            self.assertIn('spare pad',details)
            self.assertEqual(targets, [('R17','1'),('R17','2')])
            for numbers, extra in [(['1','2','1'],''), (['1','2'],'(pad "" np_thru_hole circle)'),
                                   (['2','3'],'(net_tie_pad_groups "2,3")'), (['1','click here'],'')]:
                self.assertIsNone(review(numbers,extra))
            with patch.object(validation, 'LIBRARY_SET_LIMIT', 8):
                self.assertIsNone(review(['1','2']))

    def test_shared_library_still_requires_matching_numbers_for_each_symbol(self):
        from experiments.native_editor_v1 import installed_worker
        with tempfile.TemporaryDirectory() as folder:
            support = Path(folder).resolve()
            fp = support/'R.kicad_mod'
            fp.write_text('(footprint "R" (pad "1" smd rect) (pad "2" smd rect))')
            mismatched = deepcopy(PART)
            mismatched['pads']['3'] = mismatched['pads'].pop('2')
            with patch.object(validation,'shipped_library_resolver',return_value=(b'table',lambda lib:('R',fp))):
                pins = {}
                with self.assertRaisesRegex(transfer.native_action.SelectionRefusal, 'R2') as issue:
                    transfer._layout_templates(support, {'R1':PART, 'R2':mismatched}, pins)
                self.assertIn('matching copper pad', installed_worker.refusal_message(issue.exception))
                self.assertEqual(pins[fp],hashlib.sha256(fp.read_bytes()).hexdigest())
                self.assertIn(support/'template/fp-lib-table',pins)

    def test_real_erc_decision_before_geometry_keeps_disabled_checks_and_exclusions(self):
        board = b'(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0"))'
        sources = {'Owned.kicad_sch':b'(kicad_sch)', 'Owned.kicad_pcb':board}
        def inspect(*args, source_erc, **kwargs):
            self.assertTrue(kwargs['for_layout'])
            row = dict(type='pin_not_connected', severity='error', description='Pin not connected', items=[])
            source_erc.update(ignored_checks=[dict(key='test',description='Disabled control')],
                              sheets=[dict(path='/',uuid_path='/',violations=[row,dict(row,excluded=True)])])
            return {'R1':PART}
        with patch.object(transfer,'read_parts',side_effect=inspect), patch.object(
                transfer,'_layout_templates',side_effect=self.fail):
            def check(raw):
                return transfer.first_layout_advice(Path('job'), sources, 'Owned.kicad_pcb', raw,
                                                    Path('/test/cli'), lambda:True, {})
            message, eligible = check(board)
            self.assertFalse(eligible)
            for item in ('1 error', '1 exclusion', '1 ERC check disabled', 'pin not connected', 'Schematic Editor'):
                self.assertIn(item, message)
            with self.assertRaisesRegex(ValueError, 'empty board'):
                check(board[:-1]+b'(segment))')

    def test_only_additions_use_the_old_board_as_fixed_geometry(self):
        board = sexpr.parse(BOARD)
        segment = sexpr.one(board,'segment')
        board.remove(segment)
        board.extend([['version','20260206'], sexpr.parse(
            '(gr_rect(start 5 8)(end 45 32)(layer "Edge.Cuts")(fill no))')])
        part = sexpr.one(board,'footprint')
        part.extend([['at','12','15','90'],['path','"/aa"'],['layer','"F.Cu"']])
        for i,pad in enumerate(sexpr.children(part,'pad')):
            pad.extend([['uuid',f'"pad{i}"'],['at',str(i),'0']])
        refs = {'R1':['1','2'],'R2':['1','2']}
        parts = {'R1':PART,'R2':dict(deepcopy(PART),path='/bb')}
        info = transfer.placement_input(board,refs)
        self.assertEqual(info,dict(mode='extend',pins=refs,kept=['R1'],outline=[5000000,8000000,45000000,32000000]))
        self.assertEqual(transfer.placement_input(board,{'R1':['1','2']})['mode'],'available')
        saved = sexpr.dump(board).encode()
        def check(tree, targets):
            rows, existing = transfer.census(tree,targets)
            transfer.admissible(rows,existing,board=tree,parts=targets)
            return transfer._existing_positions(saved,tree,existing)
        positions = check(board, parts)
        self.assertEqual(positions['R1']['2'], [12000000,14000000])
        self.assertEqual(saved,sexpr.dump(board).encode())
        self.assertEqual(check(board+[['title_block',['title','"Unrelated edit"']]],parts),positions)
        slot = sexpr.parse('(gr_rect(start 20 20)(end 25 28)(layer "Edge.Cuts")(fill no))')
        two = board+[slot]
        self.assertEqual(transfer._existing_positions(sexpr.dump(two).encode(),board[:1]+[slot]+board[1:],
                                                       {'R1':part}),positions)
        self.assertEqual(transfer.placement_input(board+[segment],refs)['mode'],'available')
        with self.assertRaisesRegex(ValueError,'edges differ'):
            transfer._existing_positions(sexpr.dump(board+[slot]).encode(),board,{'R1':part})
        legacy = sexpr.parse('(model "${KICAD9_3DMODEL_DIR}/part.step")')
        with self.assertRaisesRegex(ValueError,'legacy 3D'):
            check(board+[legacy],parts)
        for extra, reason in ((['gr_arc'],'without arcs'), (['group'],'grouped objects'),
                              (['gr_circle',['layer','"F.SilkS"']],'circles on F.SilkS'),
                              (['arc',['layer','"B.Cu"']],'curved tracks on B.Cu')):
            with self.assertRaisesRegex(ValueError,reason):
                check(board+[extra],parts)
        with self.assertRaises(ValueError):
            check(board+[['via']],parts)
        changed = deepcopy(parts)
        changed['R2']['pads']['1']['net']='NEW'
        with self.assertRaisesRegex(ValueError,'additional nets'):
            check(board,changed)
        # A new net may join added components, but two pins on one new part
        # cannot stand in for two owners. A retained assignment never moves.
        changed['R2']['pads']['2']['net']='NEW'
        with self.assertRaisesRegex(ValueError,'only R2'):
            check(board, changed)
        changed['R2']['pads']['2']['net']='GND'
        changed['R3']=dict(deepcopy(PART),path='/cc')
        changed['R3']['pads']['2']['net']='NEW'
        rows,kept=transfer.census(board,changed)
        self.assertEqual(transfer.admissible(rows,kept,board=board,parts=changed),['NEW'])
        self.assertEqual(transfer._new_connections(['NEW'],changed),'  NEW · R2.1, R3.2')
        self.assertEqual(check(board,changed),positions)
        changed['R1']=deepcopy(PART)
        changed['R1']['pads']['1']['net']='NEW'
        with self.assertRaisesRegex(ValueError,'differences'):
            check(board,changed)
        self.assertEqual(saved,sexpr.dump(board).encode())
        for before,after in [('(at 12 15','(at 11 15'),('"pad1"','"pad3"'),
                             ('smd rect','smd rect (size 3 3)'), ('(at 12 15','(locked yes)(at 12 15'),
                             ('"SIG"','"OTHER"'),('(path "/aa")',''),('(end 45 32)','(end 46 32)')]:
            with self.subTest(change=after), self.assertRaises(ValueError):
                check(sexpr.parse(saved.decode().replace(before,after)), parts)

    def test_extension_keeps_complete_registered_track_records_on_both_faces(self):
        board = sexpr.parse(BOARD)
        board.extend([['version','20260206'],sexpr.parse(
            '(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'),
            sexpr.parse('(gr_rect(start 0 0)(end 45 32)(layer "Edge.Cuts")(fill no))')])
        fp = sexpr.one(board,'footprint')
        fp.extend([['at','12','15'],['path','"/aa"'],['layer','"F.Cu"']])
        for i,pad in enumerate(sexpr.children(fp,'pad')):
            pad.append(['at',str(i),'0'])
        first = sexpr.one(board,'segment')
        sexpr.one(first,'uuid')[1] = '"dda0000c-42fc-4682-a308-fab621ad16bf"'
        back = sexpr.parse('(segment(start 3 4)(end 7 8)(width 0.25)(layer "B.Cu")(net "GND")'
                           '(locked yes)(uuid "edf2e064-2bba-4df5-905b-84d8d51f28ea"))')
        saved = sexpr.dump(board+[back])
        live = board[:1]+[back]+board[1:]
        def check(candidate):
            transfer._addition_bounds(candidate)
            return transfer._existing_positions(saved.encode(),candidate,{'R1':fp})
        self.assertEqual(check(live)['R1']['2'],[13000000,15000000])
        parts = {'R1':PART,'R2':dict(deepcopy(PART),path='/bb')}
        rows, existing = transfer.census(live,parts)
        transfer.admissible(rows,existing,board=live,parts=parts)
        orphan = deepcopy(live)
        sexpr.one(orphan[1],'net')[1] = '"OLD_NET"'
        with self.assertRaisesRegex(ValueError,'no matching net'):
            transfer.admissible(rows,existing,board=orphan,parts=parts)
        with self.assertRaisesRegex(ValueError,'Tracks'):
            check(board)
        with self.assertRaisesRegex(ValueError,'unique identity'):
            check(live+[first])
        for before,after in [('(width 0.25)','(width 0.24)'), ('(locked yes)','(locked no)'),
                             ('(net "SIG")','(net "GND")'), ('(start 3 4)','(start 4 5)'),
                             ('edf2e064','edf2e065'), ('(layer "B.Cu")','(layer "F.Cu")'),
                             ('(layer "B.Cu")','(layer "In1.Cu")'), ('(2 "B.Cu"', '(4 "In1.Cu" signal) (2 "B.Cu"')]:
            changed = saved.replace(before,after)
            self.assertNotEqual(saved,changed)
            with self.subTest(field=before), self.assertRaises(ValueError):
                check(sexpr.parse(changed))

        via = sexpr.parse('(via(at 3 4)(size 0.8)(drill 0.4)(layers "F.Cu" "B.Cu")(locked yes)'
                          '(net "GND")(uuid "194603b6-9251-46ca-bfa4-434a49bd55c3"))')
        live.append(via)
        saved = sexpr.dump(board+[via,back])
        self.assertEqual(check(live)['R1']['2'],[13000000,15000000])
        transfer.admissible(rows,existing,board=live,parts=parts)
        for before, after in [('drill 0.4','drill 0.401'),('size 0.8','size 0.85'),('at 3 4','at 3 4.01'),
                              ('194603b6','194603bd'),('locked yes','locked no'),('net "GND"','net "SIG"'),
                              ('"F.Cu" "B.Cu"','"In1.Cu" "B.Cu"'),('via ','via (free yes) ')]:
            with self.subTest(field=before), self.assertRaises(ValueError):
                check(sexpr.parse(saved.replace(before,after)))
        with self.assertRaisesRegex(ValueError,'Tracks'):
            check(live[:-1])
        original = saved
        saved = saved.replace('(2 "B.Cu"', '(4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu"')
        saved = saved.replace('(layer "B.Cu")','(layer "In1.Cu")')
        four = sexpr.parse(saved)
        self.assertEqual(check(four)['R1']['2'], [13000000,15000000])
        transfer.admissible(rows,existing,board=four,parts=parts)
        from autorouter.layer_policy import _physical_table, _two_copper_table, NONCOPPER
        self.assertEqual(len(_physical_table(four, NONCOPPER, four=True)), 4)
        with self.assertRaisesRegex(ValueError, 'two-layer'):
            _two_copper_table(four)
        for src, edit in [('(layer "In1.Cu")', '(layer "In2.Cu")'),
                          ('(4 "In1.Cu"', '(6 "In1.Cu"'), ('(drill 0.4)', '(drill 0.5)'),
                          ('(layer "In1.Cu")', '(layer "In3.Cu")')]:
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                check(sexpr.parse(saved.replace(src, edit)))
        saved = original
        sexpr.one(via,'net')[1]='"ORPHAN"'
        with self.assertRaisesRegex(ValueError,'via has no matching'):
            transfer.admissible(rows,existing,board=live,parts=parts)

    def test_back_silk_order_and_coordinate_zero_only(self):
        def part(first,second,y):
            return sexpr.parse(f'(footprint "A" (layer "B.Cu") (pad "2" smd rect(at 3 {y})) '
                               f'(fp_line (layer "B.SilkS")(uuid "{first}")(start {first} 2)) '
                               f'(fp_line (layer "B.SilkS")(uuid "{second}")(start {second} 2)))')
        saved,live = part(1,2,'-0.0'),part(2,1,'0')
        unchanged = deepcopy(saved)
        compare = transfer._retained_part
        self.assertEqual(compare(saved),compare(live))
        self.assertEqual(saved,unchanged)
        for changed in (part(2,2,'0'),part(1,2,'0.000001'),part(2,3,'0')):
            self.assertNotEqual(compare(saved),compare(changed))
        sexpr.one(live[-1],'start')[2]='3'
        self.assertNotEqual(compare(saved),compare(live))

    def test_original_areas_bind_authorization_and_exclude_pours_and_mixed_policies(self):
        original = b'''(kicad_pcb (zone (layer "F.Cu") (uuid "effed0e6-7f8a-4904-868e-dd328108cbc9")
            (keepout (tracks not_allowed) (vias allowed) (pads not_allowed)
                     (copperpour allowed) (footprints not_allowed))
            (polygon (pts (xy 3 4)(xy 7 5)(xy 5 9)))))'''
        board = sexpr.parse(original.decode())
        check = transfer._first_layout_areas
        self.assertEqual(check(original, board), 1)
        implied = original.replace(b'(polygon', b'(fill (thermal_gap 0.5)) (polygon')
        written = implied.replace(b'0.5)', b'0.5)(island_removal_mode 0)')
        captured = sexpr.parse(written.decode())
        untouched = deepcopy(captured)
        self.assertEqual(check(implied, captured), 1)
        self.assertEqual(captured, untouched)
        for change in (b'1', b'0)(island_removal_mode 0'):
            other = written.replace(b'mode 0', b'mode '+change)
            for saved in (implied, other):
                with self.assertRaises(ValueError):
                    check(saved,sexpr.parse(other.decode()))
        for saved, live in ((None, board), (original, ['kicad_pcb']), (b'(kicad_pcb)', board),
                            (original.replace(b'7 5', b'7 6'), board)):
            with self.assertRaisesRegex(ValueError, 'Save|differ'):
                check(saved, live)
        for old, new in ((b'tracks not_allowed', b'tracks allowed'), (b'pads not_allowed', b'pads allowed'),
                         (b'footprints not_allowed', b'footprints allowed'), (b'keepout', b'other'),
                         (b'F.Cu', b'In1.Cu'), (b'(polygon', b'(placement (enabled yes)) (polygon')):
            saved = original.replace(old, new)
            with self.subTest(old=old), self.assertRaises(ValueError):
                check(saved, sexpr.parse(saved.decode()))
        with self.assertRaises(ValueError):
            check(original[:-1]+original[11:], board+[board[1]])


class FirstBoardLabels(unittest.TestCase):
    def test_value_can_clear_two_staggered_obstacles_but_must_stay_near_its_owner(self):
        # Only the space beyond the two strips can fit the full label.
        # Rotate the fixture to exercise all four directions.
        unit = 100000
        def rect(x1, y1, x2, y2):
            return tuple(i*unit for i in (x1, y1, x2, y2))
        def turn(box):
            x,y,r,b = box
            return (-b,x,-y,r)
        owner = rect(40,40,60,60)
        first, second = rect(30,61,70,71), rect(30,80,70,85)
        target = rect(40,87,60,107)
        border = rect(38,38,62,130)
        peer = rect(40,111,60,121)
        far = rect(40,-100,60,-80)
        for _ in range(4):
            def locate(order, envelopes, start=owner):
                return transfer._value_position('A', start, border, envelopes, owner, order, 2*unit)
            for obstacles in ([first,second], [second,first]):
                self.assertEqual(locate(obstacles, {'A':owner})[1], target)
                self.assertIsNone(locate(obstacles, {'A':owner, 'B':peer}))
                self.assertIsNone(locate(obstacles, {'A':owner}, far))
            owner,first,second,target,border,peer,far = map(turn,(owner,first,second,target,border,peer,far))

    def values(self, first='2k 1%'):
        board = sexpr.parse(f'''(kicad_pcb
          (gr_rect (start 0 0) (end 30 20) (layer "Edge.Cuts") (uuid "edge"))
          (footprint "A" (uuid "new") (layer "F.Cu") (at 12 10 90)
            (property "Reference" "R1" (at 0 -2 90) (layer "F.SilkS") (uuid "field")
              (effects (font (size 1 1) (thickness 0.15))))
            (property "Value" "{first}" (at 0 2 90) (layer "F.Fab") (uuid "one")
              (effects (font (size 1 1) (thickness 0.15)))))
          (footprint "B" (uuid "other") (layer "F.Cu") (at 17 10)
            (property "Reference" "R2" (at 0 -2 0) (layer "F.SilkS") (uuid "b")
              (effects (font (size 1 1) (thickness 0.15))))
            (property "Value" "3k 5%" (at 0 2 0) (layer "F.Fab") (uuid "two")
              (effects (font (size 1 1) (thickness 0.15))))
            (pad "1" smd rect (uuid "pad"))))''')
        layout = dict(envelopes_nm=dict(R1=[11000000,9000000,13000000,11000000],
                                        R2=[16000000,9000000,18000000,11000000]))
        return board, layout, (0,0,30000000,20000000)

    def test_front_values_separate_after_silk_change_without_moving_anything_else(self):
        board, layout, outline = self.values()
        raw, _, _ = transfer._legend_alternative(board, self.new, self.report)
        shifted = sexpr.parse(raw.decode())
        for test in (board, shifted):
            before = deepcopy(test)
            moved, crowded = transfer._first_values(test, self.new, layout, outline)
            self.assertTrue(moved)
            self.assertFalse(crowded)
            self.assertEqual(transfer._first_values(test, self.new, layout, outline), ([], []))
            for i in (2, 3):
                value = sexpr.children(test[i], 'property')[1]
                at = sexpr.one(value, 'at')
                at[1:3] = sexpr.one(sexpr.children(before[i], 'property')[1], 'at')[1:3]
            self.assertEqual(test, before)

    def test_retain_unqualified_fields_and_existing_parts(self):
        for kind in ('inherited','group','via','locked','hide','diagonal','expression','custom'):
            with self.subTest(kind=kind):
                board, layout, outline = self.values()
                additions = self.new
                field = sexpr.children(board[2], 'property')[1]
                if kind == 'inherited':
                    additions = self.new[:1]
                elif kind in ('group','via'):
                    board.append([kind])
                elif kind in ('locked','hide'):
                    field.append([kind,'yes'])
                elif kind == 'diagonal':
                    sexpr.one(field,'at')[-1] = '45'
                elif kind == 'expression':
                    field[2] = '"${REFERENCE}"'
                else:
                    sexpr.one(sexpr.one(field,'effects'),'font').append(['face','"Custom"'])
                before = deepcopy(board)
                self.assertEqual(transfer._first_values(board, additions, layout, outline), ([], []))
                self.assertEqual(board, before)

    def test_crowded_field_is_reported_when_no_nearby_position_fits(self):
        board, layout, _ = self.values('VERY LONG LABEL')
        before = deepcopy(board)
        moved, crowded = transfer._first_values(board, self.new, layout, (10500000,8500000,18500000,11500000))
        self.assertFalse(moved)
        self.assertEqual(crowded, ['R1','R2'])
        self.assertEqual(board, before)

    def test_fit_a_new_reference_over_a_neighbour_pad_before_native_review(self):
        board = sexpr.parse('''(kicad_pcb
          (gr_rect (start 0 0) (end 30 20) (layer "Edge.Cuts") (uuid "edge"))
          (footprint "A" (uuid "new") (layer "F.Cu") (at 12 10 90)
            (property "Reference" "R1" (at 0 -2 90) (layer "F.SilkS") (uuid "a")
              (effects (font (size 1 1) (thickness 0.15))))
            (fp_line (start -1 -1) (end 1 1) (layer "F.SilkS") (stroke (width 0.12))))
          (footprint "B" (uuid "other") (layer "F.Cu") (at 9 10)
            (property "Reference" "R2" (at 0 -2 0) (layer "F.SilkS") (uuid "b")
              (effects (font (size 1 1) (thickness 0.15))))))''')
        placement = dict(envelopes_nm=dict(R1=[11000000,9000000,13000000,11000000],
                                           R2=[8000000,9000000,10000000,11000000]),
                         pads_nm={'R1':{'1':[12000000,10000000]},'R2':{'1':[9900000,10000000]}})
        def fit(additions):
            return transfer._first_references(board,additions,placement,0)
        original = deepcopy(board)
        field = sexpr.one(board[2],'property')
        self.assertFalse(fit(self.new[:1]))
        for restriction in (['locked','yes'], ['hide','yes']):
            field.append(restriction)
            self.assertFalse(fit(self.new))
            field.pop()
        self.assertEqual(board,original)
        self.assertEqual(len(fit(self.new)),1)
        self.assertFalse(fit(self.new))
        at = sexpr.one(field,'at')
        self.assertGreater(float(at[2]),0)
        at[1:3] = ['0','-2']
        self.assertEqual(board,original)

        # The neighbour's pad centre is now outside the text. Its package
        # still overlaps the printed reference by 1 mm.
        placement['pads_nm']['R2']['1'][0] = 8500000
        for copper in ('segment', 'arc', 'via'):
            board.append([copper])
            self.assertFalse(fit(self.new))
            board.pop()
        self.assertFalse(fit(self.new[:1]))
        self.assertEqual(board, original)
        moved, = fit(self.new)
        self.assertTrue(moved.startswith('R1 at '))
        self.assertFalse(fit(self.new))
        self.assertEqual(board[-1], original[-1])
        at[1:3] = ['0','-2']
        self.assertEqual(board, original)
        # At x=9 the boxes just touch. Do not move the label on that evidence.
        placement['envelopes_nm']['R2'][2] = 9000000
        self.assertFalse(fit(self.new))
        self.assertEqual(board, original)

    def test_reference_pair_is_resolved_once_in_rotated_board_coordinates(self):
        board = sexpr.parse('''(kicad_pcb
          (gr_rect (start 0 0) (end 30 20) (layer "Edge.Cuts") (uuid "edge"))
          (footprint "A" (uuid "new") (layer "F.Cu") (at 12 10 90)
            (property "Reference" "R1" (at 0 -2 90) (layer "F.SilkS") (uuid "a")
              (effects (font (size 1 1) (thickness 0.15))))
            (fp_line (start -1 -1) (end 1 1) (layer "F.SilkS") (stroke (width 0.12))))
          (footprint "B" (uuid "other") (layer "F.Cu") (at 8 10 -90)
            (property "Reference" "R2" (at 0 -2 270) (layer "F.SilkS") (uuid "b")
              (effects (font (size 1 1) (thickness 0.15))))))''')
        issue = dict(type='silk_overlap',severity='warning',items=[dict(uuid='a'),dict(uuid='b')])
        envelopes = dict(R1=[11000000,9000000,13000000,11000000],R2=[7000000,9000000,9000000,11000000])
        def trial():
            return transfer._legend_alternative(board,self.new,dict(self.report,violations=[issue]),
                                                 envelopes=envelopes,silk_rule=0.2)
        raw, moves, resolved = trial()
        self.assertEqual(resolved,[issue])
        self.assertEqual(len(moves),1)
        result = sexpr.parse(raw.decode())
        at = sexpr.one(sexpr.one(result[2],'property'),'at')
        self.assertEqual(at[3],'90')
        self.assertGreater(float(at[2]),0)
        at[1:3] = ['0','-2']
        self.assertEqual(board,result)
        issue['excluded']=True
        self.assertIsNone(trial())

    def setUp(self):
        self.board = sexpr.parse('''(kicad_pcb
          (footprint "A" (uuid "new") (at 20 30 90) (layer "F.Cu")
            (property "Reference" "R1" (uuid "field") (at 0 -1 90) (layer "F.SilkS")
             (effects (font (size 1 1)))))
          (footprint "B" (uuid "other") (pad "1" smd rect (uuid "pad"))))''')
        self.issue = dict(type='silk_over_copper', severity='warning', items=[dict(uuid='field'), dict(uuid='pad')])
        self.report = dict(warnings=1, font_diagnostics=[], violations=[self.issue])
        self.new = [dict(uuid='new'), dict(uuid='other')]

    def test_correct_cardinal_offset_and_only_field_change(self):
        before = deepcopy(self.board)
        data, changes, issues = transfer._legend_alternative(self.board, self.new, self.report)
        self.assertEqual(issues, [self.issue])
        self.assertEqual(changes, ['R1 at (21, 30) mm'])
        self.assertEqual(before, self.board)
        sexpr.one(sexpr.one(before[1], 'property'), 'at')[2] = '1'
        self.assertEqual(sexpr.parse(data.decode()), before)

    def test_existing_locked_hidden_custom_ambiguous_and_excluded(self):
        def check():
            self.assertIsNone(transfer._legend_alternative(self.board, self.new, self.report))
        for row in (['hide','yes'], ['locked','yes']):
            field = sexpr.one(self.board[1], 'property')
            field.append(row)
            check()
            field.pop()
        self.board.append(['group'])
        check()
        self.board.pop()
        self.new.pop()
        check()
        self.new.append(dict(uuid='other'))
        self.issue['excluded'] = True
        check()
        self.issue['excluded'] = False
        self.issue['items'].append(dict(uuid='another'))
        check()
        self.issue['items'].pop()
        font = sexpr.one(sexpr.one(sexpr.one(self.board[1], 'property'), 'effects'), 'font')
        font.append(['face', '"custom"'])
        check()

    def test_initial_legends_need_identified_geometry_and_an_unoccupied_position(self):
        board = sexpr.parse('''(kicad_pcb
            (gr_rect (start 0 0) (end 20 20) (layer "Edge.Cuts") (uuid "edge"))
            (footprint "Fixture" (uuid "new") (layer "F.Cu") (at 10 3)
             (property "Reference" "X73" (at 0 -3) (layer "F.SilkS") (uuid "field")
              (effects (font (size 1 1) (thickness 0.15))))
             (fp_line (start -1 -1) (end 1 1) (layer "F.SilkS") (uuid "outline")
              (stroke (width 0.10) (type solid)))))''')
        field = sexpr.one(board[2], 'property')
        before = deepcopy(board)
        body = {'X73': [9000000, 2000000, 11000000, 4000000]}
        def trial(kind, obj, boxes=body, rule=0.2):
            issue = dict(type=kind, severity='warning', items=[dict(uuid='field'), dict(uuid=obj)])
            return transfer._legend_alternative(board, [dict(uuid='new')], dict(self.report, violations=[issue]),
                                                envelopes=boxes, silk_rule=rule)
        for kind, obj in [('silk_edge_clearance','edge'), ('silk_overlap','outline')]:
            candidate, offsets, removed = trial(kind, obj)
            changed = sexpr.parse(candidate.decode())
            self.assertEqual(len(offsets), 1)
            self.assertEqual(removed[0]['type'], kind)
            at = sexpr.one(sexpr.one(changed[2], 'property'), 'at')
            self.assertNotEqual(at, sexpr.one(field, 'at'))
            at[1:3] = ['0','-3']
            self.assertEqual(before, changed)
            self.assertIsNone(trial(kind, 'foreign'))
            for rule in (None, False, -0.2, 0.10000000000000002):
                self.assertIsNone(trial(kind, obj, rule=rule))
            # A pin-one tick is too small to establish where the package ends.
            large = {'X73': [6000000, 0, 14000000, 7000000]}
            full, _, _ = trial(kind, obj, large)
            proposed = sexpr.one(sexpr.one(sexpr.parse(full.decode())[2], 'property'), 'at')
            x, y = (sexpr.coordinate_units(v, 10**6) for v in proposed[1:3])
            self.assertTrue(abs(x) >= 4000000+200000+1575000 or y >= 4000000+200000+1000000)
            self.assertIsNone(trial(kind, obj, dict(body, R5=[0, 0, 20000000, 20000000])))
        self.assertEqual(before, board)
        field.append(['locked','yes'])
        self.assertIsNone(trial('silk_edge_clearance', 'edge'))

    def test_only_targeted_warnings_can_disappear(self):
        first = dict(tool_sha256='A', shipped_libraries_sha256={'symbol': 'x'},
                     candidate=dict(normalized=dict(self.report, opens=7)))
        fixed = dict(tool_sha256='A', shipped_libraries_sha256={'symbol': 'x', 'footprint':'y'},
                     source=dict(normalized=dict(self.report, warnings=0, violations=[], opens=7)))
        self.assertTrue(transfer._legend_improved(first, fixed, [self.issue]))
        fixed['source']['normalized']['opens'] = 6
        self.assertFalse(transfer._legend_improved(first, fixed, [self.issue]))
        fixed['source']['normalized']['opens'] = 7
        for key, val in [('tool_sha256', 'B'), ('shipped_libraries_sha256', {'symbol':'changed'})]:
            with self.assertRaisesRegex(ValueError, 'source checks changed'):
                transfer._legend_improved(first, {**fixed, key: val}, [self.issue])


class Transfer(unittest.TestCase):
    def test_flagged_pin_read_preserves_annotations_without_advising_an_edit(self):
        for kind in ('text','text_box'):
            raw = f'''(kicad_sch(version 20260306)(generator "eeschema")(generator_version "10.0")
                (uuid "12000000-0000-4000-8000-000000000001")
                ({kind} "Example note")
                (symbol(lib_id "power:PWR_FLAG")(uuid "12000000-0000-4000-8000-000000000002")))'''.encode()
            with self.assertRaisesRegex(transfer.native_action.SelectionRefusal, 'text annotations') as caught:
                transfer.layout_parts(raw,Path('Project.kicad_sch'))
            self.assertNotIn('resistor',str(caught.exception))

    def test_flagged_outputs_need_power_evidence_erc_and_a_complete_stock_sheet(self):
        # A matching flag name alone never admits a physical project.
        raw = b'(kicad_sch (symbol (lib_id "power:PWR_FLAG")))'
        files = {'Board.kicad_sch':raw}
        def checked(**kwargs):
            return transfer.read_parts(Path('unused'),files,'Board.kicad_pcb',None,lambda: True,
                                       output_board=BOARD.encode(),**kwargs)
        self.assertTrue(transfer.has_power_flags(raw))
        self.assertFalse(transfer.has_power_flags(b'(kicad_sch (text "power:PWR_FLAG"))'))
        with self.assertRaisesRegex(ValueError,'electrical check'):
            checked(evidence_pins={})
        with self.assertRaisesRegex(ValueError,'power library'):
            checked(source_erc={})
        with self.assertRaises(ValueError):
            checked(source_erc={}, evidence_pins={})
        with self.assertRaisesRegex(ValueError,'Board review'):
            checked(source_erc={}, evidence_pins={}, for_layout=True)

    def test_flagged_layout_preserves_assembly_exclusions_sheet_and_pin_function(self):
        board = sexpr.parse(BOARD)
        fp = sexpr.one(board,'footprint')
        fp.append(['path','"/aa"'])
        parts = dict(R1=dict(PART,sheet='Board.kicad_sch'))
        raw = b'''(kicad_sch (uuid "root")
          (symbol (lib_id "Device:R") (unit 1) (in_bom yes) (on_board yes) (in_pos_files yes) (dnp no)
            (property "Reference" "R1") (property "Value" "10k")
            (property "Footprint" "Resistor_SMD:R_0603_1608Metric")
            (instances (project "Board" (path "/root" (reference "R1") (unit 1))))))'''
        transfer.check_flagged_layout(board,raw,parts)
        for flag in (b'in_bom',b'in_pos_files'):
            with self.assertRaises(ValueError):
                transfer.check_flagged_layout(board,raw.replace(flag+b' yes',flag+b' no'),parts)
        fp.append(['sheetfile','"Other.kicad_sch"'])
        with self.assertRaisesRegex(ValueError,'sheet linked'):
            transfer.check_flagged_layout(board,raw,parts)
        fp.pop()
        sexpr.children(fp,'pad')[0].append(['pinfunction','"wrong"'])
        with self.assertRaisesRegex(ValueError,'pin label'):
            transfer.check_flagged_layout(board,raw,parts)

    def test_router_census_requires_the_exact_set_of_verified_locators(self):
        board=sexpr.parse(BOARD)
        fp=sexpr.one(board,'footprint')
        fp.append(['path','"/aa"'])
        hole=sexpr.parse('(pad "" np_thru_hole circle (at 3 4)(size 1 1)(drill 1)(layers "*.Cu" "*.Mask")(uuid "33"))')
        fp.append(hole)
        parts={'R1':PART}
        self.assertTrue(transfer.census(board,parts)[0]['net_changes'])
        changes,_=transfer.census(board,parts,routing_locators={'33'})
        self.assertFalse(any(changes[k] for k in transfer.CATEGORIES))
        with self.assertRaises(ValueError):
            transfer.census(board,parts,routing_locators={'34'})
        hole.append(['net','"SIG"'])
        with self.assertRaises(ValueError):
            transfer.census(board,parts,routing_locators={'33'})

    def test_all_distances_remeasured_from_actual_pad_coordinates(self):
        pads = {'IC1': {'1': [0, 0], '2': [100, 101]},
                'C1': {'1': [3000000, 4000000]}, 'C2': {'2': [101, 103]}}
        limits = [dict(a=['IC1','1'], b=['C1','1'], max_nm=5000000),
                  dict(a=['IC1','2'], b=['C2','2'], max_nm=3)]
        planned = [5000000**2, 5]
        result = transfer._measured_limits(limits, planned, pads)
        self.assertEqual(len(result), 2)
        self.assertIn('5.000 mm apart', result[0])
        self.assertIn('IC1.2 to C2.2 · 0.000002 mm apart', result[1])
        for gap in (1842500, 1867500):
            rows = transfer._measured_limits(limits[:1], [gap**2], dict(pads, C1={'1':[gap, 0]}))
            self.assertIn(f'{gap / 1000000:.4f} mm apart', rows[0])
        for wrong in (planned[:1], planned[::-1]):
            with self.assertRaises(ValueError):
                transfer._measured_limits(limits, wrong, pads)
        limits[1]['max_nm'] = 2
        with self.assertRaisesRegex(ValueError, 'exceeds the limit'):
            transfer._measured_limits(limits, planned, pads)
        limits[1]['max_nm'] = 3
        pads['C2']['2'][0] += 1
        with self.assertRaisesRegex(ValueError, 'differs from the plan'):
            transfer._measured_limits(limits, planned, pads)
        del pads['C2']
        with self.assertRaisesRegex(ValueError, 'missing'):
            transfer._measured_limits(limits, planned, pads)

    def test_inspection_links_siblings_only_with_confirmed_pin_ownership(self):
        part = dict(PART, sheet='Pair.kicad_sch', read_units={'A': dict(path='/aa', pins={'1'}),
                                      'B': dict(path='/bb', pins={'2'})})
        board = BOARD.replace('(uuid "11")', '''(uuid "11") (path "/bb")
            (units (unit (name "A") (pins "1")) (unit (name "B") (pins "2")))''').replace(
            '(kicad_pcb ', '(kicad_pcb (version 20260206) ')
        def check(raw):
            return schematic._saved_pad_review(raw.encode(), {'R1': part})[0]
        self.assertIn('2 pad assignments match', check(board))
        transfer._check_output_packages(sexpr.parse(board), {'R1': part})
        for extra in ('(sheetfile "Other.kicad_sch")', '(sheetname "/Other/")'):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError,'sheet linked to R1'):
                changed = board.replace('(path "/bb")', '(path "/bb")' + extra)
                transfer._check_output_packages(sexpr.parse(changed), {'R1':part})
        for before, after in [('"/bb"', '"/cc"'), ('(net "SIG")', '(net "GND")'),
                              ('(pins "2")', '(pins "1")'), ('10k', '1k'),
                              ('(pintype "passive")', '(pintype "input")'),
                              ('(net "SIG")', '(net "SIG")(pinfunction "unrelated")')]:
            with self.subTest(after=after), self.assertRaises(ValueError):
                transfer._check_output_packages(sexpr.parse(board.replace(before, after)), {'R1': part})
        self.assertEqual(part['path'], '/aa')
        self.assertTrue(transfer.census(sexpr.parse(board), {'R1': part})[0]['associations'])
        self.assertIn('difference', check(board.replace('"/bb"', '"/cc"')))
        for old, new in [('(name "B")', '(name "A")'), ('(pins "2")', '(pins "1")'),
                         ('(pins "2")', '(pins "2" "2")'), ('10k', '1k'),
                         ('(unit (name "A") (pins "1"))', '')]:
            with self.subTest(new=new):
                self.assertIn('unavailable', check(board.replace(old, new)))
        self.assertIn('unit B', schematic._pin_answer(('R1', '2'), {'R1': part}, False)[0])
        part['read_units']['A']['pins'].add('2')
        self.assertIn('Check the unit', schematic._pin_answer(('R1', '2'), {'R1': part}, False)[0])

    def test_three_unit_read_proves_uuid_library_and_section_sets_and_stays_read_only(self):
        # Synthetic exporter rows. A sibling can precede either other sibling.
        ids = ['1' * 8 + '-1111-4111-8111-' + str(n)*12 for n in (1, 2, 3)]
        part = dict(alias=False, lib_id='Demo:Pair', ids=[], names=[], footprint='Demo:Pack',
                    definition=dict(pins={'1','5','8'}, units={1:{'1'}, 2:{'5'}, 3:{'8'}}),
                    units={i:dict(uuid=u) for i,u in enumerate(ids, 1)})
        rows = '''(export (version "E") (design (source "Pair.kicad_sch") (tool "Eeschema 10.0.8")
             (sheet (number "1")(name "/")(tstamps "/")))
             (components (comp (ref "U7") (footprint "Demo:Pack") (value "Pair") (fields)
              (tstamps "sibling1" "sibling2" "primary") (sheetpath (names "/")(tstamps "/"))
              (libsource (lib "Demo")(part "Pair"))
              (units (unit (name "A")(pins (pin (num "1"))))
                     (unit (name "B")(pins (pin (num "5"))))
                     (unit (name "C")(pins (pin (num "8")))))))
             (groups)(variants)(libparts)(libraries)
             (nets (net (code "1")(name "channel")(class "Default")
                   (node (ref "U7")(pin "1"))(node (ref "U7")(pin "5")))
                   (net (code "2")(name "rail")(class "Default")(node (ref "U7")(pin "8")))))'''
        def read(raw, enabled=True):
            data = raw.replace('sibling1', ids[1]).replace('sibling2', ids[2]).replace('primary', ids[0])
            return transfer.observations(data.encode(), Path('Pair.kicad_sch'), {'U7':part},
                    [dict(ids=[], names=[])], electrical_read=enabled)['U7']
        self.assertEqual(read(rows)['read_units']['C']['pins'], {'8'})
        self.assertEqual(read(rows.replace('sibling1" "sibling2', 'sibling2" "sibling1')), read(rows))
        with self.assertRaises(ValueError):
            read(rows, False)
        for old, new in [('sibling1', 'primary'), ('sibling2" "primary', 'primary" "sibling2'),
                         ('(num "1")', '(num "5")'), ('(part "Pair")','(part "Other")'),
                         ('(name "C")','(name "B")'), ('(pin "8")', '(pin "1")')]:
            with self.subTest(new=new), self.assertRaises(ValueError):
                read(rows.replace(old,new))

    def test_split_output_hint_checks_live_pads_sibling_value_and_flags(self):
        from unittest.mock import patch
        part = dict(alias=False, ids=[], footprint='Demo:Pack',
                    definition=dict(pins={'1','2'}, units={1:{'1'}, 2:{'2'}}),
                    units={1:dict(uuid='aa'), 2:dict(uuid='bb')})
        symbols = ''.join(f'''(symbol (lib_id "Demo:Pair")(unit {i})(uuid "{uid}")
              (property "Reference" "U7")(property "Value" "Pair")(property "Footprint" "Demo:Pack")
              (in_bom yes)(on_board yes)(dnp no)
              (instances(project "Pair"(path "/root"(reference "U7")(unit {i})))))'''
                          for i,uid in enumerate(('aa','bb'),1))
        sheet = f'(kicad_sch(uuid "root"){symbols})'.encode()
        board = '''(kicad_pcb (footprint "Demo:Pack"(path "/bb")(property "Reference" "U7")
                 (property "Value" "Pair")(attr smd)(pad "1" smd rect)(pad "2" smd rect)
                 (units(unit(name "A")(pins "1"))(unit(name "B")(pins "2")))))'''
        def hint(raw):
            return transfer.package_review_hint(sexpr.parse(raw), Path('Pair.kicad_sch'), sheet)
        with patch.object(transfer,'_output_packages',return_value=([],{'U7':part},set())):
            self.assertTrue(hint(board)[0],hint(board))
            self.assertTrue(hint(board.replace('/bb','/aa'))[0])
            for old,new in [('/bb','/cc'), ('(pins "1")','(pins "2")'), ('"Pair"','"A"'),
                            ('(attr smd)','(sheetfile "Other.kicad_sch")'), ('(attr smd)','(sheetname "/Other/")'),
                            ('(attr smd)','(attr smd dnp)'), ('pad "2"','pad "1"'),
                            ('(pad "2" smd rect)',''), ('Demo:Pack','Demo:Other')]:
                with self.subTest(new=new):
                    self.assertFalse(hint(board.replace(old,new))[0])
            part['alias'] = True
            self.assertFalse(hint(board)[0])

    def test_electrical_view_keeps_multiunit_and_power_flags_out_of_transfer(self):
        from autorouter import schematic_hierarchy as hierarchy
        from experiments.native_editor_v1 import schematic_indicator as si
        definition = '''(symbol "Test:Pair"
            (symbol "Pair_1_1" (pin output line (number "1")))
            (symbol "Pair_2_1" (pin output line (number "7")))
            (symbol "Pair_3_1" (pin power_in line (number "8"))))'''
        inspect = lambda raw: hierarchy._definition(sexpr.parse(raw), electrical_read=True)
        self.assertEqual(inspect(definition)['units'][3], {'8'})
        with self.assertRaises(ValueError):
            hierarchy._definition(sexpr.parse(definition))
        with self.assertRaises(ValueError):
            inspect(definition.replace('"8"', '"7"'))
        flag = '''(symbol "power:PWR_FLAG" (power global)
            (property "Reference" "#FLG") (property "Value" "PWR_FLAG") (property "Footprint" "")
            (symbol "PWR_FLAG_0_0" (pin power_out line (at 0 0 90) (length 0) (name "~") (number "1")))
            (symbol "PWR_FLAG_0_1" (polyline)))'''
        def flags(raw, enabled=True):
            return si._global_power_definitions({'power:PWR_FLAG':sexpr.parse(raw)}, electrical_read=enabled)
        self.assertEqual(flags(flag), {'power:PWR_FLAG'})
        with self.assertRaises(ValueError):
            flags(flag, False)
        for old, new in [('power_out', 'power_in'), ('length 0', 'length 2'), ('#FLG', '#PWR')]:
            with self.assertRaises(ValueError):
                flags(flag.replace(old, new))

    def test_flat_package_reader_holds_unstaged_sheets_and_variants_before_native_work(self):
        from unittest.mock import patch
        path = Path(__file__).resolve().parents[1]/'examples/owned-placement-routing/source/owned-placement-ordinary.kicad_sch'
        raw = path.read_bytes()
        with patch.object(schematic,'signed_tools',side_effect=self.fail) as native:
            for item in ('(sheet (property "Sheetfile" "../other.kicad_sch"))',
                         '(variants)', '(variant "other")', '(rule_area)', '(symbol (variant "alias"))'):
                tree = sexpr.parse(raw.decode())
                tree.append(sexpr.parse(item))
                inputs = {path.name: sexpr.dump(tree).encode()}
                name = path.with_suffix('.kicad_pcb').name
                with self.subTest(item=item), self.assertRaises(ValueError):
                    transfer.read_parts(path.parent,inputs,name,None,lambda: True,source_erc={},inspect_pad=True,
                                        evidence_pins={})
                with self.subTest(item=item), self.assertRaises(ValueError):
                    transfer.inspect_alignment(path.parent,inputs,name,[],None,lambda: True,{})
            native.assert_not_called()

    def test_single_unit_pin_membership_is_checked_even_when_the_part_is_not_split(self):
        part = dict(PART,sheet='demo.kicad_sch')
        def verify(units):
            board = BOARD.replace('(uuid "11")', '(uuid "11") (path "/aa") ' + units)
            transfer._check_output_packages(sexpr.parse(board),{'R1':part})
        verify('')
        verify('(units (unit (name "A")(pins "2" "1")))')
        for pins in ('"1" "2" "2"', '"2"', '"1" "99"'):
            with self.subTest(pins=pins), self.assertRaises(ValueError):
                verify(f'(units (unit (name "A")(pins {pins})))')

    def test_read_only_sheet_reports_saved_assignments_without_claiming_copper_is_connected(self):
        board = BOARD.replace('(uuid "11")', '(uuid "11") (path "/aa")').replace(
            '(kicad_pcb ', '(kicad_pcb (version 20260206) ')
        def compare(raw):
            return schematic._saved_pad_review(raw.encode(), {'R1': PART})
        self.assertEqual(schematic._saved_pad_review(None, {'R1': PART}), ('', '', False))
        summary, scope, differs = compare(board)
        self.assertFalse(differs)
        self.assertIn('2 pad assignments match', summary)
        self.assertIn('excludes unsaved PCB edits', scope)
        old = board.replace('"10k"', '"20k"')
        markings = {}
        summary, details, _ = schematic._saved_pad_review(old.encode(), {'R1':PART}, saved_values=markings)
        self.assertEqual(markings, {'R1':'20k'})
        self.assertIn("R1 · PCB '20k' → sheet '10k'", summary)
        self.assertIn('before updating', details)
        for broken in (old.replace('/aa','/bad'),old.replace('GND','wrong'),old.replace('20k','${R9}')):
            markings = {}
            summary, _, _ = schematic._saved_pad_review(broken.encode(), {'R1':PART}, saved_values=markings)
            self.assertEqual(markings, {})
            self.assertNotIn("PCB '20k'",summary)
        for old, new, expected in (
                ('"GND"', '"WRONG"', 'PCB WRONG → schematic GND'),
                ('(path "/aa")', '(path "/other")', 'Different symbol link · R1'),
                ('(pad "2"', '(pad "8"', 'R1 pin 2: PCB pad missing'),
                ('(pad "2"', '(pad "1"', None),
                ('(net "GND")', '(net "X" "GND")', None),
                ('(version 20260206)', '', None)):
            with self.subTest(new=new):
                result, details, differs = compare(board.replace(old, new))
                self.assertEqual(differs, expected is not None)
                self.assertNotIn('assignments match', result)
                if expected is None:
                    self.assertEqual(result, schematic._FULL_COMPARISON_HELD)
                    self.assertIn('footprint links and pad numbers', details)
                else:
                    self.assertIn(expected, details)

    def test_compare_physical_groups_without_assuming_copper_or_approval(self):
        board = BOARD.replace('(uuid "11")', '(uuid "11") (path "/aa")').replace(
            '(kicad_pcb ', '(kicad_pcb (version 20260206) ')

        def inspect(raw, part=PART):
            notes = []
            result = schematic._saved_pad_review(raw.encode(), {'R1': part}, assignment_notes=notes)
            self.assertIn('excludes unsaved PCB edits', result[1])
            return result, '\n'.join(notes)

        self.assertFalse(inspect(board)[1])
        renamed = board.replace('"SIG"', '"SIGNAL"')
        message, text = inspect(renamed)
        self.assertTrue(message[2])
        self.assertIn('same physical pins', text)
        self.assertIn('PCB SIGNAL → schematic SIG', message[1])
        _, text = inspect(board.replace('"GND"', '"SIG"'))
        self.assertIn('Saved PCB · R1.1', text)
        self.assertIn('Open sheet · no other physical pin', text)
        joined = deepcopy(PART)
        joined['pads']['2']['net'] = 'SIG'
        _, text = inspect(board, joined)
        self.assertIn('Open sheet · R1.1', text)
        self.assertIn('Saved PCB · no other physical pin', text)
        for a, b in (('(net "GND")', ''), ('"/aa"', '"/elsewhere"'),
                     ('(pad "2"', '(pad "3"'), ('R_0603', 'R_1206')):
            result, notes = inspect(renamed.replace(a, b))
            self.assertTrue(result[2])
            self.assertFalse(notes)
        self.assertNotIn('pin groups', schematic._saved_pad_review(
            board.replace('"GND"', '"SIG"').encode(), {'R1': PART})[1])

    def test_selected_pad_compares_the_live_marking_with_its_own_saved_symbol(self):
        from tests.test_native_pcb_route_worker import uid
        footprint, first, second, symbol = [uid(n) for n in (21,22,23,24)]
        body = f'''(kicad_pcb (footprint "Resistor_SMD:R_0603_1608Metric"
          (uuid "{footprint}") (path "/{symbol}") (property "Reference" "R1") (property "Value" "5K1")
          (pad "1" smd rect (uuid "{first}") (net "VDD") (pintype "passive"))
          (pad "2" smd rect (uuid "{second}") (net "/SIG") (pintype "passive"))))'''
        native = dict(PART, sheet='Practice.kicad_sch', path='/'+symbol, value='4K7',
                      pads={'1':dict(type='passive', function='', net='VDD'),
                            '2':dict(type='passive', function='', net='/SIG')})
        def read(text=body, pad=first, net='VDD'):
            return transfer.compare_selected_pad(sexpr.parse(text), {'R1':native}, pad, net)
        result = read()
        self.assertEqual((result['number'],result['footprint_id'],result['symbol_path']), ('1',footprint,'/'+symbol))
        self.assertEqual((result['pcb']['value'],result['schematic']['value']), ('5K1','4K7'))
        self.assertEqual(result['pcb']['net'], result['schematic']['net'])
        self.assertEqual(read(pad=second, net='/SIG')['schematic']['net'], '/SIG')
        self.assertEqual(read(body.replace('"VDD"', '"OTHER"'), net='OTHER')['schematic']['net'], 'VDD')
        self.assertEqual(read(body.replace('"passive"', '"input"'))['pcb']['electrical_type'], 'input')
        for text in (body.replace('/'+symbol,'/'+uid(28)), body.replace(second,first),
                     body.replace('(pad "2"', '(pad "1"'), body.replace(footprint,second),
                     body[:-1] + '(footprint "Other" (property "Reference" "r1")))',
                     body[:-1] + f'(footprint "Other" (property "Reference" "R2") (path "/{symbol}")))'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                read(text)
        with self.assertRaises(ValueError):
            read(pad=first, net='/SIG')
        for tag in ('(sheetfile "Other.kicad_sch")', '(sheetname "/Other/")'):
            with self.subTest(tag=tag), self.assertRaisesRegex(ValueError, 'different schematic sheet'):
                read(body.replace('(path ', tag + ' (path '))
        self.assertNotIn('command', result)

    def test_saved_pad_resolves_its_section_without_relinking_or_value_authority(self):
        from tests.test_native_pcb_route_worker import uid
        a,b,first,second,owner = (uid(i) for i in range(21,26))
        fields = '(property "Reference" "U7")(property "Value" "Pair")'
        symbols = ''.join(f'''(symbol(lib_id "Demo:Pair")(unit {i})(uuid "{sid}")
            {fields}(property "Footprint" "Demo:Pack")(on_board yes)(in_bom yes)(dnp no)
            (instances(project "Pair"(path "/root"(reference "U7")(unit {i})))))'''
            for i,sid in enumerate((a,b),1))
        pcb = f'''(kicad_pcb(footprint "Demo:Pack"(uuid "{owner}")(path "/{b}"){fields}
            (units(unit(name "A")(pins "1"))(unit(name "B")(pins "2")))
            (pad "1" smd rect(uuid "{first}")(net "GND")(pintype "passive"))
            (pad "2" smd rect(uuid "{second}")(net "SIG")(pintype "passive"))))'''
        parts = dict(U7=dict(value='Pair',library='Demo:Pack',fields={},sheet='Pair.kicad_sch',path='/'+a,
            pads={'1':dict(type='passive',function='',net='GND'), '2':dict(type='passive',function='',net='SIG')},
            read_units={'A':dict(path='/'+a,pins={'1'}),'B':dict(path='/'+b,pins={'2'})}))
        def read(live=pcb, saved=pcb, pad=first, net='GND'):
            files={'Pair.kicad_sch': f'(kicad_sch(uuid "root"){symbols})'.encode(), 'Pair.kicad_pcb': saved.encode()}
            return transfer.inspect_saved_pad(sexpr.parse(live),parts,pad,net,files,'Pair.kicad_pcb')
        checked = read()
        self.assertEqual((checked['section'],checked['section_path'],checked['symbol_path']), (1,'/'+a,'/'+b))
        self.assertNotIn('value_correction',checked)
        self.assertEqual(read(pad=second,net='SIG')['section'],2)
        self.assertEqual(parts['U7']['path'],'/'+a)
        self.assertEqual(read(pcb.replace('(kicad_pcb','(kicad_pcb(title_block(title "draft"))')),checked)
        for old,new in [(b,a),(b,uid(29)),('GND','OTHER'),('SIG','OTHER'),('(pins "1")','(pins "2")'),
                        (owner,uid(30)),(first,uid(31))]:
            for side in ('live','saved'):
                with self.subTest(new=new,side=side), self.assertRaises(ValueError):
                    read(**{side:pcb.replace(old,new)})

    def test_inspection_rejects_an_embedded_symbol_missing_from_its_shipped_library(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            stock = root/'SharedSupport'
            (stock/'template').mkdir(parents=True)
            (stock/'symbols').mkdir()
            table = b'(sym_lib_table (lib (name "Devices")(uri "${KICAD10_SYMBOL_DIR}/Devices.kicad_sym")))'
            (stock/'template/sym-lib-table').write_bytes(table)
            (stock/'symbols/Devices.kicad_sym').write_text('(kicad_symbol_lib (symbol "AnotherPart"))')
            with patch.object(transfer, 'sheet_parts', return_value=([], {'R1': {'lib_id': 'Devices:R'}}, set())), \
                    patch.object(schematic, 'signed_tools', return_value={}), \
                    patch.dict(validation.TABLES, {'sym-lib-table': hashlib.sha256(table).hexdigest()}), \
                    patch.object(schematic, '_native') as exporter:
                with self.assertRaises(validation.UnresolvedStockSymbol):
                    transfer.read_parts(root/'check', {'Board.kicad_sch': b'captured'}, 'Board.kicad_pcb',
                                        root/'MacOS/kicad-cli', lambda: True, source_erc={}, evidence_pins={})
                exporter.assert_not_called()

    def test_reporting_inherited_erc_keeps_every_finding_and_cannot_approve_a_sheet_edit(self):
        finding = dict(severity='error', type='power_pin_not_driven', description='Undriven supply', items=[])
        report = dict(sheets=[dict(path='/', uuid_path='/root', violations=[finding, dict(finding, excluded=True)])],
                      ignored_checks=[dict(key='footprint_filter', description='Footprint filter')])
        counts, display = schematic.describe_erc(report)
        self.assertEqual(counts, dict(error=1, warning=0, exclusion=1))
        self.assertIn('1 ERC check disabled', display['summary'])
        self.assertIn('Excluded error', display['details'])
        self.assertEqual(display['details'].count('Undriven supply'), 2)
        with self.assertRaises(schematic.ActiveErcErrors):
            schematic._findings(dict(erc=report, graph={}, terminals=0))

    def test_relink_preserves_other_work_and_reports_every_category(self):
        tree=sexpr.parse(BOARD);original=deepcopy(tree)
        rows,old=transfer.census(tree,{'R1':PART})
        transfer.admissible(rows,old)
        after=transfer.association_candidate(tree,rows)
        self.assertEqual(tree,original)
        self.assertEqual(rows['associations'],[dict(reference='R1',uuid='11',before='',path='/aa')])
        self.assertEqual(transfer.single(sexpr.one(after,'footprint'),'path'),'/aa')
        after[1].remove(sexpr.one(after[1],'path'))
        self.assertEqual(after,original)
        self.assertIn('Remove footprints (0)',transfer.summary(rows))

    def test_real_conflicts_refuse_without_discarding_the_reason(self):
        for old,new,section in [('"SIG"','"OTHER"','net_changes'),('"abc"','"different"','properties'),
                                ('"10k"','"9k"','properties'),('R_0603_1608Metric','R_0805','substitutions'),
                                ('"R1"','"R2"','removals'),('"passive"','"output"','properties')]:
            with self.subTest(section=section,old=old):
                rows,existing=transfer.census(sexpr.parse(BOARD.replace(old,new,1)),{'R1':PART})
                self.assertTrue(rows[section])
                with self.assertRaises(ValueError):transfer.admissible(rows,existing)
        tree=sexpr.parse(BOARD);tree[1].append(['path','"/different"'])
        rows,existing=transfer.census(tree,{'R1':PART})
        with self.assertRaisesRegex(ValueError,'different schematic symbol'):transfer.admissible(rows,existing)

    def test_history_is_inert_and_draft_survives(self):
        row=dict(request='Why is R1 here?',context='You',body='Earlier answer',title='Checked',details='Two pads')
        clean=dict(draft='Follow up about C1',history=[row],requirements=dict(min_mv=4750,max_mv=5250,max_ua=1800))
        self.assertEqual(transfer.checked_context(clean),clean)
        for wrong in [dict(clean,approval=True),dict(clean,history=[dict(row,action='apply')]),
                      dict(clean,requirements={'cost_limit':1}),dict(clean,requirements=dict(min_mv=5250,max_mv=4750,max_ua=1800))]:
            with self.assertRaises(ValueError):transfer.checked_context(wrong)

    def test_new_instances_retain_exact_fields_from_their_own_stock_template(self):
        template = sexpr.parse('(footprint "lib" (property "KiLib_Generator" "maker") (property "Value" "library"))')
        expected = transfer.library_part(PART, template)
        self.assertEqual(expected['value'], '10k')
        self.assertEqual(expected['fields'], {'Datasheet': 'abc', 'KiLib_Generator': 'maker'})
        board = sexpr.parse(BOARD)
        footprint = sexpr.one(board, 'footprint')
        footprint.append(['property','"KiLib_Generator"','"maker"'])
        rows, _ = transfer.census(board, {'R1': expected})
        self.assertFalse(rows['properties'] or rows['retained_labels'])
        footprint[-1][-1] = '"another"'
        rows, _ = transfer.census(board, {'R1': expected})
        self.assertTrue(rows['properties'])
        footprint.append(['property','"unreviewed"','"other"'])
        self.assertTrue(transfer.census(board, {'R1': expected})[0]['retained_labels'])

    def test_first_board_preserves_notices_and_refuses_an_uncovered_dependency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve();sheet=root/'T.kicad_sch';source=installed_entry.blank_project(sheet,b'{"meta":{},"schematic":{}}')
            for name,raw in source.items():(root/name).write_bytes(raw)
            (root/'LICENSE.md').write_bytes(b'owned notice')
            self.assertEqual(transfer.original_notices(sheet,source),{'LICENSE.md':b'owned notice'})
            (root/'custom.pretty').mkdir()
            with self.assertRaisesRegex(ValueError,'custom.pretty'):transfer.original_notices(sheet,source)

    def test_source_absent_footprint_does_not_relax_candidate_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp).resolve();origin=folder/'footprint-origin.json'
            self.assertFalse(transfer.origin_current(folder,'1'*64))
            self.assertTrue(transfer.origin_current(folder))
            origin.write_text('{}')
            self.assertFalse(transfer.origin_current(folder,'1'*64))
        # Missing object rows are legitimate only for declared source parts on an empty board.
        report={'$schema':'https://schemas.kicad.org/drc.v1.json','source':'B.kicad_pcb',
                'date':'2026-12-05T12:00:00','kicad_version':'10.0.8','coordinate_units':'mm',
                'included_severities':['error','warning','exclusion'],'ignored_checks':[],
                'violations':[],'unconnected_items':[],
                'schematic_parity':[dict(type='missing_footprint',description='Missing footprint R1 (10k)',severity='error',items=[])]}
        raw=json.dumps(report).encode()
        with self.assertRaises(ValueError):validation._normalized(raw,'B.kicad_pcb')
        with self.assertRaises(ValueError):validation._normalized(raw,'B.kicad_pcb',missing_footprints=('Missing footprint R2 (10k)',))
        checked=validation._normalized(raw,'B.kicad_pcb',missing_footprints=('Missing footprint R1 (10k)',))
        self.assertEqual(checked['schematic_parity'],report['schematic_parity'])


class SavedResistorValue(unittest.TestCase):
    """The comparison stays readable when the appearance or either terminal is uncertain."""

    def setUp(self):
        from tests.test_native_schematic_indicator import BLANK, DOC, candidate
        from tests.test_native_pcb_route_worker import uid
        self.sheet = DOC
        sheet = sexpr.parse(candidate(BLANK)[0].decode())
        symbol, = (fp for fp in sexpr.children(sheet, 'symbol') if transfer.single(fp, 'lib_id') == 'Device:R')
        next(row for row in sexpr.children(symbol, 'property') if row[1] == '"Value"')[2] = '"4K7"'
        # The generator specifies an actual orderable resistor and notes.
        # Preserve that mismatched case and use a plain part for positive reads.
        self.specified = sexpr.dump(sheet).encode()
        for row in sexpr.children(symbol, 'property'):
            if row[1] not in ('"Reference"', '"Value"', '"Footprint"'):
                symbol.remove(row)
        for note in sexpr.children(sheet, 'text'):
            sheet.remove(note)
        self.raw_sheet = sexpr.dump(sheet).encode()
        self.first, self.second, self.field, self.fp = map(uid, (20,21,22,23))
        path = '/' + transfer.single(symbol, 'uuid')
        self.assignment = transfer.fields._properties(symbol)['Footprint']
        self.body = f'''(kicad_pcb (version 20260206) (layers (35 "F.Fab" user))
          (footprint "{self.assignment}" (layer "F.Cu") (uuid "{self.fp}") (attr smd)
            (path "{path}") (sheetfile "{self.sheet.name}") (sheetname "/")
            (property "Reference" "R1")
            (property "Value" "5K1" (at 0 1.43 90) (layer "F.Fab") (uuid "{self.field}")
                (effects (font (size 1 1) (thickness 0.15))))
            (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu") (uuid "{self.first}") (net "VDD") (pintype "passive"))
            (pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu") (uuid "{self.second}") (net "/SIG") (pintype "passive"))))'''
        self.native = {'R1':dict(sheet=self.sheet.name,path=path,library=self.assignment,value='4K7',fields={},
                        pads={'1':dict(net='VDD',type='passive',function=''),'2':dict(net='/SIG',type='passive',function='')})}

    def read(self, *, selected='1', original=None, live=None, sheet=None, native=None, extra=None, errors=2, disabled=None):
        observations = self.native if native is None else native
        board = sexpr.parse(self.body if live is None else live)
        source_name = self.sheet.with_suffix('.kicad_pcb').name
        source = {source_name: (self.body if original is None else original).encode(),
                  self.sheet.name: self.raw_sheet if sheet is None else sheet, **(extra or {})}
        pad, net = (self.first,'VDD') if selected == '1' else (self.second,'/SIG')
        result = transfer.compare_selected_pad(board, observations, pad, net)
        result.update(schema='copperpath.pad-schematic/1', errors=errors, warnings=0, exclusions=0,
                      disabled_erc=disabled if disabled is not None else ['simulation_model_issue'], erc_details='Observed stock findings')
        ordinary = deepcopy(result)
        transfer.qualify_passive_value(result, board, observations, source, source_name)
        return ordinary, result

    def test_generic_resistor_cannot_inherit_a_stale_rating_or_sourcing_field(self):
        self.assertIn(b'Manufacturer Part Number', self.specified)
        self.assertEqual(*self.read(sheet=self.specified))
        incomplete = deepcopy(self.native)
        del incomplete['R1']['fields']
        self.assertEqual(*self.read(native=incomplete))
        for key in ('Manufacturer Part Number', 'BOM-code', 'Power rating', 'MPN', 'tolerance', 'part'):
            issued = self.body.replace('(attr smd)', f'(attr smd) (property "{key}" "old")')
            for kw in ({'original':issued}, {'live':issued}, {'live':issued,'original':issued}):
                with self.subTest(key=key,side=list(kw)):
                    self.assertEqual(*self.read(**kw))
            observed = deepcopy(self.native)
            observed['R1']['fields'] = {key:'selected'}
            self.assertEqual(*self.read(native=observed))
            placed = sexpr.parse(self.raw_sheet.decode())
            symbol, = [s for s in sexpr.children(placed, 'symbol') if transfer.single(s,'lib_id') == 'Device:R']
            symbol.append(['property', '"'+key+'"','"selected"'])
            self.assertEqual(*self.read(sheet=sexpr.dump(placed).encode()))
        for key in ('dnp','on_board','in_bom'):
            placed = sexpr.parse(self.raw_sheet.decode())
            symbol, = [s for s in sexpr.children(placed, 'symbol') if transfer.single(s,'lib_id') == 'Device:R']
            sexpr.one(symbol,key)[1] = 'yes' if key == 'dnp' else 'no'
            self.assertEqual(*self.read(sheet=sexpr.dump(placed).encode()))

    def test_value_candidate_keeps_native_layout_comments_and_other_identical_markings(self):
        from experiments.native_editor_v1.pcb_label_action import passive_value_candidate
        _, reading = self.read()
        raw = self.body.replace('(attr smd)', '; standalone comment "5K1"\n\t(attr smd)').replace(
            '(attr smd)', '(attr smd) (property "Other" "5K1")')
        candidate = passive_value_candidate(raw.encode(), reading)
        self.assertEqual(candidate, raw.replace('(property "Value" "5K1"', '(property "Value" "4K7"').encode())
        self.assertEqual(candidate.count(b'\n'), raw.count('\n'))

    def test_printed_tolerance_needs_exact_markings_and_complete_board_agreement(self):
        from experiments.native_editor_v1.pcb_label_action import passive_value_candidate
        self.assertTrue(transfer.one_percent_pair('5K1 1%', '4K7 1%'))
        for new in ('4700 1%', '4K7', '4K7 2%', '4K7 1% ', '4.7k 1%', '0R 1%', '5k1 1%', '4K7 1%\n', None):
            self.assertFalse(transfer.one_percent_pair('5K1 1%', new))
        old = self.body.replace('"5K1"', '"5K1 1%"')
        saved = self.raw_sheet.replace(b'"4K7"', b'"4K7 1%"')
        observed = deepcopy(self.native)
        observed['R1']['value'] = '4K7 1%'
        # The test board omits two other footprints. Even a valid literal
        # and two matching pads are insufficient for this new edit scope.
        original, result = self.read(original=old,live=old,sheet=saved,native=observed,errors=0)
        self.assertEqual(original, result)
        _, proposal = self.read()
        proposal['pcb']['value'] = '5K1 1%'
        proposal['schematic']['value'] = '4K7 1%'
        self.assertEqual(passive_value_candidate(old.encode(),proposal),old.replace('"5K1 1%"','"4K7 1%"').encode())
        for new in ('4K7','4K7 5%','4K7 1% apply'):
            proposal['schematic']['value'] = new
            with self.assertRaises(ValueError):
                passive_value_candidate(old.encode(),proposal)

    def test_selected_value_changes_one_literal_and_requires_the_original_marking(self):
        import json
        from experiments.native_editor_v1 import schematic_indicator as op
        tree = sexpr.parse(self.raw_sheet.decode())
        symbol, = (part for part in sexpr.children(tree, 'symbol') if transfer.single(part,'lib_id') == 'Device:R')
        selection = op.object_id(tree) + '@' + op.sha(json.dumps([op.object_id(symbol)]).encode())
        command = 'Change R1 from 4K7 to 2k2'
        def review(raw=self.raw_sheet, message=command, target=selection):
            return op.resistor_revision(raw, self.sheet, message, target)
        after, change = review()
        self.assertEqual(after, self.raw_sheet.replace(b'"4K7"', b'"2k2"'))
        self.assertEqual((change['old_ohms'],change['new_ohms']), ('4700','2200'))
        value, = (row for row in sexpr.children(symbol, 'property') if row[1] == '"Value"')
        value.remove(sexpr.one(value, 'effects'))
        default = sexpr.dump(tree).encode()
        self.assertEqual(review(default)[0], default.replace(b'"4K7"', b'"2k2"'))
        with self.assertRaisesRegex(ValueError, "no unit"):
            review(self.raw_sheet.replace(b'"4K7"',b'"4700"'), 'Change R1 from 4700 to 2k2')
        for before, new, expected in (('4.7k','2.2k','2200'), ('4K7','1M2','1200000'), ('4K7','R10',None)):
            if expected:
                self.assertEqual(review(self.raw_sheet.replace(b'4K7', before.encode()),
                    f'Set R1 from {before} to {new}')[1]['new_ohms'], expected)
            else:
                with self.assertRaises(ValueError):
                    review(message=f'Set R1 from {before} to {new}')
        for text in ['Do not ' + command, command + ' if approved', command.replace('4K7','4k7'),
                     command.replace('R1','R2'), *(command.replace('2k2', v) for v in
                        ('0R','2m2','220','5.1k','4k7','4K7','1e3','2K2 1%'))]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                review(message=text)
        with self.assertRaises(ValueError):
            review(target=selection+'x')
        for raw in (self.specified, self.raw_sheet.replace(b'"4K7"', b'"4K7" (hide yes)'),
                    self.raw_sheet.replace(b'(dnp no)', b'(dnp yes)')):
            with self.assertRaises(ValueError):
                review(raw)

    def test_passive_value_requires_a_consistent_package_and_clean_sheet_for_added_sizes(self):
        for body, supported in [('0402_1005Metric',True), ('0805_2012Metric',True), ('1206_3216Metric',True),
                                ('0805_1608Metric',False), ('0402_1005Metric_Pad0.72x0.64mm_HandSolder',False)]:
            package = 'Resistor_SMD:R_' + body
            pcb = self.body.replace(self.assignment, package)
            sheet = self.raw_sheet.replace(self.assignment.encode(), package.encode())
            native = {'R1':dict(self.native['R1'], library=package)}
            def compare(errors, raw=sheet, disabled=None):
                return self.read(original=pcb, live=pcb, sheet=raw, native=native, errors=errors, disabled=disabled)
            with self.subTest(body=body):
                self.assertEqual('value_correction' in compare(0)[1], supported)
                self.assertEqual(*compare(1))
                for key in ('lib_symbol_issues', 'lib_symbol_mismatch'):
                    self.assertEqual(*compare(0, disabled=[key]))
                self.assertEqual(*compare(0, self.raw_sheet))
                issued = self.specified.replace(self.assignment.encode(), package.encode())
                self.assertEqual(*compare(0, issued))

    def test_both_selected_pads_identify_one_visible_field_and_keep_the_original_reading(self):
        expected = dict(library_id='Device:R', field_id=self.field,
                        pads=[dict(number='1',id=self.first,net='VDD'),dict(number='2',id=self.second,net='/SIG')])
        for selected in ('1','2'):
            ordinary, result = self.read(selected=selected, live=self.body[:-1]+' (title_block (title "keep this draft")))')
            self.assertEqual(result, dict(ordinary, schema='copperpath.pad-schematic/2', value_correction=expected))

    def test_ambiguous_value_artwork_or_changed_second_terminal_preserve_an_ordinary_comparison(self):
        for pattern, replacement in (
                ('(net "/SIG")','(net "/OTHER")'), ('(at 1 0)','(at 1.01 0)'),
                ('(pintype "passive"))))','(pintype "input"))))'), (self.second,self.field),
                ('(attr smd)','(attr smd dnp)'), ('(attr smd)','(attr smd)(locked yes)'),
                ('(attr smd)','(attr smd)(variant "assembly")'), ('(attr smd)','(attr smd)(fp_text value "5K1")'),
                ('(at 0 1.43 90)','(at 0 1.43 90)(hide yes)'), ('(layer "F.Fab")','(layer "F.SilkS")'),
                ('(font (size 1 1)', '(font (face "arbitrary") (size 1 1)'),
                ('(attr smd)','(attr smd)(fp_text user "${VALUE}" (layer "F.SilkS"))'),
                ('(attr smd)','(attr smd)(fp_text user "@{expression}" (layer "F.SilkS"))')):
            with self.subTest(replacement=replacement):
                self.assertIn(pattern, self.body)
                self.assertEqual(*self.read(live=self.body.replace(pattern,replacement)))
        for original in (self.body.replace(self.field,self.first), self.body.replace('5K1','3K3'),
                         self.body.replace('"/SIG"','"OTHER"'), self.body.replace('"5K1"','"4K7"')):
            with self.subTest(original=original[-100:]):
                self.assertEqual(*self.read(original=original))

    def test_indirect_printed_value_keeps_the_ordinary_read_for_saved_and_live_boards(self):
        # KiCad retains the brace spelling on save, converts legacy %V when reading
        # footprint text, and decodes numeric string escapes before resolving variables.
        for text in ('{dollar}{VALUE}', '{dollar}{brace}VALUE}', 'part %V',
                     r'\x24{VALUE}', r'\044{VALUE}', r'%\x56', r'@\1731+2}'):
            item = f'(fp_text user "{text}" (layer "F.SilkS"))'
            changed = self.body.replace('(attr smd)', '(attr smd)' + item)
            for source in ('original','live'):
                with self.subTest(text=text, source=source):
                    self.assertEqual(*self.read(**{source:changed}))
        literal = '(fp_text user "R1 5% {bar} V_{DD}" (layer "F.SilkS"))'
        checked = self.body.replace('(attr smd)', '(attr smd)' + literal)
        self.assertEqual(self.read(original=checked,live=checked)[1]['schema'], 'copperpath.pad-schematic/2')

    def test_changed_or_unreadable_saved_symbol_is_still_a_read(self):
        for pattern, replacement in ((b'(lib_id "Device:R")',b'(lib_id "Device:R")(lib_name "Device:R")'),
                                     (b'"4K7"',b'"2K7"'), (b'(pin passive line',b'(pin input line')):
            with self.subTest(replacement=replacement):
                self.assertIn(pattern,self.raw_sheet)
                self.assertEqual(*self.read(sheet=self.raw_sheet.replace(pattern,replacement)))
        native = deepcopy(self.native)
        native['R1']['pads']['2']['function'] = 'secondary'
        self.assertEqual(*self.read(native=native))
        for mark in ('5K1', '${VALUE}', '4K7 Ω', '400.00k'):
            native = deepcopy(self.native)
            native['R1']['value'] = mark
            self.assertEqual(*self.read(native=native, sheet=self.raw_sheet.replace(b'"4K7"', json.dumps(mark).encode())))
        self.assertEqual(*self.read(extra={'sym-lib-table':b'private project declaration'}))
