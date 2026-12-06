"""Read-only selected-pin comparison for a project-owned four-unit component."""
from hashlib import sha256
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import UUID

from experiments.native_editor_v1 import project_symbols as symbols
from tests.test_native_project_symbols import ROOT, TABLE, library, placed, sheet


DOC = Path('/private/stock/source/Demo.kicad_sch')
PINS = {2: ('A', 'input'), 6: ('O', 'tri_state'), 7: ('GND', 'power_in'),
        9: ('D', 'input'), 11: ('Y', 'output')}
NETS = {6: 'OUT_B', 7: 'GND', 9: 'DATA_C'}
ACTIVE = {1: 2, 2: 6, 3: 9, 4: 11}


def uid(i):
    return str(UUID(int=i))


def declaration(name, embedded=False):
    body = []
    for unit, number in {0: 7, **ACTIVE}.items():
        label, kind = PINS[number]
        effects = '(effects (font (size 1 1)))'
        body.append(f'(symbol "{name}_{unit}_1" (pin {kind} line (at 0 0 0) (length 1.27) '
                    f'(name "{label}" {effects}) (number "{number}" {effects})))')
    key = f'Device:{name}' if embedded else name
    return f'(symbol "{key}" (in_bom yes) (on_board yes) {" ".join(body)})'


def instance(unit):
    key = 'GateB' if unit == 2 else 'Logic'
    all_pins = ''.join(f'(pin "{n}" (uuid "{uid(100 * unit + n)}"))' for n in PINS)
    # KiCad records every package pin on every gate. A placed pin record alone cannot identify its owner.
    return placed('U1', f'Device:{key}', unit=unit, uid=unit).replace('(instances', all_pins + '(instances')


SOURCE = library(declaration('Logic'), declaration('GateB'))
SHEET = sheet([instance(u) for u in ACTIVE], [declaration('Logic', True), declaration('GateB', True)])


def physical_board():
    pads = ''.join(f'(pad "{n}" thru_hole oval (at {n} 0) (layers "*.Cu") (uuid "{uid(500 + n)}") '
                   f'(net "{net}") (pinfunction "{PINS[n][0]}") (pintype "{PINS[n][1]}"))'
                   for n, net in NETS.items())
    return (f'(kicad_pcb (footprint "Local:PCBPackage" (uuid "{uid(500)}") (at 10 10) '
            f'(sheetname "Racine") (sheetfile "{DOC.name}") (path "/{uid(2)}") '
            f'(property "Reference" "U1") (property "Value" "Board value") {pads}))').encode()


def export():
    units = ''.join(f'(unit (name "{chr(64 + u)}") (pins (pin (num "{n}")) (pin (num "7"))))'
                    for u, n in ACTIVE.items())
    stamps = ' '.join(f'"{uid(u)}"' for u in (2, 3, 4, 1))
    nets = ''.join(f'(net (name "{net}") (node (ref "U1") (pin "{n}") '
                   f'(pinfunction "{PINS[n][0]}_{n}") (pintype "{PINS[n][1]}")))'
                   for n, net in NETS.items())
    return (f'(export (version E) (design (source "{DOC}") (tool "Eeschema 10.0.8") '
            '(sheet (name "/") (tstamps "/"))) (groups) (variants) '
            '(libraries (library (logical "Device") (uri "${KIPRJMOD}/Parts.kicad_sym"))) '
            '(components (comp (ref "U1") (value "R") (footprint "Local:Header") '
            '(libsource (lib "Device") (part "Logic")) (sheetpath (names "/") (tstamps "/")) '
            f'(tstamps {stamps}) (units {units}))) (nets {nets}))').encode()


BOARD = physical_board()
REPORT = export()


def compare(n=6, *, saved=BOARD, live=BOARD, sch=SHEET, source=SOURCE, report=REPORT):
    return symbols.compare_project_pad(saved, live, sch, TABLE, source, report, DOC, uid(500 + n), NETS[n])


