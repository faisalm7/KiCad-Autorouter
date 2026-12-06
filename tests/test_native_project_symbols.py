"""Byte-only control projects for the local symbol identity prerequisite of fabrication review."""
import unittest
from uuid import UUID

from experiments.native_editor_v1 import project_symbols as symbols


ROOT = '61c72c24-29e7-48c5-8122-bb9d4b7e8c04'
TABLE = b'(sym_lib_table (version 7) (lib (name "Device") (type "KiCad") (uri "${KIPRJMOD}/Parts.kicad_sym") (options "") (descr "")))'


def definition(name='R', embedded=None, *, pin='passive', extra='', units=(1,)):
    """An original small declaration using the native KiCad drawing and pin syntax."""
    prefix = (embedded or name).split(':')[-1]
    drawings = ''.join(
        f'(symbol "{prefix}_{u}_1" (pin {pin} line (at 0 2.54 270) (length 1.27) '
        f'(name "~" (effects (font (size 1.27 1.27)))) (number "{u}" (effects (font (size 1.27 1.27))))))'
        for u in units)
    return (f'(symbol "{embedded or name}" (in_bom yes) (on_board yes) '
            f'(property "Reference" "R" (at 0 0 0)) (property "Value" "{name}" (at 0 0 0)) '
            f'{extra} {drawings} (embedded_fonts no))')


def library(*rows):
    return ('(kicad_symbol_lib (version 20251024) (generator kicad_symbol_editor) ' + ' '.join(rows) + ')').encode()


def placed(ref='R1', lib='Device:R', *, unit=1, alias='', uid=1, project='Demo', root=ROOT, bound_ref=None):
    key = f'(lib_name "{alias}")' if alias else ''
    return (f'(symbol (lib_id "{lib}") {key} (unit {unit}) (uuid "{UUID(int=uid)}") '
            f'(property "Reference" "{ref}") (property "Value" "R") (property "Footprint" "Local:Header") '
            f'(instances (project "{project}" (path "/{root}" (reference "{bound_ref or ref}") (unit {unit})))))')


def sheet(rows, declarations):
    return (f'(kicad_sch (version 20260306) (uuid "{ROOT}") (lib_symbols ' + ' '.join(declarations) + ') '
            + ' '.join(rows) + ')').encode()


SOURCE = library(definition())
SHEET = sheet([placed()], [definition(embedded='Device:R')])


