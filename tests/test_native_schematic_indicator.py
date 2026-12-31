"""Small controlled sheet/graph cases for additive native indicator verification."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from autorouter import sexpr
from experiments.native_editor_v1 import native_intent, schematic_indicator as indicator
from tests.test_native_schematic_worker import export_erc, export_netlist

ROOT = Path(__file__).resolve().parents[1]
BLOCK = next((ROOT/'examples/indicator-design-block').rglob('*.kicad_sch')).read_bytes()
UID = 'a3db22f6-bbe2-4839-b492-4ec9941ea949'
DOC = Path('/owned/IndicatorPractice.kicad_sch')
BLANK = f'(kicad_sch (version 20260306)(generator "eeschema")(generator_version "10.0")(uuid "{UID}")(paper "A5")(lib_symbols)(sheet_instances(path "/"(page "1")))(embedded_fonts no))'.encode()


def add_virtual_flag(tree, document, root_uuid):
    lib = sexpr.one(tree,'lib_symbols')
    lib.append(sexpr.parse('''(symbol "power:PWR_FLAG" (power global) (property "Reference" "#FLG")
        (property "Value" "PWR_FLAG")(property "Footprint" "")
        (symbol "PWR_FLAG_0_0" (pin power_out line (at 0 0 90)(length 0)(name "")(number "1")))
        (symbol "PWR_FLAG_0_1" (polyline)))'''))
    tree.append(sexpr.parse(f'''(symbol (lib_id "power:PWR_FLAG")(at 4 5 0)(unit 1)(on_board no)
        (in_bom no)(dnp no)(uuid "{indicator.fresh_id('trial','flag')}")
        (property "Reference" "#FLG01")(property "Value" "PWR_FLAG")(property "Footprint" "")
        (pin "1" (uuid "{indicator.fresh_id('trial','pin')}"))(instances(project "{document.stem}"
            (path "/{root_uuid}"(reference "#FLG01")(unit 1)))))'''))


def candidate(source, cap=2000, low=4750, high=5250):
    tree = sexpr.parse(source.decode())
    template = sexpr.parse(BLOCK.decode())
    members, _, _ = indicator.members(tree)
    orig_refs = {indicator.fields._properties(row)['Reference'] for row in members.values() if row[0]=='symbol'}
    orig_nets = {indicator.fields._atom(row[1], 'net') for row in members.values() if row[0] in ('label','global_label')}
    refs = [prefix+str(next(n for n in range(1,10) if prefix+str(n) not in orig_refs)) for prefix in ('J','R','D')]
    nets = [net if net not in orig_nets else net+'_2' for net in ('VIN+','LED_A','RETURN')]
    command = f'Indicator {low} {high} {cap}'
    values = native_intent.indicator_values(low, high, cap)
    offset = [0, 0] if not members else [0, 508000]
    ink = [500000, 480000+offset[1], 1550000, 890000+offset[1]]
    occupied = {uid:[500000,480000,1550000,890000] for uid in members}
    plan = dict(schema='copperpath.editor-indicator/1', operation=indicator.OPERATION, state='proposed', status='proposed',
                requires_editor_approval=True, selection=UID,min_mv=low,max_mv=high,max_ua=cap,
                resistance_ohm=values['resistance_ohms'],refs=refs,nets=nets,item_ids=[],
                ink_bounds=ink)
    seed = 'Copperpath schematic.indicator.insert/1:'+indicator.sha(source)+':'+command
    raw, libs, _ = indicator.members(template)
    reviewed = indicator.reviewed_circuit(raw, libs)
    cached=sexpr.one(tree,'lib_symbols')
    for name, definition in libs.items():
        if not any(r[1] == definition[1] for r in cached[1:]): cached.append(definition)
    for row in reviewed.values():
        added=indicator._expected_item(row, {**plan, **values}, seed, offset, DOC.stem, UID)
        tree.append(added)
        plan['item_ids'].append(indicator.object_id(added))
    plan['item_ids'].sort()
    out=sexpr.dump(tree).encode()
    request=dict(schema='copperpath.editor-request/1', request=command, context=dict(
        operation=indicator.OPERATION, document=str(DOC),project=DOC.stem,instance=str(DOC)+'@42',sheet_uuid=UID,
        selection=UID,selected_ids=[],revision_sha256=indicator.sha(source),candidate_sha256=indicator.sha(out),
        source_refs=sorted(orig_refs),source_item_count=len(members),approved=plan,translation_iu=offset,occupied_bounds=occupied,
        usable_bounds=[130000,130000,1970000,1500000]))
    return out, request


def owned_power_sheet(raw):
    """Original controlled two-rail symbols and junction for the read-only inspector."""
    tree = sexpr.parse(raw.decode())
    for part in sexpr.children(tree, 'symbol'):
        sexpr.one(sexpr.one(part, 'instances'), 'project')[1] = '""'
    libraries = sexpr.one(tree, 'lib_symbols')
    for name, angle, ref in (('GND', 270, '#PWR01'), ('VDD', 90, '#PWR02')):
        uid = indicator.fresh_id('owned-power-read', name)
        pin_id = indicator.fresh_id('owned-power-pin', name)
        definition = f'''(symbol "power:{name}" (power global) (property "Reference" "#PWR")
            (property "Value" "{name}")(property "Footprint" "")
            (symbol "{name}_1_1" (pin power_in line (at 0 0 {angle})(length 0)(name "")(number "1"))))'''
        part = f'''(symbol (lib_id "power:{name}")(at 4 5 0)(unit 1)(on_board yes)(dnp no)(uuid "{uid}")
            (property "Reference" "{ref}")(property "Value" "{name}")(property "Footprint" "")
            (pin "1" (uuid "{pin_id}"))(instances(project ""(path "/{UID}"(reference "{ref}")(unit 1)))))'''
        libraries.append(sexpr.parse(definition))
        tree.append(sexpr.parse(part))
    junction = indicator.fresh_id('owned-power-read', 'junction')
    tree.append(sexpr.parse(f'(junction(at 4 5)(diameter 0)(color 0 0 0 0)(uuid "{junction}"))'))
    return sexpr.dump(tree).encode()


class IndicatorTests(unittest.TestCase):
    def marked_resistor(self):
        root = sexpr.parse(candidate(BLANK)[0].decode())
        for note in sexpr.children(root, 'text'):
            root.remove(note)
        sym = next(r for r in sexpr.children(root,'symbol') if indicator.fields._properties(r)['Reference']=='R1')
        for field in sexpr.children(sym,'property'):
            key = sexpr.unquote(field[1])
            if key in ('Manufacturer','Manufacturer Part Number','Tolerance'):
                sym.remove(field)
            elif key in ('Description','Datasheet','Value'):
                field[2] = '"30k 1%"' if key=='Value' else '""'
        plain = sexpr.dump(root).encode()
        uid = indicator.object_id(sym)
        selected = UID+'@'+indicator.sha(json.dumps([uid]).encode())
        return root, sym, plain, selected

    def test_power_revision_requires_the_exact_nominal_trial_percentage_and_selection(self):
        from experiments.native_editor_v1 import wire_review
        root,sym,plain,selected = self.marked_resistor()
        power = wire_review.sheet_network_question('dc power between j2.1 and j2.2 limit 2 milliwatts each '
                                                   'try one resistor at 0.25% at 8 v')
        def trial(mark='30k 0.25%', *, focus=selected, question=power, sheet=plain):
            return indicator._passive_revision(sheet,DOC,'Change R1 from 30k 1% to '+mark,
                                               focus,indicator.RESISTOR_CHANGE,power=question)
        result,plan = trial()
        self.assertEqual(result,plain.replace(b'"30k 1%"', b'"30k 0.25%"'))
        self.assertEqual(plan['old_ohms'],plan['new_ohms'])
        for mark in ('30k', '30K 0.25%', '3k 0.25%', '30k 0.1%', '30k 2%', '30k 0.25% then apply'):
            with self.subTest(mark=mark), self.assertRaises(ValueError):
                trial(mark)
        for bad in (dict(question=None),dict(question=power[:-1]),dict(focus=UID)):
            with self.assertRaises(ValueError):
                trial(**bad)
        for name in ('Manufacturer Part Number','Effective tolerance'):
            field = sexpr.parse(f'(property "{name}" "specified")')
            sym.append(field)
            with self.assertRaises(ValueError):
                trial(sheet=sexpr.dump(root).encode())
            sym.remove(field)

    def test_supply_trial_preserves_marked_tolerance_and_refuses_other_edit_paths(self):
        from fractions import Fraction as F
        from experiments.native_editor_v1 import component_review as review
        root,sym,plain,selected = self.marked_resistor()
        def trial(new='20k 1%', *, raw=plain, target=selected, guarded=True):
            return indicator._passive_revision(raw,DOC,'Change R1 from 30k 1% to '+new,
                                               target,indicator.RESISTOR_CHANGE,supply=guarded)
        result, plan = trial()
        self.assertEqual(result,plain.replace(b'"30k 1%"',b'"20k 1%"'))
        self.assertEqual((plan['old_ohms'],plan['new_ohms']),('30000','20000'))
        for wrong in ('20k', '20k 2%', '31k6 1%', '20k 1% apply', '30K 1%'):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                trial(wrong)
        for args in (dict(guarded=False),dict(target=UID),dict(raw=plain.replace(b'"30k 1%"',b'"33k 1%"'))):
            with self.assertRaises(ValueError):
                trial(**args)
        for question,want in [('1.8V within 4%','20k 1%'),('2.5V within 5%',None),('1.8V within 3%',None)]:
            fits=[]
            review._switch_target(question,'R1','R2','30k 1%','10k 1%',
                                  (F('0.6'),F('.588'),F('.612')),{},fits_out=fits)
            self.assertEqual(indicator._supply_marking(fits[0],'30k 1%') if fits else None,want)
        sym.append(sexpr.parse('(property "Manufacturer Part Number" "fixed")'))
        with self.assertRaises(ValueError):
            trial(raw=sexpr.dump(root).encode())

    def test_virtual_power_flag_does_not_excuse_an_omitted_physical_part(self):
        tree = sexpr.parse(candidate(BLANK)[0].decode())
        for note in sexpr.children(tree,'text'):
            tree.remove(note)
        with self.assertRaisesRegex(ValueError,'order code'):
            indicator._supply_parts(sexpr.dump(tree).encode(),DOC)
        resistor = next(s for s in sexpr.children(tree,'symbol') if indicator.fields._properties(s)['Reference']=='R1')
        for field in sexpr.children(resistor,'property'):
            if sexpr.unquote(field[1]) in ('Manufacturer','Manufacturer Part Number','Tolerance'):
                resistor.remove(field)
        add_virtual_flag(tree, DOC, UID)
        raw=sexpr.dump(tree).encode()
        self.assertEqual(set(indicator._supply_parts(raw,DOC)[1]),{'J1','R1','D1'})
        from experiments.native_editor_v1 import footprint_transfer as transfer
        _, inventory, power = transfer.layout_parts(raw, DOC)
        self.assertEqual(set(inventory), {'J1','R1','D1'})
        self.assertEqual(power, {'power:PWR_FLAG'})
        with self.assertRaises(ValueError):
            indicator._sheet_components(raw,DOC)
        with self.assertRaises(ValueError):
            transfer.sheet_parts(raw,DOC)
        for start,end in [(b'(on_board yes)',b'(on_board no)'),(b'(in_bom no)',b'(in_bom yes)'),
                          (b'(on_board no)',b'(on_board yes)'),
                          (b'(dnp no)',b'(dnp yes)'),(b'pin power_out',b'pin input'),(b'"PWR_FLAG"',b'"VDD"')]:
            with self.subTest(start=start):
                self.assertIn(start,raw)
                with self.assertRaises(ValueError):
                    indicator._supply_parts(raw.replace(start,end),DOC)
                with self.assertRaises(ValueError):
                    transfer.layout_parts(raw.replace(start,end),DOC)

    def test_nominal_change_preserves_every_terminal_and_does_not_inherit_an_erc_exception(self):
        plan = dict(reference='R7', old='8.2k', new='6k8', symbol_uuid=UID)
        pins = {'1': {'net':'SIG'}, '2': {'net':'REF'}}
        part = dict(path='/'+UID, value='8.2k', pads=pins)
        erc = export_erc()
        erc['sheets'][0]['violations'].clear()
        source = dict(parts=dict(R7=part,J2=dict(pads=pins)),erc=erc)
        proposed = copy.deepcopy(source)
        proposed['parts']['R7']['value']='6k8'
        self.assertEqual(indicator._verify_terminals(source, proposed, plan)[0], ['SIG','REF'])
        for fault in ('terminal','identity','other_value','disabled','warning'):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                old, new = copy.deepcopy(source), copy.deepcopy(proposed)
                if fault == 'terminal':
                    new['parts']['J2']['pads']['2']['net']='SUPPLY'
                if fault == 'identity':
                    new['parts']['R7']['path']='/other'
                if fault == 'other_value':
                    new['parts']['J2']['value']='changed'
                if fault == 'warning':
                    old['erc']=new['erc']=export_erc()
                if fault == 'disabled':
                    for revision in (old,new):
                        revision['erc']['ignored_checks'][0]['key']='lib_symbol_mismatch'
                indicator._verify_terminals(old,new,plan)

    def test_generated_sheet_identity_is_specific_to_flat_electrical_diagnosis(self):
        from experiments.native_editor_v1 import installed_entry
        template = next((ROOT/'examples/owned-placement-routing/source').glob('*.kicad_pro'))
        generated = installed_entry.blank_project(DOC, template.read_bytes())[DOC.name]
        def checked(raw, *, diagnostic=True, flat=True):
            return indicator.hierarchy._closure({DOC.name:raw}, DOC.name,
                       read_only_current_flat=flat, generated_diagnosis=diagnostic)
        self.assertIn(DOC.name, checked(generated)[0])
        for raw, flags in [(generated, dict(diagnostic=False)), (generated, dict(flat=False)),
                           (generated.replace(b'"copperpath"', b'"another"'), {}),
                           (generated.replace(b'generator_version "1"', b'generator_version "2"'), {}),
                           (generated.rstrip()[:-1] + b'(sheet))', {})]:
            with self.assertRaises(ValueError):
                checked(raw, **flags)

    def test_supply_inspection_does_not_expand_resistor_or_edit_scope(self):
        raw = owned_power_sheet(candidate(BLANK)[0]).replace(b'VDD', b'+1.8V')
        tree = sexpr.parse(raw.decode())
        rect = indicator.fresh_id('read-only', 'frame')
        tree.append(sexpr.parse(f'(rectangle (start 1 1) (end 20 30) (uuid "{rect}"))'))
        for allow_junctions in (False, True):
            with self.assertRaises(ValueError):
                indicator.members(tree, inspect_junctions=allow_junctions)
        items, definitions, _ = indicator.members(tree, inspect_junctions=True, electrical_read=True)
        self.assertIn(rect, items)
        with self.assertRaises(ValueError):
            indicator._global_power_definitions(definitions)
        self.assertEqual(indicator._global_power_definitions(definitions, electrical_read=True),
                         {'power:GND', 'power:+1.8V'})
        unit, = sexpr.children(definitions['power:+1.8V'], 'symbol')
        sexpr.one(unit, 'pin')[1] = 'power_out'
        with self.assertRaises(ValueError):
            indicator._global_power_definitions(definitions, electrical_read=True)

    def test_block_refusal_distinguishes_a_different_sheet_from_installation_damage(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        job = root/'native-jobs'/('a'*32)
        job.parent.mkdir(mode=0o700)
        job.mkdir(mode=0o700)
        doc = root/'inspection'/'Practice.kicad_sch'
        for member in indicator.INPUTS:
            (job/member).touch()
        other = root/'elsewhere.kicad_sch'
        other.write_bytes(BLOCK)
        resource = root/indicator.indicator_block.TEMPLATE_MEMBER
        resource.parent.mkdir(parents=True)
        with patch.object(indicator, '__file__', str(root/'experiments/native_editor_v1/schematic_indicator.py')):
            with self.assertRaisesRegex(indicator.native_action.SelectionRefusal, 'Reopen the intended schematic'):
                indicator.check_indicator(job, {}, other, None, None, resource)
            for path in (resource, other):
                with self.subTest(path=path.name):
                    with self.assertRaisesRegex(indicator.native_action.SelectionRefusal, 'complete Copperpath Editors'):
                        indicator.check_indicator(job, {}, doc, None, None, path)
            resource.symlink_to(other)
            with self.assertRaisesRegex(indicator.native_action.SelectionRefusal, 'complete Copperpath Editors'):
                indicator.check_indicator(job, {}, doc, None, None, resource)
            resource.unlink()
            resource.write_bytes(BLOCK)
            self.assertEqual(indicator._read_installed_block(resource), BLOCK)
            with self.assertRaisesRegex(indicator.native_action.SelectionRefusal, 'complete Copperpath Editors'):
                indicator.verify_candidate(b'', b'', {}, BLOCK + b' ', doc)

    def test_peer_location_requires_one_pin_on_the_captured_instance(self):
        raw, _ = candidate(BLANK)
        tree = sexpr.parse(raw.decode())
        def diode(sheet):
            return next(s for s in sexpr.children(sheet, 'symbol') if indicator.fields._properties(s)['Reference'] == 'D1')
        def pin_two(symbol):
            return next(p for p in sexpr.children(symbol, 'pin') if indicator.fields._atom(p[1], 'pin') == '2')
        terminal = ('1', 'D1', '2')
        placed = diode(tree)
        expected = dict(reference='D1', source_pin='1', number='2', symbol_uuid=indicator.object_id(placed),
                        pin_uuid=indicator.object_id(pin_two(placed)))
        self.assertEqual(indicator.resistor_peer_locations(tree, DOC, [terminal]), [expected])
        self.assertEqual(indicator.reading_locations(tree, DOC, [('D1','2')]),
                         [{k:v for k,v in expected.items() if k != 'source_pin'}])
        for invalid in [[('D1','2')]*2, [('D1','1'),('D1','03')], [('D1','2'),('D2','2')]]:
            self.assertEqual(indicator.reading_locations(tree, DOC, invalid), [])
        hidden = copy.deepcopy(tree)
        key = indicator.fields._single(placed,'lib_id')
        lib, = [s for s in sexpr.children(sexpr.one(hidden,'lib_symbols'),'symbol') if sexpr.unquote(s[1]) == key]
        drawing, = [p for u in sexpr.children(lib,'symbol') for p in sexpr.children(u,'pin')
                    if sexpr.unquote(sexpr.one(p,'number')[1]) == '2']
        drawing.append(['hide','yes'])
        self.assertEqual(indicator.reading_locations(hidden, DOC, [('D1','2')]), [])
        for wrong in (('3','D1','2'), ('1','D2','2'), ('1','D1','3')):
            self.assertEqual(indicator.resistor_peer_locations(tree, DOC, [wrong]), [])
        for condition in ('cross-sheet', 'wrong bound reference', 'wrong unit', 'nil pin', 'duplicate UUID', 'ambiguous unit'):
            with self.subTest(condition=condition):
                other = copy.deepcopy(tree)
                placed = diode(other)
                binding = sexpr.one(sexpr.one(sexpr.one(placed, 'instances'), 'project'), 'path')
                if condition == 'cross-sheet':
                    binding[1] = '"/another-sheet"'
                elif condition == 'wrong bound reference':
                    sexpr.one(binding, 'reference')[1] = '"D7"'
                elif condition == 'wrong unit':
                    sexpr.one(placed, 'unit')[1] = sexpr.one(binding, 'unit')[1] = '2'
                elif condition == 'nil pin':
                    sexpr.one(pin_two(placed), 'uuid')[1] = '"00000000-0000-0000-0000-000000000000"'
                elif condition == 'duplicate UUID':
                    sexpr.one(pin_two(placed), 'uuid')[1] = sexpr.one(placed, 'uuid')[1]
                else:
                    duplicate = copy.deepcopy(placed)
                    for item in [duplicate, *sexpr.children(duplicate, 'pin')]:
                        sexpr.one(item, 'uuid')[1] = json.dumps(indicator.fresh_id('other unit', indicator.object_id(item)))
                    other.append(duplicate)
                self.assertEqual(indicator.resistor_peer_locations(other, DOC, [terminal]), [])
                self.assertEqual(indicator.reading_locations(other, DOC, [('D1','2')]), [])

    def test_peer_choices_resolve_complete_distinct_pins_in_one_sheet_census(self):
        raw, _ = candidate(BLANK)
        tree = sexpr.parse(raw.decode())
        terminals = [('2','J1','2'), ('1','J1','1'), ('1','D1','2')]
        with patch.object(indicator, 'members', wraps=indicator.members) as census:
            choices = indicator.resistor_peer_locations(tree, DOC, terminals)
        census.assert_called_once()
        self.assertEqual([(row['source_pin'], row['reference'], row['number']) for row in choices], sorted(terminals))
        self.assertEqual(len({row['pin_uuid'] for row in choices}), 3)
        self.assertEqual(choices[1]['symbol_uuid'], choices[2]['symbol_uuid'])
        for extra in (('1','J1','99'), ('1','J1','2'), ('1','Q92','1')):
            with self.subTest(extra=extra):
                self.assertEqual(indicator.resistor_peer_locations(tree, DOC, [*terminals, extra]), [])

    def test_selected_resistor_binds_one_root_symbol_and_its_live_value(self):
        raw, _ = candidate(BLANK)
        tree = sexpr.parse(raw.decode())
        symbols = {indicator.fields._properties(row)['Reference']: row for row in sexpr.children(tree, 'symbol')}
        def signature(ref):
            return UID + '@' + indicator.sha(json.dumps([indicator.object_id(symbols[ref])]).encode())
        self.assertEqual(indicator.selected_resistor(raw, DOC, signature('R1'), 'R1'), '2.7k')
        for target, ref in ((UID, 'R1'), (signature('J1'), 'R1'), (signature('R1'), 'R2'), (signature('J1'), 'J1')):
            with self.subTest(reference=ref, target=target), self.assertRaisesRegex(ValueError, 'Select one'):
                indicator.selected_resistor(raw, DOC, target, ref)
        for old, new in ((b'(lib_id "Device:R")', b'(lib_id "Device:LED")'),
                         (b'(pin passive line', b'(pin bidirectional line'),
                         (b'(property "Value" "2.7k"', b'(property "Value" ""'),
                         (b'(property "Reference" "R1"', b'(property "Reference" "R2"')):
            with self.subTest(field=old), self.assertRaises(ValueError):
                indicator.selected_resistor(raw.replace(old, new), DOC, signature('R1'), 'R1')

    def controlled_resistor_read(self, fault=None, *, power=False, reuse=False, partial=False):
        """Read through the worker with a complete simulated netlist and real protected file checks."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        worker = indicator.worker
        document = root/DOC.name
        raw, _ = candidate(BLANK)
        if power:
            raw = owned_power_sheet(raw)
        tree = sexpr.parse(raw.decode())
        symbols = {indicator.fields._properties(row)['Reference']: row for row in sexpr.children(tree, 'symbol')}
        target = UID+'@'+indicator.sha(json.dumps([indicator.object_id(symbols['R1'])]).encode())
        files = {document.name: BLANK, document.with_suffix('.kicad_pro').name: b'{}'}
        for name, data in files.items():
            (root/name).write_bytes(data)
        job = root/'job'
        job.mkdir(mode=0o700)
        (job/'snapshot.kicad_sch').write_bytes(raw)
        cli = root/'Contents/MacOS/kicad-cli'
        module = root/'Contents/PlugIns/_eeschema.kiface'
        tools = {'test': 'original'}
        if reuse:
            for path in (cli, module):
                path.parent.mkdir(parents=True)
                path.write_bytes(path.name.encode())
            tools = {p.name: indicator.sha(p.read_bytes()) for p in (cli, module)}
        stock = root/'Contents/SharedSupport/template'
        stock.mkdir(parents=True)
        tables = {}
        for table in ('sym-lib-table', 'fp-lib-table'):
            data = table.encode()
            if power and table == 'sym-lib-table':
                data = b'(sym_lib_table (lib (name "power")(uri "${KICAD10_SYMBOL_DIR}/power.kicad_sym")))'
            (stock/table).write_bytes(data)
            tables[table] = indicator.sha(data)
        mock_lib = b'(kicad_symbol_lib (symbol "GND") (symbol "VDD"))'
        library = stock.parent/'symbols/power.kicad_sym'
        if power:
            library.parent.mkdir()
            library.write_bytes(mock_lib)
        launched, pins = [], {}
        second_report = partial or fault in ('wrong_erc_pin', 'changed_erc', 'changed_first_receipt')
        def export(argv, *, cwd, log, **limits):
            self.assertIn('(deny network*)', argv[argv.index('-p')+1])
            self.assertIn('(deny file-write* (subpath (param "CONFIG")))', argv[argv.index('-p')+1])
            sheet, output = Path(argv[-1]), Path(argv[-2])
            self.assertEqual(sheet.read_bytes(), raw)
            self.assertLessEqual(limits['timeout'], 35)
            self.assertEqual(limits['max_group_rss_bytes'], 2*1024**3)
            launched.append(output.name)
            if output.name == 'source-erc.json':
                self.assertTrue(second_report)
                self.assertEqual(argv[argv.index('sch')+1:-3], ['erc','--format','json','--severity-all','--units','mm'])
                report = export_erc()
                report['source'] = sheet.name
                report['sheets'][0]['uuid_path'] = '/' + UID
                number = '2' if fault == 'wrong_erc_pin' else '1'
                pin, = [p for p in sexpr.children(symbols['R1'], 'pin') if indicator.fields._atom(p[1], 'pin') == number]
                report['sheets'][0]['violations'].append(dict(type='pin_not_connected', severity='error',
                    description='Pin not connected', items=[dict(uuid=indicator.object_id(pin),
                    description='Resistor pin', pos=dict(x=10, y=10))]))
                output.write_text(json.dumps(report))
                if fault == 'changed_first_receipt':
                    (cwd/'source-netlist-process.json').write_bytes(b'{}')
                log.write_bytes(b'')
                return dict(status='success', exit_code=0, cleanup_complete=True, log_truncated=False, argv=argv,
                            cwd=str(cwd), log=str(log), log_bytes=0)
            self.assertEqual(argv[-7:-3], ['export', 'netlist', '--format', 'kicadsexpr'])
            netlist = sexpr.parse(export_netlist(sheet).decode())
            comps = sexpr.one(netlist, 'components')
            for comp in sexpr.children(comps, 'comp'):
                ref = indicator.fields._single(comp, 'ref')
                if ref.startswith('#PWR'):
                    comps.remove(comp)  # KiCad omits nonphysical power symbols from the physical netlist.
                    continue
                value = indicator.fields._properties(symbols[ref])['Value']
                comp.append(['value', json.dumps('390' if fault == 'value' and ref == 'R1' else value)])
            nets = sexpr.one(netlist, 'nets')
            nets[:] = ['nets']
            graph = {name: set(pairs) for name, pairs in indicator.indicator_block.TERMINALS.items()}
            if fault == 'floating' or second_report:
                graph['/VIN+'].remove(('J1','1'))
                graph['/RETURN'].add(('J1','1'))
            if fault == 'shared':
                graph['/VIN+'].update(graph.pop('/LED_A'))
            if fault == 'virtual_peer':
                graph['/VIN+'].add(('#PWR02','1'))
            if fault == 'library':
                library.write_bytes(b'changed')
            for code, (name, pairs) in enumerate(graph.items(), 1):
                nodes = [['node', ['ref', ref], ['pin', pin]] for ref, pin in sorted(pairs)]
                if second_report and name == '/VIN+':
                    nodes[0].append(['pintype', 'passive'])
                nets.append(['net', ['name', json.dumps(name)], ['code', str(code)], ['class', 'Default'], *nodes])
            output.write_bytes(sexpr.dump(netlist).encode())
            log.write_bytes(b'')
            if fault == 'cancel':
                (job/'cancel').touch()
            if fault == 'saved':
                document.write_bytes(b'changed')
            if fault == 'snapshot':
                (job/'snapshot.kicad_sch').write_bytes(BLANK)
            if fault == 'tables':
                (stock/'sym-lib-table').write_bytes(b'changed')
            return dict(status='success', exit_code=0, cleanup_complete=True, log_truncated=False, argv=argv,
                        cwd=str(cwd), log=str(log), log_bytes=0 if fault != 'process' else 1)

        def tool_identity(_cli):
            if fault == 'changed_erc':
                (job/'native/source-erc.json').write_bytes(b'{}')
            return {'test': 'different'} if fault == 'tool' else tools

        with (patch.object(worker, 'signed_tools', return_value=tools),
              patch.object(worker, 'tool_identity', side_effect=tool_identity),
              patch.object(worker, 'CLI_SHA256', tools.get(cli.name, worker.CLI_SHA256)),
              patch.object(worker, 'SCHEMATIC_MODULE_SHA256', tools.get(module.name, worker.SCHEMATIC_MODULE_SHA256)),
              patch.dict(indicator.pcb_label_validation.TABLES, tables),
              patch.object(indicator, 'POWER_LIBRARY_SHA256', indicator.sha(mock_lib)),
              patch.object(worker.runner, 'run', side_effect=export)):
            if fault:
                with self.assertRaises(ValueError) as refused:
                    indicator.inspect_resistor(job, files, document, raw, target, 'R1', cli=cli, current=lambda: {},
                                               evidence_pins=pins)
                if second_report:
                    expected_reason = {'wrong_erc_pin': indicator.UNCONFIRMED_PIN,
                                       'changed_erc': 'The KiCad checker or source report changed.',
                                       'changed_first_receipt': worker.REFUSALS['report']}
                    self.assertIn(expected_reason[fault], str(refused.exception))
                self.assertEqual(pins, {})
            else:
                proof = {} if reuse else None
                result = indicator.inspect_resistor(job, files, document, raw, target, 'R1', cli=cli, current=lambda: {},
                                                    evidence_pins=pins, reuse_proof=proof)
                first = dict(number='1', net='/VIN+', peers=[] if partial else [dict(reference='J1', pin='1')])
                if partial:
                    first['erc_finding'] = 'pin_not_connected'
                    self.assertGreaterEqual(result['sheet_erc']['error'], 1)
                self.assertEqual(result['reference'], 'R1')
                self.assertEqual(result['value'], '2.7k')
                self.assertEqual(result['pins'], [first, dict(number='2', net='/LED_A', peers=[dict(reference='D1', pin='2')])])
                netlist = job/'native/source-netlist.net'
                expected = {netlist:(worker.OUTPUT_LIMIT, indicator.sha(netlist.read_bytes()))}
                if power:
                    expected[library] = (512*1024, indicator.sha(mock_lib))
                if reuse:
                    self.check_resistor_replay(job, files, document, raw, target, cli, pins, proof, result)
                else:
                    self.assertEqual(pins, expected)
                self.assertEqual(document.read_bytes(), BLANK)
        self.assertEqual(launched, ['source-netlist.net', 'source-erc.json'] if second_report else ['source-netlist.net'])
        self.assertFalse((job/'native/candidate').exists())
        self.assertEqual((job/'native/source-erc.json').exists(), second_report)
        self.assertFalse((job/'checked-result.json').exists())

    def test_source_only_netlist_matches_value_and_complete_peers(self):
        self.controlled_resistor_read()

    def check_resistor_replay(self, job, files, document, raw, target, cli, original_pins, proof, reading):
        def replay(pins, retained=proof, **kwargs):
            return indicator.replay_resistor(job, files, document, raw, target, 'R1', cli=cli,
                                             evidence_pins=pins, reuse_proof=retained,
                                             current=kwargs.get('current', lambda: {}))
        published = {}
        self.assertEqual(replay(published), reading)
        self.assertEqual(published, original_pins)
        for path in (*original_pins, document):
            with self.subTest(changed=path.relative_to(job.parent)):
                before = path.read_bytes()
                path.write_bytes(before + b'changed')
                pins = {}
                try:
                    with self.assertRaises(ValueError):
                        replay(pins)
                finally:
                    path.write_bytes(before)
                self.assertEqual(pins, {})
        forbidden = dict(proof['artifacts_sha256'])
        forbidden['../another-job'] = '0'*64
        incomplete = dict(proof['artifacts_sha256'])
        incomplete.pop('source-netlist-process.json')
        for retained in ({}, dict(proof, source_sha256='0'*64), dict(proof, artifacts_sha256=forbidden),
                         dict(proof, artifacts_sha256=incomplete)):
            with self.assertRaises(ValueError):
                replay({}, retained)
        checks = 0
        def cancel_at_publication():
            nonlocal checks
            checks += 1
            if checks == 2:
                (job/'cancel').touch()
            return True
        unpublished = {}
        with self.assertRaisesRegex(ValueError, 'stopped'):
            replay(unpublished, current=cancel_at_publication)
        self.assertEqual(unpublished, {})
        (job/'cancel').unlink()
        with self.assertRaises(ValueError):
            replay({}, current=lambda: False)
        (job/'cancel').touch()
        with self.assertRaises(ValueError):
            replay({})

    def test_verified_resistor_reuse_checks_original_files_without_native_dispatch(self):
        self.controlled_resistor_read(reuse=True)
        self.controlled_resistor_read(reuse=True, partial=True, power=True)

    def test_source_only_netlist_rejects_incomplete_graph_and_changed_proof(self):
        for fault in ('value', 'floating', 'shared', 'cancel', 'saved', 'snapshot', 'tables', 'process', 'tool',
                      'wrong_erc_pin', 'changed_erc', 'changed_first_receipt'):
            with self.subTest(fault=fault):
                self.controlled_resistor_read(fault)

    def test_unconnected_pin_requires_one_active_finding_for_the_exact_placed_pin(self):
        ids = {'1': '6e2bd991-9766-4a07-b365-1c337b31f474', '2': 'c2718967-3755-4f91-bbd3-4ffa42237716'}
        report = export_erc()
        report['source'] = DOC.name
        sheet = report['sheets'][0]
        sheet['uuid_path'] = '/' + UID
        finding = dict(type='pin_not_connected', description='Pin not connected', severity='error',
                       items=[dict(uuid=ids['1'], description='Pin 1', pos=dict(x=30, y=20))])
        sheet['violations'].append(finding)

        def read(data):
            return indicator._unconnected_findings(json.dumps(data).encode(), DOC, UID, ids, ['1'])

        counts = read(report)
        examples = counts.pop('examples')
        self.assertEqual(counts, dict(error=1, warning=1, exclusion=0, ignored=1))
        self.assertEqual([(row['severity'], row['item']) for row in examples], [('error', 'Pin 1'), ('warning', 'J1')])
        large = copy.deepcopy(report)
        for i in range(6):
            item = dict(uuid=UID, description='Note\n' + '長'*90, pos=dict(x=i, y=20))
            large['sheets'][0]['violations'].append(dict(type='label_dangling', description='Label not connected',
                                                        severity='warning', items=[item]))
        extensive = read(large)
        self.assertEqual(extensive['warning'], 7)
        self.assertEqual(len(extensive['examples']), native_intent.RESISTOR_FINDING_LIMIT)
        self.assertTrue(any('…' in row['item'] for row in extensive['examples']))
        self.assertTrue(all(row['item'].isprintable() and len(row['item'].encode()) <= 128 for row in extensive['examples']))
        for fault in ('wrong_pin', 'unrelated', 'missing', 'duplicate', 'excluded', 'disabled', 'different_sheet'):
            with self.subTest(fault=fault):
                altered = copy.deepcopy(report)
                rows = altered['sheets'][0]['violations']
                if fault == 'wrong_pin':
                    rows[-1]['items'][0]['uuid'] = ids['2']
                elif fault == 'unrelated':
                    rows[-1]['items'][0]['uuid'] = rows[0]['items'][0]['uuid']
                elif fault == 'missing':
                    rows.pop()
                elif fault == 'duplicate':
                    rows.append(rows[-1])
                elif fault == 'excluded':
                    rows[-1]['excluded'] = True
                elif fault == 'disabled':
                    altered['ignored_checks'].append(dict(key='pin_not_connected', description='Disabled in project'))
                elif fault == 'different_sheet':
                    altered['sheets'][0]['uuid_path'] = '/' + ids['2']
                with self.assertRaises(ValueError):
                    read(altered)

    def test_explicit_no_connect_marker_is_outside_this_inspection(self):
        tree = sexpr.parse(candidate(BLANK)[0].decode())
        resistor, = [row for row in sexpr.children(tree, 'symbol') if indicator.fields._properties(row)['Reference'] == 'R1']
        target = UID+'@'+indicator.sha(json.dumps([indicator.object_id(resistor)]).encode())
        tree.append(['no_connect', ['at','101.6','60.96'], ['uuid','3aa2ccd0-331e-4a17-9a76-e76e9cb08615']])
        with self.assertRaises(ValueError):
            indicator.selected_resistor(sexpr.dump(tree).encode(), DOC, target, 'R1')

    def test_global_power_and_junction_are_inspection_only(self):
        raw = owned_power_sheet(candidate(BLANK)[0])
        tree = sexpr.parse(raw.decode())
        r = next(row for row in sexpr.children(tree,'symbol') if indicator.fields._properties(row)['Reference'] == 'R1')
        target = UID+'@'+indicator.sha(json.dumps([indicator.object_id(r)]).encode())
        for capture in (raw, raw.replace(b'(power global)', b'(power)'),
                        raw.replace(b'(project ""', b'(project "IndicatorPractice"')):
            with self.subTest(digest=indicator.sha(capture)):
                self.assertEqual(indicator.selected_resistor(capture, DOC, target, 'R1'), '2.7k')
        with self.assertRaises(ValueError):
            indicator.members(tree)  # The existing insertion policy still excludes junctions.
        closure = indicator.hierarchy._closure({DOC.name: raw}, DOC.name, read_only_current_flat=True)
        with self.assertRaisesRegex(ValueError, 'power definition schema'):
            indicator.hierarchy._symbols(*closure)
        legacy = raw.replace(b'(power global)', b'(power)')
        closure = indicator.hierarchy._closure({DOC.name: legacy}, DOC.name, read_only_current_flat=True)
        with self.assertRaisesRegex(ValueError, 'instance project identity'):
            indicator.hierarchy._symbols(*closure)
        for old, new in ((b'(power global)', b'(power local)'), (b'"power:GND"', b'"power:PWR_FLAG"'),
                         (b'pin power_in line', b'pin power_out line'), (b'(at 0 0 270)', b'(at 1 0 270)'),
                         (b'(reference "#PWR01")', b'(reference "#PWR99")'),
                         (b'(reference "J1")', b'(reference "J99")'),
                         (b'(project ""', b'(project "Other"'), (b'(diameter 0)', b'(diameter 0.2)')):
            changed = raw.replace(old, new, 1)
            self.assertNotEqual(changed, raw)
            with self.subTest(change=(old,new)), self.assertRaises(ValueError):
                indicator.selected_resistor(changed, DOC, target, 'R1')
        # The named block on one symbol cannot lend project identity to blank blocks on the others.
        with self.assertRaises(ValueError):
            indicator.selected_resistor(raw.replace(b'(project ""', b'(project "IndicatorPractice"', 1), DOC, target, 'R1')

    def test_read_only_power_uses_the_complete_physical_graph_and_pinned_library(self):
        for fault in (None, 'virtual_peer', 'library'):
            with self.subTest(fault=fault):
                self.controlled_resistor_read(fault, power=True)

    def test_curated_runtime_reads_all_original_board_terminals(self):
        from experiments.native_editor_v1 import install_workspace
        with tempfile.TemporaryDirectory() as directory:
            installed = Path(directory).resolve()
            for path in install_workspace.files():
                if path.suffix == '.py' or path.parent == Path('examples/owned-placement-routing/source'):
                    (installed/path).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ROOT/path, installed/path)
            script = """
from pathlib import Path
import sys
root = Path.cwd()
sys.path.insert(0, str(root))
from experiments.native_editor_v1 import schematic_indicator as indicator
assert Path(indicator.__file__).is_relative_to(root)
sheet = root/'examples/owned-placement-routing/source/owned-placement-ordinary.kicad_sch'
_, _, parts = indicator._sheet_components(sheet.read_bytes(), sheet)
tree = indicator.fields._tree(sheet.with_suffix('.kicad_pcb').read_bytes(), 'original PCB', 'kicad_pcb')
nets, pins, extra = indicator.hierarchy._board(tree, parts)
assert len(parts) == 6 and len(nets) == 4 and len(pins) == 8 and not extra
"""
            subprocess.run([sys.executable, '-I', '-B', '-c', script], cwd=installed, check=True, timeout=10)

    def test_handoff_matches_library_copper_pads_and_the_checked_netlist(self):
        parts = indicator.indicator_block.PARTS
        refs = list(parts)
        section = ''.join(f'(comp (ref "{ref}")(footprint "{name}"))' for ref, (_, name) in parts.items())
        netlist = f'(export (components {section}))'.encode()
        graph = indicator.indicator_block.TERMINALS
        with tempfile.TemporaryDirectory() as directory:
            stock = Path(directory).resolve()
            libraries, modules = [], {}
            for ref, (_, assignment) in parts.items():
                lib, name = assignment.split(':')
                libraries.append(f'(lib(name "{lib}")(uri "${{KICAD10_FOOTPRINT_DIR}}/{lib}.pretty"))')
                module = stock/'footprints'/(lib+'.pretty')/(name+'.kicad_mod')
                module.parent.mkdir(parents=True)
                module.write_text(f'(footprint "{name}"(pad "1" smd rect (layers "F.Cu"))'
                                  '(pad "2" smd rect (layers "F.Cu")))')
                modules[ref] = module
            table = ('(fp_lib_table' + ''.join(libraries) + ')').encode()
            (stock/'template').mkdir()
            (stock/'template/fp-lib-table').write_bytes(table)
            pins = {'fp-lib-table': indicator.sha(table)}
            reports = dict(source={'observation': {'graph': {}}}, candidate=dict(
                observation={'graph': graph}, sha256={'netlist': indicator.sha(netlist)}, shipped_tables_sha256=pins))
            with patch.dict(indicator.pcb_label_validation.TABLES, pins):
                def check(raw=netlist):
                    return indicator.pcb_handoff(stock, {'refs': refs}, reports, raw, BLANK, DOC, None)
                observed = check()
                self.assertEqual(observed['status'], 'no_board')
                self.assertIn('open its .kicad_pro in KiCad Manager', observed['guidance'])
                self.assertIn('Tools > Update PCB from Schematic', observed['guidance'])
                self.assertEqual(observed['parts']['D1']['pad_nets'], {'1': '/RETURN', '2': '/LED_A'})
                with self.assertRaisesRegex(ValueError, 'netlist changed'):
                    check(netlist + b' ')
                led = modules['D1'].read_text()
                for changed, message in [(led.replace('pad "2"', 'pad "1"'), 'exactly one copper pad'),
                                         (led.replace('F.Cu', 'F.Mask'), 'checked copper-pad types')]:
                    modules['D1'].write_text(changed)
                    with self.assertRaisesRegex(ValueError, message):
                        check()
                (stock/'template/fp-lib-table').write_bytes(table + b' ')
                with self.assertRaisesRegex(ValueError, 'table differs'):
                    check()

    def test_existing_part_library_gate_distinguishes_missing_parts_and_assignment_changes(self):
        board = {'J1':'custom_dual','J2':'custom_dual','R1':'Stock:R','R2':'Stock:Missing'}
        sheet = {ref:dict(lib_id='Stock:R',footprint=value) for ref,value in board.items()}
        sheet['J1'].update(lib_id='External:Dual',footprint='External:Dual')
        sheet['R2']['lib_id'] = 'Stock:R_0_1'
        with tempfile.TemporaryDirectory() as directory:
            support = Path(directory).resolve()
            (support/'template').mkdir()
            (support/'footprints/Stock.pretty').mkdir(parents=True)
            (support/'footprints/Stock.pretty/R.kicad_mod').write_text('(footprint R)')
            (support/'symbols').mkdir()
            symbol_library = b'(kicad_symbol_lib(symbol "R"(symbol "R_0_1")))'
            (support/'symbols/Stock.kicad_sym').write_bytes(symbol_library)
            tables = {'fp-lib-table':b'(fp_lib_table(lib(name "Stock")(uri "${KICAD10_FOOTPRINT_DIR}/Stock.pretty")))',
                      'sym-lib-table':b'(sym_lib_table(lib(name "Stock")(uri "${KICAD10_SYMBOL_DIR}/Stock.kicad_sym")))'}
            for key,raw in tables.items():
                (support/'template'/key).write_bytes(raw)
            with patch.dict(indicator.pcb_label_validation.TABLES,{key:indicator.sha(raw) for key,raw in tables.items()}):
                pins = {}
                observed=indicator.existing_library_review(support,board,sheet,library_pins=pins)
                issues={(v['kind'],v['part']):v['references'] for v in observed['unresolved']}
                self.assertEqual(issues,{('footprint','custom_dual'):['J1','J2'],
                                         ('footprint','Stock:Missing'):['R2'],('symbol','External:Dual'):['J1'],
                                         ('symbol','Stock:R_0_1'):['R2']})
                self.assertEqual(pins['symbols/Stock.kicad_sym'],indicator.sha(symbol_library))
                self.assertEqual(observed['different_assignments'],{'J1':{'pcb':'custom_dual','schematic':'External:Dual'}})
                with self.assertRaises(ValueError):
                    indicator.pcb_label_validation.shipped_library_files(support,'fp-lib-table',board.values())
                (support/'template/sym-lib-table').write_bytes(b'(sym_lib_table)')
                with self.assertRaisesRegex(ValueError,'table differs'):
                    indicator.existing_library_review(support,board,sheet)

    def test_blank_and_occupied_pin_reference_separation(self):
        first, request = candidate(BLANK)
        plan, values = indicator.verify_candidate(BLANK, first, request, BLOCK, DOC)
        self.assertEqual((plan['refs'], values['worst_current_ua']), (['J1', 'R1', 'D1'], 1965))
        second, revision = candidate(first, cap=1800, low=5000, high=5200)
        updated, values = indicator.verify_candidate(first, second, revision, BLOCK, DOC)
        self.assertEqual(updated['refs'], ['J2', 'R2', 'D2'])
        self.assertEqual(updated['nets'], ['VIN+_2', 'LED_A_2', 'RETURN_2'])
        self.assertEqual(values['resistor_mpn'], 'CRCW06033K30FKEA')
        self.assertIn('5–5.2 V DC', second.decode())

    def test_native_cleanup_ownership_and_protected_boundaries(self):
        template=sexpr.parse(BLOCK.decode())
        items,libraries,_=indicator.members(template)
        compiled=indicator.reviewed_circuit(items,libraries)
        self.assertEqual((len(items),len(compiled)),(19,16))
        self.assertEqual(sum(r[0]=='wire' for r in compiled.values()),7)
        indicator._stable_original_wires(compiled)
        with self.assertRaisesRegex(ValueError,'collinear'):
            indicator._stable_original_wires(items)
        def covers(rows, p):
            return any(indicator._on_span(p,indicator.wire_points(r)) for r in rows.values() if r[0]=='wire')
        # All original wire endpoints and every label stay on conductive lines.
        for row in items.values():
            if row[0]=='wire':
                self.assertTrue(all(covers(compiled,p) for p in indicator.wire_points(row)))
            if row[0]=='label':
                self.assertTrue(covers(compiled,tuple(map(indicator._dimension,sexpr.one(row,'at')[1:3]))))
        # A third wire at the reviewed joint is outside this safe transformation.
        wire=copy.deepcopy(next(row for row in items.values() if row[0]=='wire'))
        sexpr.one(wire,'pts')[1:]=[['xy','82.55','60.96'],['xy','82.55','55']]
        extra='9aa1405e-4783-4ed5-88ab-2cf759953057'
        sexpr.one(wire,'uuid')[1]='"'+extra+'"'
        with self.assertRaisesRegex(ValueError,'branch'):
            indicator.reviewed_circuit({**items,extra:wire},libraries)
        # A zero-length original must also be refused before a native commit.
        sexpr.one(wire,'pts')[2]=sexpr.one(wire,'pts')[1][:]
        with self.assertRaisesRegex(ValueError,'zero-length'):
            indicator._stable_original_wires({extra:wire})

    def test_unused_cached_symbol_refuses_reuse_before_undo_can_remove_it(self):
        tree=sexpr.parse(BLANK.decode())
        template=sexpr.parse(BLOCK.decode())
        sexpr.one(tree,'lib_symbols').append(sexpr.one(template,'lib_symbols')[1])
        original=sexpr.dump(tree).encode()
        candidate_sheet, request=candidate(original)
        with self.assertRaisesRegex(ValueError, 'unused or aliased'):
            indicator.verify_candidate(original,candidate_sheet,request,BLOCK,DOC)

    def test_overlay_collision_refused_before_native_execution(self):
        first, _ = candidate(BLANK)
        second, request = candidate(first, 1800)
        boxes = request['context']['occupied_bounds']
        boxes[next(iter(boxes))] = request['context']['approved']['ink_bounds']
        with self.assertRaisesRegex(ValueError, 'overlap'):
            indicator.verify_candidate(first,second,request,BLOCK,DOC)

    def test_reversed_diode_and_altered_existing_note_refused(self):
        first, request = candidate(BLANK)
        tree=sexpr.parse(first.decode())
        led=next(row for row in sexpr.children(tree,'symbol') if indicator.fields._single(row,'lib_id')=='Device:LED')
        sexpr.one(led,'at')[3]='270'
        bad=sexpr.dump(tree).encode()
        request['context']['candidate_sha256']=indicator.sha(bad)
        with self.assertRaisesRegex(ValueError,'reviewed circuit geometry'):
            indicator.verify_candidate(BLANK, bad, request, BLOCK, DOC)
        second, revision=candidate(first, 1800)
        source_ids=indicator.members(sexpr.parse(first.decode()))[0]
        tree=sexpr.parse(second.decode())
        old=next(row for row in sexpr.children(tree, 'text') if indicator.object_id(row) in source_ids)
        old[1]='"changed title note"'
        bad=sexpr.dump(tree).encode()
        revision['context']['candidate_sha256']=indicator.sha(bad)
        with self.assertRaisesRegex(ValueError, 'existing sheet'):
            indicator.verify_candidate(first,bad,revision,BLOCK,DOC)

    def test_lost_native_terminal_wrong_polarity_and_joined_existing_net(self):
        plan={'refs':['J1','R1','D1'],'nets':['VIN+','LED_A','RETURN']}
        erc={'ignored_checks': [], 'sheets':[{'path':'/', 'uuid_path':'/'+UID,'violations':[]}]}
        old={'erc':erc, 'graph':{'/S':[('J2','1'),('J3','1')]}, 'terminals':2}
        graph={**old['graph'], '/VIN+':[('J1','1'),('R1','1')], '/LED_A':[('D1','2'),('R1','2')],
               '/RETURN':[('D1','1'),('J1','2')]}
        new={'erc':erc,'graph':graph,'terminals':8}
        indicator.verify_native(old,new,plan)
        for corrupted in ({**graph,'/RETURN':[('D1','2'),('J1','2')]},
                          {k: v for k,v in graph.items() if k!='/S'}, {**graph,'/VIN+':graph['/VIN+']+graph['/S']}):
            with self.assertRaisesRegex(ValueError,'pin connections'):
                indicator.verify_native(old, {**new,'graph':corrupted}, plan)

    def test_checked_summary_identifies_the_new_power_input_and_both_pin_nets(self):
        erc = {'ignored_checks': [], 'sheets':[{'path':'/', 'uuid_path':'/'+UID, 'violations':[]}]}
        original = {'/VIN+':[('J1','1'),('R1','1')], '/RETURN':[('D1','1'),('J1','2')]}
        for existing, suffix, number in (({}, '', 1), (original, '_2', 2)):
            with self.subTest(occupied=bool(existing)):
                j, r, d = (prefix+str(number) for prefix in ('J','R','D'))
                positive, led_net, ground = ('VIN+'+suffix, 'LED_A', 'RETURN'+suffix)
                plan = {'refs':[j,r,d], 'nets':[positive,led_net,ground]}
                added = {'/'+positive:[(j,'1'),(r,'1')], '/'+led_net:[(d,'2'),(r,'2')],
                         '/'+ground:[(d,'1'),(j,'2')]}
                before = {'erc':erc,'graph':existing,'terminals':sum(map(len,existing.values()))}
                after = {'erc':erc,'graph':{**existing,**added},'terminals':before['terminals']+6}
                findings = indicator.verify_native(before, after, plan)
                self.assertIn(f'New power connector {j} has pin 1 on /{positive} (positive) '
                              f'and pin 2 on /{ground} (return).', findings['summary'])
                self.assertEqual('separate from the original sheet nets' in findings['summary'], bool(existing))
                self.assertTrue(findings['summary'].splitlines()[1].startswith(f'{len(after["graph"])} nets'))
                self.assertIn('0 errors · 0 warnings · 0 exclusions', findings['summary'])
                self.assertIn('No ERC findings.', findings['details'])

    def test_stale_change_to_candidate_request_page_or_power_limit_refused(self):
        out, request=candidate(BLANK)
        for path, value in [(('candidate_sha256',),'bad'),(('usable_bounds',),[0,0,500000,230000]),
                            (('selected_ids',),[UID]), (('approved','resistance_ohm'),1000)]:
            wrong=copy.deepcopy(request)
            child=wrong['context']
            for key in path[:-1]:child=child[key]
            child[path[-1]]=value
            with self.assertRaises(ValueError):
                indicator.verify_candidate(BLANK, out, wrong, BLOCK, DOC)