class SelectedProjectPad(unittest.TestCase):
    def test_unique_active_gate_uses_its_declaration_and_preserves_both_assignments(self):
        self.assertEqual(symbols.inspection_assignments(SHEET, TABLE, SOURCE),
                         {'Device:Logic': 'Parts.kicad_sym', 'Device:GateB': 'Parts.kicad_sym'})
        with self.assertRaises(symbols.MultiUnitProjectSymbols):
            symbols.verify(SHEET, TABLE, SOURCE)
        # An old numbered net representation and an unrelated unsaved position change are legitimate.
        saved = BOARD.replace(b'(kicad_pcb', b'(kicad_pcb (net 1 "OUT_B")').replace(b'(net "OUT_B")', b'(net 1 "OUT_B")')
        live = BOARD.replace(b'(at 10 10)', b'(at 12 10)')
        side = dict(net='OUT_B', electrical_type='tri_state', pin_name='O')
        self.assertEqual(compare(saved=saved, live=live),
                         dict(schema='copperpath.project-pad-schematic/1', reference='U1', number='6',
                              pad_id=uid(506), footprint_id=uid(500), symbol_path='/' + uid(2), sheet=DOC.name,
                              pcb=dict(**side, value='Board value', footprint='Local:PCBPackage'),
                              schematic=dict(**side, value='R', footprint='Local:Header'), unit=2,
                              source=dict(library_id='Device:GateB', member='Parts.kicad_sym', sha256=sha256(SOURCE).hexdigest())))

    def test_shared_and_different_gate_pins_have_specific_refusals(self):
        with self.assertRaisesRegex(symbols.ProjectSymbolRefusal, r'pad 7 is shared by schematic units A, B, C, D'):
            compare(7)
        with self.assertRaisesRegex(symbols.ProjectSymbolRefusal, r'pad 9 belongs to unit C.*links to unit B'):
            compare(9)
        incomplete = SHEET.replace(instance(4).encode(), b'')
        with self.assertRaisesRegex(symbols.ProjectSymbolRefusal, 'needs every declared gate'):
            compare(sch=incomplete)

    def test_live_relink_to_another_real_gate_cannot_change_the_original_anchor(self):
        relink = BOARD.replace(('/' + uid(2)).encode(), ('/' + uid(3)).encode())
        for n in (6, 9):
            with self.subTest(n=n), self.assertRaisesRegex(symbols.ProjectSymbolRefusal, 'saved symbol link changed'):
                compare(n, live=relink)
        for old, new in ((uid(500), uid(700)), ('"U1"', '"U2"'), ('pad "6"', 'pad "8"'),
                         ('sheetname "Racine"', 'sheetname "Other"'), ('Demo.kicad_sch', 'Other.kicad_sch'),
                         ('pinfunction "O"', 'pinfunction "Q"'), ('pintype "tri_state"', 'pintype "input"')):
            with self.subTest(change=old), self.assertRaises(symbols.ProjectSymbolRefusal):
                compare(live=BOARD.replace(old.encode(), new.encode()))
        with self.assertRaises(symbols.ProjectSymbolRefusal):
            compare(sch=SHEET.replace(('/' + ROOT).encode(), ('/' + uid(800)).encode(), 1))

    def test_duplicate_placed_pin_uuid_elsewhere_or_pin_override_cannot_prove_the_witness(self):
        for sch in (SHEET.replace(uid(106).encode(), uid(206).encode()),
                    SHEET.replace(uid(206).encode(), uid(0).encode())):
            with self.subTest(sch=sha256(sch).hexdigest()), self.assertRaisesRegex(
                    symbols.ProjectSymbolRefusal, 'unique root, placed unit and pin UUID'):
                compare(sch=sch)
        original_pin = f'(pin "6" (uuid "{uid(206)}"))'.encode()
        with self.assertRaisesRegex(symbols.ProjectSymbolRefusal, 'overridden or ambiguous placed pin'):
            compare(sch=SHEET.replace(original_pin, original_pin[:-1] + b'(alternate "Q"))'))
        collision = BOARD[:-1] + f'(gr_text "other" (uuid "{uid(500)}")))'.encode()
        with self.assertRaisesRegex(symbols.ProjectSymbolRefusal, 'unique package'):
            compare(live=collision)

    def test_raw_native_names_types_net_unit_membership_and_primary_library_are_independent_evidence(self):
        for old, new, reason in (
            ('"O_6"', '"WRONG_6"', 'pin name or type'), ('"O_6"', '"O"', 'pin name or type'),
            ('"tri_state"', '"input"', 'pin name or type'), ('"OUT_B"', '"ELSE"', 'net differ'),
            ('(num "6")', '(num "9")', 'pin membership'), (uid(3), uid(30), 'unit UUID set'),
            ('(part "Logic")', '(part "GateB")', 'library identity'), ('${KIPRJMOD}', '${KICAD10_SYMBOL_DIR}', 'does not confirm'),
            ('(ref "U1") (pin "9")', '(ref "U1") (pin "6")', 'single named node'),
        ):
            with self.subTest(change=(old, new)), self.assertRaisesRegex(symbols.ProjectSymbolRefusal, reason):
                compare(report=REPORT.replace(old.encode(), new.encode()))
        with self.assertRaisesRegex(symbols.ProjectSymbolRefusal, 'differs between'):
            compare(source=SOURCE.replace(b'(name "O"', b'(name "Q"'))
        wrong = BOARD.replace(b'pinfunction "O"', b'pinfunction "Q"')
        with self.assertRaisesRegex(symbols.ProjectSymbolRefusal, 'pin name or type'):
            compare(saved=wrong, live=wrong)


