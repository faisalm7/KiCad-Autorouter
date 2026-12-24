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
