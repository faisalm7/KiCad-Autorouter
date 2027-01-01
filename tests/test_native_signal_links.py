"""A snapshot is a pin census. It must never confer edit or electrical authority."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from autorouter import sexpr as sx
from experiments.native_editor_v1 import signal_links as links


def uid(n):
    return f'00000000-0000-4000-8000-{n:012}'


def footprint(n, net, shared=''):
    second = f'(pad "1" (net "{shared}") (uuid "{uid(n+300)}"))' if shared else ''
    return (f'(footprint "Demo:Land" (uuid "{uid(n+100)}") (property "Reference" "U{n}") '
            f'(path "/{uid(n)}")(sheetname "/")(sheetfile "A.kicad_sch") '
            f'(pad "1" (net "{net}") (uuid "{uid(n+200)}")){second})')


class SignalLinks(unittest.TestCase):
    def test_saved_width_recovery_follows_one_verified_net_only_on_a_miss(self):
        import json
        from unittest.mock import patch
        from experiments.native_editor_v1 import pcb_route_worker as route
        from tests.test_native_pcb_route_worker import line
        board = ('(kicad_pcb ' + line(5,(2,3),(3,3),width='0.2') + line(6,(3,3),(4,3)) +
                 f'(footprint "Package:One"(at 2 3)(layer "F.Cu")(pad "1" smd rect (at 0 0)'
                 f'(layers "F.Cu")(net "/signal")(uuid "{uid(7)}"))))')
        def review(value, text=board):
            project = json.dumps(dict(board=dict(design_settings=dict(rules=dict(min_track_width=value)))))
            return links._saved_width_review(sx.parse(text),project,lambda:False)
        with patch.object(route,'inspect_net',wraps=route.inspect_net) as follow:
            title, facts = review(.2)
            self.assertFalse(title)
            self.assertIn('0 of 2', str(facts))
            follow.assert_not_called()
            title, facts = review(.25)
            self.assertIn('0.2 mm is below the 0.25 mm',title)
            self.assertIn('/signal · 1 of 2 sections',str(facts))
            follow.assert_called_once()
        title, facts = review(.25, board.replace('(at 2 3)','(at 2 3 61)'))
        self.assertIn('below',title)
        self.assertNotIn('One affected net',str(facts))
        self.assertIn('no positive minimum',str(review(0)))
        self.assertIn('Min · 0.2 mm',str(review(0)))
        self.assertIn('No minimum comparison',str(review(0)))
        with self.assertRaises(ValueError):
            route.board_widths(sx.parse(board),None,lambda:False)
        for v in (None,-2, 0.0000001, True, '0.35'):
            self.assertIn('unavailable',str(review(v)))
        self.assertIn('no drawn tracks',str(review(.25,'(kicad_pcb)')))
        self.assertIn('Could not measure',str(review(.2,board.replace('(width 0.2)','(width -1)'))))

    def test_combined_review_keeps_both_alerts_at_the_pane_limit(self):
        alert = 'Check the supply pins'
        width = 'Track below minimum'
        full = ['a'*640]*49 + ['b'*639]
        long = alert + ' ·'*356
        for title, rows, issue in [(long,['A'],width), (alert,full,width), (long,full,width), (alert,full,'')]:
            brief, facts = links._merge_opening(title,rows,issue,['Width details'*9])
            self.assertIn(alert,brief)
            self.assertIn(issue,brief+' '.join(facts))
            self.assertLessEqual(len(brief.encode()),1100)
            self.assertLessEqual(sum(len(s.encode()) for s in facts),32000)
            if rows != full or title == alert:
                self.assertEqual(facts[-len(rows):],rows)

    def test_first_checks_replan_parts_without_borrowing_an_unverified_power_result(self):
        from unittest.mock import patch
        board = sx.parse('(kicad_pcb)')
        root = Path('main.kicad_sch')
        source = {root.name:b'(kicad_sch)'}
        locations=[]
        def review(current=lambda:None):
            return links.first_checks(dict(assembly=True,sheets=1),source,root,b'bad export',board,board,
                                      None,locations,current,lambda:False)
        with patch.object(links,'order_review',return_value=('Assembly mismatch',['Check C2'])) as parts:
            summary, rows=review()
            self.assertIn('review incomplete',summary)
            self.assertIn('Check C2',rows)
            self.assertIn('Saved track width limit unavailable',str(rows))
            self.assertFalse(locations)
            parts.assert_called_once()
            with self.assertRaisesRegex(ValueError,'stale'):
                review(lambda: (_ for _ in ()).throw(ValueError('stale')))
            parts.assert_called_once()

    def test_missing_part_ranges_preserve_exact_labels_and_gaps(self):
        names = ['R09','R08','R2','R3','R1','R4','R6','R7','R8','R9','R10','r11']
        self.assertEqual(list(links._ordering_gaps('Missing', names)),
                         ['Missing · R1, R2, R3, R4, R6–R10, R08, R09, r11'])
        rows = list(links._ordering_gaps('Gap', [f'D{i}' for i in range(1, 74)]))
        self.assertEqual(rows, ['Gap · D1–D73'])
        sparse = [f'X{2*i}' for i in range(40)] + [f'Z{i}' for i in range(5)]
        self.assertTrue(list(links._ordering_gaps('Gap', sparse))[-1].startswith('5 more.'))

    def test_optional_highlight_never_substitutes_unmeasured_copper(self):
        pairs = [dict(a=['D9','1'], b=['J1','1']), dict(a=['R8','2'], b=['J1','3'])]
        def shapes(y, face='F.Cu', *, origin=0, width=200000):
            pts = {'D9':{'1':(0,0)}, 'R8':{'2':(0,y)}, 'J1':{'1':(2000000,0),'3':(2000000,y)}}
            a = [('F.Cu',(0,0),(2000000,0),200000)]
            b = [(face,(origin,y),(2000000,y),width)]
            return links._comparison_locations(pairs,(a,b),pts)
        self.assertEqual(len(shapes(200001)),2)
        self.assertFalse(shapes(200000))  # contact despite separate centrelines
        self.assertFalse(shapes(200001,width=200001))  # half-unit uncertainty
        self.assertFalse(shapes(600000,face='B.Cu'))
        self.assertFalse(shapes(600000,origin=1))
        self.assertFalse(shapes(900000001))

    def test_two_route_difference_cancels_only_identical_rounding_uncertainty(self):
        from tests.test_native_pcb_route_worker import series_board, line
        from experiments.native_editor_v1.component_review import length_pm
        paths = [dict(a=['U1','1'], b=['R3','1']), dict(a=['U1','2'], b=['R4','2'])]
        raw = series_board()
        # Equal 45-degree bends, despite opposite traversal. No display rounding in the verdict.
        for n,y,name in ((3,0,'"/signal"'), (4,4,'"B"')):
            turns = line(2*n+30,(0,y),(1,y+1),name) + line(2*n+31,(1,y+1),(2,y),name)
            raw = raw.replace(line(n,(0,y),(2,y),name), turns)
        board = sx.parse(raw)
        self.assertIn('Within limit', links.compare_paths(board, paths, 0)[1])
        self.assertIn('2.828 mm', links.compare_paths(board, paths, 0)[1])
        # Different irrational lengths may round down to the same picometre.
        # Do not cancel those errors. A zero limit remains unresolved.
        def interval(a, b):
            strokes = {i:[('F.Cu',(0,0),x,300000)] for i,x in enumerate((a,b))}
            pm = [length_pm((0,0),x) for x in (a,b)]
            return links._length_difference(0,1,strokes,{i:(v,v+1) for i,v in enumerate(pm)})
        self.assertEqual(interval((3,3),(3,-3)),(0,0))
        self.assertEqual(interval((1000000,1),(1000000,2)),(-1,1))

    def test_pin_list_diagnosis_distinguishes_a_pair_from_repeat_or_absent_labels(self):
        def check(observed, wanted):
            pads = ''.join(f'(pad "{n}" (uuid "{uid(n)}")' +
                           (f'(net "{net}")' if net else '') + ')'
                           for n, net in enumerate(observed, 1))
            board = sx.parse(f'(kicad_pcb(version 20260206)(footprint "Demo:Test" (uuid "{uid(88)}")'
                             f'(property "Reference" "J18"){pads}))')
            targets = []
            title, rows = links.check_pcb_contacts(
                board, None, None, 'J18', [(str(n), label) for n, label in enumerate(wanted, 1)],
                display_targets=targets)
            return title, rows, [row['number'] for row in targets]

        title, rows, targets = check(['OUT', 'S', 'GND'], ['GND', 'S', 'OUT'])
        self.assertEqual(targets, ['1', '3'])
        self.assertIn('J18.1 and J18.3 have each other’s requested labels', title)
        self.assertIn('J18.1 · requested GND · PCB OUT', title)
        self.assertIn('J18.3 · requested OUT · PCB GND', title)
        self.assertIn('J18.2 · requested S · PCB S', rows)
        for actual in (['OUT','GND','GND'], ['out','GND','GND'], ['OUT','GND',''], ['OUT','GND','other']):
            title, _, targets = check(actual, ['GND','GND','OUT'])
            self.assertNotIn('each other', title)
            self.assertIn('2 of 3 differ', title)
            if not actual[2]:
                self.assertEqual(targets, [])
                self.assertIn('(unassigned)', title)
        self.assertNotIn('each other', check(['out', 'GND'], ['GND', 'OUT'])[0])
        for actual in (['power' * 19, 'signal' * 16], ['X', 'A', 'D', 'Y']):
            title, rows, targets = check(actual, ['Z'] * len(actual))
            self.assertIn('Show findings', title)
            self.assertNotIn('J18.1', title)
            self.assertEqual(len(targets), len(actual))
            for n, label in enumerate(actual, 1):
                self.assertIn(f'J18.{n} · requested Z · PCB {label}', rows)

    def test_path_limit_uses_the_open_interval_before_rounding(self):
        for lo, hi, result in ((999, 1000, 'Within limit'), (1000, 1000, 'Within limit'),
                               (1000, 1001, 'Over limit'), (999, 1001, 'Too close to call')):
            self.assertEqual(links._path_limit(lo, hi, 1000), result)

    def test_routed_limit_to_an_explicit_kept_outer_ring_is_read_only(self):
        from tests.test_native_pcb_route_worker import series_board, uid as segment_id
        from experiments.native_editor_v1 import pcb_route_worker as route
        raw = series_board()
        tree = sx.parse(raw)
        pad = sx.children(sx.children(tree,'footprint')[2], 'pad')[0]
        self.assertEqual(sx.one(pad,'at'),['at','2','0'])
        pad[2:4] = ['thru_hole','circle']
        sx.one(pad,'size')[2] = '0.8'
        sx.one(pad,'layers')[1:] = ['"*.Cu"','"*.Mask"']
        pad.extend([['drill','0.4'],['remove_unused_layers','yes'],['keep_end_layers','yes'],
                    ['zone_layer_connections']])
        text = sx.dump(tree)
        pair = segment_id(31),segment_id(11)
        self.assertFalse(route.pad_route_spans(tree, [pair]))  # no routing eligibility change
        limit = dict(a=['R3','1'],b=['U1','1'],max_nm=2_000_000,measure='track_path')
        def answer(source):
            return links.check_pad_distances(sx.parse(source),[limit])[0]
        self.assertIn('Within limit',answer(text))
        for old,new in [('keep_end_layers yes','keep_end_layers no'),
                        ('zone_layer_connections','zone_layer_connections "F.Cu"'),
                        ('(keep_end_layers yes)',''),
                        ('(keep_end_layers yes)','(keep_end_layers yes)(keep_end_layers yes)'),
                        ('(remove_unused_layers yes) (keep_end_layers yes)',
                         '(keep_end_layers yes) (remove_unused_layers yes)'),
                        ('drill 0.4','drill 0.8'),('size 0.8 0.8','size 0.8 0.6'),
                        ('20260206','20241229'),('(end 2 0)','(end 1.9 0)')]:
            self.assertIn(old,text)
            self.assertIn('no verified single-face path',answer(text.replace(old,new)))
        self.assertEqual(sx.dump(tree),text)

    @staticmethod
    def divider_fixture():
        # Different references, pin order and non-electrical net labels.
        spec = (
            ('U8','AP3012','SparkFun-IC-Power:AP3012',[
                ['A','SW','passive'], ['B','GND','power_in'], ['S','FB','input'],
                ['C','~{SHDN}','input'], ['D','IN','power_in']]),
            ('R22','2k','Device:R',[['O','','passive'],['S','','passive']]),
            ('R11','1k','Device:R',[['B','','passive'],['S','','passive']]),
            ('D9','Test','Device:D',[['O','K','passive'],['A','A','passive']]))
        parts, nets, fps = {}, {}, []
        for i,(ref,value,kind,rows) in enumerate(spec,1):
            pins, pads = {}, []
            for j,(net,fn,role) in enumerate(rows,1):
                pins[str(j)] = [net,fn,role]
                nets.setdefault(net,[]).append([ref,str(j)])
                label = f'(pinfunction "{fn}")' if fn else ''
                pads.append(f'(pad "{j}" (uuid "{uid(100*i+j)}")(net "{net}")(pintype "{role}"){label})')
            path = '/'+uid(i)
            parts[ref] = dict(kind=kind,value=value,package='Example:Test',pins=pins,path=path,order_fields={})
            fps.append(f'(footprint "Example:Test"(uuid "{uid(i+20)}")(path "{path}")'
                       f'(sheetname "Root")(sheetfile "A.kicad_sch")(property "Reference" "{ref}")'
                       f'(property "Value" "{value}"){"".join(pads)})')
        return (dict(parts=parts,nets=nets,filename='A.kicad_sch',differences=[['U1','U8']],
                     unresolved=['U8'],count=4),'(kicad_pcb '+''.join(fps)+')')

    def test_detached_divider_has_no_ownership_or_operating_guarantee(self):
        view, text = self.divider_fixture()
        b = sx.parse(text)
        def answer(**kwargs):
            return '\n'.join(links.terminal_review(view,b,b,'S',**kwargs))
        self.assertIn('What connects to U8.3?', links.terminal_overview(view,b,b)[0])
        self.assertIn('What sets this voltage?', answer(selected=uid(103)))
        self.assertNotIn('form a divider', answer(selected=uid(104)))
        report = answer(setting=True)
        for note in ['3.7500 V','R22 2k above','R11 1k below','1 of 4','Drawing label U1',
                     'No guaranteed range', 'No check of continuity']:
            self.assertIn(note, report)
        view['parts']['U8']['kind'] = 'Unknown:other'
        self.assertIn('Reference unknown',answer(setting=True))
        self.assertNotIn('3.7500',answer(setting=True))
        view['parts']['U8']['kind'] = ''
        self.assertNotIn('Passive ratio', answer(setting=True))

    def test_saved_comparison_traces_both_branches_and_refuses_ambiguous_labels(self):
        from experiments.native_editor_v1.wire_review import _saved_question
        view, text = self.divider_fixture()
        package = 'SparkFun-Semiconductor-Standard:SOT23-5'
        view['parts']['U8']['package'] = package
        text = text.replace('"Example:Test"',f'"{package}"',1)
        def trial(q, board=text):
            return links.saved_feedback_trial(view,sx.parse(board),_saved_question(q))
        for phrase in ('Would 1 kohm work for R22?', 'Would 2 kΩ work for R11?', 'Which resistor would set U8 to 2.5V?'):
            with self.subTest(phrase=phrase):
                result = trial(phrase)
                self.assertEqual(set(result), {'title','note','rows','checks','joined'})
                self.assertFalse(result['joined'])
                self.assertIn('3.7500 V',result['note'])
                self.assertIn('2.5000 V ideal',result['note'])
                self.assertIn('Drawing label U1 · exported as U8.',result['rows'])
                self.assertIn('1 of 4',str(result['checks']))
                self.assertIn('No design changes',str(result['checks']))
        wrong = trial('Which resistor would set U1 to 2.5 V?')
        self.assertEqual(wrong['title'],'No calculation')
        self.assertIn('exported as U8',str(wrong))
        self.assertNotIn(' V ideal',str(wrong))
        for q in ('Would 100 kΩ work for R22?', 'Would 0 ohm work for R22?',
                  'Which resistor would set U8 to 1 V?', 'Which resistor would set U8 to 29 V?'):
            with self.subTest(q=q),self.assertRaises(ValueError):
                trial(q)
        for old,new in [(package,'Example:Test'), ('(pad "3"','(pad "6"'), ('"2k"','"20k"'),
                        ('"1k")','"1k")(attr dnp)'),('"K"','"A"'),(uid(101),uid(103))]:
            with self.subTest(old=old),self.assertRaises(ValueError):
                trial(phrase,text.replace(old,new,1))
        order = view['parts']['U8']['order_fields']
        order['MPN'] = 'other'
        with self.assertRaisesRegex(ValueError,'ordering code'):
            trial(phrase)
        order.clear()
        view['nets']['O'].append(['U9','4'])
        for role in ('power_in','power_out','power_out+no_connect','unspecified'):
            view['parts']['U9'] = dict(pins={'4':['O','OUT',role]})
            view['parts']['U9']['path'] = '/'+uid(9)
            peer = footprint(9,'O').replace('pad "1"', 'pad "4"')
            board = text[:-1]+peer+')'
            if role=='power_in':
                self.assertIn('2.5000 V',trial(phrase,board)['note'])
                continue
            with self.subTest(role=role),self.assertRaises(ValueError):
                trial(phrase,board)

    def test_detached_divider_refuses_unverified_contacts_and_added_branches(self):
        view, text = self.divider_fixture()
        b = sx.parse(text)
        for old, new in [('2k','2M'), ('"R11"','"R22"'), ('"O"','"B"'), ('"FB"','"SW"'),
                         ('"GND"','"Z"'), (uid(3),uid(1)), (uid(103),uid(102)), (uid(301),uid(311)),
                         ('"AP3012")','"AP3012")(property "value" "AP3019")'),
                         ('"AP3012")','"AP3012")(property "PROD_ID" "other")'),
                         ('"K"','"A"'),
                         ('"1k")','"1k")(attr dnp)'), ('"A.kicad_sch"', '"B.kicad_sch"'),
                         ('"2k")','"2k")(net_tie_pad_groups "1,2")')]:
            with self.subTest(change=new):
                self.assertIn(old,text)
                edited = sx.parse(text.replace(old,new,1))
                self.assertNotIn('3.7500',str(links.terminal_review(view,edited,b,'S',setting=True)))
        split = sx.parse(text.replace('(pad "3"',f'(pad "3"(net "O")(uuid "{uid(911)}"))(pad "3"',1))
        self.assertNotIn('match the export',str(links.terminal_review(view,split,b,'S',selected=uid(103))))
        view['nets']['S'].append(['R44','1'])
        self.assertNotIn('3.7500',str(links.terminal_review(view,b,b,'S',setting=True)))
        view, text = self.divider_fixture()
        view['nets']['OPEN'] = [view['nets']['O'].pop(0)]
        view['parts']['R22']['pins']['1'][0]='OPEN'
        isolated = sx.parse(text.replace('(net "O")','(net "OPEN")',1))
        self.assertNotIn('3.7500',str(links.terminal_review(view,isolated,isolated,'S',setting=True)))
        self.assertNotIn('What connects',links.terminal_overview(view,isolated,isolated)[0])

    def test_export_annotation_rejects_ambiguous_root_spelling(self):
        root = 'a'+uid(1)[1:]
        def matches(other):
            return links._export_annotation(sx.parse(
                f'(symbol(instances(project "old"(path "/{root}"(reference "U8")(unit 1)))'
                f'(project "another"(path "/{other}"(reference "U2")(unit 1)))))'),root,'U8')
        self.assertTrue(matches(uid(2)))
        self.assertFalse(matches(root.upper()))
        self.assertFalse(matches(root))

    def test_kicad8_census_is_detached_one_sheet_only(self):
        p = Path('A.kicad_sch')
        root = f'(kicad_sch (version 20231120)(uuid "{uid(1)}")'
        with self.assertRaises(ValueError):
            links._capture(p,(root+')').encode())
        self.assertIn(p.name,links._capture(p,(root+')').encode(),copper_snapshot=True)[0])
        for extra in ('(variant "V")','(sheet (property "Sheetfile" "B.kicad_sch"))'):
            with self.assertRaises(ValueError):
                links._capture(p,(root+extra+')').encode(),copper_snapshot=True)

    @staticmethod
    def _gate_board():
        def part(n, ref, value, nets):
            lib = 'Package_SO:SOIC-8_3.9x4.9mm_P1.27mm' if n==1 else 'Test:Passive'
            pads = []
            for i,net in enumerate(nets,1):
                role = 'input' if n==1 and i in (2,4) else 'passive'
                pads.append(f'(pad "{i}" smd rect (at {i} 0) (layers "F.Cu") (net "{net}") '
                            f'(pintype "{role}") (uuid "{uid(n*10+i)}"))')
            return (f'(footprint "{lib}" (attr smd) (uuid "{uid(n*10)}") (layer "F.Cu") '
                    f'(property "Reference" "{ref}") (property "Value" "{value}") {" ".join(pads)})')
        chip = part(1,'Q8','FDS4935A',['middle','G','middle','G','out','out','in','in'])
        resistors = part(2,'R9','22k',['G','middle']) + part(3,'R6','4K7',['switch','G'])
        return sx.parse('(kicad_pcb (version 20260206)' + chip + resistors + part(4,'J7','Jack',['switch','return']) + ')')

    def test_gate_reference_and_conditional_ratio_follow_assignments(self):
        from experiments.native_editor_v1 import pcb_route_worker as route
        board = self._gate_board()
        highlights = []
        details = route.local_net_pad_findings(board,route.inspect_net(board,uid(12),'G'),
                                               selected_id=uid(12), highlights=highlights)
        self.assertIn('sources (1 and 3) to middle',highlights[0])
        self.assertIn('220/267 × (voltage at J7.1 − source voltage)', ' '.join(details))
        self.assertIn('Drains 5 and 6 · out', ' '.join(details))
        self.assertIn('absolute gate-to-source limit', ' '.join(details))
        self.assertFalse(links.gate_notes(board,{},'Q8',uid(21)))
        self.assertNotIn('VGS',str(links.check_pcb_contacts(board,uid(14),'G','Q8',[('7','wrong')])))
        self.assertIn('VGS',str(links.check_pcb_contacts(board,uid(14),'G','Q8',[('7','in')])))
        # A changed nominal value changes the ratio, never the pin map.
        sx.children(sx.children(board,'footprint')[2],'property')[1][2] = '"22k"'
        self.assertIn('VGS = 1/2', ' '.join(links.gate_notes(board,{},'Q8')))

    def test_unverified_gate_pins_or_control_contact_withhold_ratio(self):
        for reason in ('dnp','extra','duplicate','variant','pin','type','part','floating','other','short','resistance','die'):
            board = self._gate_board()
            chip, pull, feed, jack = sx.children(board,'footprint')
            pins = sx.children(chip,'pad')
            if reason=='dnp': sx.one(feed,'attr').append('dnp')
            if reason=='extra': sx.one(sx.children(jack,'pad')[1],'net')[1] = '"G"'
            if reason=='duplicate': sx.one(jack,'uuid')[1] = sx.one(pins[0],'uuid')[1]
            if reason=='variant': pull.append(['variants'])
            if reason=='pin': pins[0].append(['pinfunction','"D"'])
            if reason=='type': sx.one(pins[3],'pintype')[1] = '"passive"'
            if reason=='part': sx.children(chip,'property')[1][2] = '"FDS4935"'
            if reason=='floating': board.remove(jack)
            if reason=='other': sx.children(jack,'property')[0][2] = '"R8"'
            if reason=='short': sx.one(pins[4],'net')[1] = '"in"'
            if reason=='resistance': sx.children(pull,'property')[1][2] = '"223"'
            if reason=='die': sx.one(pins[2],'net')[1] = '"other"'
            self.assertNotIn('VGS',str(links.gate_notes(board,{},'Q8')),reason)

    @staticmethod
    def _bank():
        # Unrelated references and arbitrary signal names. Second link's rails are reversed.
        ident = iter(uid(n) for n in range(1,160))
        board = ['kicad_pcb',['version','20260206']]
        def add(ref, package, value, pins):
            pads = []
            for number,(net,role,kind) in pins.items():
                label = f'(pinfunction "{role}")' if role else ''
                pads.append(f'(pad "{number}" smd rect (at {int(number)-2} 0) (layers "F.Cu") '
                            f'(net "{net}") {label}(pintype "{kind}") (uuid "{next(ident)}"))')
            item = sx.parse(f'(footprint "{package}" (uuid "{next(ident)}") (attr smd) (layer "F.Cu") '
                            f'(property "Reference" "{ref}") (property "Value" "{value}") {" ".join(pads)})')
            board.append(item)
            return item
        pins = {i:(f'signal{i}',f'p{i}','bidirectional') for i in (4,5,6,7,10)}
        pins.update({0:('return','GND','power_in'),1:('rail','VDD','power_in'),8:('tap','VBUS','input')})
        for i,(number,name) in enumerate(((9,'JP11'),(2,'JP7'),(3,'JP22')),1):
            a,b = ('rail','return') if i!=2 else ('return','rail')
            line = f'mode{i}'
            pins[number]=(line,f'CFG{i}','input')
            add(name,'Jumper:SolderJumper-3_P1.3mm_Open','Open',
                {1:(a,'A','passive'),2:(line,'C','passive'),3:(b,'B','passive')})
        add('IC9','Library:ESSOP-10_Standard','CH224K',pins)
        for ref,net in [('R19','rail'),('R7','tap')]:
            add(ref,'Library:R_0805','2k', {1:('input','','passive'),2:(net,'','passive')})
        add('J5','Library:Port','Port',{1:('input','VBUS','power_out'),2:('return','GND','power_out')})
        return board

    def test_link_bank_uses_terminal_roles_and_the_actual_feed_not_reference_order(self):
        from experiments.native_editor_v1 import pcb_route_worker as route
        board = self._bank()
        link = sx.children(board,'footprint')[1]
        selected = sx.one(sx.children(link,'pad')[1],'uuid')[1].strip('"')
        header = []
        rows = route.local_net_pad_findings(board,route.inspect_net(board,selected,'mode2'),
                                             selected_id=selected,highlights=header)
        self.assertIn('JP11, JP7, JP22',str(header))
        self.assertIn('JP7 pad 3 = VDD, 1 = GND',str(rows))
        self.assertIn('R19 dissipates 138.4–140.5 mW',str(rows))
        self.assertIn('output voltage are unknown',str(rows))
        self.assertIn('3.7 V',str(rows))
        self.assertNotIn('20 V',str(links.check_pcb_contacts(board,selected,'mode2','JP7',[('2','other')])))

    def test_unverified_links_drop_the_model_and_unverified_feeds_drop_only_the_loss(self):
        for fault in ('variant','duplicate','sibling','role','same','sense','mark','input','ground','extra','fit','alias','other_cfg'):
            board = self._bank()
            link,second,third,chip,feed,sense,port = sx.children(board,'footprint')
            def pad(fp,i):
                return next(p for p in sx.children(fp,'pad') if sx.unquote(p[1])==str(i))
            if fault=='variant': sx.children(chip,'property')[1][2]='"CH224A"'
            if fault=='duplicate': sx.one(pad(third,1),'uuid')[1]=sx.one(pad(link,1),'uuid')[1]
            if fault=='sibling': third.append(['dnp','yes'])
            if fault=='role': sx.one(pad(chip,3),'pinfunction')[1]='"CFG2"'
            if fault=='same': sx.one(pad(chip,8),'net')[1]='"rail"'
            if fault=='other_cfg': sx.one(pad(chip,5),'pinfunction')[1]='"CFG3"'
            if fault=='alias': port.append(sx.parse(f'(pad "1" smd rect (net "bad") (uuid "{uid(909)}"))'))
            if fault=='sense': sx.one(pad(sense,1),'net')[1]='"separate"'
            if fault=='mark': sx.children(feed,'property')[1][2]='"202"'
            if fault=='input': sx.one(pad(port,1),'pintype')[1]='"passive"'
            if fault=='ground': sx.one(pad(port,2),'net')[1]='"other"'
            if fault=='extra': sx.one(pad(chip,4),'net')[1]='"tap"'
            if fault=='fit': feed.append(['property','"DNP"','"yes"'])
            rows = ' '.join(links.selector_notes(board,{},['mode2']))
            self.assertIn('JP7.2',rows,fault)
            self.assertNotIn('dissipates',rows,fault)
            self.assertEqual('Level mode' in rows,fault in ('sense','mark','input','ground','fit','alias'),fault)

    @staticmethod
    def _selector(old=False):
        key = 'tstamp' if old else 'uuid'
        version = '20221018' if old else '20260206'
        def label(name, i):
            tag = 'fp_text reference' if old else 'property "Reference"'
            return f'({tag} "{name}" (layer "F.SilkS") ({key} "{uid(i)}"))'
        def contact(pin, x, net, role):
            return (f'(pad "{pin}" smd rect (at {x} 0) (layers "F.Cu" "F.Mask") (net "{net}")'
                    f'(pinfunction "{role}") (pintype "passive") ({key} "{uid(pin)}"))')
        return sx.parse(f'''(kicad_pcb (version {version})
          (footprint "Test:Chip" ({key} "{uid(4)}") {label('IC7',5)} (layer "F.Cu")
            (pad "5" smd rect (net "/Mode") (pintype "input") (pinfunction "MODE0") ({key} "{uid(6)}")))
          (footprint "Jumper:SolderJumper-3_P1.3mm_Open" (layer "F.Cu") ({key} "{uid(7)}") {label('JP8',8)}
            {contact(1,-1,'A','A')}{contact(2,0,'/Mode','C')}{contact(3,1,'B','B')})
          (footprint "Test:Text" ({key} "{uid(9)}") {label('REF**',10)})
          (footprint "Test:Text" ({key} "{uid(11)}") {label('REF**',12)}))''')

    def test_three_lands_bind_to_the_actual_signal_not_the_order_or_net_name(self):
        from experiments.native_editor_v1 import pcb_route_worker as route
        for old in (False,True):
            board = self._selector(old)
            title, rows = links.check_pcb_contacts(board,uid(6),'/Mode','IC7',[('5','/Mode')])
            self.assertIn('IC7.5 (MODE0) and JP8.2 share /Mode',title)
            self.assertIn('pad 1 A, pad 3 B',title)
            self.assertIn('input state and output voltage are unknown',' '.join(rows))
            self.assertIn('differ',links.check_pcb_contacts(board,uid(6),'/Mode','IC7',[('5','A')])[0])
            self.assertFalse(links.selector_notes(board,{},['/Mode'],selected=uid(1)))
            if not old:
                highlight = []
                detail = route.local_net_pad_findings(board,route.inspect_net(board,uid(2),'/Mode'),
                                                       selected_id=uid(2),highlights=highlight)
                self.assertIn('JP8.2',highlight[0])
                self.assertIn('Check the fitted solder links',' '.join(detail))

    def test_missing_or_ambiguous_selector_evidence_withholds_the_extra_explanation(self):
        for error in ('alias','role','offcentre','duplicate','tied','inner','variant','missing'):
            board = self._selector()
            chip,fp,*_ = sx.children(board,'footprint')
            left,middle,right = sx.children(fp,'pad')
            if error=='alias':
                sx.one(right,'net')[1]='"A"'
            elif error=='role':
                sx.one(sx.one(chip,'pad'),'pintype')[1]='"output"'
            elif error=='offcentre':
                sx.one(middle,'at')[1]='0.001'
            elif error=='duplicate':
                sx.one(left,'uuid')[1]=sx.one(right,'uuid')[1]
            elif error=='tied':
                fp.append(['net_tie_pad_groups','"1,2"'])
            elif error=='inner':
                sx.one(middle,'layers').append('"In1.Cu"')
            elif error=='variant':
                fp.append(['variant','"optional"'])
            else:
                fp.remove(left)
            self.assertFalse(links.selector_notes(board,{},['/Mode']),error)

    def test_only_unlinked_padless_placeholder_text_can_repeat_in_pad_check(self):
        for extra in ('(path "/unknown")','(pad "1" smd rect)','(net_tie_pad_groups "1,2")',
                      '(fp_line (layer "B.Cu"))','(variant "test")'):
            board = self._selector()
            sx.children(board,'footprint')[-1].append(sx.parse(extra))
            with self.assertRaises(ValueError):
                links.check_pcb_contacts(board,uid(6),'/Mode','IC7',[('5','/Mode')])
        for name in ('IC7','JP8'):
            board = self._selector()
            sx.one(sx.children(board,'footprint')[-1],'property')[2] = f'"{name}"'
            with self.assertRaises(ValueError):
                links.check_pcb_contacts(board,uid(6),'/Mode','IC7',[('5','/Mode')])

    def test_supply_follow_up_cannot_borrow_another_rails_calculation(self):
        from unittest.mock import patch
        from experiments.native_editor_v1 import wire_review
        report = dict(title='unrelated', note='12 V nominal', rows=['other divider'])
        with patch.object(wire_review, 'switch_setting', return_value=report):
            answer, rows = links._linked_setting({}, {}, {}, {}, 'expected', 'U4')
        self.assertIn('U4 setting unverified', answer)
        self.assertNotIn('12 V', answer)
        self.assertNotIn('other divider', rows)


    def test_split_package_pin_location_does_not_clear_the_net_hold(self):
        import json
        root = uid(1)
        lib = '(symbol "Chip:X"'+''.join(
            f'(symbol "X_{i}_1"(pin input line(at 0 0 0)(name "A")(number "{i}")))'
            for i in (1,2))+')'
        symbols = ''.join(f'''(symbol(lib_id "Chip:X")(at 10 10 0)(unit {i})(uuid "{uid(i+1)}")
            (on_board yes)(in_bom yes)(dnp no)(property "Reference" "U4")
            (property "Value" "X")(property "Footprint" "P:X")
            (pin "1"(uuid "{uid(10*i)}"))(pin "2"(uuid "{uid(10*i+1)}"))
            (instances(project "demo"(path "/{root}"(reference "U4")(unit {i})))))''' for i in (1,2))
        package = f'''(comp(ref "U4")(libsource(lib "Chip")(part "X"))(footprint "P:X")(value "X")
            (sheetpath(names "/")(tstamps "/"))(tstamps "{uid(3)}" "{uid(2)}")
            (units(unit(name "A")(pins(pin(num "1"))))(unit(name "B")(pins(pin(num "2"))))))'''
        doc = f'''(export(version "E")(design(source "demo.kicad_sch")(tool "Eeschema 10.0.8")
            (sheet(tstamps "/")(name "/")))(variants)(components {package})
            (nets(net(name "N")(node(ref "U4")(pin "1")(pinfunction "A")(pintype "input")))
            (net(name "P")(node(ref "U4")(pin "2")(pinfunction "A")(pintype "input")))))'''
        def snapshot(placed=symbols,export=doc):
            name = 'demo.kicad_sch'
            tree = sx.parse(f'(kicad_sch(uuid "{root}")(lib_symbols {lib}){placed})')
            closure = ({name:tree},[dict(file=name,ids=(),names=())],{name:{'/'+root}},root,'demo')
            return json.loads(json.dumps(links._index(Path(name),export.encode(),closure,snapshot=True)))
        ix = snapshot()
        raw = f'''(kicad_pcb(footprint "P:X"(uuid "{uid(101)}")(path "/{uid(3)}")
            (property "Reference" "U4")(property "Value" "X")(sheetname "/")(sheetfile "demo.kicad_sch")
            (pad "1"(uuid "{uid(201)}")(net "N")(pinfunction "A")(pintype "input"))
            (pad "2"(uuid "{uid(202)}")(net "P")(pinfunction "A")(pintype "input"))))'''
        board = sx.parse(raw)
        pages = links.pad_journey(ix,board,board,dict(net='N'),uid(201))
        self.assertIn('section A',pages[0])
        self.assertIn('links to section B',pages[1])
        suffixed = snapshot(export=doc.replace('pinfunction "A"', 'pinfunction "A_1"',1))
        self.assertEqual(links.pad_journey(suffixed,board,board,dict(net='N'),uid(201)),pages)
        drift = sx.parse(raw.replace('pinfunction "A"','pinfunction "A_1"',1))
        self.assertFalse(links._section_answer(suffixed,drift,board,'N',uid(201)))
        self.assertIn('Whole net unverified',pages[0])
        self.assertEqual(ix['unresolved'],['U4'])
        self.assertIsNone(ix['assembly']['U4'])
        self.assertNotIn('U4',ix['components'])
        other = sx.parse(raw.replace('sheetname "/"','sheetname "/Old/"'))
        self.assertIn('page names differ',links._section_answer(ix,other,other,'N',uid(201))[0])
        self.assertFalse(links._section_answer(ix,other,board,'N',uid(201)))
        self.assertFalse(links._section_answer(ix,board,board,'N',uid(202)))
        tagged = raw.replace('(pad "1"', '(units(unit(name "A")(pins "1"))(unit(name "B")(pins "2")))(pad "1"')
        with_table = sx.parse(tagged)
        self.assertIn('PCB section table agrees', str(links._section_answer(ix,with_table,with_table,'N',uid(201))))
        self.assertFalse(links._section_answer(ix,with_table,board,'N',uid(201)))
        for conflict in (tagged.replace('pins "1"','pins "2"'),tagged.replace('name "A"','name "B"')):
            bad = sx.parse(conflict)
            self.assertFalse(links._section_answer(ix,bad,bad,'N',uid(201)))
        for bad in (raw.replace(uid(202),uid(204)),raw.replace(uid(3),uid(2)),
                    raw.replace(uid(3),uid(5)),raw.replace('"P"','"N"'),raw.replace('"X"','"Y"'),
                    raw.replace('input','passive'),raw.replace('"P:X"','"Q:X"'),
                    raw.replace('kicad_pcb','kicad_pcb(variant)'),
                    raw.replace('kicad_pcb',f'kicad_pcb(segment(uuid "{uid(202)}"))')):
            self.assertFalse(links._section_answer(ix,sx.parse(bad),board,'N',uid(201)))
        for bad in (doc.replace('pinfunction "A"','pinfunction "Z"'),doc.replace('input','passive'),
                    doc.replace('num "2"','num "1"'),doc.replace(uid(2),uid(9))):
            self.assertNotIn('package_sections',snapshot(export=bad))
        foreign = snapshot(symbols.replace('project "demo"','project "other"'))
        self.assertNotIn('package_sections',foreign)
        self.assertEqual(foreign['project_issues']['U4'],'other')

    def test_holes_inside_one_front_land_remain_outside_pin_parity(self):
        idx = {'nets':{'BUS':[('U1','1'),('U2','1')]},'components':{'U1':{},'U2':{}},'unresolved':[]}
        hole = ('(pad "" thru_hole circle (at 0.7 0 90)(size 0.6 0.6)(drill 0.3)'
                f'(layers "*.Cu")(net "BUS")(uuid "{uid(451)}"))')
        pad = '(pad "1" smd rect(at 0 0 90)(size 2 1)(layers "F.Cu")'
        part = footprint(1,'BUS').replace('(pad "1"',f'(layer "F.Cu")(at 10 5 90){hole}{pad}')
        text = '(kicad_pcb'+part+footprint(2,'BUS')+')'
        tree = sx.parse(text)
        attention = set()
        title,rows = links.project_pins(idx,tree,tree,attention=attention)
        self.assertEqual(attention,{'incomplete'})
        self.assertIn('1 unnumbered pad unchecked',title)
        self.assertIn('0.3 mm drill) fits inside U1.1',str(rows))
        self.assertIn('Full pin comparison held',str(rows))
        self.assertIn('held',links.project_pins(idx,tree,tree)[0])
        for before,after in [('0.7','0.700001'),('2 1','1 2'),('0.6 0.6','0.6 0.7'),
                             ('0.3)','0.6)'),('0.3)','0.3 (offset 0.01 0))'),('0 0 90','0 0 60'),
                             ('(size 2','(padstack)(size 2'),('(layers "*.Cu")','(layers "*.Cu")(remove_unused_layers yes)'),
                             ('(layer "F.Cu")','(layer "B.Cu")'),(hole,hole+hole.replace(uid(451),uid(452)))]:
            with self.subTest(after=after):
                bad = sx.parse(text.replace(before,after))
                notes = str(links.project_pins(idx,bad,bad,attention=set())[1])
                self.assertNotIn('fit inside',notes)
                self.assertIn('Full pin comparison held',notes)
        for before,after in [('0.7','0.6'),('0.3)','0.2)'),('10 5','9 5')]:
            new = sx.parse(text.replace(before,after))
            self.assertNotIn('fit inside',str(links.project_pins(idx,new,tree,attention=set())))

    def test_project_start_does_not_group_unassigned_pads_or_silently_include_unnumbered_ones(self):
        index={'nets':{'BUS':[('U1','1'),('U2','1')]},'components':{'U1':{},'U2':{}},'unresolved':[]}
        base = '(kicad_pcb'+footprint(1,'X')+footprint(2,'X')+')'
        original=sx.parse(base)
        self.assertEqual(links.project_pins(index,original,original),('',[]))
        bare=base.replace('(net "X")','')
        plain=sx.parse(bare)
        self.assertIn('U1.1 and U2.1 have no PCB net assignment',links.project_pins(index,plain,plain)[0])
        # A single terminal with two lands is not evidence of two different pins.
        self.assertEqual(links._partitions({('U1','1'):'BUS'},{('U1','1'):{''}}),[])
        drill=f'(pad "" thru_hole circle (drill 0.3)(layers "*.Cu")(net "GND")(uuid "{uid(45)}"))'
        text=bare.replace('(pad "1"',drill+'(pad "1"',1)
        t=sx.parse(text)
        self.assertIn('held',links.project_pins(index,t,t)[0])
        concerns=set()
        title,notes=links.project_pins(index,t,t,attention=concerns)
        self.assertIn('no PCB net assignment',title)
        self.assertIn('U1 · 1 unnumbered through-hole pad',str(notes))
        self.assertEqual(concerns,{'pins','incomplete'})
        for changed in [text.replace(uid(45),uid(46)),text.replace('GND','OTHER')]:
            self.assertIn('changed',links.project_pins(index,sx.parse(changed),t,attention=set())[0])
        for changed in [text.replace(uid(45),uid(201)),text.replace('thru_hole','smd'),
                        text.replace('(drill 0.3)','(pinfunction "G")')]:
            title,notes=links.project_pins(index,sx.parse(changed),t,attention=set())
            self.assertIn('held',title)
            self.assertNotIn('no PCB net assignment',str(notes))
        # Only explicit export flags on every terminal qualify, never the name alone.
        idx=dict(index,project_issues={},assembly={})
        flags={('U1','1'):('A','passive+no_connect'),('U2','1'):('B','passive+no_connect')}
        review=lambda: links._first_review(idx,plain,plain,('Power summary',[]),set(),flags)
        self.assertIn('Do not infer a connection',str(review()[1]))
        duplicate=sx.parse('(kicad_pcb'+footprint(1,'A','B')+footprint(2,'C')+')')
        conflict,_=links._first_review(idx,duplicate,duplicate,('Power summary',[]),set(),flags)
        self.assertIn('U1.1 · repeated PCB pads have different net assignments',conflict)
        added=sx.parse(base.replace('(pad "1"',f'(pad "3"(net "ALT")(uuid "{uid(203)}"))(pad "1"',1))
        _,unmatched=links._first_review(idx,added,added,('Power summary',[]),set(),flags)
        self.assertIn('U1.3. 1 with net labels',str(unmatched))
        flags['U2','1']=('B','passive')
        self.assertIn('no PCB net assignment',review()[0])

    def test_unmapped_pads_explain_the_project_hold_without_guessing_correspondence(self):
        part = footprint(4,'GND').replace('(pad "1"', '(pad ""')
        tree = sx.parse('(kicad_pcb'+part+')')
        title,rows = links.project_pins({},tree,tree)
        self.assertIn('U4 has 1 unnumbered pad on GND',title)
        self.assertIn('may be deliberate',rows[1])
        with self.assertRaises(ValueError):
            links._pad_inventory(tree)
        both = sx.parse('(kicad_pcb'+part+part+')')
        self.assertIsNone(links._unnumbered_finding(both))
        self.assertIsNone(links._unnumbered_finding(sx.parse('(kicad_pcb'+footprint(4,'GND')+')')))

    def test_mapped_return_pads_need_the_same_symbol_pad_id_and_role_in_both_boards(self):
        text = ('(kicad_pcb(footprint "Demo:Land"(property "Reference" "U1")(property "Value" "Part")'
                f'(uuid "{uid(101)}")(path "/{uid(1)}")(sheetname "/")(sheetfile "A.kicad_sch")'
                f'(pad "1" smd rect(uuid "{uid(201)}")(net "A")(pinfunction "VSS")(pintype "power_in+no_connect"))'
                f'(pad "2" smd rect(uuid "{uid(202)}")(net "B")(pinfunction "VSS")(pintype "passive+no_connect"))))')
        opening = sx.parse(text)
        marks = dict(roles={'1':['VSS','power_in+no_connect'],'2':['VSS','passive+no_connect']},
                     groups=[dict(pins=['1','2'], notes=['One mark.'])])
        part = dict(sheet='/',file='A.kicad_sch',path='/'+uid(1),footprint='Demo:Land',pins=['1','2'])
        assembly = links._assembly_fields(sx.one(opening,'footprint'))
        index = dict(sheets=1,components={'U1':part},assembly={'U1':assembly},marked_power={'U1':marks})
        def read(board=text, net='B', selected=uid(202)):
            return links.marked_pad_review(index,sx.parse(board),opening,net,selected)
        def locate(board,targets=None):
            return links._inspect_marked_pin(index,sx.parse(board),opening,'U1','2',targets)
        targets = []
        self.assertEqual(locate(text,targets),read())
        self.assertEqual(targets,[dict(reference='U1',number='2',uuid=uid(202)),
                                  dict(reference='U1',number='1',uuid=uid(201))])
        self.assertIn('2 different PCB net labels',read()[0])
        self.assertIn('U1.2 · PCB label B',read())
        self.assertIn('U1.1 · no-connect',read(net='A',selected=uid(201))[0])
        self.assertFalse(read(net='A'))
        self.assertFalse(read(selected=uid(200)))
        for before,after in ((uid(101),uid(111)),(uid(201),uid(205)),(uid(201),uid(202)),('Demo:Land','Other'),
                             ('passive+', 'output+'),('VSS','VDD'),('Part','Wrong'),('net "A"','net "B"'),
                             ('"A.kicad_sch"','"Other.kicad_sch"'),(uid(1),uid(2))):
            with self.subTest(before=before):
                self.assertFalse(read(text.replace(before,after)))
                offered = []
                self.assertFalse(locate(text.replace(before,after),offered))
                self.assertFalse(offered)

    def test_termination_requires_both_header_pins_the_passive_resistor_and_known_fit(self):
        from unittest.mock import patch
        from experiments.native_editor_v1 import wire_review
        raw = ('(kicad_pcb '
               '(footprint "demo:driver" (property "Reference" "U2")(property "Value" "SN65HVD230"))'
               '(footprint "demo:R" (property "Reference" "R9")(property "Value" "120")'
               '(pad "1" (pintype "passive"))(pad "2" (pintype "passive")))'
               '(footprint "demo:header" (property "Reference" "P4")(property "Value" "Enable")'
               '(pad "1" (pintype "passive")(pinfunction "Pin_1"))'
               '(pad "2" (pintype "passive")(pinfunction "Pin_2"))))')
        t = sx.parse(raw)
        refs = ['U2','R9','P4']
        branch = dict(nodes=['a','b','c'],refs=refs,rows=['conditional','check assembly'])
        index = dict(assembly=dict(zip(refs,map(links._assembly_fields,sx.children(t,'footprint')))),
                     can_links={'U2':branch},unresolved=['L7'])
        # Isolate the additional assembly checks after an otherwise matching pad census.
        with patch.object(links,'_circuit_members',return_value={'a':{('U2','7'):('fp',['id'])}}):
            self.assertIn('conditional',links.termination_review(index,t,t,'a','id'))
            self.assertFalse(links.termination_review(index,t,t,'a','other'))
            for changed in (raw.replace('Pin_2','Pin_1'),raw.replace('passive','input',1),
                            raw.replace('Enable','Other'),raw.replace('SN65HVD230','SN65HVD231'),
                            raw.replace('(property "Value" "120")','(property "Value" "120")(property "DNF" "yes")')):
                changed = sx.parse(changed)
                self.assertIn('held',links.termination_review(index,changed,t,'a','id')[0])
                self.assertIn('held',links.termination_review(index,t,changed,'a','id')[0])
                self.assertIn('held',wire_review._can_review(index,[changed],'U2')[0]['note'])

    def test_connector_followup_checks_shown_pads_and_unexpected_connections_separately(self):
        from unittest.mock import patch
        roles = {'R1':({'1':('','passive'),'2':('','passive')},True),
                 'U3':({'1':('A','input'),'2':('B','output'),'3':('EN','input')},False)}
        ends = {'J1':{'1':'a','2':'b'},'J2':{'1':'c','2':'d'}}
        pins = {'R1':{'1':('a',),'2':('b',)},'U3':{'1':('b',),'2':('d',),'3':('enable',)}}
        groups = {'J1':('a','b'),'J2':('c','d'),'R1':('a','b'),'U3':('b','d','enable')}
        index = dict(components={},assembly={},sheets=1)
        board = ['kicad_pcb']
        for i,(ref,nets) in enumerate(groups.items(),1):
            fp = sx.parse(footprint(i,'a').replace('U'+str(i),ref))
            fp.pop()
            fp.append(['property','"Value"','"10k"' if ref=='R1' else '"Part_1"'])
            for j,name in enumerate(nets,1):
                n = str(j)
                label,kind = roles[ref][0][n] if ref in roles else ('Pin_'+n,'passive')
                pad = ['pad',n,['net','"'+name+'"'],['uuid',uid(i*1000+j)],['pintype',kind]]
                if label:
                    pad.append(['pinfunction',label])
                fp.append(pad)
            index['components'][ref]=dict(footprint='Demo:Land',sheet='/',file='A.kicad_sch',
                                          pins=[str(j+1) for j in range(len(nets))],path='/'+uid(i))
            index['assembly'][ref]=links._assembly_fields(fp)
            board.append(fp)

        def check():
            return links.connector_endpoints(index,board,ends,roles,pins)
        with patch.object(links,'_pad_inventory',wraps=links._pad_inventory) as inventory:
            self.assertIn('4 linked pads match',check()[0])
            self.assertEqual(inventory.call_count,1)
        with self.assertRaises(ValueError):
            links.saved_endpoint_labels(index,board,{'R1':roles['R1'][0]})
        resistor,device = board[-2:]
        # Even the internal side of a series resistor must agree.
        pins['R1']['2']=('inner',)
        sx.one(resistor[-1],'net')[1]='"other"'
        self.assertEqual(check()[2],[('R1','2')])
        pins['R1']['2']=('b',)
        sx.one(resistor[-1],'net')[1]='"b"'
        sx.one(device[-1],'net')[1]='"c"'
        note,rows,focus=check()
        self.assertEqual(focus,[('U3','3')])
        self.assertIn('PCB c, schematic enable',note)
        sx.one(resistor[-1],'net')[1]='"d"'
        self.assertIn('Linked pad differences · 2',check()[0])
        device.append(['dnp','yes'])
        self.assertIn('Unverified: U3',check()[0])
        self.assertEqual(check()[2],[('R1','2')])
        resistor[-1].append(['pinfunction','wrong'])
        self.assertIn('Unverified: R1, U3',check()[0])
        sx.one(board[1][-1],'net')[1]='"c"'
        self.assertEqual(check()[2],[('J1','2')])
        self.assertNotIn('linked pads match',check()[0])
        self.assertIn('PCB differences',check()[0])
        sx.one(board[1],'path')[1]='/other'
        with self.assertRaises(ValueError):
            check()

    def test_header_label_can_include_underscore_only_in_literal_endpoint_comparison(self):
        fp = sx.parse('(footprint "A:Header"(property "Value" "Conn_01x04"))')
        index = {'assembly':{'J2':links._assembly_fields(fp)}}
        links._checked_branch_fields(index,fp,'J2',None,endpoint=True)
        with self.assertRaises(ValueError):
            links._checked_branch_fields(index,fp,'J2',None)
        for bad in [fp+[['property','Value','Conn_01x04']], fp+[['property','DNF','yes']],
                    sx.parse('(footprint "A:Header"(property "Value" "Conn_01x03"))')]:
            with self.assertRaises(ValueError):
                links._checked_branch_fields(index,bad,'J2',None,endpoint=True)

    def test_ambiguous_part_and_population_notes_hold_setting(self):
        source = sx.parse('(footprint "Package" (property "Value" "10k")(property "MPN" "Order"))')
        for name in ('manufacturer_part_number','Mfr. Part #',' MPN','Manufacturer Part Number'):
            self.assertIsNone(links._order_fields(source+[['property',name,'Other']],exported=False))
        with self.assertRaises(ValueError):
            links._linked_value(source+[['property','value','100']],False,passive=False)
        self.assertTrue(links._uncertain_fit(source+[['property','JLC_DNF','yes']]))

    def test_older_single_root_table_needs_every_owner_and_native_terminal(self):
        sheet = Path('/owned/Desk.kicad_sch')
        tree = f'''(kicad_sch (version 20211123)(uuid "{uid(9)}")
           (symbol (lib_id "Demo:Part")(unit 1)(on_board yes)(uuid "{uid(1)}")
              (property "Reference" "U1")(property "Value" "Test")(property "Footprint" "Demo:Land")
              (pin "1" (uuid "{uid(7)}")))
           (sheet_instances (path "/" (page "1")))
           (symbol_instances(path "/{uid(1)}"(reference "U1")(unit 1)(value "Test")(footprint "Demo:Land"))))'''
        raw = f'''(export(version "E")(design(source "{sheet}")(tool "Eeschema 10.0.8")
                   (sheet(tstamps "/")(name "/")))(variants)
                   (components(comp(ref "U1")(value "Test")(footprint "Demo:Land")
                     (sheetpath(names "/")(tstamps "/"))(tstamps "{uid(1)}")))
                   (nets(net(name "N")(node(ref "U1")(pin "1")))))'''
        def resolve(source=tree,report=raw,read=True):
            _,index = links._capture(sheet,source.encode(),copper_snapshot=read)
            return links._index(sheet,report.encode(),index,snapshot=read)
        index = resolve()
        self.assertEqual(set(index), {'nets','components','sheets','unresolved','project_issues','older_root_only','flat_table'})
        current = '(kicad_pcb(version 20260206)'+footprint(1,'N').replace('(sheetname "/")','').replace('A.kicad_sch','Desk.kicad_sch')+')'
        old = current.replace('20260206','20211014').replace('(uuid','(tstamp').replace(
            'property "Reference"','fp_text reference').replace('(sheetfile "Desk.kicad_sch")','')
        def compare(source):
            return ' '.join(links.compare(index,sx.parse(current),sx.parse(source),'N'))
        self.assertIn('1 terminal agrees',compare(old))
        for bad in (old.replace('20211014','20221018'),old.replace(uid(201),uid(50)),old.replace(uid(1),uid(8))):
            self.assertNotIn('terminal agrees',compare(bad))
        with self.assertRaises(ValueError):
            resolve(read=False)
        for bad in (tree.replace('(unit 1)','(unit 2)'),tree.replace('(symbol_instances','(sheet)(symbol_instances'),
                    tree.replace('(reference "U1")','(reference "U2")'),tree.replace('(value "Test")','(value "X")'),
                    tree.replace('(footprint "Demo:Land")','(footprint "Demo:Other")'),
                    tree.replace('(pin "1"','(instances)(pin "1"'),tree.replace(uid(7),uid(1)),
                    tree.replace('/'+uid(1),'/'+uid(2)),tree.replace('(pin "1"','(pin "2")(pin "1"')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                resolve(bad)
        for bad in (raw.replace('Test','X'),raw.replace('Demo:Land','Demo:Other'),
                    raw.replace('pin "1"','pin "2"'),raw.replace('Desk','Other')):
            with self.assertRaises(ValueError):
                resolve(report=bad)

    def test_opening_review_locates_only_verified_reciprocal_pad_pairs(self):
        second=f'(pad "2" smd rect (net "L")(uuid "{uid(206)}"))'
        first=footprint(1,'R').replace('(pad "1"','(pad "1" smd rect')[:-1]+second+')'
        raw='(kicad_pcb'+first+footprint(2,'L')+footprint(3,'R')+')'
        nets={'L':[['U1','1'],['U2','1']], 'R':[['U1','2'],['U3','1']]}
        parts={'U'+str(i):dict(path='/'+uid(i),file='A.kicad_sch',sheet='/',footprint='Demo:Land',
                               pins=['1','2'] if i==1 else ['1']) for i in (1,2,3)}
        index=dict(nets=nets,components=parts,unresolved=[],project_issues=[],assembly={})
        roles={(ref,n):('','passive') for group in nets.values() for ref,n in group}

        def review(text, opening=None):
            navigation=[]
            title,details=links._first_review(index,sx.parse(text),sx.parse(opening or text),
                                              ('Supply review',['Keep this finding']),set(),roles,
                                              navigation=navigation)
            self.assertIn('Keep this finding',details)
            return title,navigation
        title,targets=review(raw)
        self.assertIn('U1.1 and U1.2 have reversed assignments',title)
        self.assertEqual(targets,[dict(reference='U1',number='1',uuid=uid(201)),
                                  dict(reference='U1',number='2',uuid=uid(206))])
        for bad in (raw.replace('"/'+uid(2)+'"','"/'+uid(44)+'"'),
                    raw.replace(uid(206),uid(201)),raw.replace(footprint(2,'L'),''),
                    raw.replace('smd rect','np_thru_hole circle'),raw.replace('Demo:Land','Demo:Other'),
                    raw.replace('net "L"','net "R"',1),
                    raw.replace('net "R"','net "L"',1),raw.replace('net "L"','net "new"'),
                    raw[:-1]+footprint(4,'R')+')'):
            self.assertEqual(review(bad)[1],[])
        self.assertEqual(review(raw,raw.replace(uid(206),uid(207)))[1],[])
        roles['U1','1']=('','passive+no_connect')
        self.assertEqual(review(raw)[1],[])
        roles['U2','1']=('','passive+no_connect')
        self.assertEqual(review(raw)[1],[])

    def test_reciprocal_assignments_need_two_independently_anchored_groups(self):
        a,b,c,d=('J1','1'),('J1','2'),('U3','5'),('U3','6')
        pins={a:'L',b:'R',c:'L',d:'R'}
        changed={**pins,a:'R',b:'L'}
        pair,message=links.exchanged_pins(pins,changed)
        self.assertEqual(pair,(a,b))
        self.assertIn('Schematic · J1.1 on L, J1.2 on R',message)
        self.assertIn('PCB · J1.1 on R, J1.2 on L',message)
        for bad in (pins,{a:'R',b:'L'}, {**changed,d:'L'}, {**changed,c:'R',d:'L'},
                    {**pins,b:'L'}, {**pins,b:'L',c:'R'}, {**changed,a:'Renamed'}):
            self.assertFalse(links.exchanged_pins(pins,bad))
        self.assertFalse(links.exchanged_pins({a:'L',b:'R'}, {a:'R',b:'L'}))

    def test_two_net_snapshot_exchange_requires_unchanged_second_net(self):
        current = ('(kicad_pcb(version 20260206)'+footprint(1,'B')[:-1]+f'(pad "2"(net "A")(uuid "{uid(30)}")))'
                   +footprint(2,'A')+footprint(3,'B')+')')
        index=dict(components={f'U{n}':dict(path='/'+uid(n),sheet='/',file='A.kicad_sch',
                    pins=['1','2'] if n==1 else ['1'],footprint='Demo:Land') for n in (1,2,3)},
                   unresolved=[],nets={'A':[['U1','1'],['U2','1']],'B':[['U1','2'],['U3','1']]})
        def compare(tree=current, baseline=current, net='A'):
            return links.compare(index,sx.parse(tree),sx.parse(baseline),net,locate_pad=uid(30))
        self.assertEqual(compare()[0],compare(net='B')[0])
        self.assertIn('U1.1 and U1.2 have reversed assignments',compare()[0])
        self.assertIn('Only on the PCB net · U1.2',compare())
        self.assertNotIn('reversed',str(compare(current.replace(uid(203),uid(99)))))
        for refused in (current.replace('"U3"','"U9"'),current.replace(uid(203),uid(30)),
                        current.replace('(property "Reference" "U3")','(property "Reference" "U3")(variant "A")'),
                        current.replace('(property "Reference" "U3")','(property "Reference" "U3")(net_tie_pad_groups "1,2")')):
            self.assertNotIn('reversed',str(compare(refused,refused)))

    def test_schematic_resistor_trace_checks_both_nets_and_labels(self):
        # A passive tap is not evidence of rail voltage, tolerance or continuity.
        sheet = Path('/owned/Flat.kicad_sch')
        parts = [('U1','Test','Demo:Part',['1']),('R7','51','Device:R_US',['1','2']),('U3','Test','Demo:Part',['1'])]
        symbols, rows, camps, lands = [],[],[],[]
        for i,(ref,value,key,pins) in enumerate(parts,1):
            lib,part=key.split(':')
            terms = ''.join(f'(pin "{pin}" (uuid "{uid(20*i+int(pin))}"))' for pin in pins)
            symbols.append(f'(symbol(lib_id "{key}")(unit 1)(in_bom yes)(on_board yes)(uuid "{uid(i)}")'
                           f'(property "Reference" "{ref}")(property "Value" "{value}")(property "Footprint" "Demo:Land"){terms})')
            rows.append(f'(path "/{uid(i)}"(reference "{ref}")(unit 1)(value "{value}")(footprint "Demo:Land"))')
            camps.append(f'(comp(ref "{ref}")(value "{value}")(footprint "Demo:Land")(libsource(lib "{lib}")(part "{part}"))'
                         f'(sheetpath(names "/")(tstamps "/"))(tstamps "{uid(i)}"))')
            fp=footprint(i,'A' if i==1 else 'B').replace(f'"U{i}"',f'"{ref}"').replace(
                '(sheetname "/")','').replace('A.kicad_sch','Flat.kicad_sch')
            if i==2:
                fp=fp.replace('(pad "1"','(property "Value" "51")(pad "2"(net "A")(pintype "passive")'
                              f'(uuid "{uid(301)}"))(pad "1" (pintype "passive")')
            lands.append(fp)
        schematic = (f'(kicad_sch(version 20211123)(uuid "{uid(9)}") (lib_symbols(symbol "Device:R_US"'
                     '(symbol "R_US_1_1"(pin passive line(name "~")(number "1"))(pin passive line(name "~")(number "2")))))'
                     + ''.join(symbols)+'(sheet_instances(path "/"(page "1")))(symbol_instances'+''.join(rows)+'))')
        report = (f'(export(version "E")(design(source "{sheet}")(tool "Eeschema 10.0.8")'
                  '(sheet(tstamps "/")(name "/")))(variants)(components'+''.join(camps)+')'
                  '(nets(net(name "A")(node(ref "U1")(pin "1"))(node(ref "R7")(pin "2")(pintype "passive")))'
                  '(net(name "B")(node(ref "U3")(pin "1"))(node(ref "R7")(pin "1")(pintype "passive")))))')
        current = '(kicad_pcb(version 20260206)'+''.join(lands)+')'
        old = current.replace('20260206','20211014').replace('(uuid','(tstamp').replace(
            'property "Reference"','fp_text reference').replace('property "Value"','fp_text value').replace(
            '(sheetfile "Flat.kicad_sch")','')
        def read(document=current, source=old, design=schematic, export=report):
            _,closure=links._capture(sheet,design.encode(),copper_snapshot=True)
            index=links._index(sheet,export.encode(),closure,snapshot=True)
            return ' '.join(links.compare(index,sx.parse(document),sx.parse(source),'A',locate_pad=uid(201)))
        self.assertIn('R7.1 is assigned to B. Resistor marked 51.',read())
        self.assertIn('schematic 51 · PCB 52',read(current.replace('"51"','"52"'),old.replace('"51"','"52"')))
        for changed in (current.replace('"51"','"52"'), current.replace('"B"','"V"'),
                        current.replace(uid(203),uid(400)),current.replace('"passive"','"output"')):
            self.assertIn('other connection is unverified',read(changed))
        labeled = current.replace('(sheetfile','(sheetname "/")(sheetfile')
        index=dict(components={
            ref:dict(path='/'+uid(i),sheet='/',file=sheet.name,pins=pins,footprint='Demo:Land')
            for i,(ref,_,_,pins) in enumerate(parts,1)},nets={'A':[['R7','2'],['U1','1']],'B':[['U3','1'],['R7','1']]},
            unresolved=[],resistor_ends={'A':dict(near='2',end='1',resistor='R7',other='B',value='51')})
        def modern(capture):
            return ' '.join(links.compare(index,sx.parse(capture),sx.parse(labeled),'A',locate_pad=uid(201)))
        self.assertIn('R7.1 is assigned to B',modern(labeled))
        for flag in ('(attr smd board_only)','(variant "A")','(net_tie_pad_groups "1,2")'):
            self.assertIn('other connection is unverified',modern(labeled.replace('(property "Value"',flag+'(property "Value"')))
        for bad in (report.replace('part "R_US"','part "C"'),report.replace('"passive"','"input"')):
            self.assertNotIn('R7.1 is assigned',read(export=bad))
        self.assertNotIn('R7.1 is assigned',read(design=schematic.replace('pin passive','pin input')))

    def test_older_root_requires_full_pin_paths_and_matching_pad_ids_in_both_encodings(self):
        index=dict(older_root_only=True,nets={'S':[['U1','1']]},unresolved=[],
                   components={'U1':dict(path='/'+uid(1),sheet='/',file='A.kicad_sch',pins=['1'],footprint='Demo:Land')})
        current = '(kicad_pcb(version 20260206)'+footprint(1,'S').replace('(sheetname "/")','')+')'
        old = (current.replace('20260206','20221018').replace('(uuid','(tstamp')
               .replace('property "Reference"','fp_text reference').replace('(sheetfile "A.kicad_sch")',''))
        def check(before=old,after=current):
            return ' '.join(links.compare(index,sx.parse(after),sx.parse(before),'S'))
        self.assertIn('1 terminal agrees',check())
        for before in (old.replace('20221018','20230201'), old.replace(uid(1),uid(3)),
                       old.replace(uid(201),uid(44)),old.replace(uid(101),uid(201)),
                       old.replace('U1','U2'),old.replace('Demo:Land','ABC:Land'),
                       old[:-1]+f'(segment(tstamp "{uid(201)}")))',
                       old.replace('(pad', '(pad "1" (net "X")) (pad'),
                       old.replace('(pad','(property "Reference" "U1")(pad')):
            self.assertNotIn('terminal agrees',check(before=before))
        for after in (current.replace('A.kicad_sch','B.kicad_sch'), current.replace(uid(101),uid(42)),
                      current.replace('(pad', '(sheetname "/Else/")(pad'), current.replace('20260206','20250513')):
            self.assertNotIn('terminal agrees',check(after=after))
        root = sx.parse(f'(kicad_sch (sheet(uuid "{uid(55)}"))(symbol(uuid "{uid(1)}")))')
        self.assertTrue(links._unique_root_links(root,'A.kicad_sch',index['components']))
        root.append(sx.parse(f'(wire(uuid "{uid(1)}"))'))
        self.assertFalse(links._unique_root_links(root,'A.kicad_sch',index['components']))
        index.pop('older_root_only')
        self.assertNotIn('terminal agrees',check())

    def test_older_shared_drawing_requires_each_sheet_owner_and_both_pcb_encodings(self):
        root = sx.parse(f'(kicad_sch (uuid "{uid(91)}")(sheet (uuid "{uid(11)}"))(sheet (uuid "{uid(12)}")))')
        cell = sx.parse(f'(kicad_sch (uuid "{uid(92)}")(symbol (uuid "{uid(21)}")))')
        pages = [dict(file='A.kicad_sch',ids=(),names=())]
        parts,nets = {},{}
        live,old = '(kicad_pcb(version 20260206)', '(kicad_pcb(version 20221018)'
        for i,side in enumerate(('Left','Right'),1):
            pages.append(dict(file='B.kicad_sch',ids=(uid(10+i),),names=(side,)))
            path = '/'+uid(10+i)+'/'+uid(21)
            parts['U'+str(i)] = dict(sheet='/'+side+'/',path=path,file='B.kicad_sch',pins=['1'],footprint='Demo:Land')
            nets[side] = [['U'+str(i),'1']]
            piece = (footprint(i,side).replace('/'+uid(i),path).replace('sheetname "/"',f'sheetname "{side}"')
                     .replace('A.kicad_sch','B.kicad_sch'))
            live += piece
            old += (piece.replace('(uuid','(tstamp').replace('property "Reference"','fp_text reference')
                    .replace('(sheetname','(property "Sheetname"').replace('(sheetfile','(property "Sheetfile"'))
        old+=')'
        live+=')'
        def valid(a=root,b=cell):
            return links._unique_page_links({'A.kicad_sch':a,'B.kicad_sch':b},pages,parts)
        self.assertTrue(valid())
        self.assertFalse(valid(a=root+[sx.parse(f'(wire(uuid "{uid(12)}"))')]))
        self.assertFalse(valid(b=cell+[sx.parse(f'(wire(uuid "{uid(21)}"))')]))
        self.assertFalse(valid(b=cell+[sx.parse(f'(junction(uuid "{uid(92)}"))')]))
        index=dict(older_contact_paths=True,nets=nets,components=parts,unresolved=[])
        def answer(before=old,after=live):
            return links.compare(index,sx.parse(after),sx.parse(before),'Left',locate_pad=uid(201))[0]
        self.assertIn('U1.1 is on /Left/',answer())
        self.assertIn('U2.1 on /Right/',answer())
        for bad in (old.replace('Sheetname" "Left','Sheetname" "Right'),old.replace(uid(11),uid(12)),
                    old.replace('Sheetfile" "B','Sheetfile" "A'),old.replace('U1','U2'),
                    old.replace('(property "Sheetname" "Left")',''),old.replace(uid(201),uid(44))):
            self.assertNotIn('is on /Left/',answer(before=bad))
        for bad in (live.replace('sheetname "Left','sheetname "Right'),live.replace(uid(11),uid(12)),
                    live.replace(uid(201),uid(202)),live.replace('B.kicad_sch','A.kicad_sch')):
            self.assertNotIn('is on /Left/',answer(after=bad))
        index.pop('older_contact_paths')
        index['older_root_only']=True
        self.assertNotIn('is on /Left/',answer())

    def test_far_side_identity_and_population_holds_preserve_the_near_net(self):
        ids={'J4':1, 'R7':2, 'U3':3, 'C8':4}
        values={'J4':'Test','R7':'330','U3':'ADC','C8':'1n'}
        pads={'J4':[('1','S','passive')], 'R7':[('1','S','passive'),('2','F','passive')],
              'U3':[('8','F','input')], 'C8':[('1','F','passive'),('2','X','passive')]}
        case=dict(resistor='R7', near='1', end='2', target='U3', number='8', label='Vin',
                  capacitor='C8', branch='1', other='F', values=dict(values,C8='1n 50V'))
        index=dict(input_branches={'S':case},unresolved=[],components={},nets={})
        text='(kicad_pcb'
        for ref,i in ids.items():
            path='/'+uid(i)
            index['components'][ref]=dict(sheet='/',file='Board.kicad_sch',path=path,footprint='Test:Land',
                                          pins=[t[0] for t in pads[ref]])
            text+=(f'(footprint "Test:Land"(uuid "{uid(20+i)}")(property "Reference" "{ref}")'
                   f'(property "Value" "{values[ref]}")(path "{path}")(sheetname "/")(sheetfile "Board.kicad_sch")')
            for pin,net,role in pads[ref]:
                index['nets'].setdefault(net,[]).append([ref,pin])
                name='(pinfunction "Vin")' if role=='input' else ''
                text+=f'(pad "{pin}"(net "{net}")(uuid "{uid(100+i*10+int(pin))}")(pintype "{role}"){name})'
            text+=')'
        text+=')'
        def answer(live=text, before=text, target=uid(111)):
            return links.compare(index,sx.parse(live),sx.parse(before),'S',locate_pad=target)
        self.assertIn('Beyond R7 · U3.8 (Vin input) and C8.1',answer()[0])
        self.assertIn('schematic 1n 50V · PCB 1n',str(answer()))
        self.assertNotIn('Beyond R7',str(answer(target=uid(138))))
        renamed=text.replace('(net "F")','(net "Alias")')
        self.assertIn('Net names differ',answer(renamed,renamed)[0])
        self.assertNotIn('Beyond R7',answer(renamed)[0])
        near=f'(uuid "{uid(121)}")(pintype "passive")'
        for bad in (text.replace(near,near.replace('passive','output')),
                    text.replace('(property "Value" "330")','(property "Value" "330")(pad "3"(net "X"))'),
                    text.replace('(kicad_pcb','(kicad_pcb(variant "Alt")'),
                    text.replace('(property "Value" "1n")','(property "DNF" "yes")(property "Value" "1n")'),
                    text.replace('Vin','Vout'),text.replace('input','output'),text.replace('330','390'),
                    text.replace(uid(138),uid(139)),text.replace('(net "X")','(net "F")')):
            self.assertNotEqual(text,bad)
            for result in (answer(bad),answer(before=bad)):
                self.assertIn('J4.1 is on',result[0])
                self.assertNotIn('Beyond R7',str(result))
                self.assertIn('Path unverified',str(result))

    def test_fit_annotation_is_a_hold_not_a_kicad_exclusion(self):
        for name in ('JLC_DNF',' DnP ','not fitted'):
            self.assertTrue(links._uncertain_fit(sx.parse(f'(symbol(property "{name}" "yes"))')))
            comp = sx.parse(f'(comp(fields(field(name "{name}")"0")))')
            self.assertTrue(links._uncertain_fit(comp, exported=True))
            self.assertEqual(links._export_flags(comp), [])
        self.assertFalse(links._uncertain_fit(sx.parse('(symbol(property "DNF" ""))')))

    def test_order_identity_uses_exact_export_and_source_with_no_alias_conflict(self):
        comp = '(comp(footprint "Lib:P")(fields(field(name "LCSC")"C300")(field(name "MPN")"A-3")))'
        sym = '(symbol(property "Footprint" "Lib:P")(property "LCSC" "C300")(property "MPN" "A-3"))'
        def compare(c=comp, s=sym):
            return links._verified_order(sx.parse(c),sx.parse(s))
        self.assertEqual(compare(), {'LCSC':'C300','MPN':'A-3'})
        for before, after in [('Lib:P','Lib:Q'), ('C300','C301'), ('MPN','MFR'), ('A-3','A-4')]:
            self.assertIsNone(compare(comp.replace(before,after)))
            self.assertIsNone(compare(s=sym.replace(before,after)))
        self.assertIsNone(compare(s=sym[:-1]+'(property "LCSC Part" "C299"))'))
        self.assertIsNone(compare(c=comp[:-2]+'(field(name "MPN")"A-3")))'))
        for bad in ('A300','C0','C300/other','${LCSC}', '=C300', 'C300\u202e', 'C300 '):
            self.assertIsNone(compare(comp.replace('C300',bad),sym.replace('C300',bad)))

    def test_compare_only_populated_parts_within_their_own_order_namespace(self):
        index = dict(components={f'R{i}':dict(sheet=f'/Cell {i}/') for i in range(1,6)},
                     assembly={f'R{i}':dict(value=f'{i}k', package='Lib:A', flags=[]) for i in range(1,6)})
        index['assembly']['R3']['flags'] = ['dnp']
        index['assembly']['R2']['package'] = 'Lib:B'
        records = {'R1':dict(LCSC='C7'),'R2':dict(LCSC='C7'),'R3':dict(LCSC='C7'),
                   'R4':dict(Maker='LCSC',MPN='C7'),'R5':dict(LCSC='C7',JLC_DNF='1')}
        group, scope = links.parts_review(index,records)
        self.assertIn('Value, Footprint',group['note'])
        self.assertIn('R2 · /Cell 2/',str(group))
        self.assertEqual(len(group['rows']),2)
        for ref in ('R3','R4','R5'):
            self.assertNotIn(ref,str(group))
        self.assertIn('R3',str(scope))
        self.assertIn('R5',str(scope))
        records['R1'] = dict(Maker='LCSC',MPN='C7')
        group, _ = links.parts_review(index,records)
        self.assertIn('R4',str(group))
        records['R1'] = dict(Maker='Other',MPN='C7')
        self.assertEqual(len(links.parts_review(index,records)),1)

    def test_ambiguous_mfr_is_a_question_not_a_substitution(self):
        index = dict(components={'C1':dict(sheet='/'),'C2':dict(sheet='/Power/')},
                     assembly={ref:dict(value='10u',package='Lib:P',flags=[]) for ref in ('C1','C2')})
        codes = {'C1':dict(LCSC='C9',MFR='Acme'),'C2':dict(LCSC='C9',MPN='B4')}
        note, _ = links.parts_review(index,codes)
        self.assertIn('may mean manufacturer',note['note'])
        self.assertIn('MFR Acme',str(note))
        self.assertNotIn('MPN Acme',str(note))
        del index['components']['C1']
        self.assertEqual(len(links.parts_review(index,codes)),1)

    def test_drawing_contacts_require_three_identical_pin_sets(self):
        sheet = ('(kicad_sch (lib_symbols (symbol "Demo:Probe" (symbol "Probe_1_1" '
                 '(pin input line (name "sense") (number "3"))))) (symbol (lib_id "Demo:Probe") '
                 '(property "Reference" "U7")(pin "3")))')
        def check(raw, pin='3'):
            return links._drawing_contacts(sx.parse(raw), {'U7':'Demo:Probe'}, {'U7':('Probe','Sample')},
                                           {'U7':{pin:('SIG','sense','input')}})
        self.assertEqual(check(sheet), {'U7':dict(library='Demo:Probe', value='Sample', pads={'3':dict(net='SIG', function='sense', type='input')})})
        self.assertEqual(check(sheet),check(sheet.replace('(lib_id','(body_style 1)(lib_id')))
        for before, after in [('pin input','pin output'), ('"sense"','"other"'),
                              ('(lib_id','(body_style 2)(lib_id'),
                              ('(pin "3")','(pin "03")'), ('(number "3")','(number "1")'),
                              ('(pin "3")','(pin "3")(pin "3")'), ('(pin "3")','(pin "3"(alternate "test"))'),
                              ('(lib_id','(lib_name "Other")(lib_id'), ('(lib_symbols','(no_connect)(lib_symbols'),
                              ('(lib_symbols','(variant "Alt")(lib_symbols')]:
            with self.subTest(after=after), self.assertRaises(ValueError):
                check(sheet.replace(before, after))
        with self.assertRaises(ValueError):
            check(sheet, '4')

    def setUp(self):
        self.index = dict(components={f'U{i}':dict(path='/'+uid(i), sheet='/', file='A.kicad_sch',
                        footprint='Demo:Land', pins=['1']) for i in range(1, 4)},
                          unresolved=[], nets={'BUS':[['U1', '1'], ['U2', '1']]})
        self.board = '(kicad_pcb' + footprint(1, 'BUS') + footprint(2, 'BUS') + footprint(3, 'OTHER') + ')'

    def read(self, board, saved=None):
        return '\n'.join(links.compare(self.index, sx.parse(board), sx.parse(saved or board), 'BUS'))

    def test_ordering_scope_counts_sheet_only_entries_and_repeated_silk_without_edit_authority(self):
        from experiments.native_editor_v1 import fabrication_readback
        name, root = 'A.kicad_sch', uid(80)
        self.index['sheets'] = 1
        self.index['nets']['OTHER'] = [['U3','1']]
        self.index['assembly'] = {}
        board = self.board.replace('(path ', '(property "Value" "Demo")(path ')
        symbols = []
        for n in range(1, 5):
            fields = '(property "PROD_ID" "vendor-1")' if n == 1 else ''
            if n <= 3:
                review = sx.parse('(comp(footprint "Demo:Land")(value "Demo"))')
                self.index['assembly']['U'+str(n)] = links._assembly_source(review, '/'+uid(n))
            symbols.append(f'''(symbol (lib_id "Test:Device") (uuid "{uid(n)}") (unit 1)
                (on_board {"yes" if n<=3 else "no"})(in_bom yes)(dnp no)
                (property "Reference" "U{n}")(property "Value" "Demo")
                (property "Footprint" "Demo:Land"){fields}
                (instances(project "B"(path "/{uid(90)}"(reference "U8")(unit 1)))
                          (project "A"(path "/{root}"(reference "U{n}")(unit 1)))))''')
        sheet = f'(kicad_sch (uuid "{root}")(lib_symbols){"".join(symbols)})'
        drawings = ''.join(f'''(footprint "Labels" (layer "B.Cu")(uuid "{uid(n)}")
            (tags "mark") (descr "artwork")
            (attr board_only exclude_from_pos_files exclude_from_bom)
            (property "Reference" "MARK"(layer "B.Fab")(uuid "{uid(n+10)}"))
            (fp_poly (layer "B.SilkS")(uuid "{uid(n+20)}"))
            (group "" (uuid "{uid(n+30)}")(members "{uid(n+20)}")))''' for n in (50,51))
        board = board[:-1]+drawings+')'
        def review(text=board, source=sheet, *, stale=False, original=None, subject=None):
            self.index['files'] = {name:links.check.digest((sheet if stale else source).encode())}
            return links.order_review(self.index, sx.parse(text), sx.parse(original or text),
                                      saved_sheet=(name, source.encode()), subject=subject)
        headline, facts = review()
        self.assertIn('4 of 4', headline)
        self.assertIn('3 on board · 1 schematic only', str(facts))
        self.assertIn('U1, U2, U3, U4', str(facts))
        self.assertIn('Check sourcing for U1', str(facts))
        self.assertIn('2 board-only drawings', str(facts))
        self.assertIn('2 board-only graphics', str(facts))
        self.assertIn('match on 3 of 3 exported pins', str(facts))
        self.assertIn('Copper continuity and circuit behavior unchecked', str(facts))
        changed = board.replace('(path ', '(property "Description" "private field")(path ', 1)
        for subject in ('U2', 'all', None):
            held, notes = review(changed, original=board, subject=subject)
            self.assertIn('U1 description',held)
            self.assertIn('reopen',held)
            self.assertNotIn('private field', str((held,notes)))
            self.assertNotIn('4 of 4', str((held,notes)))
        # Keep the raw census strict when the linked assembly proof is absent.
        self.assertIn('Project pin list unavailable', links.project_pins(
            self.index, sx.parse(board), sx.parse(board))[0])
        stale = review(source=sheet+' ', stale=True)
        self.assertIn('Full BOM field count unavailable', str(stale[1]))
        self.assertNotIn('match on', str(stale))
        functions = {(f'U{n}', '1'):('', 'passive') for n in range(1, 4)}
        def opening(text, original, source=sheet):
            return links._first_review(dict(self.index, project_issues={}), sx.parse(text), sx.parse(original),
                                       ('Supply check', []), {'power'}, functions,
                                       sheets=({name:sx.parse(source)}, {}))
        title, rows = opening(board, board)
        self.assertIn('Start with the supply pins', title)
        self.assertIn('match on 3 of 3 exported pins', str(rows))
        # A marked supply offers a location without populating first_inputs.
        # No artwork exemption should be required for the change to be seen.
        plain = board.replace(drawings,'')
        # Numbered references on unnumbered holes. No exemption for arbitrary
        # unlinked parts, no inferred hardware order and no parity clearance.
        hole = f'''(footprint "MountingHole:MountingHole_2.1mm"
            (uuid "{uid(701)}")(property "Reference" "MH1")
            (attr exclude_from_pos_files exclude_from_bom)
            (pad "" np_thru_hole circle (at 0 0)(size 2.1 2.1)(drill 2.1)
            (layers "*.Cu" "*.Mask")(uuid "{uid(702)}")))'''
        mounted = plain[:-1]+hole+')'
        summary, items = review(mounted, subject='all')
        self.assertIn('4 of 4', summary)
        self.assertEqual(summary.count('Show findings'), 1)
        self.assertIn('MH1 · unplated', str(items))
        self.assertIn('PCB references outside the schematic export', str(items))
        self.assertIn('MH1 · unplated', str(review(mounted, subject='U2')))
        title, notes = opening(mounted, mounted)
        self.assertTrue(title.startswith('Start with the supply pins'))
        self.assertIn('excluded mounting holes', title)
        self.assertNotIn('Ordering fields', title)
        self.assertIn('Ordering fields to review · 4 of 4', str(notes))
        self.assertIn('PCB references outside the schematic export', str(notes))
        state = set()
        summary, detail = links._first_review(dict(self.index, project_issues={}),
            sx.parse(mounted), sx.parse(mounted), ('Supply check', []), state, functions,
            sheets=({name:sx.parse(sheet)}, {}))
        self.assertIn('Check the mounting holes', summary)
        self.assertIn('pin_coverage_hold', state)
        self.assertIn('Ordering fields to review · 4 of 4', summary)
        self.assertIn('U1, U2, U3, U4', str(detail))
        self.assertNotIn('Ordering fields to review', str(opening(mounted, mounted, sheet.replace(
            '(in_bom yes)', '(in_bom no)', 1))))
        altered = mounted.replace('(at 0 0)(size 2.1', '(at 1 0)(size 2.1')
        self.assertIn('Changed since opening', review(altered, original=mounted)[0])
        self.assertNotIn('4 of 4', str(review(altered, original=mounted)))
        for old, new in [('np_thru_hole', 'thru_hole'), ('(pad ""', '(pad "1"'),
                         ('(at 0 0)(size 2.1', '(net "A")(at 0 0)(size 2.1'),
                         ('exclude_from_bom', ''), ('"MH1"', '"u1"'),
                         ('(attr exclude', '(property "MPN" "A")(attr exclude'),
                         ('(attr exclude', '(path "/hole")(attr exclude'),
                         ('(attr exclude', '(variant "test")(attr exclude'),
                         ('(drill 2.1)', '(drill 1.0)'), (uid(702), uid(701))]:
            unsafe = mounted.replace(old, new)
            self.assertNotEqual(unsafe, mounted)
            refused = review(unsafe, subject='all')
            self.assertNotIn('4 of 4', str(refused))
            self.assertLessEqual(refused[0].count('Show findings'), 1)
        # A second real contact issue still takes precedence.
        split = mounted.replace('"BUS"', '"BAD"', 1)
        self.assertIn('Start with the pin assignments', opening(split, split)[0])
        with self.assertRaises(ValueError):
            links._ordering_board(sx.parse(mounted), self.index, set())
        changed = plain.replace('(property "Value" "Demo")','(property "Value" "Other")',1)
        state, navigation = {'power'}, []
        title, rows = links._first_review(dict(self.index, project_issues={}),sx.parse(changed),
                                        sx.parse(plain),('Supply check', ['Verify this source.']),
                                        state, functions, sheets=({name:sx.parse(sheet)}, {}),
                                        navigation=navigation, first_inputs=[],
                                        power_targets=[dict(reference='U2',number='1',uuid=uid(202))])
        self.assertIn('U1 value',title)
        self.assertIn('pin_coverage_hold',state)
        self.assertFalse(navigation)
        self.assertNotIn('Select the marked pad',title)
        self.assertIn('Verify this source.',rows)
        moved = board.replace('(net "BUS")', '(net "OTHER")', 1)
        title, rows = opening(moved, moved)
        self.assertIn('Start with the pin assignments', title)
        self.assertIn('Schematic BUS splits', str(rows))
        self.assertNotIn('match on', str(opening(moved, board)))
        self.index['export_no_connect'] = {'U1':['1'], 'U2':['1']}
        separated = board.replace('(net "BUS")', '(net "AUX")', 1)
        _, rows = review(separated)
        self.assertIn('marked no-connect', str(rows))
        self.assertNotIn('splits on the PCB', str(rows))
        self.index['export_no_connect'].pop('U2')
        self.assertIn('Schematic BUS splits', str(review(separated)))
        del self.index['export_no_connect']
        mismatch = board.replace('"Value" "Demo"', '"Value" "2k"', 1)
        self.assertNotIn('match on', str(opening(mismatch, mismatch)))
        for altered in (board.replace('"mark"', '"edited"', 1), board.replace('B.SilkS', 'F.SilkS', 1),
                        board.replace(uid(70),uid(78)), board.replace('(fp_poly', '(fp_poly (pts (xy 1 2))', 1)):
            self.assertNotIn('match on', str(review(altered, original=board)))
            self.assertNotIn('match on', str(opening(altered, board)))
        for altered, finding in ((board.replace('(pad "1"', '(pad "8"', 1), 'missing pad number'),
                                 (board.replace('(net "BUS")', '(net "OTHER")', 1), 'Schematic BUS splits on the PCB'),
                                 (board.replace('(net "OTHER")','(net "AUX")'), 'Different or empty labels · U3.1'),
                                 (board.replace(uid(201), uid(202)), 'assignments unavailable')):
            rows = str(review(altered, subject='U1')[1])
            self.assertIn(finding, rows)
            self.assertNotIn('match on 3 of 3', rows)
            self.assertNotIn('match on 3 of 3', str(review(altered, original=board)))
        with self.assertRaises(ValueError):
            fabrication_readback._part_data(sx.parse(board), sx.parse(sheet))
        self.assertEqual(len(sx.children(sx.parse(board),'footprint')), 5)
        for unsafe in (board.replace('B.SilkS','B.Cu'), board.replace('board_only ',''),
                       board.replace('(tags', '(pad "2")(tags', 1),
                       board.replace('MARK','u1'), board.replace('MARK','U4'), board.replace(uid(51),uid(50)),
                       board.replace('(path ', '(variants(variant "A"))(path ', 1),
                       board.replace('members "'+uid(70), 'members "'+uid(71)),
                       board.replace('exclude_from_bom','allow_missing_courtyard'),
                       board.replace('(descr','(variant "B")(descr',1),
                       board.replace('tags "mark"', 'tags "mark") (net 7'),
                       board.replace('"/'+uid(1)+'"', '"/'+uid(2)+'"')):
            with self.subTest(unsafe=unsafe):
                self.assertNotIn('4 of 4', review(unsafe)[0])
                self.assertNotIn('match on', str(review(unsafe)))
        for altered in (sheet.replace(uid(90),root), sheet.replace('project "A"', 'project "C"'),
                        sheet.replace('unit 1', 'unit 2', 1), sheet.replace('PROD_ID','MPN'),
                        sheet.replace('(dnp no)', '(dnp yes)',1), sheet.replace('PROD_ID','DNP'),
                        sheet.replace(uid(4),'00000000-0000-0000-0000-000000000000'), sheet.replace(uid(4),root),
                        sheet[:-1]+f'(wire (uuid "{uid(4)}")))',
                        sheet.replace('(on_board no)', '(on_board no)(variants(variant "Alt"))'),
                        sheet[:-1]+'(rule_area))', sheet[:-1]+'(variants))',
                        sheet.replace('(on_board yes)', '(on_board yes)(variant "alt")', 1),
                        sheet[:-1]+'(variant "new"))'):
            with self.subTest(altered=altered):
                self.assertNotIn('4 of 4', review(source=altered)[0])
                self.assertNotIn('match on', str(opening(board, board, altered)))
        self.assertNotIn('4 of 4', review(source=sheet+' ', stale=True)[0])
        self.assertIn('4 of 4', review(source=sheet.replace(uid(4),uid(0)))[0])
        self.assertIn('unavailable',review(source=sheet.replace('PROD_ID','DNP'))[0])
        changed = board.replace('(path ', '(property "MPN" "A")(path ',1)
        self.assertNotIn('of 4', review(changed, original=board)[0])
        headline, rows = review(changed)
        self.assertIn('3 of 4', headline)
        self.assertIn('PCB + schematic', headline)
        self.assertIn('Part number on PCB only · 1 (U1)', str(rows))
        headline, rows = review(changed, subject='U1')
        self.assertIn('U1 · Missing manufacturer', headline)
        self.assertIn('Part number · PCB only', rows)
        self.assertIn('Check BOM sourcing', str(rows))
        self.assertIn('match on 3 of 3 exported pins', str(rows))
        self.assertNotIn('U2, U3, U4', str(rows))
        self.assertNotIn('vendor-1', str(rows))
        self.assertIn('Schematic only ·', str(review(subject='U4')[1]))
        self.assertIn('No matching BOM entry', review(subject='U6')[0])
        self.assertNotIn('U1 · Missing', review(source=sheet+' ', stale=True, subject='U1')[0])

    def test_missing_instance_paths_only_offer_label_comparison_and_never_join(self):
        import copy
        name = 'A.kicad_sch'
        sheets = {name: ('(kicad_sch(uuid "'+uid(77)+'")'+
                         ''.join(f'(symbol(uuid "{uid(i)}"))' for i in range(1,4))+')').encode()}
        index = copy.deepcopy(self.index)
        index.update(sheets=1,project_issues={},assembly={r:dict(path=part['path'],flags=[],value='Demo',package='Demo:Land')
                                      for r,part in index['components'].items()})
        index['nets']['OTHER'] = [['U3','1']]
        raw = self.board
        for i in range(1,4):
            raw = raw.replace(f'(path "/{uid(i)}")','(property "Value" "Demo")')
        tree = sx.parse(raw)
        def read(text=raw, baseline=None):
            board = sx.parse(text)
            return links.sheet_review(sheets,name,board,baseline or board,index=index)
        summary, rows = read()
        self.assertIn('3 footprints have no schematic path',summary)
        self.assertIn('3 of 3 share reference',str(rows))
        self.assertIn('No schematic identity verified',str(rows))
        self.assertIn('Check schematic links',links.assembly_review(index,tree,tree)[0])
        self.assertIn('No pin match confirmed',links.compare(index,tree,tree,'BUS')[0])
        self.assertIn('1 of 3 share reference',str(read(raw.replace('net "BUS"','net "new"',1))))
        self.assertIn('Check package or value',str(read(raw.replace('"Demo"','"other"',1))))
        # A different footprint and several lands on a single pin should
        # surface a useful discrepancy, never substitute for a missing path.
        repeated = raw.replace('(pad "1"', f'(pad "1"(net "BUS")(uuid "{uid(801)}"))(pad "1"',1)
        repeated = repeated.replace('"Demo:Land"', '"Land"',1).replace('"Demo"','"other"',1)
        index['nets']['BUS'].remove(['U1','1'])
        index['nets']['unconnected-label'] = [['U1','1']]
        summary,detail=read(repeated)
        self.assertIn('U1.1 · 2 PCB pads on BUS',summary)
        self.assertIn('unconnected-label (one pin in export)',summary)
        self.assertNotIn('marks this pin no-connect',summary)
        self.assertIn('Value on PCB · other\nOn schematic · Demo','\n'.join(detail))
        self.assertIn('Footprint on PCB · Land\nOn schematic · Demo:Land','\n'.join(detail))
        index['export_no_connect']={'U1':['1']}
        self.assertIn('marks this pin no-connect',read(repeated)[0])
        self.assertIn('No schematic identity verified',str(read(repeated)))
        self.assertIn('1 PCB pad on BUS, 1 PCB pad on N',read(repeated.replace('net "BUS"','net "N"',1))[0])
        holes=repeated.replace('(pad "1"', f'(pad "" np_thru_hole circle(uuid "{uid(802)}"))'
                                           f'(pad "A8"(uuid "{uid(803)}"))(pad "1"',1)
        rows=read(holes)[1]
        self.assertIn('PCB only · A8',str(rows))
        self.assertIn('Unnumbered pads or holes',str(rows))
        self.assertNotIn('(empty)',str(rows))
        _,pages,*_=links.hierarchy._instance_index({name:sx.parse(sheets[name].decode())},name)
        def first(layout,opening=None):
            return links._first_review(index,sx.parse(layout),sx.parse(opening or layout),
                    ('Supply review',['Keep this power warning']),{'power'},
                    {(r,n):('','passive') for pins in index['nets'].values() for r,n in pins},
                    sheets=({name:sx.parse(sheets[name].decode())},pages))
        top,facts=first(holes)
        self.assertIn('2 PCB pads on BUS',top)
        self.assertIn('compared by reference only',top)
        self.assertIn('Keep this power warning',facts)
        self.assertIn('Also check the supply wiring',top)
        self.assertNotIn('2 PCB pads on BUS',str(first(holes,raw)))
        alone=raw.replace('net "BUS"','net ""',1)
        self.assertIn('no PCB net and marked no-connect',str(read(alone)))
        self.assertNotIn('2 PCB pads',str(read(repeated,tree)))
        self.assertNotIn('2 PCB pads',str(read(repeated.replace('(pad','(attr dnp)(pad',1))))
        self.assertNotIn('2 PCB pads',str(read(repeated.replace(uid(801),uid(201)))))
        del index['export_no_connect'],index['nets']['unconnected-label']
        index['nets']['BUS'].append(['U1','1'])
        self.assertIn('2 of 3 share reference',str(read(raw.replace('(pad','(attr dnp)(pad',1))))
        for changed in (raw.replace('"Demo"','"other"',1),raw.replace('net "BUS"','net "N"',1),
                        raw.replace('(pad','(net_tie_pad_groups "1,2")(pad',1),
                        raw.replace('kicad_pcb','kicad_pcb(variant "Test")'),
                        raw.replace(uid(202),uid(201)),raw.replace(uid(102),uid(101))):
            self.assertNotIn('3 of 3 share reference',str(read(changed,tree)))
        index['unresolved'] = ['U1']
        self.assertIn('Label comparison unavailable',str(read()))

    def test_flat_root_links_do_not_authorize_missing_partial_or_mixed_ownership(self):
        root = sx.parse('(kicad_sch' + ''.join(f'(symbol(uuid "{uid(i)}"))' for i in range(1,4)) + ')')
        parts = self.index['components']
        self.assertTrue(links._verified_root_paths(root, 'A.kicad_sch', parts))
        for item in (['uuid', uid(1)], ['sheet'], ['variant']):
            self.assertFalse(links._verified_root_paths(root+[item], 'A.kicad_sch', parts))
        self.assertFalse(links._verified_root_paths(root, 'B.kicad_sch', parts))
        self.index.update(root_paths=True, sheets=1)
        original = self.board.replace('(kicad_pcb','(kicad_pcb(version 20260206)')
        raw = original.replace('(sheetname "/")(sheetfile "A.kicad_sch")','')
        self.assertIn('Root sheet matched', self.read(raw))
        self.assertIn('No pin match', self.read(raw, original))
        for a,b in [('(path','(sheetname "/")(path'), ('(path','(sheetfile "A.kicad_sch")(path'),
                    ('(path','(attr board_only)(path'), (uid(1), uid(3)), ('Demo:Land','Other:Land'),
                    ('20260206','20241229'), ('(path','(variant "X")(path')]:
            with self.subTest(edit=b):
                self.assertIn('No pin match', self.read(raw.replace(a,b,1)))
        with self.assertRaises(ValueError):
            links._members(sx.parse(raw), 'BUS', parts)
        self.index['sheets']=2
        self.assertIn('No pin match', self.read(raw))

    def test_find_selected_land_across_reused_nested_page(self):
        tree = sx.parse(self.board)
        for i in (1, 2):
            sheet = f'/Sensors/Channel {i}/'
            path = '/' + uid(44) + '/' + uid(44+i) + '/' + uid(i)
            self.index['components'][f'U{i}'].update(sheet=sheet, file='sch/Cell.kicad_sch', path=path)
            for key, value in [('path', path), ('sheetname', sheet), ('sheetfile', 'sch/Cell.kicad_sch')]:
                sx.one(tree[i], key)[1] = f'"{value}"'
        def locate(selected=202, live=tree):
            return links.compare(self.index, live, tree, 'BUS', locate_pad=uid(selected))
        rows = locate()
        self.assertIn('U2.1 is on /Sensors/Channel 2/', rows[0])
        self.assertIn('2 sheets', rows[0])
        self.assertEqual(rows[1:3], ['/Sensors/Channel 2/ · sch/Cell.kicad_sch · U2.1',
                                     '/Sensors/Channel 1/ · sch/Cell.kicad_sch · U1.1'])
        self.assertIn('U1.1 is on', locate(201)[0])
        self.assertIn('Select one numbered', locate(203)[0])
        for key in ('path', 'sheetname', 'sheetfile', 'uuid'):
            changed = sx.clone(tree)
            sx.one(changed[1],key)[1] = '"Other.kicad_sch"' if key == "sheetfile" else sx.one(changed[2],key)[1]
            self.assertNotIn('Cell.kicad_sch', str(locate(live=changed)))
        self.index['components']['U2']['sheet'] = '/Sensors/\u202eChannel 2/'
        sx.one(tree[2], 'sheetname')[1] = '"/Sensors/\u202eChannel 2/"'
        self.assertIn('No reliable', locate()[0])

    def test_page_lookup_keeps_pin_holds_and_counts_shared_lands_once(self):
        tree = sx.parse(self.board.replace(footprint(1,'BUS'), footprint(1,'BUS','BUS')))
        def locate():
            return links.compare(self.index, tree, tree, 'BUS', locate_pad=uid(301))
        self.assertIn('U1.1 is on the root sheet', locate()[0])
        self.assertIn('2 terminals agree across 3 assigned pads', str(locate()))
        self.index['nets']['BUS'].pop()
        self.assertIn('disagree', locate()[0])
        self.assertNotIn('root sheet', str(locate()))
        self.index['unresolved'] = ['U1']
        self.assertIn('Check the saved symbol instances', locate()[0])
        self.assertNotIn('root sheet', str(locate()))

    def test_resistor_conflict_maps_both_ends_without_authorizing_a_value(self):
        name = 'A.kicad_sch'
        root = uid(901)
        declared, components, pads = [], [], []
        for i, ref in enumerate(('R8','U2','U3'),1):
            resistor = i == 1
            kind, mark = ('R','2K2') if resistor else ('X','other')
            pins = ''.join(f'(pin "{n}"(uuid "{uid(i*10+n)}"))' for n in ([1,2] if resistor else [1]))
            declared.append(f'''(symbol(lib_id "Device:{kind}")(unit 1)(uuid "{uid(i)}")
                (on_board yes)(in_bom yes)(dnp no)(property "Reference" "{ref}")
                (property "Value" "{mark}")(property "Footprint" "Demo:Land"){pins}
                (instances(project "A"(path "/{root}"(reference "{ref}")(unit 1)))
                  (project "Other"(path "/{uid(902)}"(reference "Other{i}")(unit 1)))))''')
            components.append(f'''(comp(ref "{ref}")(libsource(lib "Device")(part "{kind}"))
                (footprint "Demo:Land")(value "{mark}")(sheetpath(names "/")(tstamps "/"))(tstamps "{uid(i)}"))''')
            land = footprint(i, 'B' if i==3 else 'A').replace(f'"U{i}"',f'"{ref}"')
            if resistor:
                land = land.replace('(pad "1"', f'''(property "Value" "4.7k")
                    (pad "2"(net "B")(pintype "passive")(uuid "{uid(351)}"))(pad "1"(pintype "passive")''')
            pads.append(land)
        board = '(kicad_pcb'+''.join(pads)+')'
        library = '(symbol "Device:R"(symbol "R_1_1"'+''.join(
            f'(pin passive line(at 0 0 0)(name "~")(number "{n}"))' for n in (1,2))+'))'
        symbols = f'(kicad_sch(uuid "{root}")(lib_symbols {library})'+''.join(declared)+')'
        report = f'''(export(version "E")(design(source "{name}")(tool "Eeschema 10.0.8")
          (sheet(tstamps "/")(name "/")))(variants)(components{''.join(components)})
          (nets(net(name "A")(node(ref "R8")(pin "1")(pintype "passive"))(node(ref "U2")(pin "1")))
               (net(name "B")(node(ref "R8")(pin "2")(pintype "passive"))(node(ref "U3")(pin "1")))))'''
        def review(raw=board, sheet=symbols, export=report, prior=None):
            closure = ({name:sx.parse(sheet)},[dict(file=name,ids=(),names=())],{name:{'/'+root}},root,'A')
            index = links._index(Path(name),export.encode(),closure,snapshot=True)
            return str(links.order_review(index,sx.parse(raw),sx.parse(prior or raw)))
        good = review()
        self.assertIn('2K2 · PCB 4.7k',good)
        self.assertIn('R8.1 shares a net with U2.1',good)
        self.assertIn('R8.2 shares a net with U3.1',good)
        self.assertIn('0.46809×',good)
        self.assertIn('Same nominal resistance',review(board.replace('4.7k','2200R')))
        # Deliberately pass an incomplete field inventory. Neither it nor the
        # saved copy can vouch for the live resistor's terminal membership.
        closure = ({name:sx.parse(symbols)},[dict(file=name,ids=(),names=())],{name:{'/'+root}},root,'A')
        index = links._index(Path(name),report.encode(),closure,snapshot=True)
        full = sx.parse(board[:-1] + footprint(4, 'A') + ')')
        projected = sx.parse(board)
        guarded = str(links.assembly_review(index, full, full, assembly_views=(projected, projected)))
        self.assertIn('2K2 · PCB 4.7k',guarded)
        self.assertNotIn('shares a net',guarded)
        self.assertNotIn('0.46809',guarded)
        for held in (review(board.replace('4.7k','4701')),review(board.replace('4.7k','4m7')),
                     review(board.replace('(pad "2"','(attr dnp)(pad "2"')),
                     review(sheet=symbols.replace('pin passive','pin output',1)),
                     review(export=report.replace('pintype "passive"','pintype "input"',1)),
                     review(board.replace(uid(351),uid(352)),prior=board),
                     review(board.replace('(net "B")','(net "A")',1))):
            self.assertIn('Confirm the intended value',held)
            self.assertNotIn('shares a net',held)
            self.assertNotIn('0.46809',held)

    def test_follow_a_passive_from_either_end_and_check_the_far_assignment(self):
        part = sx.parse(footprint(1, 'BUS'))
        part[-1].append(['pintype','"passive"'])
        part.extend([['property','"Value"','"5 A"'],
                     sx.parse(f'(pad "2" (net "OTHER") (uuid "{uid(900)}") (pintype "passive"))')])
        self.index['components']['U1']['pins'].append('2')
        self.index.update(two_pin={'U1':['BUS','OTHER']}, assembly={'U1':links._assembly_fields(part)})
        self.index['nets']['OTHER'] = [['U1','2'],['U3','1']]
        tree = sx.parse(self.board)
        tree[1] = part
        def show(board, net='BUS', selected=201):
            return '\n'.join(links.across_part(self.index, board, tree, net, uid(selected)))
        self.assertIn('U1.2 on OTHER shares its net with U3.1', show(tree))
        self.assertIn('U1.1 on BUS shares its net with U2.1', show(tree,'OTHER',900))
        self.assertEqual(show(tree, selected=202), '')
        self.assertIn('unconfirmed', show(tree, selected=900))
        for path,text in [((1,-1,2,1),'BUS'), ((1,-1,4,1),'power_out'), ((1,-2,2),'8 A'),
                          ((3,-1,2,1),'CHANGED')]:
            changed = sx.clone(tree)
            node = changed
            for step in path[:-1]:
                node = node[step]
            node[path[-1]] = f'"{text}"'
            self.assertIn('unconfirmed', show(changed))
        part.append(['attr','dnp'])
        self.assertIn('unconfirmed', show(tree))

    def test_pin_census_checks_all_repeated_hidden_graphic_fields(self):
        def mark(n):
            return (f'(footprint "Graphic" (layer "F.Cu") (uuid "{uid(n)}")'
                    f'(property "Reference" "" (uuid "{uid(n+1)}") (layer "F.SilkS"))'
                    f'(property "Description" "" (uuid "{uid(950)}") (hide yes) (layer "F.Fab"))'
                    f'(fp_line (uuid "{uid(n+2)}") (layer "F.SilkS")))')
        board = self.board[:-1] + mark(901) + mark(911) + ')'
        self.assertIn('all 2 terminals agree', self.read(board))
        for before, after in [(uid(950),uid(201)),(uid(911),uid(901)),('hide yes','hide no'),
                              ('"Description" ""','"Description" "source"'),('F.SilkS','F.Cu'),
                              ('(fp_line','(pad "3" (net "OTHER")) (fp_line'),
                              ('(fp_line','(path "/other") (fp_line'),('fp_line','zone'),
                              ('"Graphic"', '(pad "4" (net "BUS"))')]:
            self.assertNotIn('agree', self.read(board.replace(before,after)))

    def test_select_one_regulator_and_hold_unselected_enable_changes(self):
        stage = dict(refs=['U1'], nodes=['A','B','C'], functions={'1':'VIN','2':'EN','3':'GND','4':'VOUT'},
                     pin_types={'1':'power_in','2':'input','3':'power_in','4':'power_out'}, rows=['Example'])
        fp = sx.parse(footprint(1, 'A'))
        fp.pop()
        fp.append(sx.parse('(property "Value" "Example")'))
        groups = {}
        for i,name in enumerate('AABC',1):
            fn,typ = stage['functions'][str(i)],stage['pin_types'][str(i)]
            fp.append(sx.parse(f'(pad "{i}" (pinfunction "{fn}") (pintype "{typ}") (net "{name}") (uuid "{uid(20+i)}"))'))
            groups.setdefault(name,[]).append(['U1',str(i)])
        self.index['components']['U1']['pins'] = list(stage['functions'])
        self.index.update(nets=groups, regulators={'U1':stage}, assembly={'U1':links._assembly_fields(fp)})
        board = ['kicad_pcb',fp]
        def show(tree):
            return links.regulator_review(self.index, tree, board, 'C', uid(24))[0]
        self.assertEqual(show(board), 'Example')
        for key,value in [('net','B'), ('pinfunction','VIN'), ('pintype','passive')]:
            modified = sx.clone(board)
            sx.one(sx.children(modified[1],'pad')[1],key)[1] = f'"{value}"'
            self.assertIn('held',show(modified))
            if key == 'net':
                with self.assertRaisesRegex(links.PinNetDifference,'U1.2 EN · schematic A, saved PCB B'):
                    links._circuit_members(self.index, modified, modified, stage)
        self.assertEqual(links.regulator_review(self.index,board,board,'C',uid(999)),[])

    def supply_geometry(self, *, custom=False, contacts=False, reversed_pair=False):
        root = uid(100)
        sheet = Path('Demo.kicad_sch')
        board = '(kicad_pcb(version 20260206)(layers(0 "F.Cu" signal)(2 "B.Cu" signal)(25 "Edge.Cuts" user))'
        libs = symbols = comps = ''
        nodes = {'Rail':'', 'Return':''}
        parts = [('U1','Demo:IC','IC',('AVDD','AVSS')),
                 ('C2','Shop:Part_0402' if custom else 'Device:C','100nF',('~','~'))]
        if contacts:
            parts.append(('X7','Shop:Entry','Breakout',('Pin_1','Pin_2')))
        if reversed_pair:
            parts.append(('J4','Shop:Other','Jack',('Pin_1','Pin_2')))
        for i,(ref,kind,value,names) in enumerate(parts,1):
            lib,key = kind.split(':')
            role = 'power_in' if i==1 else 'passive'
            stamp = uid(i)
            pins = placed = lands = ''
            for j,(name,net) in enumerate(zip(names,reversed(nodes) if ref=='J4' else nodes),1):
                pins += f'(pin {role} line(at {j} 0 0)(name "{name}")(number "{j}"))'
                placed += f'(pin "{j}"(uuid "{uid(100+i*10+j)}"))'
                function = f'(pinfunction "{name}")' if i!=2 else ''
                nodes[net] += f'(node(ref "{ref}")(pin "{j}")(pintype "{role}"){function})'
                lands += (f'(pad "{j}" smd rect(at {j} 0)(layers "F.Cu")(size 0.6 0.6)(uuid "{uid(i*10+j)}")'
                          f'(net "{net}"){function}(pintype "{role}"))')
            props = f'(property "Reference" "{ref}")(property "Value" "{value}")'
            description = ''
            fields = ''
            if custom and i == 2:
                description = '(description "Unpolarized capacitor")'
                props += '(property "Description" "Unpolarized capacitor")'
                fields = ('(property "Reference" "C")(property "Value" "100nF")(property "Footprint" "P:S")'
                          '(property "Description" "Unpolarized capacitor")')
            libs += f'(symbol "{kind}"{fields}(symbol "{key}_1_1"{pins}))'
            symbols += (f'(symbol(lib_id "{kind}")(uuid "{stamp}")(unit 1){placed}(in_bom yes)(on_board yes)(dnp no)'
                        f'{props}(property "Footprint" "P:S")(instances(project "Demo"'
                        f'(path "/{root}"(reference "{ref}")(unit 1)))))')
            comps += (f'(comp(ref "{ref}")(value "{value}"){description}(libsource(lib "{lib}")(part "{key}"))(footprint "P:S")'
                      f'(sheetpath(names "/")(tstamps "/"))(tstamps "{stamp}"))')
            board += (f'(footprint "P:S"(uuid "{uid(50+i)}")(path "/{stamp}")(layer "F.Cu")(at 0 {i})(attr smd)'
                      f'(sheetfile "{sheet}")(sheetname "/"){props}{lands})')
        board += ')'
        source = f'(kicad_sch(uuid "{root}")(lib_symbols{libs}){symbols})'.encode()
        nets = ''.join(f'(net(name "{k}"){v})' for k,v in nodes.items())
        export = (f'(export(version "E")(design(source "{sheet}")(tool "Eeschema 10.0.8")(sheet(name "/")(tstamps "/")))'
                  f'(variants)(components{comps})(nets{nets}))').encode()
        return board, sheet, source, export

    def test_supply_contacts_follow_verified_labels_not_names_or_proximity(self):
        board, sheet, source, export = self.supply_geometry(contacts=True)

        def ask(saved=board, live=board, text=source, netlist=export, *, named=False):
            return links.snapshot_supply({sheet.name:text},sheet,netlist,sx.parse(saved),sx.parse(live),
                                         '' if named else 'Rail','' if named else uid(11),
                                         'U1' if named else 'selected','supplies')

        summary, rows = ask()
        self.assertIn('X7.1',summary)
        self.assertIn('X7.2',summary)
        self.assertIn('X7.1 · Rail',str(rows))
        self.assertIn('X7.2 · Return',str(rows))
        self.assertIn('direction unverified',str(rows))
        from experiments.native_editor_v1 import native_intent
        question, = [r.split('“')[1].split('”')[0] for r in rows if 'Check sourcing for ' in r]
        self.assertEqual(native_intent.snapshot_order_subject(question),'X7')
        self.assertIn('Missing manufacturer and part number',str(rows))
        self.assertNotIn('X7.2',ask(named=True)[0])
        # The package is a numbered passive interface, not an inferred supply or connector.
        for old,new in [('(net "Return")(pinfunction "Pin_2")','(net "Else")(pinfunction "Pin_2")'),
                        ('(pinfunction "Pin_2")','(pinfunction "Pin_7")'),
                        ('(pinfunction "Pin_2")','(pinfunction "Pin_2_2")'),
                        (uid(32),uid(31)), (uid(32),uid(82)), (uid(53),uid(83)),
                        ('(net "Return")(pinfunction "AVSS")','(net "Else")(pinfunction "AVSS")'),
                        ('(at 0 3)(attr smd)','(at 0 3)(attr smd)(net_tie_pad_groups "1,2")')]:
            self.assertIn(old,board)
            altered = board.replace(old,new)
            for side in ('saved','live'):
                with self.subTest(field=new,side=side):
                    self.assertNotIn('X7.2',ask(**{side:altered})[0])
            if old not in (uid(32), uid(53)) or new==uid(31):
                self.assertNotIn('X7.2',ask(saved=altered,live=altered)[0])
        for old,new in [(uid(132),uid(131)),('Pin_2','Pin_1'),('AVSS','GND')]:
            self.assertIn(old.encode(),source)
            self.assertNotIn('X7.2',ask(text=source.replace(old.encode(),new.encode()))[0])
        changed = export.replace(b'(pinfunction "Pin_2")',b'(pinfunction "Pin_9")')
        self.assertNotEqual(export,changed)
        self.assertNotIn('X7.2',ask(netlist=changed)[0])

    def test_different_contact_numbers_require_review_without_declaring_a_wiring_error(self):
        board, sheet, source, export = self.supply_geometry(contacts=True,reversed_pair=True)
        def ask(text):
            return links.snapshot_supply({sheet.name:source},sheet,export,sx.parse(text),sx.parse(text),
                                         'Rail',uid(11),'selected','supplies')
        summary, rows = ask(board)
        self.assertIn('J4.2 / J4.1',summary)
        self.assertIn('X7.1 / X7.2',summary)
        self.assertIn('Pin order differs',summary)
        self.assertIn('J4.2 · Rail',str(rows))
        self.assertIn('J4.1 · Return',str(rows))
        # A package with an unverified contact should never hide a verified pair.
        summary, rows = ask(board.replace('(pinfunction "Pin_2")','(pinfunction "Pin_7")',1))
        self.assertIn('J4.2 / J4.1',summary)
        self.assertNotIn('X7.1 / X7.2',summary)
        self.assertNotIn('Pin order differs',summary)

    def test_value_named_part_needs_agreeing_capacitor_description_for_geometry_only(self):
        board, sheet, source, export = self.supply_geometry(custom=True)
        def ask(saved=board, live=board, text=source, netlist=export, *, accepted=False):
            targets = []
            summary, rows = links.snapshot_supply({sheet.name:text},sheet,netlist,sx.parse(saved),sx.parse(live),
                                                   'Rail',uid(11),'selected','supplies',locations=targets)
            if accepted:
                self.assertEqual(targets,[dict(reference='C2',number='1',uuid=uid(21))])
                self.assertIn('1.000 mm between centres',str(rows))
                self.assertIn('Part type from matching project descriptions',str(rows))
                self.assertIn('Actual drive unverified',summary)
            else:
                self.assertFalse(targets)
                self.assertNotIn('between centres',str(rows))
                self.assertNotIn('four pad assignments',str(rows))
        ask(accepted=True)
        for src, dst in [(b'Unpolarized capacitor',b'Not a capacitor'),
                         (b'"Reference" "C"',b'"Reference" "R"'),
                         (b'"Value" "100nF"',b'"Value" "10nF"'),
                         (b'"Description"',b'"description"'), (b'pin passive',b'pin input')]:
            self.assertIn(src,source)
            ask(text=source.replace(src,dst,1))
        ask(text=source.replace(b'"C2")(property "Value" "100nF")(property "Description" "Unpolarized capacitor"',
                                b'"C2")(property "Value" "100nF")(property "Description" "Unknown"'))
        ask(netlist=export.replace(b'Unpolarized capacitor',b'Unknown'))
        pin = f'(pin "1"(uuid "{uid(121)}"))'.encode()
        self.assertIn(pin,source)
        for label, alternate in {
                'repeated row':source.replace(pin,pin+pin),
                'duplicate ID':source.replace(uid(122).encode(),uid(121).encode()),
                'symbol collision':source.replace(uid(122).encode(),uid(1).encode()),
                'IC collision':source.replace(uid(112).encode(),uid(111).encode()),
                'nil':source.replace(uid(122).encode(),b'00000000-0000-0000-0000-000000000000')}.items():
            with self.subTest(ambiguous=label):
                self.assertNotEqual(alternate,source)
                ask(text=alternate)
        variant = '(variants (variant "alt" (dnp yes)))'
        for ref in ('C2','U1'):
            mark = f'(property "Reference" "{ref}")'
            altered = board.replace(mark,mark+variant)
            with self.subTest(component=ref, source='sheet'):
                ask(text=source.replace(mark.encode(),(mark+variant).encode()))
            with self.subTest(component=ref, source='board'):
                ask(saved=altered,live=altered)
        bad = board.replace('Unpolarized capacitor','Unknown')
        ask(saved=bad)
        ask(live=bad)
        ask(live=board.replace('100nF','10nF'))
        ask(text=source.replace(b'Unpolarized capacitor',b'Not a capacitor'),
            netlist=export.replace(b'Unpolarized capacitor',b'Not a capacitor'),
            live=bad.replace('Unknown','Not a capacitor'),saved=bad.replace('Unknown','Not a capacitor'))

    def test_selected_supply_follows_into_geometry_only_for_matching_captured_lands(self):
        board, sheet, source, export = self.supply_geometry()
        targets=[]
        def ask(live=board, saved=board, named=False):
            targets.clear()
            return links.snapshot_supply({sheet.name:source},sheet,export,sx.parse(saved),sx.parse(live),
                                         '' if named else 'Rail','' if named else uid(11),
                                         'U1' if named else 'selected','supplies',locations=targets)
        summary, facts = ask()
        expected=dict(reference='C2',number='1',uuid=uid(21))
        self.assertEqual(targets,[expected])
        self.assertIn('Current PCB · C2',summary)
        self.assertIn('Supply 1.000 mm · return 1.000 mm. Distances only.',summary)
        self.assertIn('four pad assignments match',str(facts))
        self.assertIn('1.000 mm between centres',str(facts))
        self.assertIn('2.000 mm between centres',str(ask(board.replace('(at 0 2)','(at 0 3)'))[1]))
        self.assertNotIn('four pad assignments',str(ask(named=True)))
        self.assertFalse(targets)
        for member in (uid(21),uid(52)):
            grouped = board[:-1]+f'(group "A"(uuid "{uid(98)}")(members "{member}")))'
            for options in ({'live':grouped},{'saved':grouped}):
                result = ask(**options)
                self.assertFalse(targets)
                self.assertIn('This pad is grouped',str(result))
                self.assertIn('four pad assignments match',str(result))
        for before,after in [('100nF','10nF'),(uid(22),uid(87)),('AVSS','VSS'),('AVDD','VDD'),
                             ('"Return"','"Wrong"'),(uid(52),uid(60)),('attr smd','attr smd dnp')]:
            bad=board.replace(before,after)
            for kwargs in ({'live':bad},{'saved':bad}):
                result=ask(**kwargs)
                self.assertFalse(targets)
                self.assertNotIn('four pad assignments',str(result))
                self.assertNotIn('between centres',str(result))

        # Exercise the application boundary with a small controlled opening export.
        import json
        from unittest.mock import patch
        from tests.test_native_editor_intent import ControlledAssistantJob, assistant_job, installed_worker, native
        task=ControlledAssistantJob('runTest')
        task.setUp()
        self.addCleanup(task.doCleanups)
        task.document=task.document.with_name('Demo.kicad_pcb')
        task.board=board.encode()
        task.document.write_bytes(task.board)
        task.document.with_suffix('.kicad_sch').write_bytes(source)
        task.document.with_suffix('.kicad_pro').write_text('{}')
        task.hashes=installed_worker.source_pins(installed_worker.source_files(task.document,net_reading=True))
        folder=task.root/'signals'
        (folder/'source').mkdir(parents=True)
        staged=folder/'source'/sheet
        staged.write_bytes(source)
        report=folder/'source-netlist.net'
        report.write_bytes(export.replace(b'(source "Demo.kicad_sch")',f'(source "{staged}")'.encode()))
        evidence={str(p.relative_to(folder)):assistant_job.digest(p.read_bytes()) for p in (report,staged)}
        proof=json.dumps(dict(files=task.hashes,evidence=evidence)).encode()
        (task.root/'signal-links.json').write_bytes(proof)
        (task.root/'unused-engineering-lane').touch(mode=0o600)
        task.config=dict(editor='pcbnew',net_reading_only=True,saved_sha256=task.hashes,signal_snapshot=assistant_job.digest(proof))
        task.operation,task.reference,task.target=native.NET_INFO,'Rail',uid(11)
        with patch.object(assistant_job.resources,'measure',return_value={'passed':True}):
            message='Read saved selected.supplies'
            _,answer=task.step('inspect',message)
            self.assertEqual(answer.get('bypass_pad'),expected)
            self.assertEqual(answer['read_subject'],'selected')
            self.assertEqual(answer['decision']['parameters']['net'],'Rail')
            self.assertEqual(answer['provider'],'local')
            self.assertEqual(answer['metrics']['request_count'],0)
            self.assertIsNone(answer['decision']['command'])
            self.assertFalse(answer['decision']['requires_editor_approval'])
            for data in (task.board.replace(b'100nF',b'10nF'),task.board.replace(uid(21).encode(),uid(88).encode())):
                self.assertNotIn('bypass_pad',task.step('inspect',message,snapshot=data)[1])
            report.write_bytes(export+b' ')
            with self.assertRaises(ValueError):
                task.step('inspect',message)

    def test_bank_needs_both_assignments_and_current_fields(self):
        index = dict(components={}, unresolved=[], nets={}, assembly={}, capacitors={})
        tree = ['kicad_pcb']
        for i, (ref, names, value) in enumerate([('U1',['BUS'], 'IC'), ('C2',['BUS','REF'], '100n'),
                                                ('C3',['REF','BUS'], '4u7'), ('C4',['BUS','OTHER'], '1u')], 1):
            fp = sx.parse(footprint(i, names[0]).replace(f'"U{i}"', f'"{ref}"'))
            fp.pop()
            fp.extend([['layer','"F.Cu"'], ['at', str(2*i), '0'], ['property','"Value"',f'"{value}"']])
            pins = [str(n+1) for n in range(len(names))]
            index['components'][ref] = dict(path='/'+uid(i), sheet='/', file='A.kicad_sch',
                                            footprint='Demo:Land', pins=pins)
            for pin, name in zip(pins, names):
                fp.append(sx.parse(f'(pad "{pin}" smd rect (at {pin} 0) (net "{name}") (uuid "{uid(i*10+int(pin))}"))'))
                index['nets'].setdefault(name, []).append([ref,pin])
            if i > 1:
                index['capacitors'][ref] = names
            index['assembly'][ref] = links._assembly_fields(fp)
            tree.append(fp)
        def show(board, selected=uid(11)):
            return '\n'.join(links.capacitor_bank(index, board, tree, 'BUS', selected))
        self.assertIn('4.8 µF nominal if fitted', show(tree))
        index['assembly']['C2']['fit_review'] = True
        self.assertIn('unavailable',show(tree))
        del index['assembly']['C2']['fit_review']
        for key in ('JLC_DNF','DNF','Do not populate'):
            disputed = sx.clone(tree)
            disputed[2].append(['property','"'+key+'"','"review"'])
            self.assertIn('unavailable', ' '.join(links.capacitor_bank(index,disputed,disputed,'BUS',uid(11))))
            self.assertIn('unavailable', ' '.join(links.capacitor_bank(index,tree,disputed,'BUS',uid(11))))
        self.assertIn('C2.1 2.000 mm, C3.2 5.000 mm', show(tree))
        self.assertNotIn('C4', show(tree))
        self.assertNotIn('nominal', show(tree, uid(999)))
        for extra in ('(attr smd dnp)', '(property "Value" "1u")', '(net_tie_pad_groups "1,2")'):
            change = sx.clone(tree)
            change[2].append(sx.parse(extra))
            self.assertIn('unavailable', show(change))
        change = sx.clone(tree)
        sx.one(sx.children(change[2], 'pad')[1], 'net')[1] = '"OTHER"'
        self.assertIn('unavailable', show(change))
        index['assembly']['C2']['value'] = '104'
        self.assertNotIn('nominal', show(tree))

    def test_selected_crystal_checks_both_signals_and_return_identity(self):
        board = sx.parse(self.board.replace(footprint(2, 'BUS'), footprint(2, 'DRIVE')))
        self.index.update(nets={'BUS':[['U1','1']], 'DRIVE':[['U2','1']], 'OTHER':[['U3','1']]},
                          assembly={}, crystals=[dict(signals=['BUS','DRIVE'], common='OTHER',
                          answer=dict(title='Load', note='Parts only', rows=[], checks=[]))])
        for i, name in enumerate(('BUS','DRIVE'),1):
            board[i].append(sx.parse('(property "Value" "X")'))
            self.index['assembly'][f'U{i}'] = links._assembly_fields(board[i])
            board.append(sx.parse(f'(segment (net "{name}")(layer "F.Cu")(width 0.2)'
                                  f'(start 0 {i})(end {i} {i})(uuid "{uid(600+i)}"))'))
        self.index['crystals'][0]['binding'] = links.crystal_binding(
            self.index, ('BUS','DRIVE'), lambda r: {'1':('IN','input')}, {'U1':{}, 'U2':{}})
        def ask(original, current, name='BUS'):
            return ' '.join(links.selected_crystal(self.index, current, original, name))
        self.assertIn('Load', ask(board, sx.clone(board)))
        self.assertEqual('', ask(board, board, 'OTHER'))
        self.assertIn('DRIVE', ask(board, board, 'DRIVE'))
        for key in ('track','return','assembly','pin','land','part'):
            changed = sx.clone(board)
            if key == 'track':
                for end in ('start','end'):
                    sx.one(changed[-1],end)[2] = '4'
            elif key == 'return':
                sx.one(sx.one(changed[3],'pad'),'uuid')[1] = f'"{uid(988)}"'
            else:
                if key=='assembly':
                    changed[2][-1][2] = '"Y"'
                elif key=='pin':
                    sx.one(changed[2],'pad').append(['pinfunction','"OUT"'])
                elif key=='land':
                    sx.one(changed[2],'pad').append(['size','2','3'])
                else:
                    changed[2].append(sx.parse('(property "LCSC" "C123")'))
                if key in ('part','pin'):
                    self.assertIn('held', ask(changed,changed))
            for a,b in ((board,changed),(changed,board)):
                self.assertIn('held', ask(a,b))
                self.assertNotIn('Load', ask(a,b))

    def test_pullup_bank_requires_both_terminals_and_the_same_component_evidence(self):
        import copy
        tree = ['kicad_pcb']
        index = dict(components={}, assembly={}, nets={'S':[], 'V':[]}, unresolved=[],
                     marked_resistors=['R1','R2'],plain_resistors=['R1','R2'])
        for n, ref in enumerate(('R1','R2'), 1):
            fp = sx.parse(footprint(n,'S').replace(f'"U{n}"',f'"{ref}"'))
            fp[-1].append(['pintype','"passive"'])
            fp.append(sx.parse(f'(pad "2" (net "V") (pintype "passive") (uuid "{uid(n+400)}"))'))
            fp.append(sx.parse('(property "Value" "4.7k")'))
            tree.append(fp)
            index['components'][ref] = dict(self.index['components'][f'U{n}'], pins=['1','2'])
            index['assembly'][ref] = links._assembly_fields(fp)
            index['nets']['S'].append([ref,'1'])
            index['nets']['V'].append([ref,'2'])
        def read(board=tree, saved=index, base=tree):
            return links.resistor_bank_links(board, base, saved, 'S', 'V', ('R1','R2'))
        self.assertEqual(read(), ['R1 · 4.7k · 1 → S, 2 → V','R2 · 4.7k · 1 → S, 2 → V'])
        for field in ('marked_resistors','plain_resistors'):
            with self.assertRaises(ValueError):
                read(saved=dict(index, **{field:['R1']}))
        altered = copy.deepcopy(index)
        altered['nets']['V'].pop()
        with self.assertRaises(ValueError):
            read(saved=altered)
        for key in ('value','rail','pad','instance','fit','supplier'):
            with self.subTest(key=key):
                changed = sx.clone(tree)
                part = changed[2]
                terminal = sx.children(part,'pad')[1]
                if key == 'value': part[-1][2] = '"4k3"'
                if key == 'rail': sx.one(terminal,'net')[1] = '"GND"'
                if key == 'pad': sx.one(terminal,'uuid')[1] = f'"{uid(725)}"'
                if key == 'instance': sx.one(part,'path')[1] = f'"/{uid(991)}"'
                if key == 'fit': part.append(['attr','dnp'])
                if key == 'supplier': part.append(['property','"MPN"','"unconfirmed"'])
                with self.assertRaises(ValueError):
                    read(board=changed)
                with self.assertRaises(ValueError):
                    read(base=changed)

    def test_related_return_lands_are_not_interchangeable_measurement_points(self):
        board = sx.parse(self.board)
        fp = board[1]
        fp.append(sx.parse('(property "Value" "X")'))
        for number in (901,902):
            fp.append(sx.parse(f'(pad "2" (net "REF") (uuid "{uid(number)}"))'))
        self.index['assembly'] = {'U1':links._assembly_fields(fp)}
        self.index['components']['U1']['pins'].append('2')
        self.index['nets']['REF'] = [('U1','2')]
        def verify(*, measure=False):
            links._verified_branch_pads(board, self.index, {'BUS','REF'} if measure else {'BUS'},
                                        ['U1'], related=('REF',))
        verify()
        with self.assertRaises(ValueError):
            verify(measure=True)
        sx.one(fp[-1], 'net')[1] = '"ELSE"'
        with self.assertRaises(ValueError):
            verify()

    def test_related_assignment_paths_need_verified_membership_and_live_assembly_fields(self):
        # Net names deliberately have no common prefix. A third device separates two nets.
        nets = {'U1': ['CLOCK', 'REQUEST', 'READY', 'SOURCE'],
                'U2': ['READY', 'CLOCK', 'REQUEST', 'LOAD'], 'U3': ['SOURCE', 'LOAD']}
        index = dict(components={}, unresolved=[], nets={}, assembly={})
        tree = ['kicad_pcb']
        for i,(ref,names) in enumerate(nets.items(), 1):
            fp = sx.parse(footprint(i, names[0]))
            fp.pop()
            pads = [str(k) for k in range(1,len(names)+1)]
            index['components'][ref] = dict(self.index['components'][ref], pins=pads)
            for number, name in zip(pads, names):
                key = uid(10*i+int(number))
                fp.append(sx.parse(f'(pad "{number}" (net "{name}") (uuid "{key}"))'))
                index['nets'].setdefault(name, []).append([ref,number])
            tree.append(fp)
        option = tree[-1]
        option.extend([['property','"Value"','"0"'], ['attr','smd','dnp']])
        index['assembly']['U3'] = links._assembly_fields(option)
        base = sx.clone(tree)
        def show():
            return '\n'.join(links.related_links(index, tree, base, 'CLOCK'))
        self.assertIn('3 two-terminal nets', show())
        self.assertIn('SOURCE · U1.4 to U3.1', show())
        self.assertIn('do not populate', show())
        self.assertEqual(show().count('path unmeasured'), 5)
        option[-1].pop()
        self.assertIn('check value and population', show())
        self.assertNotIn('no DNP flag', show())
        index['unresolved'].append('U1')
        self.assertEqual('', show())
        index['unresolved'].clear()
        pad = sx.children(tree[2], 'pad')[0]
        sx.one(pad, 'net')[1] = '"OTHER"'
        self.assertEqual('', show())
        sx.one(pad, 'net')[1] = '"READY"'
        sx.one(pad, 'uuid')[1] = f'"{uid(11)}"'
        self.assertEqual('', show())

    def test_estimate_only_with_same_net_and_selected_pad_identities(self):
        self.index['feedback'] = {'BUS':['saved only']}
        tree = sx.parse(self.board)
        def read(raw):
            return links.feedback_review(self.index, sx.parse(raw), tree, 'BUS')
        self.assertEqual(read(self.board), ['saved only'])
        for a,b in [('BUS','OTHER'),(uid(201),uid(229)), (uid(101),uid(121)), ('U1','U4')]:
            self.assertEqual(read(self.board.replace(a,b,1)),[])
        self.index['nets']['BUS'].append(['TP1','1'])
        self.assertEqual(read(self.board),[])

    def test_unique_saved_source_required_for_read_only_estimate(self):
        path = '/' + uid(1)
        symbol = ('(symbol (lib_id "Device:R")(unit 1)(on_board yes)(dnp no)(in_bom yes)'
                  '(property "Reference" "R77")(property "Value" "100k")'
                  f'(instances (project "" (path "{path}" (reference "R77")(unit 1)))))')
        comp = sx.parse('(comp (value "100k")(libsource (lib "Device")(part "R")))')
        def read(raw):
            return links._schematic_part(comp, sx.parse(raw), 'Demo', {path}, path, 'R77')
        self.assertEqual(read(symbol), ('R','100k'))
        # A sheet can mark a fitted-looking local symbol DNP in the actual export.
        comp.append(sx.parse('(property (name "dnp"))'))
        self.assertIsNone(read(symbol))
        comp.pop()
        for a,b in [('dnp no','dnp yes'), ('on_board yes','on_board no'), ('in_bom yes','in_bom no'),
                    ('100k','10k'), ('Device:R','Device:L'), ('unit 1','unit 2'), ('R77','R1'),
                    ('project ""','project "Unrelated"'), ('instances','instances (project "Demo")')]:
            self.assertIsNone(read(symbol.replace(a,b)))

    def test_padless_unreferenced_graphics_are_counted_without_masking_pin_discrepancies(self):
        self.index['nets']['BUS'].append(['U1','7'])
        extra = f'(footprint "Custom" (uuid "{uid(900)}") (property "Reference" "") %s)'
        def board(text):
            return sx.parse(self.board[:-1] + text + ')')
        a = board(extra % '')
        result, rows = links.project_pins(self.index, a, a)
        self.assertIn('unreferenced',result)
        self.assertIn('7 (BUS)',str(rows))
        self.assertIn('changed',links.project_pins(self.index, a, sx.parse(self.board))[0])
        for raw in [(extra % '')*2, extra % '(pad "1")']:
            self.assertIn('unavailable',links.project_pins(self.index,board(raw),board(raw))[0])

    def test_whole_project_checks_unselectable_pins_without_approving_or_repairing(self):
        def check(raw=None):
            return links.project_pins(self.index, sx.parse(raw or self.board), sx.parse(self.board))
        self.assertEqual(check(), ('', []))
        self.index['unresolved'] = ['U1']
        self.index['nets']['BUS'].extend([['U1','M1'],['U2','M1']])
        self.index['nets']['RETURN'] = [['U2','M2']]
        attention, notes = check()
        self.assertIn('3 missing pad numbers on 2 footprints',attention)
        self.assertIn('M1 (BUS), M2 (RETURN)',notes[1])
        self.assertIn('only',notes[-1])
        self.assertIn('changed',check(self.board.replace('pad "1"','pad "M1"',1))[0])
        self.assertIn('unavailable',check(self.board.replace('"U3"','"u2"'))[0])

    def test_project_inventory_distinguishes_board_only_from_bom_and_fit_status(self):
        self.index['components']['C4'] = {}
        for attr in ('smd dnp','exclude_from_pos_files exclude_from_bom','board_only'):
            b=sx.parse(self.board[:-1]+footprint(8,'X','X')[:-1]+f'(attr {attr})))')
            attention, rows = links.project_pins(self.index, b, b)
            self.assertIn('without a footprint',attention)
            self.assertIn('C4',str(rows))
            self.assertEqual('U8' in str(rows),attr != 'board_only')
            self.assertNotIn('missing pad',attention)

    def test_membership_and_unrelated_changes(self):
        self.assertIn('2 terminals agree', self.read(self.board))
        self.assertIn('2 terminals agree', self.read(self.board.replace('OTHER', 'ELSE'), self.board))
        self.assertIn('2 terminals agree across 3 assigned pads',
                      self.read(self.board.replace(footprint(1, 'BUS'), footprint(1, 'BUS', 'BUS'))))
        self.assertNotIn('agree', self.read(self.board.replace(footprint(1, 'BUS'), footprint(1, 'BUS', 'OTHER'))))

    def test_split_net_locates_displaced_pins_and_distinguishes_live_edit(self):
        changed = self.board.replace('"BUS"', '"OTHER"', 1).replace(footprint(3,'OTHER'),footprint(3,'BUS'))
        self.assertIn('Only on the schematic net · U1.1', self.read(changed))
        self.assertIn('Only on the PCB net · U3.1', self.read(changed))
        self.assertIn('changed after opening', self.read(changed, self.board))
        self.index['nets']['renamed'] = self.index['nets'].pop('BUS')
        self.assertIn('different names', self.read(self.board))
        self.assertNotIn('agree', self.read(self.board))

    def test_foreign_references_duplicate_owners_and_links_fail_closed(self):
        for a, b in [(203,201),(103,101),(3,1),(103,201),(203,101)]:
            self.assertNotIn('agree', self.read(self.board.replace(uid(a),uid(b))))
        for a in (201,101):
            self.assertNotIn('agree', self.read(self.board.replace(uid(a),uid(999)), self.board))
        for a,b in [('Demo:Land','Demo:Wrong'), ('A.kicad_sch','B.kicad_sch'), (uid(1),uid(4)),
                    ('"U3"','"U1"'), (uid(101),'00000000-0000-0000-0000-000000000000')]:
            self.assertNotIn('agree', self.read(self.board.replace(a,b)))
        self.index['unresolved'] = ['U2']
        self.assertIn('instances for U2', self.read(self.board))
        for owner, wording in [('Previous','“Previous”'), ('','blank project entry')]:
            self.index['project_issues'] = {'U2':owner}
            result = self.read(self.board)
            self.assertIn(wording,result)
            self.assertIn('Saved KiCad netlist only · U1.1, U2.1',result)
            self.assertIn('No PCB pin match confirmed',result)
            self.assertNotIn('agree',result)

    def test_repeat_project_issues_are_grouped_without_losing_unresolved_counts(self):
        refs = [f'U{i}' for i in range(15)]
        self.index.update(nets={'BUS':[[r,'1'] for r in refs]}, unresolved=refs,
                          project_issues={r:'' for r in refs})
        result = self.read(self.board)
        self.assertEqual(result.count('a blank project entry'),1)
        self.assertIn('and 3 more',result)
        self.assertIn('No PCB pin match confirmed',result)

    def test_distinct_project_annotations_are_not_merged(self):
        path = '/' + uid(1) + '/' + uid(2)
        instance = (f'(symbol(unit 1)(instances(project "Panel"(path "{path}"(reference "U2")(unit 1)))'
                    f'(project "Other"(path "/{uid(3)}/{uid(4)}"(reference "U5")(unit 1)))))')
        def read(raw):
            return links._snapshot_bindings(sx.parse(raw), 'Panel', path)
        self.assertEqual(read(instance), {path:dict(reference='U2',unit='1')})
        single = instance.split('(project "Other"')[0] + '))'
        self.assertEqual(read(instance),read(single))
        for text in [instance,single]:
            with self.assertRaises(ValueError):
                read(text.replace('"U2")(unit 1)', '"U2")(unit 2)'))
            with self.assertRaises(ValueError):
                read(text.replace('(symbol(unit 1)', '(symbol(unit 2)'))
        for old,new in [(uid(3),uid(1)), ('"Other"','"pANEL"'), ('"Panel"','""'),
                        ('"Panel"','"Moved"'), ('unit 1','unit 2'), (uid(3),'00000000-0000-0000-0000-000000000000')]:
            with self.subTest(new=new), self.assertRaises(ValueError):
                read(instance.replace(old,new))
        with self.assertRaises(ValueError):
            links.hierarchy._instance_paths(sx.parse(instance),'Panel',('reference','unit'))

    def test_single_placeholder_still_counts_as_an_unmatched_part(self):
        board = self.board[:-1]+footprint(4,'OTHER').replace('"U4"', '"TP**"')+')'
        self.assertIn('all 2 terminals agree', self.read(board))
        tree = sx.parse(board)
        summary, rows = links.project_pins(self.index, tree, tree)
        self.assertIn('TP**', ' '.join(rows))
        self.assertIn('1 PCB reference outside', summary)

    def test_repeated_board_graphics_are_neither_pins_nor_schematic_evidence(self):
        def artwork(n,layer):
            return (f'(footprint "Art" (layer "B.Cu")(uuid "{uid(n)}")'
                    f'(property "Reference" "ART***" (layer "B.SilkS")(uuid "{uid(n+1)}"))'
                    '(attr board_only exclude_from_pos_files exclude_from_bom)'
                    f'(fp_poly (layer "{layer}")(uuid "{uid(n+2)}")))')
        board = self.board[:-1]+artwork(20,'B.Mask')+artwork(24,'B.SilkS')+')'
        self.assertIn('all 2 terminals agree',self.read(board))
        tree = sx.parse(board)
        summary, rows = links.project_pins(self.index,tree,tree)
        self.assertIn('2 board-only graphics',summary)
        self.assertIn('mask openings',' '.join(rows))
        self.assertIn('changed',links.project_pins(self.index,sx.parse(board.replace('B.Mask','B.SilkS')),tree)[0])
        for before,after in [('(fp_poly','(pad "1" smd rect)(fp_poly'),('B.Mask','B.Cu'),
                             ('"Art"',f'(pad "8" (net "BUS") (uuid "{uid(28)}"))'),
                             ('"Art"','(path "/a")'), ('"Art"','""'),
                             ('board_only','dnp'),(uid(22),uid(21)),('(fp_poly','(path "/a")(fp_poly'),
                             ('(layer "B.Mask")','(net "BUS")(layer "B.Mask")')]:
            with self.subTest(change=after):
                raw = board.replace(before,after,1)
                self.assertNotIn('agree',self.read(raw))
                self.assertIn('unavailable',links.project_pins(self.index,sx.parse(raw),tree)[0])

    def test_unlinked_silk_never_hides_duplicate_pads_or_certifies_a_match(self):
        mark = (f'(footprint "Art" (layer "F.Cu")(uuid "{uid(20)}")(descr "Mark")(tags "Logo")'
                f'(property "Reference" "REF**" (layer "F.Fab")(uuid "{uid(21)}"))'
                '(attr exclude_from_pos_files exclude_from_bom allow_missing_courtyard)'
                f'(fp_poly (layer "F.SilkS")(uuid "{uid(22)}")))')
        board = self.board[:-1]+mark+')'
        self.assertNotIn('agree', self.read(board))
        tree = sx.parse(board.replace(uid(203), uid(201)))
        summary, rows = links.project_pins(self.index, tree, tree)
        self.assertIn('assignments unavailable', summary)
        self.assertIn('unlinked artwork', summary)
        self.assertIn('U1.1', str(rows))
        for before, after in [('(tags', '(pad "1")(tags'), ('F.SilkS','F.Cu'), ('F.Fab','F.Mask'),
                              (uid(22),uid(21)), ('(tags','(path "/other")(tags'),
                              ('(tags','(zone)(tags'), ('exclude_from_bom','dnp'),
                              ('(fp_poly','(fp_poly(net "BUS")')]:
            with self.subTest(after=after):
                changed = sx.parse(board.replace(before,after))
                self.assertIn('list unavailable',links.project_pins(self.index, changed, changed)[0])

    def test_export_groups_need_exact_members_and_links_even_with_mechanical_marks(self):
        index = dict(self.index, sheets=1)
        root = sx.parse('(kicad_sch'+''.join(f'(symbol(uuid "{uid(i)}")(on_board yes))' for i in (1,2,3))+')')
        marks = ('(footprint "Demo:Mark" (layer "F.Cu") (property "Reference" "REF**"'
                 f'(layer "F.Fab")(uuid "{uid(30)}"))(uuid "{uid(31)}")'
                 '(attr exclude_from_pos_files exclude_from_bom)'
                 f'(fp_poly(layer "F.SilkS")(uuid "{uid(32)}")))'
                 f'(footprint "MountingHole:MountingHole_M2" (uuid "{uid(33)}")'
                 '(property "Reference" "REF**")(attr exclude_from_pos_files exclude_from_bom)'
                 f'(pad "" np_thru_hole circle(at 0 0)(size 2 2)(drill 2)(layers "*.Cu" "*.Mask")(uuid "{uid(34)}")))')
        pcb = self.board[:-1]+'(version 20260206)'+marks+')'
        def compare(text):
            return links.saved_export_pads(text.encode(),root,index)
        summary, notes, matches = compare(pcb)
        self.assertEqual(matches,{'BUS'})
        self.assertFalse(notes)
        self.assertIn('U3.1',summary)
        _, stack_notes, stack_matches = links.saved_export_pads(pcb.encode(),root,index,stacked_opens={'BUS'})
        self.assertNotIn('BUS',stack_matches)
        self.assertIn('no-connect',stack_notes['BUS'][0])
        extra = ''.join(f'(pad "" thru_hole circle (at 0 {i})(size 1 1)(drill 0.3)'
                        f'(layers "*.Cu" "*.Mask")(net "BUS")(uuid "{uid(i)}"))' for i in range(50,54))
        drilled = pcb.replace('(pad "1"',extra+'(pad "1"',1)
        _, issues, confirmed = compare(drilled)
        self.assertNotIn('BUS',confirmed)
        self.assertIn('4 assigned through-hole',issues['BUS'][0])
        self.assertEqual(compare(drilled.replace('(net "BUS")(uuid','(net "X")(uuid'))[2],{'BUS'})
        with self.assertRaises(ValueError):
            links._pad_inventory(sx.parse(drilled),numbered_only=True,export_marks=True)
        for bad in [drilled.replace(uid(50),uid(51)),drilled.replace(uid(50),uid(201)),
                    drilled.replace('thru_hole circle','smd circle'),drilled.replace('(drill 0.3)',''),
                    drilled.replace('(drill 0.3)','(drill 0.3)(pintype "passive")')]:
            with self.assertRaises(ValueError):
                compare(bad)
        old = (pcb.replace('20260206','20241229').replace('(net "BUS")','(net 1 "BUS")')
               .replace('(net "OTHER")','(net 2 "OTHER")')[:-1]+'(net 0 "")(net 1 "BUS")(net 2 "OTHER"))')
        self.assertEqual(compare(old), (summary,notes,matches))
        for bad in (old.replace('(net 1 "BUS")','(net 2 "BUS")',1),
                    old.replace('(net 1 "BUS")','(net "BUS")',1),
                    old.replace('(net 0 "")','(net 00 "")'),
                    old.replace('20241229','20241228')):
            with self.assertRaises(ValueError):
                compare(bad)
        missing = dict(index, components={},project_issues={'U1':'','U2':''})
        _, issues, links_ok = links.saved_export_pads(old.encode(),root,missing)
        self.assertFalse(links_ok)
        self.assertIn('Project name missing',issues['BUS'][0])
        changed = old.replace('(net 1 "BUS")','(net 2 "OTHER")',1)
        _, issues, _ = links.saved_export_pads(changed.encode(),root,missing)
        self.assertIn('different or empty',issues['BUS'][0])
        for bad in (pcb.replace('OTHER','BUS'), pcb.replace('BUS','OTHER',1),
                    pcb.replace('/'+uid(1),'/'+uid(4)), pcb.replace('Demo:Land','Test:Different',1)):
            _, notes, matches = compare(bad)
            self.assertIn('BUS',notes)
            self.assertFalse(matches)
        for key, replacement in [('(drill','(net "BUS")(drill'), ('(drill 2)','(drill 1)'),
                                 ('F.SilkS','F.Cu'), (uid(33),uid(202)), ('np_thru_hole','thru_hole')]:
            with self.assertRaises(ValueError):
                compare(pcb.replace(key,replacement))
        with self.assertRaises(ValueError):
            links._pad_inventory(sx.parse(pcb))
        self.assertNotIn('agree',self.read(pcb))

    def test_two_unassigned_holes_do_not_confer_signal_ownership(self):
        def hole(n):
            return (f'(footprint "MountingHole:MountingHole_M2" (uuid "{uid(n)}")'
                    '(property "Reference" "REF**")(attr exclude_from_pos_files exclude_from_bom)'
                    f'(pad "1" thru_hole circle (drill 2.2)(layers "*.Cu" "*.Mask")(uuid "{uid(n+1)}")))')
        board = self.board[:-1]+hole(7)+hole(9)+')'
        self.assertIn('all 2 terminals agree',self.read(board))
        self.assertIn('2 unassigned mounting holes',links.project_pins(
            self.index,sx.parse(board),sx.parse(board))[0])
        self.assertIn('changed',links.project_pins(self.index,sx.parse(board),sx.parse(self.board))[0])
        for old,new in [('(drill','(net "BUS")(drill'), ('(attr','(path "/other")(attr'),
                        ('exclude_from_bom','dnp'), ('2.2','0'), (uid(7),uid(9)),
                        (uid(8),uid(201)), ('circle','rect'), ('MountingHole:', 'Connector:')]:
            with self.subTest(new=new):
                self.assertNotIn('agree',self.read(board.replace(old,new,1)))

    def test_no_expansion_alias_or_uncontrolled_sheet_reads(self):
        for member in ['../file.kicad_sch', 'sch/../file.kicad_sch', '/file.kicad_sch', 'usr/file.kicad_sch',
                       'x.kicad_sym', '\n.kicad_sch', 'sch//A.kicad_sch', '$HOME/A.kicad_sch']:
            with self.assertRaises(ValueError):
                links.check_member(member)
        with TemporaryDirectory() as directory:
            folder = Path(directory).resolve()
            root = folder/'A.kicad_sch'
            child = folder/'B.kicad_sch'
            template = ('(kicad_sch (version 20250114)(uuid "%s")(sheet (uuid "%s")'
                        '(property "Sheetname" "Child")(property "Sheetfile" "B.kicad_sch") %%s'
                        '(instances (project "A" (path "/%s" (page "2"))))))' % (uid(1),uid(2),uid(1)))
            child.write_text(f'(kicad_sch (version 20250114)(uuid "{uid(3)}"))')
            raw = (template % '').encode()
            self.assertEqual(len(links._capture(root, raw)[1][1]), 2)
            older = raw.replace(b'20250114',b'20230121')
            with self.assertRaises(ValueError):
                links._capture(root,older,copper_snapshot=True)
            original = child.read_bytes()
            child.write_bytes(original.replace(b'20250114',b'20230121'))
            with self.assertRaises(ValueError):
                links._capture(root,older)
            self.assertEqual(len(links._capture(root,older,copper_snapshot=True)[1][1]),2)
            child.write_bytes(original)
            larger = raw.ljust(links.check.SHEET_LIMIT + 1)
            self.assertEqual(len(links._capture(root, larger)[1][1]), 2)
            with self.assertRaises(ValueError):
                links._capture(root, raw.ljust(links.check.OUTPUT_LIMIT + 1))
            with self.assertRaises(ValueError):
                links._capture(root, (template % '(property "Sheet file" "C.kicad_sch")').encode())
            child.rename(folder/'C.kicad_sch')
            child.symlink_to(folder/'C.kicad_sch')
            with self.assertRaises(ValueError):
                links._capture(root, raw)

    def test_project_splits_and_joins_use_membership_even_after_renaming(self):
        self.index['nets']['OTHER'] = [['U3','1']]
        def report(board):
            tree = sx.parse(board)
            return str(links.project_pins(self.index, tree, tree))
        self.assertNotIn('splits', report(self.board.replace('BUS','replacement')))
        conflict = report(self.board.replace('"BUS"', '"OTHER"', 1))
        self.assertIn('Schematic BUS splits', conflict)
        self.assertIn('PCB OTHER joins', conflict)
        self.assertIn('U1.1', conflict)

    def test_ambiguous_lands_cannot_hide_missing_numbers_or_confirm_assignments(self):
        duplicate = sx.parse(self.board.replace(uid(203),uid(201)))
        self.index['nets']['OTHER'] = [['U3','2']]
        note, rows = links.project_pins(self.index,duplicate,duplicate)
        self.assertIn('missing pad', note)
        self.assertIn('identifiers',str(rows))
        self.assertIn('unavailable',links.project_pins(self.index,duplicate,duplicate,focus='BUS')[0])

    def test_pin_labels_do_not_depend_on_verified_ownership(self):
        self.index['unresolved'] = ['U1']
        def report(board, net='BUS', saved=None):
            return str(links.project_pins(self.index, sx.parse(board), sx.parse(saved or board), focus=net))
        self.assertIn('ownership', report(self.board))
        split = self.board.replace('"BUS"', '"SPARE"', 1)
        self.assertIn('U1.1 · PCB SPARE · schematic BUS', report(split))
        self.assertIn('U1.1 · PCB SPARE · schematic BUS', report(split, 'SPARE'))
        self.assertIn('changed', report(split, saved=self.board))
        self.assertIn('different names', report(self.board.replace('BUS','SPARE'), 'SPARE'))
        self.assertIn('unavailable', report(self.board.replace(uid(201),uid(202))))
        self.assertIn('BUS / SPARE',report(self.board.replace(footprint(1,'BUS'),footprint(1,'BUS','SPARE'))))

    def test_independent_labels_survive_an_unrelated_id_hold_without_a_project_match(self):
        other = footprint(3, 'OTHER', 'OTHER').replace(uid(303), uid(203))
        tree = sx.parse(self.board.replace(footprint(3,'OTHER'), other))
        note, rows = links.project_pins(self.index, tree, tree, focus='BUS')
        self.assertIn('Selected labels only', note)
        self.assertIn('2 matching terminal labels', note)
        self.assertIn('Inspect U3.1', str(rows))
        self.assertIn('unavailable', str(rows))
        self.assertIn('unavailable', links.project_pins(self.index,tree,tree,focus='OTHER')[0])
        self.assertIn('changed', links.project_pins(self.index,tree,sx.parse(self.board),focus='BUS')[0])
        self.index['nets']['BUS'].append(['U3','1'])
        self.assertIn('unavailable',links.project_pins(self.index,tree,tree,focus='BUS')[0])

    def test_pad_and_owner_collisions_with_other_items_hold_focused_labels(self):
        for identity in (uid(201),uid(101)):
            tree = sx.parse(self.board[:-1]+f'(segment (uuid "{identity}")))')
            note, details = links.project_pins(self.index, tree, tree, focus='BUS')
            self.assertIn('unavailable', note)
            self.assertIn('U1.1', str(details))

    def test_output_setting_requires_both_pad_sets_and_unique_regulator(self):
        self.index.update(feedback={'OTHER':['setpoint']}, rails={'BUS':['OTHER']})
        self.index['nets']['OTHER'] = [['U3','1']]
        def ask(raw):
            return links.feedback_review(self.index,sx.parse(raw),sx.parse(self.board),'BUS',requested=True)
        self.assertEqual(ask(self.board),['setpoint'])
        for old in (uid(201),uid(203),'OTHER','BUS'):
            self.assertIn('Check',ask(self.board.replace(old,uid(880)))[0])
        self.index['rails']['BUS'].append('x')
        self.assertIn('Multiple',ask(self.board)[0])
        self.index['rails'].clear()
        self.assertIn('No supported',ask(self.board)[0])

    def test_default_assembly_flags_are_not_free_text(self):
        marker = '(property (name "dnp"))'
        self.assertEqual(links._export_flags(sx.parse(f'(comp {marker})')), ['dnp'])
        for bad in ['(property (name "dnp")(value "no"))', marker * 2, '(property (name "DNP"))',
                    '(property (name "dnp")(name "other"))', '(variant "Rev A")',
                    '(property (name "exclude_from_board"))']:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                links._export_flags(sx.parse(f'(comp {bad})'))

    def test_alternate_mpn_columns_do_not_confer_part_identity_or_mask_conflicts(self):
        def inspect(first, second, key='Manufacturer_Part_Number', changed=None):
            src = sx.parse(f'(comp (footprint "Demo:Land")(value "Z1")(fields'
                           f'(field(name "MPN") "{first}")(field(name "{key}") "{second}")))')
            source = links._assembly_source(src, '/'+uid(1))
            self.index['assembly'] = {'U1':source}
            self.assertIsNone(source['order_fields'])
            def board(value):
                fields=f'(property "Value" "Z1")(property "MPN" "{first}")(property "{key}" "{value}")'
                return sx.parse('(kicad_pcb '+footprint(1,'BUS')[:-1]+fields+'))')
            a = board(second)
            answer = str(links.assembly_review(self.index, board(changed) if changed else a, a))
            self.assertNotIn('literal-',answer + str(source))
            return answer
        self.assertIn('fields blank on both sides', inspect('',''))
        self.assertIn('alternate fields blank',inspect('literal-x',''))
        self.assertIn('repeated in matching fields',inspect('literal-x','literal-x'))
        self.assertIn('conflicting manufacturer part numbers',inspect('literal-x','literal-y'))
        self.assertIn('Assembly data changed',inspect('literal-x','','MFR. Part #','literal-y'))
        for first,second,name in [('literal-x','', 'mpn'),('literal-x','',' MPN'),
                                  ('${MPN}','','MFR. Part #'),('literal-x','', 'Manufacturer Part Number ')]:
            note=inspect(first,second,name)
            self.assertIn('Assembly fields unverified',note)
            self.assertNotIn('alternate fields blank',note)

    def test_supplier_field_differences_do_not_publish_untrusted_part_codes(self):
        src = sx.parse('(comp (footprint "Demo:Land")(value "Z1")(fields'
                       '(field(name "BOM-VENDOR") "literal-a")(field(name "MPN") "same")))')
        source = links._assembly_source(src, '/'+uid(1))
        self.index['assembly'] = {'U1':source}
        def board(value):
            fields = ('(property "Value" "Z2")(property "Manufacturer Part Number" "same")'
                      f'(property "BOM-VENDOR" "{value}")')
            return sx.parse('(kicad_pcb '+footprint(1,'BUS')[:-1]+fields+'))')
        original = board('literal-b')
        result = str(links.assembly_review(self.index, original, original))
        self.assertIn('BOM-VENDOR differs · U1',result)
        self.assertNotIn('MPN differs',result)
        self.assertNotIn('literal-',result + str(source))
        self.assertIn('Assembly data changed', links.assembly_review(self.index,board('other'),original)[0])
        unknown = board('${SKU}')
        self.assertIn('Assembly fields unverified',str(links.assembly_review(self.index,unknown,unknown)))

    def test_order_question_includes_simultaneous_value_population_and_ownership_holds(self):
        expected = sx.parse('(comp (footprint "Demo:Land")(value "22R")(property (name "dnp")))')
        self.index['assembly'] = {'U1': links._assembly_source(expected, '/'+uid(1))}
        self.index['unresolved'] = ['U1']
        del self.index['components']['U1']
        raw = self.board.replace('(path', '(property "Value" "33R")(path', 1)
        board = sx.parse(raw)
        headline, rows = links.order_review(self.index, board, board)
        self.assertIn('schematic 22R · PCB 33R', headline)
        self.assertIn('Review assembly flags on U1', headline)
        self.assertIn('Unconfirmed schematic ownership · U1', str(rows))
        self.assertIn('schematic do not populate · PCB no DNP flag', str(rows))
        self.assertIn('Unsaved source edits', rows[0])
        self.assertIn('unverified', rows[-1])
        self.assertEqual(links.order_review(None, board, board)[0], links.UNAVAILABLE)
        changed = sx.parse(raw.replace('33R', '47R'))
        held, notes = links.order_review(self.index, changed, board)
        self.assertIn('changed', held)
        self.assertNotIn('33R', str(notes))

    def test_population_and_placement_exclusions_report_independently(self):
        expected = sx.parse('(comp (footprint "Demo:Land")(value "L1")(description "diode")'
                            '(property (name "dnp")))')
        source = links._assembly_source(expected, '/'+uid(1))
        self.index['assembly'] = {'U1':source}
        def raw(attr='', value='L1'):
            extra = f'(property "Value" "{value}")(property "Description" "")(property "DESCRIPTION" "diode")'
            return sx.parse('(kicad_pcb '+footprint(1,'BUS')[:-1]+extra+attr+'))')
        def review(board):
            return str(links.assembly_review(self.index,board,board))
        a = raw()
        self.assertIn('schematic do not populate · PCB no DNP flag',review(a))
        self.assertIn('Description differs',review(a))
        self.assertNotIn('Review assembly flags',review(raw('(attr dnp)')))
        for attr in ('(attr virtual)', '(attr board_only)', '(variant "new")','(attr dnp dnp)'):
            self.assertIn('incomplete',review(raw(attr)))
        self.assertIn('incomplete',review(raw(value='L2')))
        self.assertIn('U1 value · schematic L1 · PCB L2.',review(raw(value='L2')))
        self.assertNotIn('L2',review(raw(value='L2' + 'x'*60)))
        self.assertNotIn('U1 value',review(sx.parse(sx.dump(raw(value='L2')).replace(uid(1),uid(5)))))
        self.assertIn('changed',links.assembly_review(self.index,raw('(attr dnp)'),a)[0])
        source['flags'] = []
        self.assertIn('position file exclusions',review(raw('(attr exclude_from_pos_files)')))
        self.assertNotIn('Review assembly flags',review(raw('(attr exclude_from_pos_files)')))
        self.assertIn('PCB excluded from BOM',review(raw('(attr exclude_from_bom)')))
        self.assertIn('PCB do not populate',review(raw('(attr dnp)')))
        source['flags'] = ['exclude_from_pos_files']
        self.assertIn('only on the schematic',review(a))