class SiblingProjectPad(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(NETS, {2: 'IN_A', 11: 'OUT_D'}):
            cls.board = physical_board()
            cls.report = export()

    def read(self, *, saved=None, live=None, report=None, sch=SHEET, net='DATA_C'):
        return symbols.compare_project_pad(self.board if saved is None else saved,
                    self.board if live is None else live, sch, TABLE, SOURCE,
                    self.report if report is None else report, DOC, uid(509), net)

    def test_sibling_retains_actual_footprint_anchor_and_separate_gate(self):
        result = self.read()
        expected = dict(compare(), schema='copperpath.project-pad-schematic/2', unit=3, number='9', pad_id=uid(509),
                        gate_path='/' + uid(3), source=dict(compare()['source'], library_id='Device:Logic'))
        for side in ('pcb', 'schematic'):
            expected[side] = dict(expected[side], net='DATA_C', pin_name='D', electrical_type='input')
        self.assertEqual(result, expected)
        with self.assertRaisesRegex(symbols.ProjectSymbolRefusal, 'shared by schematic units A, B, C, D'):
            compare(7, saved=self.board, live=self.board, report=self.report)
        with self.assertRaises(symbols.MultiUnitProjectSymbols):
            symbols.verify(SHEET, TABLE, SOURCE)

    def test_net_named_for_another_gate_still_opens_its_actual_unit(self):
        name = 'Net-(U1B-E)'
        pcb = self.board.replace(b'DATA_C', name.encode())
        native = self.report.replace(b'DATA_C', name.encode())
        reading = self.read(saved=pcb, live=pcb, report=native, net=name)
        self.assertEqual((reading['unit'], reading['gate_path'], reading['pcb']['net']), (3, '/' + uid(3), name))

    def test_conflicting_physical_owner_and_a_second_stock_component_are_held(self):
        for path in ('/' + uid(3), '/' + uid(2000) + '/' + uid(4)):
            other = f'(footprint "Duplicate:Case" (uuid "{uid(800)}") (property "Reference" "U2") (path "{path}"))'
            pcb = self.board[:-1] + other.encode() + b')'
            for saved, live in ((self.board, pcb), (pcb, self.board), (pcb, pcb)):
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'Another PCB footprint'):
                    self.read(saved=saved, live=live)
        another = f'(comp (ref "U2") (tstamps "{uid(3)}"))'.encode()
        with self.assertRaisesRegex(ValueError, 'more than one stock component'):
            self.read(report=self.report.replace(b'(components ', b'(components ' + another))

    def test_missing_or_changed_non_selected_terminal_and_duplicated_pin_witness(self):
        with self.assertRaisesRegex(ValueError, 'physical and declared package pin sets differ'):
            self.read(saved=BOARD, live=BOARD)
        for old, new in ((uid(506), uid(806)), ('(net "OUT_B")', '(net "ELSE")'),
                         ('(pintype "tri_state")', '(pintype "input")'), ('(at 6 0)', '(at 6 1)')):
            with self.subTest(modified=old), self.assertRaisesRegex(ValueError, 'physical package pad changed'):
                self.read(live=self.board.replace(old.encode(), new.encode()))
        wrong = self.board.replace(b'(net "OUT_B")', b'(net "OTHER")')
        with self.assertRaisesRegex(ValueError, 'complete physical and stock package pin assignments differ'):
            self.read(saved=wrong, live=wrong)
        with self.assertRaisesRegex(ValueError, 'stock package pin name or electrical type'):
            self.read(report=self.report.replace(b'"O_6"', b'"BAD_6"'))
        with self.assertRaisesRegex(ValueError, 'ambiguous UUIDs'):
            self.read(sch=SHEET.replace(uid(109).encode(), uid(309).encode()))
