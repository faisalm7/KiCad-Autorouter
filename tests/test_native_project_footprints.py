"""Small serialized controls for the PCB fabrication project's scoped library inputs."""
from hashlib import sha256
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from autorouter import sexpr
from experiments.native_editor_v1 import project_footprints as fp


def lib(name='Local', uri='${KIPRJMOD}/lib/Headers.pretty', plugin='KiCad', options=''):
    return f'(lib (name "{name}") (type "{plugin}") (uri "{uri}") (options "{options}") (descr ""))'


def table(*entries):
    return ('(fp_lib_table (version 7) ' + ' '.join(entries) + ')').encode()


def board(*assignments):
    rows = [f'(footprint "{part}" (property "Reference" "{ref}"))' for ref, part in assignments]
    return ('(kicad_pcb ' + ' '.join(rows) + ')').encode()


def sheet(*assignments):
    rows = [f'(symbol (property "Reference" "{ref}") (property "Footprint" "{part}"))' for ref, part in assignments]
    return ('(kicad_sch ' + ' '.join(rows) + ')').encode()


BOARD = board(('J1','Local:Header'), ('R1','Stock:Resistor'))
SHEET = sheet(('J1','Local:Header'), ('R1','Stock:Resistor'), ('J2','Local:Second'), ('#PWR01',''))
MEMBER = 'lib/Headers.pretty/Header.kicad_mod'
SECOND = 'lib/Headers.pretty/Second.kicad_mod'
HEADER = b'(footprint "Header" (pad "1" thru_hole rect (at 0 0) (drill 1)))'
OTHER = b'(footprint "Second")'
SYMBOL_TABLE = fp.project_symbols.TABLE
SYMBOL_PATH = 'Connector.kicad_sym'
SYMBOL_ID = 'Connector_Generic:Conn_01x02'


def symbol_fixture():
    directory = Path(__file__).resolve().parents[1]/'examples/indicator-design-block/Copperpath.kicad_blocks'
    raw = (directory/'DC_Indicator.kicad_block/DC_Indicator.kicad_sch').read_bytes()
    cached = sexpr.one(sexpr.parse(raw.decode()), 'lib_symbols')
    connector = next(row for row in sexpr.children(cached, 'symbol') if sexpr.unquote(row[1]) == SYMBOL_ID)
    definition = ['symbol', '"Conn_01x02"', *connector[2:]]
    source = sexpr.dump(['kicad_symbol_lib', ['version', '20251024'], definition]).encode()
    entry = lib('Connector_Generic', '${KIPRJMOD}/' + SYMBOL_PATH)
    return raw, {SYMBOL_TABLE: f'(sym_lib_table (version 7) {entry})'.encode(), SYMBOL_PATH: source}


