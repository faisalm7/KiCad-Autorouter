"""Pin the new transfer boundaries independently of GUI event delivery."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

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


class Transfer(unittest.TestCase):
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