class ProjectSymbols(unittest.TestCase):
    def test_native_netlist_names_the_exact_project_source_for_a_used_library(self):
        from autorouter import sexpr
        row = '(library (logical "Device") (uri "${KIPRJMOD}/Parts.kicad_sym"))'
        stock = '(library (logical "Connector_Generic") (uri "${KICAD10_SYMBOL_DIR}/Connector_Generic.kicad_sym"))'
        def tree(rows):
            return sexpr.parse('(export (libraries ' + rows + '))')
        used = ['Device:R', 'Connector_Generic:Conn_01x02']
        symbols.check_native_library(tree(stock + row), TABLE, used)
        symbols.check_native_library(tree(stock), TABLE, used[1:])
        for rows in (stock, row + row, row.replace('Device', 'device'), row.replace('Parts', 'Renamed'),
                     row.replace('${KIPRJMOD}/Parts', '${KICAD10_SYMBOL_DIR}/Device'), '(library (logical "Device"))'):
            with self.subTest(rows=rows), self.assertRaises(symbols.ProjectSymbolRefusal):
                symbols.check_native_library(tree(rows), TABLE, used)
        with self.assertRaises(symbols.ProjectSymbolRefusal):
            symbols.check_native_library(tree(stock + row), TABLE, used[1:])

    def test_project_nickname_and_stock_only_assignments_stay_distinct(self):
        data = sheet([placed(), placed('J1', 'Connector:Header', uid=2)],
                     [definition(embedded='Device:R'), definition('Header', 'Connector:Header')])
        self.assertEqual(symbols.member(TABLE), 'Parts.kicad_sym')
        self.assertEqual(symbols.verify(data, TABLE, SOURCE), {'Device:R': 'Parts.kicad_sym'})
        unused = TABLE.replace(b'(name "Device")', b'(name "Other")')
        self.assertEqual(symbols.verify(data, unused, SOURCE), {})
        with self.assertRaisesRegex(ValueError, 'missing project symbol file'):
            symbols.verify(data, unused, None)

    def test_table_has_exactly_one_plain_project_root_native_file(self):
        for val in (b'/outside.kicad_sym', b'${HOME}/Parts.kicad_sym', b'${KIPRJMOD}/sub/Parts.kicad_sym',
                    b'${KIPRJMOD}/../Parts.kicad_sym', b'${KIPRJMOD}/.hidden.kicad_sym',
                    b'${KIPRJMOD}/NUL.kicad_sym', b'${KIPRJMOD}/Parts.kicad_symdir',
                    b'${KIPRJMOD}/A\\B.kicad_sym', b'${KIPRJMOD}/' + b'x'*119 + b'.kicad_sym'):
            with self.subTest(uri=val), self.assertRaises(symbols.ProjectSymbolRefusal):
                symbols.member(TABLE.replace(b'${KIPRJMOD}/Parts.kicad_sym', val))
        for t in (TABLE.replace(b'(version 7)', b'(version 8)'), TABLE.replace(b'(type "KiCad")', b'(type "Legacy")'),
                  TABLE.replace(b'(options "")', b'(options "foo")'), TABLE.replace(b'(descr "")', b'(enabled yes)'),
                  TABLE.replace(b'(descr "")', b'(name "Second")'), TABLE.replace(b'(lib ', b'(lib) (lib ', 1),
                  b'(sym_lib_table (version 7))', TABLE.replace(b'(descr "")', b'((broken) "")'),
                  TABLE + b' ' * symbols.TABLE_LIMIT):
            with self.subTest(table=t[:100]), self.assertRaises(symbols.ProjectSymbolRefusal):
                symbols.member(t)

    def test_missing_shadow_and_changed_pin_graphics_and_metadata_have_different_diagnoses(self):
        with self.assertRaisesRegex(symbols.ProjectSymbolRefusal, r'R1 unit 1 \(Device:R\).*missing project symbol file Parts'):
            symbols.verify(SHEET, TABLE, None)
        for data in (library(definition(pin='output')), SOURCE.replace(b'2.54 270', b'2.55 270'),
                     SOURCE.replace(b'(in_bom yes)', b'(in_bom no)')):
            with self.subTest(source=data), self.assertRaisesRegex(ValueError, r'R1 unit 1 \(Device:R\).*differs between Parts'):
                symbols.verify(SHEET, TABLE, data)
        with self.assertRaisesRegex(ValueError, r'Device:R.*missing from Parts'):
            symbols.verify(SHEET, TABLE, library(definition('Other')))
        with self.assertRaisesRegex(ValueError, r'Device:R.*missing or conflicting embedded key'):
            symbols.verify(sheet([placed()], [definition('Other', 'Device:Other')]), TABLE, SOURCE)

    def test_explicit_native_cache_alias_preserves_every_field_and_never_guesses_a_fallback(self):
        for alias in ('R', 'R_snapshot'):
            saved = sheet([placed(alias=alias)], [definition(embedded=alias)])
            self.assertEqual(symbols.verify(saved, TABLE, SOURCE), {'Device:R': 'Parts.kicad_sym'})
            with self.assertRaisesRegex(ValueError, 'differs between'):
                symbols.verify(saved, TABLE, library(definition(pin='input')))
        stale = sheet([placed(alias='missing')], [definition(embedded='Device:R')])
        with self.assertRaisesRegex(ValueError, 'missing or conflicting embedded key missing'):
            symbols.verify(stale, TABLE, SOURCE)
        wrong = sheet([placed(alias='Other')], [definition(embedded='Other')])
        with self.assertRaisesRegex(ValueError, 'conflicting embedded key Other'):
            symbols.verify(wrong, TABLE, library(definition(), definition('Other')))
        malformed = sheet([placed(alias='R_snapshot')], [definition(embedded='R_snapshot').replace('R_snapshot_1_1', 'R_1_1')])
        with self.assertRaisesRegex(ValueError, 'renamed, duplicate or ambiguous drawing unit'):
            symbols.verify(malformed, TABLE, SOURCE)

    def test_duplicate_ids_case_collisions_and_unbound_units_are_held(self):
        for raw, source, text in (
            (SHEET, library(definition(), definition()), 'duplicate or case-ambiguous declaration'),
            (SHEET, library(definition(), definition('r')), 'duplicate or case-ambiguous declaration'),
            (sheet([placed()], [definition(embedded='Device:R')]*2), SOURCE, 'duplicate or case-ambiguous declaration'),
            (sheet([placed(lib='device:R')], [definition(embedded='device:R')]), SOURCE, 'differs in case'),
            (sheet([placed(root=str(UUID(int=44)))], [definition(embedded='Device:R')]), SOURCE, 'root-sheet instance'),
            (sheet([placed(bound_ref='R2')], [definition(embedded='Device:R')]), SOURCE, 'root-sheet instance'),
            (sheet([placed(), placed(uid=2)], [definition(embedded='Device:R')]), SOURCE, 'duplicate placed'),
            (sheet([placed(), placed('R2')], [definition(embedded='Device:R')]), SOURCE, 'duplicate placed'),
            (sheet([placed(unit=2)], [definition(embedded='Device:R')]), SOURCE, 'absent from the matched drawing units'),
            (sheet([placed(), placed('R2', project='Other', uid=2)], [definition(embedded='Device:R')]), SOURCE, 'root-sheet instance'),
        ):
            with self.subTest(reason=text), self.assertRaisesRegex(ValueError, text):
                symbols.verify(raw, TABLE, source)

    def test_unsupported_inherited_and_external_content_is_never_a_source_match(self):
        for extra in ('(extends "Other")', '(embedded_files (file "x"))', '(image (file "outside.png"))',
                      '(property "Sim.Library" "../external.lib")', '(property "Description" "${ENV}/dynamic")',
                      '(text "text" (effects (font (face "other"))))'):
            with self.subTest(content=extra), self.assertRaisesRegex(ValueError, r'R1 unit 1 \(Device:R\)'):
                symbols.verify(sheet([placed()], [definition(embedded='Device:R', extra=extra)]),
                               TABLE, library(definition(extra=extra)))
        with self.assertRaisesRegex(ValueError, 'Other.*unsupported symbol content'):
            symbols.verify(SHEET, TABLE, library(definition(), definition('Other', extra='(extends "Base")')))
        with self.assertRaisesRegex(ValueError, 'unsupported external or library-level data'):
            symbols.verify(SHEET, TABLE, SOURCE[:-1] + b'(embedded_files (file "x")))')

    def test_source_aliases_across_units_inspected_before_multi_unit_assembly_is_held(self):
        u1, u2 = definition('Gate_1', units=(1, 2)), definition('Gate', units=(1, 2))
        data = sheet([placed('U1', 'Device:Gate_1', alias='Gate_1'), placed('U1', 'Device:Gate', uid=2, unit=2)],
                     [u1, definition('Gate', 'Device:Gate', units=(1, 2))])
        with self.assertRaises(symbols.MultiUnitProjectSymbols) as held:
            symbols.verify(data, TABLE, library(u1, u2))
        self.assertIn('U1 needs multi-unit assembly', str(held.exception))
        self.assertIn('U1 unit 1: Device:Gate_1', held.exception.details)
        self.assertIn('U1 unit 2: Device:Gate', held.exception.details)
        with self.assertRaisesRegex(ValueError, r'U1 unit 2 \(Device:Gate\).*differs between'):
            symbols.verify(data, TABLE, library(u1, u2.replace('pin passive', 'pin input', 1)))

    def test_power_pseudo_references_and_hidden_electrical_pins_require_their_own_check(self):
        for source, saved in (
            (library(definition(extra='(power global)')), sheet([placed()], [definition(embedded='Device:R', extra='(power global)')])),
            (SOURCE, sheet([placed('#PWR01')], [definition(embedded='Device:R')])),
            (SOURCE.replace(b'(length 1.27)', b'(length 1.27) (hide yes)'), SHEET.replace(b'(length 1.27)', b'(length 1.27) (hide yes)')),
            (SOURCE, SHEET.replace(b'Device:R', b'power:R')),
        ):
            t = TABLE.replace(b'"Device"', b'"power"') if b'power:R' in saved else TABLE
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, r'unit 1.*power-symbol or hidden-pin'):
                symbols.verify(saved, t, source)