class ProjectFootprints(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.source = self.root/'project'
        self.inputs = self.root/'inputs'
        self.inputs.mkdir(mode=0o700)
        (self.source/MEMBER).parent.mkdir(parents=True)
        self.inventory = {fp.TABLE:table(lib()), MEMBER:HEADER, SECOND:OTHER}
        for name, data in self.inventory.items():
            (self.source/name).write_bytes(data)

    def capture(self, **kwargs):
        return fp.capture(self.source, BOARD, SHEET, **kwargs)

    def test_handoff_inventory_never_stages_stock_paths_or_authorizes_outputs(self):
        data = sheet(('J1','Local:Header'), ('J2','Local:Second'), ('J3','Private:Spare'))
        data = data.replace(b'(symbol ', b'(symbol (lib_id "Device:R") ')
        stock = lib('Stock','${KICAD10_FOOTPRINT_DIR}/Stock.pretty')
        (self.source/fp.TABLE).write_bytes(table(stock, lib()))
        (self.source/SECOND).unlink()
        groups = fp.library_review(self.source, BOARD, data)
        self.assertIn('J2 · ' + SECOND, groups[0]['rows'])
        self.assertIn('Footprint · Private', groups[1]['rows'])
        self.assertIn('Symbol · Device', groups[1]['rows'])
        self.assertNotIn('Footprint · Stock', str(groups))
        self.assertIn('J1 · ' + MEMBER, str(groups))
        self.assertIn('1 KiCad 10 paths declared', str(groups))
        with self.assertRaises(ValueError):
            self.capture(allow_missing=True)
        (self.source/SECOND).symlink_to(self.source/MEMBER)
        with self.assertRaises(ValueError):
            fp.library_review(self.source, BOARD, data)
        for entry in (stock.replace('Stock.pretty','Other.pretty'), lib('local'), lib(uri='/tmp/kit.pretty')):
            (self.source/fp.TABLE).write_bytes(table(stock,entry))
            with self.assertRaises(ValueError):
                fp.library_review(self.source, BOARD, data)

    def test_local_pad_review_covers_repeated_lands_holes_and_relative_rotation(self):
        pads = ('(pad "7" smd rect (at 1 2 90)(size 2 4)(layers "F.Cu"))'
                '(pad "7" thru_hole circle (at 0 0)(size 1 1)(drill 0.4)(layers "*.Cu"))'
                '(pad "" np_thru_hole circle (at -2 -1)(size 1 1)(drill 1)(layers "*.Cu"))')
        (self.source/MEMBER).write_text('(footprint "Header"(layer "F.Cu")'+pads+')')
        live = (pads.replace('1 2 90','1 2 0').replace('0 0)','0 0 270)').replace('-2 -1)','-2 -1 -90)')
                    .replace('(size 2 4)','(size 2 4)(net 2 "A")(pinfunction "VIN")(pintype "power_in")'))
        def inspect(records, side='F', ref='J1', extra=''):
            raw = f'(kicad_pcb (footprint "Local:Header"(property "Reference" "{ref}")' + \
                  f'(at 32 41 -90)(layer "{side}.Cu"){records}){extra})'
            rows = fp.library_review(self.source,raw.encode(),sheet())
            return next(group for group in rows if 'Local pad' in group['title'])
        self.assertIn('Matching pad records · 3',str(inspect(live)))
        for left,right,pin in [('1 2 0','1 2 90','7'),('0.4','0.45','7'),('1 2 0','1 1 0','7'),
                               ('-2 -1','-2 -2','(unnumbered)'),('2 4','4 2','7'),('"7"','"3"','3'),
                               ('"F.Cu"','"B.Cu"','7')]:
            row = inspect(live.replace(left,right,1))
            self.assertIn('differences · 1', row['title'])
            self.assertIn('check pads '+pin,row['rows'][0])
        lost = sexpr.parse('(rows '+live+')')
        lost.pop(2)
        self.assertIn('PCB 2, library 3',str(inspect(sexpr.dump(lost)[6:-1])))
        for row in [inspect(live,side='B'),inspect(live.replace('rect','custom')),
                    inspect(live,extra='(footprint "Other:Place"(property "Reference" "j1"))'),
                    inspect(live.replace('0 0 270','0 0 135'))]:
            self.assertIn('Unchecked placements',str(row))
            self.assertNotIn('Matching pad records',str(row))

    def test_pad_numbers_require_project_occurrence_and_embedded_definition(self):
        root = '15275cf5-6333-4347-b22d-063a63b6b0a5'
        marker = '18275cf5-6333-4347-b22d-063a63b6b0a5'
        pads = ('(pad "S1" thru_hole circle (at 0 0)(size 1 1)(drill 0.4)(layers "*.Cu"))'
                '(pad "S1" thru_hole circle (at 1 0)(size 1 1)(drill 0.4)(layers "*.Cu"))')
        (self.source/MEMBER).write_text('(footprint "Header"(layer "F.Cu")'+pads+')')
        pcb = (f'(kicad_pcb (footprint "Local:Header"(property "Reference" "J1")'
               f'(path "/{marker}")(at 3 4)(layer "F.Cu"){pads}))')
        sheet_data = (f'(kicad_sch (uuid "{root}") (lib_symbols (symbol "Demo:Shield"'
                      '(symbol "Shield_1_1" (pin passive line (number "S1")))))'
                      f'(symbol (lib_id "Demo:Shield")(unit 1)(uuid "{marker}")(on_board yes)'
                      '(property "Reference" "J1")(property "Footprint" "Local:Header")(pin "S1")'
                      f'(instances (project "Example"(path "/{root}"(reference "J1")(unit 1))))))')
        def inspect(text=sheet_data, board=pcb):
            return str(fp.library_review(self.source,board.encode(),text.encode(),project='Example'))
        self.assertIn('Matching numbers · J1',inspect())
        mismatch = inspect(sheet_data.replace('"S1"','"G1"'))
        self.assertIn('sheet only G1',mismatch)
        self.assertIn('pads only S1',mismatch)
        self.assertNotIn('Matching numbers',mismatch)
        for left,right in [('Example','Other'),('Example',''),('number "S1"','number "G1"'),
                           ('Local:Header','Other:Header'),('unit 1','unit 2')]:
            self.assertIn('Pin numbers unchecked',inspect(sheet_data.replace(left,right,1)))
        self.assertIn('Pin numbers unchecked',inspect(board=pcb.replace(marker,root)))

    def test_local_pad_and_pin_conflict_counts_survive_a_long_list(self):
        library = '(footprint "Header"(layer "F.Cu")(pad "1" smd rect(at 0 0)(size 1 1)(layers "F.Cu")))'
        (self.source/MEMBER).write_text(library)
        def item(i):
            body = library.replace('"Header"',f'"Local:Header"(property "Reference" "J{i}")(at 1 2)')
            return body if i<10 else body.replace('size 1 1','size 1 2')
        raw = ('(kicad_pcb '+''.join(item(i) for i in range(1,12))+')').encode()
        with patch.object(fp,'_sheet_pad_numbers',return_value=lambda ref,*_: ref+' · sheet only 2'):
            groups = fp.library_review(self.source,raw,sheet(),project='Example')
        group = next(g for g in groups if g['title'].startswith('Local pad'))
        self.assertIn('Local pad differences · 2',group['title'])
        self.assertIn('Pin differences · 9',group['title'])
        self.assertIn('Compare the full pad lists',str(group))
        self.assertIn('J11 · check pads 1',str(group))

    def test_handoff_registration_and_cached_symbol_rechecked(self):
        raw, library = symbol_fixture()
        external = lib('Device','${KICAD10_SYMBOL_DIR}/Device.kicad_sym')
        (self.source/SYMBOL_TABLE).write_bytes(library[SYMBOL_TABLE][:-1]+external.encode()+b')')
        check = lambda: fp.library_review(self.source, BOARD, raw)
        self.assertIn('Symbol library · ' + SYMBOL_PATH, str(check()))
        (self.source/SYMBOL_PATH).write_bytes(library[SYMBOL_PATH])
        self.assertIn('local symbol IDs checked', str(check()))
        with patch.object(fp, '_read_tables', side_effect=[{SYMBOL_TABLE:library[SYMBOL_TABLE]}, {}]):
            with self.assertRaisesRegex(ValueError, 'changed'):
                check()
        (self.source/SYMBOL_PATH).write_bytes(library[SYMBOL_PATH].replace(b'Conn_01x02',b'Other'))
        with self.assertRaises(ValueError):
            check()

    def test_subfolder_symbols_keep_exact_order_fields_only_for_sharing(self):
        raw, library = symbol_fixture()
        sub = 'lib/symbols/' + SYMBOL_PATH
        table = library[SYMBOL_TABLE].replace(SYMBOL_PATH.encode(),sub.encode())
        (self.source/SYMBOL_TABLE).write_bytes(table)
        sample = self.source/sub
        sample.parent.mkdir()
        check = lambda: fp.library_review(self.source, BOARD, raw)
        self.assertIn('Symbol library · ' + sub, str(check()))
        cached = sexpr.parse(raw.decode())
        source = sexpr.parse(library[SYMBOL_PATH].decode())
        part = next(r for r in sexpr.children(sexpr.one(cached,'lib_symbols'),'symbol')
                    if sexpr.unquote(r[1]) == SYMBOL_ID)
        for symbol in (part,sexpr.one(source,'symbol')):
            symbol.append(['property','"MPN"','"TEST-CORE"'])
        raw = sexpr.dump(cached).encode()
        member = sexpr.dump(source).encode()
        sample.write_bytes(member)
        self.assertIn(sub + ' · 1 local symbol',str(check()))
        with self.assertRaises(ValueError):
            fp.capture(self.source, BOARD, raw, net_reading=True)
        with self.assertRaises(ValueError):
            fp.pins({SYMBOL_TABLE:table,sub:member})
        sample.write_bytes(member.replace(b'TEST-CORE',b'OTHER'))
        with self.assertRaisesRegex(ValueError, 'differs'):
            check()
        sample.unlink()
        real = self.source/'external'
        real.write_bytes(member)
        sample.symlink_to(real)
        with self.assertRaises(ValueError):
            check()
        sample.unlink()
        sample.parent.rmdir()
        sample.parent.symlink_to(self.source)
        (self.source/SYMBOL_PATH).write_bytes(member)
        with self.assertRaises(ValueError):
            check()
        for folder in ('..', 'sym-lib-table', 'LPT1', 'foo.pretty', 'a//b', 'a/b/c/d', 'a.kicad_sch', '/abs'):
            with self.subTest(folder=folder),self.assertRaises(ValueError):
                fp.project_symbols.handoff_count(raw,table.replace(b'lib/symbols',folder.encode()),member)

    def test_net_reader_limits_assignments_to_board_and_requires_actual_members(self):
        board_bytes = BOARD + b' ' * fp.FILE_LIMIT
        hierarchical = SHEET[:-1] + b'(sheet (property "Sheetfile" "not-resolved.kicad_sch")))'
        def inspect():
            return fp.capture(self.source, board_bytes, hierarchical, net_reading=True)
        expected = {fp.TABLE:table(lib()), MEMBER:HEADER}
        self.assertEqual(inspect(), expected)
        with self.assertRaises(ValueError):
            fp.capture(self.source, board_bytes, hierarchical)
        with self.assertRaises(ValueError):
            fp.capture(self.source, BOARD, hierarchical)
        with self.assertRaises(ValueError):
            self.capture(net_reading=True, allow_missing=True)
        (self.source/MEMBER).unlink()
        with self.assertRaises(fp.MissingProjectFootprint):
            inspect()
        (self.source/MEMBER).symlink_to(self.source/SECOND)
        with self.assertRaises(ValueError):
            inspect()
        (self.source/fp.TABLE).write_bytes(table(lib(uri='${KIPRJMOD}/../escape.pretty')))
        with self.assertRaises(ValueError):
            inspect()

    def test_net_reader_pins_symbol_member_without_claiming_library_verification(self):
        _, files = symbol_fixture()
        for path,data in files.items():
            (self.source/path).write_bytes(data)
        known = self.capture(net_reading=True)
        self.assertEqual(fp.pins(known)[SYMBOL_PATH], sha256(files[SYMBOL_PATH]).hexdigest())
        (self.source/SYMBOL_PATH).write_bytes(b'(kicad_symbol_lib)')
        self.assertNotEqual(fp.pins(self.capture(net_reading=True)), fp.pins(known))
        (self.source/SYMBOL_PATH).write_bytes(b'(kicad_sch)')
        with self.assertRaises(ValueError):
            self.capture(net_reading=True)
        (self.source/SYMBOL_PATH).unlink()
        with self.assertRaises(ValueError):
            self.capture(net_reading=True)

    def test_stock_only_needs_no_design_parse_and_preserves_exact_base_inventory(self):
        (self.source/fp.TABLE).unlink()
        self.assertEqual(fp.capture(self.source), {})
        self.assertEqual(fp.validate(BOARD, SHEET, {}), {})
        keep = 'Board.kicad_pro'
        (self.inputs/keep).write_bytes(b'{}')
        fp.stage(self.inputs, BOARD, SHEET, {}, base_names=[keep])
        fp.check_staged(self.inputs, BOARD, SHEET, {}, base_names=[keep])
        with self.assertRaisesRegex(ValueError, 'unexpected'):
            fp.check_staged(self.inputs, BOARD, SHEET, {})
        (self.inputs/keep).unlink()
        with self.assertRaisesRegex(ValueError, 'missing'):
            fp.check_staged(self.inputs, BOARD, SHEET, {}, base_names=[keep])

    def test_copy_only_referenced_members_from_board_and_placed_sheet(self):
        (self.source/'lib/Headers.pretty/Stale.kicad_mod').write_bytes(b'unreadable as a footprint')
        (self.source/'lib/Headers.pretty/Link.kicad_mod').symlink_to(self.root/'absent')
        self.assertEqual(self.capture(), self.inventory)
        self.assertEqual(fp.validate(BOARD,SHEET,self.inventory), {'Local:Header':MEMBER,'Local:Second':SECOND})
        self.assertEqual(fp.assignments(BOARD, SHEET, self.inventory)[1], {})
        self.assertEqual(fp.pins(self.inventory), {n:sha256(v).hexdigest() for n,v in self.inventory.items()})
        designs = {'Board.kicad_pcb':BOARD,'Board.kicad_sch':SHEET,'Board.kicad_pro':b'{}','Board.kicad_dru':b''}
        self.assertEqual(fp.split({**designs, **self.inventory}), (designs,self.inventory))
        self.assertEqual(fp.split(designs), (designs,{}))
        for bad in ('a/../escape','Outside.kicad_mod','sym-lib-table','../outside.kicad_pcb','unlisted'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                fp.split({**designs, **self.inventory, bad:b'other'})

    def test_project_aliases_can_share_one_identical_member_and_unreferenced_tables_remain_pinned(self):
        (self.source/fp.TABLE).write_bytes(table(lib(),lib('Another'),lib('Unused','${KIPRJMOD}/Missing.pretty')))
        b = board(('J1','Local:Header'),('J2','Another:Header'))
        detached = fp.capture(self.source,b,sheet())
        self.assertEqual(set(detached),{fp.TABLE,MEMBER})
        self.assertEqual(fp.validate(b,sheet(),detached),{'Local:Header':MEMBER,'Another:Header':MEMBER})

    def test_project_precedence_missing_is_visible_to_open_then_refused_at_validation_and_stage(self):
        # Same nickname and part as an available stock library; there is no lookup outside the registered project.
        shadow_table = table(lib('Stock'))
        (self.source/fp.TABLE).write_bytes(shadow_table)
        pcb = board(('J1','Stock:Header'))
        global_file = self.root/'stock/Stock.pretty/Header.kicad_mod'
        global_file.parent.mkdir(parents=True)
        global_file.write_bytes(HEADER)
        (self.source/MEMBER).unlink()
        missing = fp.capture(self.source,pcb,sheet(),allow_missing=True)
        self.assertEqual(missing, {fp.TABLE:shadow_table,MEMBER:None})
        self.assertEqual(fp.pins(missing)[MEMBER],fp.MISSING)
        for check in (lambda:fp.capture(self.source,pcb,sheet()),
                      lambda:fp.validate(pcb,sheet(),missing),
                      lambda:fp.validate(pcb,sheet(),{fp.TABLE:shadow_table}),
                      lambda:fp.stage(self.inputs,pcb,sheet(),missing),
                      lambda:fp.check_staged(self.inputs,pcb,sheet(),missing)):
            with self.assertRaises(fp.MissingProjectFootprint) as ctx:
                check()
            self.assertEqual((ctx.exception.identifier,ctx.exception.references,ctx.exception.relative_path),('Stock:Header',('J1',),MEMBER))
            self.assertIn(MEMBER,str(ctx.exception))
        self.assertEqual(list(self.inputs.iterdir()),[])
        (self.source/MEMBER).write_bytes(HEADER)
        complete = fp.capture(self.source,pcb,sheet(),allow_missing=True)
        self.assertNotEqual(fp.pins(missing),fp.pins(complete))
        self.assertEqual(fp.validate(pcb,sheet(),complete),{'Stock:Header':MEMBER})

    def test_referenced_library_directory_itself_can_be_missing_only_during_open(self):
        (self.source/'lib').rename(self.root/'elsewhere')
        missing = self.capture(allow_missing=True)
        self.assertIsNone(missing[MEMBER])
        with self.assertRaisesRegex(fp.MissingProjectFootprint, 'J1.*Local:Header'):
            self.capture()
        self.assertEqual(fp.pins(missing).keys(),fp.pins(self.inventory).keys())

    def test_unused_plugin_or_unsupported_uri_options_and_duplicate_entries_are_rejected(self):
        for uri in ('https://outside/a.pretty','/outside/a.pretty','../a.pretty','./a.pretty','a.pretty',
                    '${HOME}/a.pretty','${KIPRJMOD}//a.pretty','${KIPRJMOD}/lib/../a.pretty',
                    '${KIPRJMOD}/./lib.pretty','${KIPRJMOD}/a.pretty/b.pretty','${KIPRJMOD}/bad\\a.pretty',
                    '${KIPRJMOD}/${VAR}/A.pretty','${KIPRJMOD}/lib/a.kicad_sym',
                    '${KIPRJMOD}/fp-lib-table/a.pretty','${KIPRJMOD}/Board.kicad_pcb/a.pretty'):
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                fp.validate(BOARD,SHEET,{**self.inventory,fp.TABLE:table(lib(),lib('Unused',uri))})
        entries = [lib('Unused',plugin='Legacy'),lib('Unused',options='parameter=1'),lib(),lib('LOCAL'),
                   lib('Other','${KIPRJMOD}/Lib/Other.pretty'),lib('X/Y'),lib('Other')[:-1]+' (disabled))',
                   lib('Other')[:-1]+' (options ""))']
        for entry in entries:
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                fp.validate(BOARD,SHEET,{**self.inventory,fp.TABLE:table(lib(),entry)})
        for raw in (table(lib()).replace(b'version 7',b'version 6'),b'(global whatever)',table(lib())[:-1]+b' extra)'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                fp.validate(BOARD,SHEET,{**self.inventory,fp.TABLE:raw})

    def test_member_identity_aliases_flat_sheet_and_supplied_inventory_are_checked(self):
        for raw in (b'(footprint "Wrong")',b'(module "Header")',b'(footprint ("Header"))',b'',b'\xff'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                fp.validate(BOARD,SHEET,{**self.inventory,MEMBER:raw})
        for part in ('Local:../Header','Local:A/Header','Local:Header:Else','local:Header'):
            with self.subTest(part=part), self.assertRaises(ValueError):
                fp.validate(board(('J1',part)), SHEET, self.inventory)
        with self.assertRaisesRegex(ValueError,'spelling'):
            fp.validate(board(('J1','Local:Header'),('J2','Local:header')), SHEET, self.inventory)
        with self.assertRaisesRegex(ValueError,'flat root'):
            fp.validate(BOARD,b'(kicad_sch (sheet))',self.inventory)
        with self.assertRaisesRegex(ValueError,'unreferenced'):
            fp.validate(BOARD,SHEET,{**self.inventory,'lib/Headers.pretty/Extra.kicad_mod':OTHER})
        with self.assertRaises(ValueError):
            fp.validate(BOARD,SHEET,{MEMBER:HEADER})
        (self.source/MEMBER).write_bytes(b'(footprint "Wrong")')
        with self.assertRaisesRegex(ValueError, 'name inside'):
            self.capture(allow_missing=True)

    def test_linked_devices_directories_and_unknown_paths_never_become_missing_or_staged(self):
        target = self.source/MEMBER
        outside = self.root/'elsewhere.kicad_mod'
        target.rename(outside)
        for make in (lambda:target.symlink_to(outside),lambda:target.symlink_to(self.root/'absent'),
                     lambda:os.link(outside,target),lambda:os.mkfifo(target)):
            make()
            with self.assertRaises(ValueError):
                self.capture(allow_missing=True)
            target.unlink()
        directory = target.parent
        directory.rename(self.root/'library')
        directory.symlink_to(self.root/'library',target_is_directory=True)
        with self.assertRaises(ValueError):
            self.capture(allow_missing=True)
        directory.unlink()
        table_file = self.source/fp.TABLE
        table_file.unlink()
        table_file.symlink_to(self.root/'absent')
        with self.assertRaises(ValueError):
            self.capture(allow_missing=True)

    def test_concurrent_parent_replacement_cannot_redirect_capture_to_another_library(self):
        original = fp._read
        outside = self.root/'outside'
        outside.mkdir()
        (outside/'Header.kicad_mod').write_bytes(b'(footprint "Header" (different))')
        def exchange(fd,name,limit):
            if name=='Header.kicad_mod' and not (self.root/'old').exists():
                (self.source/MEMBER).parent.rename(self.root/'old')
                (self.source/MEMBER).parent.symlink_to(outside,target_is_directory=True)
            return original(fd,name,limit)
        with patch.object(fp,'_read',exchange), self.assertRaises(ValueError):
            self.capture()
        self.assertEqual((outside/'Header.kicad_mod').read_bytes(),b'(footprint "Header" (different))')

    def test_earlier_member_change_and_previously_absent_member_appearance_invalidate_capture(self):
        first = self.source/MEMBER
        original = fp._read
        def change_during_second(fd,name,limit):
            if name=='Second.kicad_mod':
                first.write_bytes(HEADER.replace(b'rect',b'oval'))
            return original(fd,name,limit)
        for initially_present in (True,False):
            if not initially_present:
                first.unlink()
            with self.subTest(initially_present=initially_present), patch.object(fp,'_read',change_during_second):
                with self.assertRaisesRegex(ValueError,'changed during capture'):
                    self.capture(allow_missing=True)

    def test_native_path_spelling_must_identify_the_exact_member(self):
        original = self.source/MEMBER
        original.rename(original.with_name('header.kicad_mod'))
        if original.exists():  # Case-insensitive volume: system lookup finds an alias.
            with self.assertRaisesRegex(ValueError, 'spelling'):
                self.capture(allow_missing=True)
        else:
            self.assertIsNone(self.capture(allow_missing=True)[MEMBER])
        with self.assertRaises(ValueError):
            self.capture()

    def test_stage_and_compare_nested_exact_members_separately_from_owned_design_bytes(self):
        keep = 'Board.kicad_pcb'
        (self.inputs/keep).write_bytes(BOARD)
        fp.stage(self.inputs,BOARD,SHEET,self.inventory,base_names=[keep])
        fp.check_staged(self.inputs,BOARD,SHEET,self.inventory,base_names=[keep])
        self.assertEqual((self.inputs/MEMBER).stat().st_mode & 0o777,0o600)
        self.assertEqual((self.inputs/MEMBER).parent.stat().st_mode & 0o777,0o700)
        require = lambda: fp.check_staged(self.inputs,BOARD,SHEET,self.inventory,base_names=[keep])
        extra = self.inputs/'lib/Headers.pretty/Extra.kicad_mod'
        extra.write_bytes(HEADER)
        with self.assertRaisesRegex(ValueError,'unexpected'):
            require()
        extra.unlink()
        target = self.inputs/MEMBER
        target.write_bytes(HEADER+b' ')
        with self.assertRaisesRegex(ValueError,'changed'):
            require()
        target.unlink()
        with self.assertRaisesRegex(ValueError,'missing'):
            require()
        target.symlink_to(self.source/MEMBER)
        with self.assertRaisesRegex(ValueError,'linked'):
            require()
        target.unlink()
        with self.assertRaisesRegex(ValueError,'unexpected'):
            fp.stage(self.inputs,BOARD,SHEET,self.inventory,base_names=[keep])
        self.assertEqual((self.inputs/keep).read_bytes(),BOARD)

    def test_stage_rejects_unsafe_destination_before_writing_or_following_links(self):
        (self.inputs/'lib').symlink_to(self.root,target_is_directory=True)
        with self.assertRaisesRegex(ValueError,'unexpected'):
            fp.stage(self.inputs,BOARD,SHEET,self.inventory)
        self.assertFalse((self.root/'Headers.pretty').exists())
        (self.inputs/'lib').unlink()
        self.inputs.chmod(0o755)
        with self.assertRaisesRegex(ValueError,'private'):
            fp.stage(self.inputs,BOARD,SHEET,self.inventory)
        self.inputs.chmod(0o700)
        linked = self.root/'linked'
        linked.symlink_to(self.inputs,target_is_directory=True)
        with self.assertRaises(ValueError):
            fp.stage(linked,BOARD,SHEET,self.inventory)
        for bad in ('../Board.kicad_pcb','extra.log',fp.TABLE):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                fp.stage(self.inputs,BOARD,SHEET,self.inventory,base_names=[bad])
        self.assertEqual(list(self.inputs.iterdir()),[])

    def test_byte_count_and_receipt_limits_cover_supplied_and_open_missing_inventory(self):
        for value in (None, b'x'*(fp.TABLE_LIMIT+1)):
            with self.assertRaises(ValueError):
                fp.pins({fp.TABLE:value})
        with self.assertRaises(ValueError):
            fp.validate(BOARD,SHEET,{**self.inventory,MEMBER:b'x'*(fp.FILE_LIMIT+1)})
        with patch.object(fp,'TOTAL_LIMIT',len(self.inventory[fp.TABLE])+len(HEADER)):
            with self.assertRaises(ValueError):
                self.capture()
            with self.assertRaisesRegex(ValueError,'combined'):
                fp.validate(BOARD,SHEET,self.inventory)
        many = {f'lib/Headers.pretty/Pin{i}.kicad_mod':None for i in range(fp.MEMBER_LIMIT+1)}
        with self.assertRaisesRegex(ValueError,'member count'):
            fp.pins({fp.TABLE:self.inventory[fp.TABLE],**many})
        long = {f"lib/Headers.pretty/Pin{'x'*95}{i}.kicad_mod":None for i in range(20)}
        with self.assertRaisesRegex(ValueError,'receipt size'):
            fp.pins({fp.TABLE:self.inventory[fp.TABLE],**long})

    def test_symbol_only_and_mixed_inventories_round_trip_exact_staged_files(self):
        schematic, symbols = symbol_fixture()
        for name, data in symbols.items():
            (self.source/name).write_bytes(data)
        base = {'Board.kicad_pcb': BOARD, 'Board.kicad_sch': schematic}
        for with_footprints in (True, False):
            with self.subTest(with_footprints=with_footprints):
                if not with_footprints:
                    (self.source/fp.TABLE).unlink()
                files = fp.capture(self.source, BOARD, schematic)
                expected = dict(symbols)
                if with_footprints:
                    expected.update({fp.TABLE: self.inventory[fp.TABLE], MEMBER: HEADER})
                self.assertEqual(files, expected)
                self.assertEqual(fp.split({**base, **files}), (base, files))
                self.assertEqual(fp.pins(files), {n: sha256(v).hexdigest() for n, v in expected.items()})
                self.assertEqual(fp.validate(BOARD, schematic, files), {'Local:Header': MEMBER} if with_footprints else {})
                self.assertEqual(fp.assignments(BOARD, schematic, files)[1], {SYMBOL_ID: SYMBOL_PATH})
                dest = self.inputs/str(with_footprints)
                dest.mkdir(mode=0o700)
                for name, data in base.items():
                    (dest/name).write_bytes(data)
                fp.stage(dest, BOARD, schematic, files, base_names=base)
                fp.check_staged(dest, BOARD, schematic, files, base_names=base)
                self.assertEqual((dest/SYMBOL_PATH).stat().st_mode & 0o777, 0o600)
                (dest/'Extra.kicad_sym').write_bytes(symbols[SYMBOL_PATH])
                with self.assertRaisesRegex(ValueError, 'unexpected'):
                    fp.check_staged(dest, BOARD, schematic, files, base_names=base)
                (dest/'Extra.kicad_sym').unlink()
                (dest/SYMBOL_PATH).write_bytes(symbols[SYMBOL_PATH] + b' ')
                with self.assertRaisesRegex(ValueError, 'changed'):
                    fp.check_staged(dest, BOARD, schematic, files, base_names=base)
                (dest/SYMBOL_PATH).unlink()
                (dest/SYMBOL_PATH).symlink_to(self.source/SYMBOL_PATH)
                with self.assertRaisesRegex(ValueError, 'linked'):
                    fp.check_staged(dest, BOARD, schematic, files, base_names=base)

    def test_missing_and_mismatched_symbol_shadows_reach_open_then_refuse_authority(self):
        schematic, symbols = symbol_fixture()
        (self.source/SYMBOL_TABLE).write_bytes(symbols[SYMBOL_TABLE])
        target = self.source/SYMBOL_PATH
        capture = lambda: fp.capture(self.source, BOARD, schematic)
        changed = symbols[SYMBOL_PATH].replace(b'(offset 1.016)', b'(offset 2.032)', 1)
        self.assertNotEqual(changed, symbols[SYMBOL_PATH])
        for raw in (None, changed):
            with self.subTest(missing=raw is None):
                if raw is not None:
                    target.write_bytes(raw)
                files = fp.capture(self.source, BOARD, schematic, allow_missing=True)
                self.assertEqual(files[SYMBOL_PATH], raw)
                self.assertEqual(fp.pins(files)[SYMBOL_PATH], fp.MISSING if raw is None else sha256(raw).hexdigest())
                for check in (capture, lambda: fp.validate(BOARD, schematic, files),
                              lambda: fp.assignments(BOARD, schematic, files),
                              lambda: fp.stage(self.inputs, BOARD, schematic, files)):
                    with self.assertRaises(ValueError) as refused:
                        check()
                    for name in ('J1', SYMBOL_ID, SYMBOL_PATH):
                        self.assertIn(name, str(refused.exception))
                self.assertEqual(list(self.inputs.iterdir()), [])

    def test_mixed_inventory_shares_bounds_and_rejects_cross_table_path_collisions(self):
        schematic, symbols = symbol_fixture()
        both = {**symbols, **self.inventory}
        for limit, ceiling, message in (('MEMBER_LIMIT', 3, 'member count'),
                                        ('TOTAL_LIMIT', sum(map(len, both.values())) - 1, 'combined'),
                                        ('PINS_LIMIT', 180, 'receipt size')):
            with self.subTest(limit=limit), patch.object(fp, limit, ceiling), self.assertRaisesRegex(ValueError, message):
                fp.pins(both)
        for inventory in ({**symbols, 'Other.kicad_sym': OTHER}, {**symbols, MEMBER: HEADER},
                          {**symbols, SYMBOL_PATH: b'x' * (fp.FILE_LIMIT + 1)},
                          {SYMBOL_TABLE: symbols[SYMBOL_TABLE]}, {SYMBOL_PATH: symbols[SYMBOL_PATH]}):
            with self.assertRaises(ValueError):
                fp.pins(inventory)
        for root in (SYMBOL_PATH, SYMBOL_PATH.upper()):
            collision = lib('Unused', '${KIPRJMOD}/' + root + '/Nested.pretty')
            with self.subTest(root=root), self.assertRaisesRegex(ValueError, 'collides'):
                fp.validate(BOARD, schematic, {**both, fp.TABLE: table(lib(), collision)})

    def test_symbol_table_and_source_links_and_table_appearance_during_capture(self):
        schematic, symbols = symbol_fixture()
        for name, data in symbols.items():
            (self.source/name).write_bytes(data)
        capture = lambda: fp.capture(self.source, BOARD, schematic, allow_missing=True)
        for name in (SYMBOL_TABLE, SYMBOL_PATH):
            target, outside = self.source/name, self.root/name
            target.rename(outside)
            for link in (lambda: target.symlink_to(outside), lambda: os.link(outside, target),
                         lambda: target.symlink_to(self.root/'absent')):
                link()
                with self.subTest(name=name), self.assertRaises(ValueError):
                    capture()
                target.unlink()
            outside.rename(target)
        (self.source/fp.TABLE).unlink()
        original = fp._read
        def add_table(fd, name, limit):
            if name == SYMBOL_PATH and not (self.source/fp.TABLE).exists():
                (self.source/fp.TABLE).write_bytes(self.inventory[fp.TABLE])
            return original(fd, name, limit)
        with patch.object(fp, '_read', add_table), self.assertRaisesRegex(ValueError, 'tables changed'):
            capture()
