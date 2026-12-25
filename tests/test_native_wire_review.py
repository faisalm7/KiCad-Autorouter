"""Small drawing geometry and controlled ERC. No CAD verification claimed."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from uuid import UUID

from autorouter import sexpr as sx
from experiments.native_editor_v1 import wire_review as review
from tests.test_native_schematic_indicator import BLANK, candidate, UID
from tests.test_native_schematic_worker import export_erc


def uid(n):
    return str(UUID(int=n))


class RootSignals(unittest.TestCase):
    def drawing(self):
        def block(page, label, point, port):
            return (f'(sheet (uuid "{uid(10+page)}")(property "Sheetname" "Page {page}")'
                    f'(property "Sheetfile" "ignored.kicad_sch")'
                    f'(pin "{label}" {port} (at {point} 0)(uuid "{uid(20+page)}"))'
                    f'(instances (project "Panel" (path "/{uid(1)}" (page "{page}")))))')
        return (f'(kicad_sch (version 20250114)(uuid "{uid(1)}")'
                +block(2,'ENABLE','0 1','output')+block(3,'ENABLE','2 1','input')
                +block(4,'ENABLE','1 2','input')
                +f'(wire(pts(xy 0 1)(xy 2 1))(uuid "{uid(30)}"))'
                +f'(wire(pts(xy 1 0)(xy 1 2))(uuid "{uid(31)}")))').encode()

    def test_same_text_or_crossing_is_not_a_connection(self):
        items = review.root_ports(self.drawing(), 'Panel')['groups']
        self.assertEqual([g['joined'] for g in items], [True,False])
        self.assertIn('p. 2 · Page 2 · output', items[0]['rows'][0])
        self.assertIn('p. 4 · Page 4 · input', items[1]['rows'][0])
        duplicate = self.drawing().replace(b'" input', b'" output')
        self.assertIn('Multiple outputs marked', review.root_ports(duplicate,'Panel')['groups'][0]['note'])
        self.assertNotIn('Multiple outputs marked', items[0]['note'])
        for raw in (self.drawing().replace(b'(wire(',b'(bus('),
                    self.drawing().replace(b'(xy 2 1)',b'(xy 2.0001 1)')):
            self.assertFalse(any(row['joined'] for row in review.root_ports(raw,'Panel')['groups']))

    def test_branches_require_a_real_junction_and_consistent_identity(self):
        data = self.drawing().replace(b'(xy 2 1)',b'(xy 1 1)').replace(b'(xy 1 0)',b'(xy 1 1)')
        data = data[:-1] + f'(wire(pts(xy 1 1)(xy 2 1))(uuid "{uid(32)}")))'.encode()
        self.assertFalse(review.root_ports(data,'Panel')['groups'][0]['joined'])
        data = data[:-1] + f'(junction(at 1 1)(uuid "{uid(33)}")))'.encode()
        self.assertEqual(len(review.root_ports(data,'Panel')['groups'][0]['rows']),3)
        for a,b in [(uid(32),uid(31)), ('Page 3','Page 2'),('Panel','Foreign'),('page "4"','page "3"')]:
            with self.assertRaises(ValueError):
                review.root_ports(data.replace(a.encode(),b.encode()),'Panel')

    def test_saved_map_ignores_child_and_board_and_checks_freshness(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            pro = Path(temp).resolve()/'Panel.kicad_pro'
            pro.write_text('{"meta":{"filename":"Panel.kicad_pro"}}')
            sheet = pro.with_suffix('.kicad_sch')
            sheet.write_bytes(self.drawing())
            self.assertEqual(review.saved_port_map(pro)['ports'],3)
            original = review.provenance.read_bytes
            seen = []
            def read(p,n):
                seen.append(p)
                return original(p,n)+(b' ' if seen.count(p)>1 else b'')
            with patch.object(review.provenance,'read_bytes',side_effect=read):
                with self.assertRaisesRegex(ValueError,'changed'):
                    review.saved_port_map(pro)
            self.assertEqual(seen,[pro,sheet,pro,sheet])
            sheet.with_name('~'+sheet.name+'.lck').touch()
            with self.assertRaisesRegex(ValueError,'Close'):
                review.saved_port_map(pro)


class WireReview(unittest.TestCase):
    def setUp(self):
        tree = sx.parse(candidate(BLANK)[0].decode())
        resistor, = [s for s in sx.children(tree,'symbol') if sx.one(s,'lib_id')[1]=='"Device:R"']
        sx.one(resistor,'at')[1:] = ['20','20','0']
        self.tree = [item for item in tree if item[0] not in ('symbol','wire','label','global_label')]
        self.tree.append(resistor)
        self.tree.extend(sx.parse(s) for s in (
            f'(wire (pts(xy 30 23.81)(xy 20 23.81))(uuid "{uid(1)}"))',
            f'(junction (at 27 23.81)(diameter 0)(color 0 0 0 0)(uuid "{uid(2)}"))',
            f'(wire (pts(xy 27 23.81)(xy 27 30))(uuid "{uid(3)}"))',
            f'(wire (pts(xy 27 20)(xy 27 23.81))(uuid "{uid(4)}"))'))
        self.name = Path('/owned/IndicatorPractice.kicad_sch')
        self.report = export_erc()
        self.report['source'] = self.name.name
        sheet = self.report['sheets'][0]
        sheet['uuid_path'] = '/' + UID
        warning = deepcopy(sheet['violations'][0])
        warning['type'] = 'unconnected_wire_endpoint'
        warning['items'][0].update(uuid=uid(1),pos={'x':20,'y':23.81})
        sheet['violations'].append(warning)

    def proposal(self):
        raw = sx.dump(self.tree).encode()
        return review.propose(self.name, raw, json.dumps(self.report).encode(), uid(1), review.check.digest(raw))

    def test_reported_label_copy_can_be_far_from_the_actual_join(self):
        tree = deepcopy(self.tree)
        tree.extend(sx.parse(row) for row in (
            f'(label "CLK" (at 72 81 0) (uuid "{uid(6)}"))',
            f'(label "CLK" (at 27 30 0) (uuid "{uid(7)}"))',
            f'(label "SYNC" (at 27 20 0) (uuid "{uid(8)}"))'))
        issue = dict(type='multiple_net_names',severity='warning',items=[
            dict(uuid=uid(6),pos=dict(x=72,y=81)),dict(uuid=uid(8),pos=dict(x=27,y=20))])
        erc = dict(sheets=[dict(violations=[issue])])
        def answer():
            return review.label_conflict(tree,erc)
        self.assertIn('CLK at (27, 30) mm joins SYNC at (27, 20) mm through 2 connected wires',answer())
        issue['excluded'] = True
        self.assertEqual(answer(),'')
        issue['excluded'] = False
        issue['items'][0]['pos']['x'] += 1
        self.assertEqual(answer(),'')
        issue['items'][0]['pos']['x'] -= 1
        tree.append(sx.parse(f'(label "SYNC" (at 72 81 0) (uuid "{uid(9)}"))'))
        self.assertEqual(answer(),'')
        tree.pop()
        # Endpoint on an interior is outside the explicit endpoint-chain proof.
        sx.one(tree[-1],'at')[1:] = ['30','23.81','0']
        issue['items'][1]['pos'] = dict(x=30,y=23.81)
        self.assertEqual(answer(),'')
        sx.one(tree[-1],'at')[1:] = ['27','30','90']
        issue['items'][1]['pos'] = dict(x=27,y=30)
        self.assertIn('share a label anchor at (27, 30) mm',answer())
        tree.append(deepcopy(tree[-1]))
        self.assertEqual(answer(),'')

    def test_inspection_only_power_flag_does_not_expand_trim_authority(self):
        sx.one(self.tree, 'lib_symbols').append(sx.parse('''(symbol "power:PWR_FLAG" (power global)
            (property "Reference" "#FLG") (property "Value" "PWR_FLAG") (property "Footprint" "")
            (symbol "PWR_FLAG_0_0" (pin power_out line (at 0 0 90) (length 0) (name "~") (number "1")))
            (symbol "PWR_FLAG_0_1" (polyline)))'''))
        with self.assertRaisesRegex(ValueError, 'inspection only'):
            self.proposal()

    def test_warning_location_can_be_the_retained_end(self):
        def message():
            return review.explain(self.name, sx.dump(self.tree).encode(),
                                  json.dumps(self.report).encode(), self.report)
        self.assertIn('loose end at (30, 23.81) mm extends 3 mm', message())
        self.assertIn('Keep the end at R1.2', message())
        self.report['sheets'][0]['violations'][-1]['excluded'] = True
        self.assertEqual('', message())

    def test_horizontal_reversed_wire_preserves_anchor_and_all_other_bytes(self):
        p = self.proposal()
        self.assertEqual('R1.2',p.pin)
        self.assertEqual((300000,238100),p.dangling)
        self.assertEqual((270000,238100),p.junction)
        self.assertEqual(p.candidate,sx.dump(self.tree).replace('(xy 30 23.81)','(xy 27 23.81)').encode())

    def test_label_crossing_second_pin_or_excluded_finding_blocks(self):
        for row in ('label "A" (at 29 23.81 0)', 'wire (pts (xy 28 23)(xy 28 25))',
                    'junction (at 23 23.81)(diameter 0)(color 0 0 0 0)'):
            self.tree.append(sx.parse(f'({row}(uuid "{uid(5)}"))'))
            with self.assertRaises(ValueError):
                self.proposal()
            self.tree.pop()
        sx.one(sx.children(self.tree,'symbol')[0],'at')[3] = '90'
        with self.assertRaises(ValueError):
            self.proposal()
        sx.one(sx.children(self.tree,'symbol')[0],'at')[3] = '0'
        self.report['sheets'][0]['violations'][-1]['excluded'] = True
        with self.assertRaises(ValueError):
            self.proposal()

    def test_proof_preserves_other_findings_rules_and_every_netlist_section(self):
        p = self.proposal()
        with tempfile.TemporaryDirectory() as temp:
            first, second = [Path(temp).resolve()/d/self.name.name for d in ('source','candidate')]
            for path in (first,second):
                path.parent.mkdir()
            first.write_bytes(sx.dump(self.tree).encode())
            second.write_bytes(p.candidate)
            after = deepcopy(self.report)
            after['sheets'][0]['violations'].pop()
            def reports(doc, erc, name='A'):
                symbol = sx.children(self.tree,'symbol')[0]
                tag = sx.one(symbol,'uuid')[1]
                net = f'''(export (version E)
                     (design (source "{doc}")(tool "Eeschema 10.0.8")(date "now")
                             (sheet(number 1)(name "/")(tstamps "/")))
                     (components(comp(ref R1)(footprint "Resistor_SMD:R_0603_1608Metric")
                            (tstamps {tag})(sheetpath(names "/")(tstamps "/"))
                            (libsource(lib Device)(part R))(units(unit(name A)(pins(pin(num 1))(pin(num 2)))))))
                     (groups)(variants)(libparts)(libraries)
                     (nets(net(code 1)(name "{name}")(class Default)(node(ref R1)(pin 1)))
                          (net(code 2)(name "Z")(class Default)(node(ref R1)(pin 2)))))'''
                return dict(netlist=net.encode(),erc=json.dumps(erc).encode())
            def verify(result):
                return review.verify(p,first,second,reports(first,self.report),result)
            self.assertEqual(verify(reports(second,after))['warning'],1)
            for bad in (reports(second,after,'B'), reports(first,after), reports(second,self.report),
                        reports(second,dict(after,ignored_checks=[]))):
                with self.assertRaises(ValueError):
                    verify(bad)
            second.write_bytes(p.candidate+b' ')
            with self.assertRaises(ValueError):
                verify(reports(second,after))
