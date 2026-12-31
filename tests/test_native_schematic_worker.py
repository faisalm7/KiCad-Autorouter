"""Exercise the schematic worker with complete owned sheets and simulated command outputs."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from autorouter import sexpr
from experiments.native_editor_v1 import schematic_check_worker as worker
from experiments.native_editor_v1 import schematic_field_review as field


FIXTURE = worker.host.FIXTURE
ORIGIN = [406400, 406400]
TARGET = [411400, 406400]
AT = b'(property "Reference" "J1" (at 40.64 40.64 0)'
EDIT = b'(property "Reference" "J1" (at 41.14 40.64 0)'


def request_for(raw, **changes):
    values = dict(schema=1, project=field.PROJECT, sheet_uuid=field.SHEET_UUID, sheet_path=field.SHEET_PATH,
                  symbol_uuid=field.SYMBOL_UUID, reference=field.REFERENCE, from_iu=ORIGIN, to_iu=TARGET,
                  snapshot_sha256=worker.digest(raw))
    return {**values, **changes}


def edited_request(raw, distance, to_iu):
    return request_for(raw, schema=2, instruction=f'Move J1 Reference right by {distance} mm', to_iu=to_iu)


def current_syntax_fixture():
    """Version-updated syntax fixture. The native writer needs a separate real KiCad check."""
    return (FIXTURE / worker.SHEET).read_bytes().replace(b'(version 20250114)', b'(version 20260306)')


def export_netlist(sheet):
    """Synthetic complete 8-terminal graph to exercise the existing native output reader."""
    symbols = sexpr.children(sexpr.parse(sheet.read_text()), 'symbol')
    result = ['export', ['version', '"E"'],
              ['design', ['source', json.dumps(str(sheet))], ['tool', '"Eeschema 10.0.8"'],
               ['sheet', ['number', '1'], ['name', '"/"'], ['tstamps', '"/"']]]]
    components = ['components']
    for symbol in symbols:
        props = {p[1]: p[2] for p in sexpr.children(symbol, 'property')}
        lib, name = sexpr.unquote(sexpr.one(symbol, 'lib_id')[1]).split(':')
        nums = [p[1] for p in sexpr.children(symbol, 'pin')]
        components.append(['comp', ['ref', props['"Reference"']], ['footprint', props['"Footprint"']],
                           ['tstamps', sexpr.one(symbol, 'uuid')[1]],
                           ['sheetpath', ['names', '"/"'], ['tstamps', '"/"']],
                           ['libsource', ['lib', lib], ['part', name]],
                           ['units', ['unit', ['name', '"A"'], ['pins', *[['pin', ['num', n]] for n in nums]]]]])
    nets = ['nets']
    for code, (name, refs, pin) in enumerate((('ROUTE_A', (1, 2), 1), ('ROUTE_B', (1, 2), 2),
                                               ('KEEP', (3, 4), 1), ('GND', (5, 6), 1)), 1):
        nets.append(['net', ['name', name], ['code', str(code)], ['class', 'Default'],
                     *[['node', ['ref', f'J{ref}'], ['pin', str(pin)]] for ref in refs]])
    result.extend([components, ['groups'], ['variants'], ['libparts'], ['libraries'], nets])
    return sexpr.dump(result).encode()


def export_erc():
    finding = dict(type='lib_symbol_issues', description='Example inherited finding', severity='warning',
                   items=[dict(uuid=field.SYMBOL_UUID, description='J1', pos=dict(x=40.64, y=40.64))])
    return {'$schema': 'https://schemas.kicad.org/erc.v1.json', 'source': worker.SHEET,
            'date': '2026-11-28T02:01:00', 'kicad_version': '10.0.8', 'coordinate_units': 'mm',
            'included_severities': ['error', 'warning', 'exclusion'],
            'ignored_checks': [dict(key='single_global_label', description='Global label appears once')],
            'sheets': [dict(uuid_path=field.SHEET_PATH, path='/', violations=[finding])]}


class WorkerTests(unittest.TestCase):
    def test_board_proof_cannot_hide_a_later_power_balance_refusal(self):
        from autorouter import native_action
        from experiments import passive_layout
        from experiments.native_editor_v1 import wire_review

        doc = Path('Load.kicad_sch')
        sheet = current_syntax_fixture()
        board = sexpr.parse('(kicad_pcb (segment (layer "F.Cu")(width 0.3)))')
        query = wire_review.sheet_network_question(
            'dc power tracks 460 microohms/sq from j1.1 to j1.2 limit 15 milliwatts each at 5 v')
        def read(*args, **kwargs):
            kwargs['read_source_netlist'](doc,b'',lambda:b'')
            self.fail('A failed solve must not publish a reading')
        def diagnose(*args, **kwargs):
            kwargs['copper']({},query[1][1:3],query[1][3])
            return dict(summary='No DC estimate. The track and resistor losses do not balance the supply.\n0 ERC errors')
        with patch.object(worker,'signed_tools'), patch.object(worker,'_native',side_effect=read), \
                patch.object(worker,'sheet_diagnosis',side_effect=diagnose), \
                patch.object(worker,'_check_probe_board',return_value=(board,{}, {},'x'*64,[])), \
                patch.object(passive_layout,'dc_resistor_drops',return_value=(None,0)):
            for live in (True,False):
                with self.assertRaisesRegex(native_action.SelectionRefusal,'do not balance'):
                    worker.inspect_sheet(Path('job'),{doc.name:sheet},doc,sheet,None,
                                         lambda:True,{},gain=query,open_board=live)

    def test_board_variants_do_not_inherit_the_fitted_resistor_assumption(self):
        for tag in ('variant', 'variants'):
            files = {'Meter.kicad_pcb':f'(kicad_pcb ({tag} "alternate"))'.encode()}
            with self.assertRaisesRegex(ValueError, 'assembly variants'):
                worker._check_probe_board(None,files,Path('Meter.kicad_sch'),None,None,None,None,None)

    def test_overlap_location_needs_a_checked_reassignment_and_matching_contact_geometry(self):
        from copy import deepcopy
        sheet, raw, _ = self.application_sheet([
            (f'J{i}', 'Test:Socket', 'Link', [(name,'~','passive')], 'Test:Pad')
            for i,name in enumerate(('SIG','SIG','OUT'),1)])
        base = sexpr.parse(raw.decode())
        symbols = sexpr.children(base,'symbol')
        for sym,x in zip(symbols,('15','2','20')):
            sym.append(['at',x,'10','0'])
        lib = sexpr.one(sexpr.one(base,'lib_symbols'),'symbol')
        sexpr.one(sexpr.one(lib,'symbol'),'pin').append(['at','0','0','0'])
        def stroke(x,y,u,v):
            return sexpr.parse(f'(wire(pts(xy {x} {y})(xy {u} {v})))')
        arm = stroke(10,4,10,10)
        saved = base+[arm,stroke(15,10,2,10),stroke(10,10,20,10)]
        opened = base+[arm,stroke(2,10,20,10)]
        key,peer,other = keys = [('J1','1'), ('J2','1'), ('J3','1')]
        before = {key:{key,peer}, peer:{key,peer}, other:{other}}
        after = {key:{key}, peer:{peer,other}, other:{peer,other}}
        now = export_erc()
        problem = now['sheets'][0]['violations'][0]
        problem.update(type='pin_not_connected',severity='error')
        problem['items'][0].update(uuid=sexpr.unquote(sexpr.one(sexpr.one(symbols[0],'pin'),'uuid')[1]),
                                   pos=dict(x=15,y=10))
        def hint(old=saved,live=opened,current=now,prior=None,original=before,active=after):
            return worker._overlap_hint(sheet,old,live,prior or export_erc(),current,original,active,key)
        title,(lead,detail),hits = hint()
        self.assertIn('J2.1 shares a net with J1.1',title)
        self.assertIn('J3.1',title)
        self.assertIn('5 mm',lead)
        self.assertIn('(10, 10) mm',detail)
        self.assertEqual([(hit['reference'],hit['number']) for hit in hits], keys)
        self.assertIsNone(hint(prior=now))
        self.assertIsNone(hint(active=before))
        self.assertIsNone(hint(original={**before,key:set(keys)}))
        self.assertIsNone(hint(active={**after,peer:{peer}}))
        self.assertIsNone(hint(live=base+[arm,stroke(2,10,19,10)]))
        self.assertIsNone(hint(old=base+[stroke(15,10,2,10),stroke(15,10,20,10),arm]))
        self.assertIsNone(hint(old=base+[stroke(15,10,2,10),stroke(10,10,20,10)]))
        for extra in (arm, stroke(12,7,12,22), stroke(3,10,13,10),
                      sexpr.parse('(label "SIG"(at 15 10 0))'), sexpr.parse('(junction(at 10 10))')):
            self.assertIsNone(hint(live=opened+[extra]))
            self.assertIsNone(hint(old=saved+[extra]))
        for edit in (dict(pos=dict(x=14,y=10)),dict(uuid=field.SYMBOL_UUID)):
            bad = deepcopy(now)
            bad['sheets'][0]['violations'][0]['items'][0].update(edit)
            self.assertIsNone(hint(current=bad))
        moved = deepcopy(opened)
        sexpr.one(sexpr.children(moved,'symbol')[2],'at')[1]='19'
        self.assertIsNone(hint(live=moved))
        problem['excluded']=True
        self.assertIsNone(hint())

    def _wiring_pair(self):
        sheet,raw,graph = self.application_sheet([
            (f'J{i}', 'Test:Socket', 'Link', [('SIG','~','passive')], 'Test:Pad') for i in range(1,4)])
        live = sexpr.parse(graph.decode())
        nets = sexpr.one(live,'nets')
        nets.append(['net',['name','"SIG2"'],nets[1].pop()])
        return sheet,raw,graph,sexpr.dump(live).encode()

    def test_driver_followup_keeps_the_pin_and_separates_unlinked_pad_labels(self):
        from uuid import UUID
        sheet,raw,graph = self.application_sheet([
            (f'J{i}', 'Test:Socket', 'Link', [('SIG','~','passive')], 'Test:Pad') for i in range(1,3)])
        root = sexpr.parse(raw.decode())
        saved = root + [sexpr.parse('(junction(uuid "144aaaed-60ef-454e-ae08-d61ca64f84f3"))')]
        report = sexpr.parse(graph.decode())
        for part in sexpr.children(sexpr.one(report,'components'),'comp'):
            part.append(['fields'])
        sexpr.one(sexpr.one(report,'nets'),'net').extend([['code','1'],['class','"Default"']])
        baseline = sexpr.dump(report).encode()
        nets = sexpr.one(report,'nets')
        nets.append(['net',['name','"LONE"'],nets[1].pop(3)])
        live = sexpr.dump(report).encode()
        focus = ('J2','1')
        erc = export_erc()
        item = erc['sheets'][0]['violations'][0]
        item.update(type='pin_not_connected',severity='error')
        item['items'][0].update(uuid=str(UUID(int=1101)),pos=dict(x=10,y=5))
        hit = worker._isolated_contact(sheet,root,erc,focus)
        self.assertEqual(hit['reference'],'J2')
        self.assertIsNone(worker._isolated_contact(sheet,root,erc,('J1','1')))
        def footprint(i,net='SIG'):
            return (f'(footprint "Test:Pad"(uuid "{UUID(int=30+i)}")'
                    f'(property "Reference" "J{i}")(property "Value" "Link")'
                    f'(pad "1" smd rect(uuid "{UUID(int=80+i)}")(net "{net}")))')
        def pcb(items):
            return ('(kicad_pcb(version 20260206)'+items+')').encode()
        items = footprint(1) + footprint(2)
        group = {focus,('J1','1')}
        def note(items):
            return worker._saved_group_note(sheet,saved,baseline,pcb(items),group)
        self.assertIn('Symbol links missing', note(items))
        for change in [items+footprint(3), footprint(1)+footprint(2,'OTHER'),
                       items.replace('Link','Spare',1), items.replace('Test:Pad','Test:Other',1),
                       items.replace(str(UUID(int=82)),str(UUID(int=81))),
                       items.replace('(pad','(path "/different")(pad',1), items+'(variant "other")']:
            self.assertEqual(note(change),'')
        def compare(work,files,contents,after,current,*,read_source_netlist,**kwargs):
            rules = json.dumps(export_erc()).encode()
            return {'source':dict(observation=read_source_netlist(sheet,baseline,lambda:rules),
                                  sha256={'netlist':worker.digest(baseline),'erc':worker.digest(rules)})}
        def run(board,opened=live):
            result = {'summary':'Full check held', 'details':'Inherited finding'}
            files = {sheet.name:sexpr.dump(saved).encode(), sheet.with_suffix('.kicad_pcb').name:board}
            worker._compare_saved_wiring(result,self.job,files,sheet,root,opened,erc,worker.CLI,
                                         lambda:None,{},(focus,),isolated=hit)
            return result
        with patch.object(worker,'_native',side_effect=compare):
            result = run(pcb(items))
            self.assertIn('No other exported pin shares J2.1',result['summary'])
            self.assertIn('Saved PCB labels group J1.1, J2.1',result['summary'])
            self.assertIn('Inherited finding',result['details'])
            self.assertEqual(result['locations'],[hit])
            self.assertNotIn('Saved PCB labels',run(None)['summary'])
            self.assertNotIn('Driver unknown',run(pcb(items),baseline)['summary'])
            self.assertNotIn('Driver unknown',run(pcb(items),live.replace(b'passive',b'output',1))['summary'])
        item['excluded']=True
        self.assertIsNone(worker._isolated_contact(sheet,root,erc,focus))

    def test_junction_cue_needs_one_unobstructed_branch_and_an_exact_pin_finding(self):
        from copy import deepcopy
        sheet,raw,_ = self.application_sheet([('J8','Test:Socket','Link',[('SIG','~','passive')],'Test:Pad')])
        base = sexpr.parse(raw.decode())
        sym = sexpr.one(base,'symbol')
        sym.append(['at','15','10','0'])
        definition = sexpr.one(sexpr.one(base,'lib_symbols'),'symbol')
        sexpr.one(sexpr.one(definition,'symbol'),'pin').append(['at','0','0','0'])
        def span(x,y,u,v):
            return sexpr.parse(f'(wire(pts(xy {x} {y})(xy {u} {v})))')
        tap = sexpr.parse('(junction(at 10 10))')
        arm = span(10,10,10,5)
        saved = base+[tap,arm,span(0,10,10,10),span(15,10,10,10)]
        opened = base+[arm,span(0,10,15,10)]
        erc = export_erc()
        issue = erc['sheets'][0]['violations'][0]
        issue.update(type='pin_not_connected',severity='error')
        pin = sexpr.unquote(sexpr.one(sexpr.one(sym,'pin'),'uuid')[1])
        issue['items'][0].update(uuid=pin,pos=dict(x=15,y=10))
        def hint(old=saved,live=opened,now=erc,then=None):
            return worker._branch_hint(sheet,old,live,then or export_erc(),now,('J8','1'))
        lead,detail = hint()
        self.assertIn('5 mm left of J8.1',lead)
        self.assertIn('(10, 10) mm',detail)
        self.assertIsNone(hint(then=erc))
        self.assertIsNone(hint(old=saved+[tap]))
        self.assertIsNone(hint(live=opened+[tap]))
        self.assertIsNone(hint(live=base+[span(10,10,10,4),span(0,10,15,10)]))
        self.assertIsNone(hint(live=base+[arm,span(1,10,15,10)]))
        for extra in [span(12,10,13,10), span(12,2,12,10), span(12,5,12,16), span(10,10,12,13),
                      arm, sexpr.parse('(label "REF"(at 10 10 0))'), sexpr.parse('(no_connect(at 15 10))')]:
            self.assertIsNone(hint(live=opened+[extra]))
            self.assertIsNone(hint(old=saved+[extra]))
        for patch_item in (dict(uuid=field.SYMBOL_UUID),dict(pos=dict(x=15.001,y=10))):
            bad = deepcopy(erc)
            bad['sheets'][0]['violations'][0]['items'][0].update(patch_item)
            self.assertIsNone(hint(now=bad))
        changed = deepcopy(saved)
        sexpr.one(sexpr.one(changed,'symbol'),'at')[1] = '16'
        self.assertIsNone(hint(old=changed))
        issue.update(excluded=True)
        self.assertIsNone(hint())

    def test_wire_comparison_preserves_membership_not_label_spelling(self):
        sheet,raw,saved,live = self._wiring_pair()
        def read(graph):
            return worker._wire_groups(sheet,sexpr.parse(raw.decode()),graph)
        original=read(saved)
        question=(('J3','1'),('J1','1'))
        title,rows,contact=worker._wire_difference(original,read(live),question)
        self.assertEqual(contact,question[0])
        self.assertIn('J3.1 shares its net with 2 other pins',title)
        self.assertIn('J1.1, J2.1',rows[0])
        self.assertIn('3 of 3 exported pins',rows[-1])
        self.assertFalse(worker._wire_difference(original,read(saved.replace(b'SIG',b'BUS')),question)[1])
        self.assertIn('Only on the open net',worker._wire_difference(read(live),original,question)[1][0])
        rail = frozenset((f'J{i}','1') for i in range(1,11))
        split = ('J9','1')
        separated = dict.fromkeys(rail,rail-{split})
        separated[split]=frozenset([split])
        delta = worker._wire_difference(({},dict.fromkeys(rail,rail)),({},separated),question)
        self.assertIn('Only on the saved net · J9.1',delta[1][0])
        malformed = sexpr.parse(live.decode())
        nets = sexpr.one(malformed,'nets')
        nets[1].append(nets[-1][-1])
        for graph in [sexpr.dump(malformed).encode(),saved.replace(str(sheet).encode(),b'other'),
                      saved.replace(b'J3',b'J4'),saved.replace(b'Test',b'Unknown')]:
            with self.assertRaises(ValueError):
                read(graph)
        with self.assertRaisesRegex(ValueError,'inventories'):
            worker._wire_difference(original,read(live.replace(b'passive',b'input',1)),question)

    def test_wiring_comparison_needs_lost_geometry_an_active_finding_and_current_inputs(self):
        sheet,raw,saved,live = self._wiring_pair()
        root = sexpr.parse(raw.decode())
        before = raw[:-1]+b'(junction(uuid "144aaaed-60ef-454e-ae08-d61ca64f84f3")))'
        erc = export_erc()
        entry = erc['sheets'][0]['violations'][0]
        def run(current):
            result = {'summary':'An open question','details':'Keep the original findings.'}
            pins={}
            worker._compare_saved_wiring(result,self.job,{sheet.name:before},sheet,root,live,erc,
                                         worker.CLI,current,pins,(('J3','1'),('J2','1')))
            return result,pins
        def compare(work,files,contents,after,current,*,read_source_netlist,**kwargs):
            self.assertIsNone(after)
            self.assertTrue(kwargs['allow_source_erc'])
            self.assertEqual(contents,before)
            rules=json.dumps(export_erc()).encode()
            return {'source':dict(observation=read_source_netlist(sheet,saved,lambda:rules),
                                  sha256={'netlist':worker.digest(saved),'erc':worker.digest(rules)})}
        with patch.object(worker,'_native',side_effect=compare) as native:
            self.assertFalse(run(lambda:None)[1])
            entry.update(type='pin_not_connected',severity='error',excluded=True)
            self.assertFalse(run(lambda:None)[1])
            native.assert_not_called()
            entry['excluded']=False
            self.assertFalse(worker._lost_wiring(root,root,erc))
            result,pins=run(lambda:None)
            self.assertEqual(len(pins),2)
            self.assertEqual(result['saved_wiring']['netlist'],worker.digest(saved))
            self.assertIn('Keep the original findings.',result['details'])
            self.assertIn('Example inherited finding',result['details'])
            self.assertIn('Open · 1 error',result['summary'])
            self.assertIn('Saved · 0 errors',result['summary'])
            self.assertTrue(result['summary'].startswith('An open question\n'))
            def stale():
                raise ValueError('cancelled or changed')
            with self.assertRaisesRegex(ValueError,'cancelled or changed'):
                run(stale)

    def test_comparison_does_not_override_an_erc_hold_or_document_change(self):
        from autorouter.native_action import SelectionRefusal
        from experiments.passive_tolerance import comparison_request
        sheet = self.source / worker.SHEET
        choice = comparison_request('gain j1.1 to j2.1 return j1.2 choose r3 4k7,5k1 r0.1% c1% for min 0.76 '
                                    'at 100hz max 0.012 at 1600hz source 50ohm load 100kohm')
        def examine(current):
            return worker.sheet_diagnosis(sheet, self.raw, export_netlist(sheet), json.dumps(export_erc()).encode(),
                                          gain=('gain_ranges', choice), current=current, locate=True)
        held = examine(lambda: True)
        self.assertIn('No gain estimate', held['summary'])
        self.assertIn('Example inherited finding', held['details'])
        self.assertEqual(set(held), {'summary', 'details'})
        with self.assertRaisesRegex(ValueError, 'current sheet'):
            examine(None)
        def cancelled():
            raise SelectionRefusal('cancelled')
        with self.assertRaisesRegex(SelectionRefusal, 'cancelled'):
            examine(cancelled)

    def test_dense_sheet_keeps_every_term_comment_and_exclusion_or_refuses(self):
        sheet, raw, graph = self.application_sheet([
            ('J7','Connector:Conn_01x02_Pin','Port',[('Tx','Pin_1','passive'),('Rx','Pin_2','passive')],'Demo:Port'),
            ('U4','Interface:Link','Link',[('Rx','IN','input'),('Tx','OUT','output')],'Demo:Link')])
        report = export_erc()
        violations = report['sheets'][0]['violations']
        row = violations[0]
        item = row['items'][0]
        other = dict(item, uuid='aaaaaaaa-0002-0000-0000-000000000000', description='U4\nPin')
        item.update(uuid='aaaaaaaa-0001-0000-0000-000000000000')
        violations[:] = [row] * 240 + [dict(row,severity='error',items=[item,other]),
            dict(row,excluded=True,comment='Reason\nhere'),dict(row,items=[],severity='exclusion')]
        def read():
            return worker.sheet_diagnosis(sheet,raw,graph,json.dumps(report).encode(),focus=('U4','pins'),locate=True)
        result = read()
        details = result['details']
        self.assertIn('1 error · 240 warnings · 2 exclusions',result['summary'])
        self.assertLessEqual(len(details.encode()),24000)
        self.assertIn('Warning ×240',details)
        self.assertIn('Excluded warning ×1',details)
        self.assertIn('Exclusion ×1',details)
        self.assertIn('No item listed',details)
        self.assertIn(r'Comment · Reason\nhere',details)
        self.assertIn(r'U4\nPin (40.64,40.64) #aaaaaaaa-0002',details)
        self.assertEqual(details.count('J1 (40.64,40.64) #aaaaaaaa-0001'),242)
        self.assertIn('single_global_label',details)
        self.assertIn(item['uuid'],worker.describe_erc(report)[1]['details'])
        violations.extend([row]*500)
        with self.assertRaisesRegex(ValueError,'too many findings'):
            read()

    def application_sheet(self, parts):
        from uuid import UUID
        sheet = self.source / worker.SHEET
        root = field.SHEET_UUID
        libraries, symbols, nets = {}, [], {}
        def place(ref, kind, value, contacts, fp):
            uid = str(UUID(int=30+len(symbols)))
            definition = pins = ''
            for number,(node,label,role) in enumerate(contacts,1):
                definition += f'(pin {role} line(name "{label}")(number "{number}"))'
                pins += f'(pin "{number}"(uuid "{UUID(int=1000+100*len(symbols)+number)}"))'
                nets.setdefault(node,[]).append(f'(node(ref "{ref}")(pin "{number}")(pinfunction "{label}")(pintype "{role}"))')
            libraries[kind] = f'(symbol "{kind}"(symbol "{kind.split(":")[1]}_1_1"{definition}))'
            symbols.append(f'(symbol(lib_id "{kind}")(uuid "{uid}")(unit 1)(in_bom yes)(on_board yes)(dnp no)'
                           f'(property "Reference" "{ref}")(property "Value" "{value}")(property "Footprint" "{fp}")'
                           f'{pins}(instances(project "{sheet.stem}"(path "/{root}"(reference "{ref}")(unit 1)))))')
        for args in parts:
            place(*args)
        captured = (f'(kicad_sch(version 20260306)(generator "eeschema")(uuid "{root}")(lib_symbols'
                    +''.join(libraries.values())+')'+''.join(symbols)+')').encode()
        sheet.write_bytes(captured)
        export = sexpr.parse(export_netlist(sheet).decode())
        for part, symbol in zip(sexpr.children(sexpr.one(export,'components'),'comp'),symbols):
            value, = [p[2] for p in sexpr.children(sexpr.parse(symbol),'property') if p[1]=='"Value"']
            part.append(['value',value])
        sexpr.one(export,'nets')[1:] = [sexpr.parse(f'(net(name "{n}")'+''.join(entries)+')') for n,entries in nets.items()]
        graph = sexpr.dump(export).encode()
        return sheet, captured, graph

    def flagged_diode_project(self):
        from tests.test_native_schematic_indicator import add_virtual_flag
        sheet, drawing, graph = self.application_sheet([
            ('D7','Device:D','LED',[('SENSE','K','passive'),('CELL','A','passive')],'Demo:Two')])
        tree = sexpr.parse(drawing.decode())
        tree.append(['generator_version','"10.0"'])
        symbol = sexpr.one(tree,'symbol')
        identity = sexpr.unquote(sexpr.one(symbol,'uuid')[1])
        add_virtual_flag(tree, sheet, field.SHEET_UUID)
        raw = sexpr.dump(tree).encode()
        export = sexpr.parse(graph.decode())
        sexpr.one(sexpr.one(export,'components'),'comp').append(['fields'])
        for code,node in enumerate(sexpr.children(sexpr.one(export,'nets'),'net'),1):
            node.extend([['code',str(code)],['class','"Default"']])
        graph = sexpr.dump(export).encode()
        pcb = f'''(kicad_pcb (version 20260206)
          (footprint "Demo:Two" (uuid "fea92481-1f29-40aa-84c3-1978c20569bc")
           (property "Reference" "D7")(property "Value" "LED")(path "/{identity}")
           (pad "1" smd rect (net "SENSE")(pintype "passive")(pinfunction "K"))
           (pad "2" smd rect (net "CELL")(pintype "passive")(pinfunction "A"))))'''.encode()
        return sheet, raw, graph, pcb, identity

    def test_matched_virtual_flag_allows_board_navigation_but_never_repair(self):
        from experiments.native_editor_v1 import footprint_transfer as transfer, installed_entry as entry
        sheet, raw, graph, pcb, _ = self.flagged_diode_project()
        path = sheet.with_suffix('.kicad_pcb')
        instances, parts, _ = transfer.layout_parts(raw, sheet)
        verified = transfer.observations(graph, sheet, parts, instances)
        nets = {'SENSE':{('D7','1')}, 'CELL':{('D7','2')}}
        def check(sheet_bytes=raw, board=pcb, *, stale=False, ambiguous=False):
            files = {sheet.name:sheet_bytes, path.name:board}
            def read(work, source, name, cli, current, *, source_erc, evidence_pins, for_layout):
                self.assertTrue(for_layout)
                source_erc.update(sheets=[dict(violations=[])], ignored_checks=(
                    [dict(key='multiple_net_names')] if ambiguous else []))
                evidence_pins[sheet] = (65536, entry.worker.digest(sheet.read_bytes()))
                return verified
            with (patch.object(entry, '_handoff_terminals', return_value=(nets,set.union(*nets.values()),[])),
                  patch.object(entry.worker, 'schematic_files', return_value={} if stale else files),
                  patch.object(transfer,'read_parts',side_effect=read),
                  patch.object(transfer,'admissible',side_effect=AssertionError('no general repair'))):
                return entry.pcb_handoff(sheet, files, self.source/'check')
        self.assertEqual(check(), 'available')
        self.assertIn('ambiguous', check(ambiguous=True))
        self.assertIn('changed', check(stale=True))
        self.assertIn('power flag', check(raw.replace(b'(in_bom no)',b'(in_bom yes)')))
        self.assertIn('power flag', check(raw.replace(b'(on_board no)',b'(on_board yes)')))
        self.assertIn('D7 pad 1', check(board=pcb.replace(b'pinfunction "K"',b'pinfunction "A"')))
        self.assertIn('different values', check(board=pcb.replace(b'"LED"',b'"Diode"')))
        nets['CELL'],nets['SENSE'] = nets['SENSE'],nets['CELL']
        self.assertIn('Check the net', check())

    def test_virtual_power_marker_never_stands_in_for_a_saved_component(self):
        sheet, raw, graph, pcb, identity = self.flagged_diode_project()

        def check(live=raw, board=pcb, focus=None):
            return worker.sheet_diagnosis(sheet,live,graph,json.dumps(export_erc()).encode(),board,focus=focus)

        for focus in (None, ('D7','pins')):
            result = check(focus=focus)
            self.assertIn('2 pad assignments match',result['summary'])
            self.assertIn('do not prove that a supply is present',result['details'])
            self.assertIn('Example inherited finding',result['details'])
        for field_name in (b'on_board', b'in_bom'):
            marker = b'('+field_name+b' no)'
            self.assertEqual(raw.count(marker),1)
            changed = check(live=raw.replace(marker,b'('+field_name+b' yes)'))
            self.assertNotIn('assignments match',str(changed))
            self.assertIn(worker._FULL_COMPARISON_HELD,changed['summary'])
        for old,new in ((b'pinfunction "K"',b'pinfunction "A"'), (b'net "CELL"',b'net "SENSE"'),
                        (b'"LED"',b'"Diode"'), (identity.encode(),field.SHEET_UUID.encode()),
                        (b'"Demo:Two" (uuid',b'"Demo:Two" (attr exclude_from_bom) (uuid')):
            with self.subTest(old=old):
                self.assertIn(old,pcb)
                answer = check(board=pcb.replace(old,new))
                self.assertNotIn('pad assignments match',str(answer))
                self.assertNotIn('pad assignments agree',str(answer))
                if old.startswith(b'pinfunction'):
                    self.assertIn('D7 pad 1',answer['details'])
                    self.assertIn('D7 pad 1',answer['summary'])
                if old == b'"LED"':
                    self.assertIn('PCB “Diode”, schematic “LED”',answer['details'])
                    self.assertIn('D7 has a different value',answer['summary'])
        self.assertNotIn('Saved PCB',str(check(board=None)))

    def test_renamed_global_preserves_verified_pin_question_only(self):
        from experiments.native_editor_v1 import schematic_indicator as indicator
        from tests.test_native_schematic_indicator import owned_power_sheet, UID
        sheet, raw, graph = self.application_sheet([
            ('D7','Device:D','LED',[('SENSE','K','passive'),('CELL','A','passive')],'Demo:Two')])
        raw = raw.replace(b'(generator "eeschema")', b'(generator "eeschema")(generator_version "10.0")')
        tree = sexpr.parse(owned_power_sheet(raw).decode())
        for symbol in sexpr.children(tree, 'symbol'):
            project = sexpr.one(sexpr.one(symbol,'instances'),'project')
            project[1] = json.dumps(sheet.stem)
            if sexpr.one(symbol,'lib_id')[1] == '"power:VDD"':
                value, = [p for p in sexpr.children(symbol,'property') if p[1]=='"Value"']
                value[2] = '"CELL"'
        current = sexpr.dump(tree).replace(UID,field.SHEET_UUID).encode()
        report = export_erc()
        def question(source=current, export=graph, pin='pins', drivers=False):
            return worker.sheet_diagnosis(sheet,source,export,json.dumps(report).encode(),
                                          focus=('D7',pin),locate=True,drivers=drivers)
        first = question()
        self.assertIn('PCB unchecked', first['summary'])
        self.assertIn('D7.1  K → SENSE', first['details'])
        self.assertIn('VDD → CELL', first['details'])
        self.assertIn('Example inherited finding', first['details'])
        self.assertIn('single_global_label', first['details'])
        self.assertEqual([r['number'] for r in first['locations']], ['1','2'])
        self.assertEqual([r['number'] for r in question(pin='2')['locations']], ['2'])
        for held in (question(export=graph.replace(b'passive',b'output')),
                     question(source=current.replace(b'Demo:Two',b'Demo:Other')),
                     question(source=current.replace(b'"CELL"',b'"bad label"')),
                     question(pin='supplies'), question(pin='2',drivers=True)):
            self.assertNotIn('renamed power labels',held['summary'])
            self.assertNotIn('locations',held)
        closure = indicator.hierarchy._closure({sheet.name:current}, sheet.name, read_only_current_flat=True)
        items, libraries, _ = indicator.members(closure[0][sheet.name], electrical_read=True, inspect_junctions=True)
        with self.assertRaisesRegex(ValueError,'power-symbol'):
            indicator._flat_inspection_parts(closure, items, libraries, sheet, electrical_read=True)

    def test_saved_handoff_keeps_findings_and_requires_current_report(self):
        from experiments.native_editor_v1 import wire_review, signal_links
        sheet, raw, graph = self.application_sheet([
            ('R7','Device:R','22k',[('A','~','passive'),('B','~','passive')],'Demo:Chip')])
        closure = signal_links.hierarchy._instance_index({sheet.name:sexpr.parse(raw.decode())}, sheet.name)
        mapping = dict(flat=True, pcb='R7.1 disagrees', netlist='Missing project names',
                       groups=[dict(title=net, rows=[pin], checks=['No other pin']) for net,pin in
                               [('A','R7.1'), ('B','R7.2'), ('B','R7.2')]])
        report = export_erc()
        def ask(board=b'(kicad_pcb)', net=graph):
            return wire_review._handoff_review(sheet.with_suffix('.kicad_pro'), raw, board, mapping,
                                               sheet, net, closure, json.dumps(report).encode())
        groups = ask()
        self.assertEqual(groups[0]['checks'], ['No other pin Reported under · A · R7.1, B · R7.2'])
        self.assertIn('Missing project names', groups[0]['rows'])
        self.assertIn('R7.1 disagrees', groups[0]['rows'])
        self.assertIn('Example inherited finding', str(groups[1]))
        self.assertIn('single_global_label', str(groups[1]))
        report['sheets'][0]['violations'][0]['severity'] = 'error'
        self.assertIn('electrical errors', ask()[0]['note'])
        with self.assertRaisesRegex(ValueError, 'matching PCB'):
            ask(None)
        with self.assertRaises(ValueError):
            ask(net=graph.replace(b'Eeschema 10.0.8', b'Eeschema 10.0.7'))
        report['source'] = 'other.kicad_sch'
        with self.assertRaises(ValueError):
            ask()

    def test_package_decisions_require_matching_export_and_current_symbol(self):
        sheet,raw,data = self.application_sheet([
            ('D5','Device:D','Diode',[('negative','K','passive'),('positive','A','passive')],''),
            ('R3','Device:R','1k',[('positive','~','passive'),('negative','~','passive')],'Demo:Chip'),
            ('V1','Simulation_SPICE:VSIN','AC',[('positive','+','passive'),('negative','-','passive')],'')])
        report = export_erc()
        graph = data.replace(b'(footprint "")',b'')
        def ask(focus=None, captured=raw, net=graph):
            return worker.sheet_diagnosis(sheet,captured,net,json.dumps(report).encode(),focus=focus)
        first = ask()
        self.assertIn('2 confirmed empty footprint fields',first['summary'])
        self.assertIn('D5 · Device:D · 2 pins',first['details'])
        self.assertIn('review simulation role',first['details'])
        self.assertIn('Assign Footprints',first['details'])
        self.assertNotIn('R3 · Device:R',first['details'])
        report['sheets'][0]['violations'].clear()
        self.assertIn('2 confirmed empty',ask()['summary'])
        report['sheets'][0]['violations'] = export_erc()['sheets'][0]['violations']
        focused = ask(('D5','pins'))
        self.assertIn('1 confirmed empty footprint field',focused['summary'])
        self.assertTrue(focused['details'].startswith('Before PCB transfer'))
        self.assertIn('D5.1 → negative',focused['details'])
        self.assertIn('D5.2 → positive',focused['details'])
        self.assertNotIn('review simulation role',focused['details'])
        self.assertIn('Drawing only',focused['summary'])
        self.assertNotIn('Assign Footprints',ask(('R3','pins'))['details'])
        for opts in [dict(captured=raw.replace(b'"Footprint" ""',b'"Footprint" "Demo:Chip"')),
                     dict(net=graph.replace(b'(pinfunction "K")',b'(pinfunction "A")')),
                     dict(net=data.replace(b'(footprint "")',b'(footprint "Demo:Chip")')),
                     dict(captured=raw.replace(b'(dnp no)',b'(dnp yes)'))]:
            held = ask(('D5','pins'), **opts)
            self.assertNotIn('Assign Footprints',held['details'])
            self.assertIn('Example inherited finding',held['details'])
            self.assertIn('Project-ignored ERC checks',held['details'])

        # Optional planning must yield to an otherwise displayable full ERC.
        unchecked = report['sheets'][0]['violations'][0]
        available = 24000 - len(first['details'].encode()) + 24
        report['sheets'][0]['violations'].append(dict(unchecked,items=[],description='x' * available))
        full = ask()
        self.assertNotIn('empty footprint',full['summary'])
        self.assertNotIn('Assign Footprints',full['details'])
        self.assertIn('x' * available,full['details'])
        self.assertIn('Project-ignored ERC checks',full['details'])

    def test_header_to_part_assignments_never_resolve_power_drive_or_board_ownership(self):
        from experiments.native_editor_v1 import wire_review
        contacts = [('Tx','Pin_1','passive'), ('Rx','Pin_2','passive')]
        sheet, raw, data = self.application_sheet([
            ('J7','Connector:Conn_01x02_Pin','Port',contacts,'Demo:Port'),
            ('U4','Interface:Link','Link',[('Rx','IN','input'),('Tx','OUT','output')],'Demo:Link')])
        report = export_erc()
        spec = 'Verify J7 against pin 1 to U4.2, 2 to U4.1'

        def ask(query=spec, captured=raw, links=data):
            return worker.sheet_diagnosis(sheet,captured,links,json.dumps(report).encode(),
                                          connector=wire_review._saved_question(query),locate=True)

        answer = ask()
        self.assertIn('assignments agree (2)',answer['summary'])
        self.assertIn('J7.1 to U4.2 (OUT · output)',answer['details'])
        self.assertIn('Example inherited finding',answer['details'])
        self.assertIn('Project-ignored ERC checks',answer['details'])
        self.assertNotIn('locations',answer)
        swap = ask('Check J7 against 1 -> U4.1, 2 -> U4.2')
        self.assertIn('Review 2 of 2',swap['summary'])
        self.assertIn('destination net on J7.2',swap['summary'])
        self.assertEqual({(x['reference'],x['number']) for x in swap['locations']},
                         {(r,n) for r in ('J7','U4') for n in '12'})
        for bad in ('1 to U4.3','1 to U5.1','3 to U4.2'):
            self.assertIn('held',ask('Check J7 against '+bad)['summary'])
        from experiments.native_editor_v1 import signal_links
        # Both PCB ends agree with each other, but they are on the wrong nets.
        labels = {'J7':{'1':'Rx','2':'Tx'}, 'U4':{'1':'Tx','2':'Rx'}}
        with patch.object(signal_links,'saved_endpoint_labels',return_value=(labels,{})):
            drift = worker.sheet_diagnosis(sheet,raw,data,json.dumps(report).encode(),b'(kicad_pcb)',
                                           connector=wire_review._saved_question(spec),locate=True)
        self.assertIn('Review 2 of 2',drift['summary'])
        self.assertIn('saved PCB Rx and Rx',drift['details'])
        self.assertEqual(len(drift['locations']),4)
        self.assertIn('held',ask(captured=raw.replace(b'"IN"',b'"VDD"'))['summary'])
        self.assertIn('held',ask(links=data.replace(b'"input"',b'"input+no_connect"'))['summary'])
        blank = raw.replace(b'(project "'+sheet.stem.encode()+b'"',b'(project ""')
        self.assertNotEqual(blank,raw)
        self.assertIn('Drawing only',ask(captured=blank)['summary'])
        for base in (raw,blank):
            for field in (b'(variant "alt")',b'(convert 2)',b'(property "DNP" "yes")',
                          b'(pin "1"(uuid "711c0e78-ff71-43dc-953f-fd757a9f1110"))'):
                symbol = b'(lib_id "Interface:Link")'
                altered = base.replace(symbol,symbol+field)
                with self.subTest(field=field,unbound=base==blank):
                    self.assertIn('held',ask(captured=altered)['summary'])
        report['ignored_checks'].append(dict(key='multiple_net_names',description='Label conflicts'))
        self.assertIn('disabled',ask()['summary'])
        self.assertNotIn('assignments agree',ask()['summary'])
        report['ignored_checks'].pop()
        self.assertIn('held',ask(captured=blank.replace(b'(project ""',b'(project "Foreign"',1))['summary'])
        report['sheets'][0]['violations'][0]['type'] = 'multiple_net_names'
        self.assertIn('held',ask()['summary'])

    def test_common_rail_does_not_prove_distinct_harness_contacts(self):
        from experiments.native_editor_v1 import wire_review
        sheet, raw, data = self.application_sheet([
            ('J3','Connector:Conn_01x02_Socket','Port',
             [('N','Pin_1','passive'),('N','Pin_2','passive')],'Demo:Port'),
            ('U2','Interface:Link','Link',[('N','VCC','power_in'),('N','GND','power_in')],'Demo:Link')])
        answer = worker.sheet_diagnosis(sheet, raw, data, json.dumps(export_erc()).encode(),
                 connector=wire_review._saved_question('Check J3 against 1 to U2.1, 2 to U2.2'))
        self.assertIn('Review 2 of 2',answer['summary'])
        self.assertIn('shared destination net',answer['details'])

    def test_live_connector_intent_keeps_erc_and_separates_saved_pcb(self):
        from experiments.native_editor_v1 import wire_review
        contacts = [('Tx','Pin_1','passive'), ('Rx','Pin_2','passive')]
        sheet, raw, data = self.application_sheet([
            ('J7','Connector_Generic:Conn_01x02','Port',contacts,'Demo:Port'),
            ('J8','Connector_Generic:Conn_01x02','Port',contacts,'Demo:Port')])
        report = export_erc()
        def ask(q, captured=raw, links=data):
            return worker.sheet_diagnosis(sheet,captured,links,json.dumps(report).encode(),
                                          connector=wire_review._saved_question(q),locate=True)
        request = 'Check J7 against 1=Tx, 2=Rx'
        first = ask(request)
        self.assertIn('Requested schematic labels match',first['summary'])
        self.assertIn('No saved PCB',first['details'])
        self.assertIn('Example inherited finding',first['details'])
        self.assertIn('Project-ignored ERC checks',first['details'])
        self.assertIn('same nets on all 2',ask('Compare pinouts of J7 and J8')['summary'])
        swapped = ask(request,links=data.replace(b'"Tx"',b'"temp"').replace(b'"Rx"',b'"Tx"').replace(b'"temp"',b'"Rx"'))
        self.assertIn('2 differences',swapped['summary'])
        self.assertIn('J7.1',swapped['summary'])
        self.assertNotIn('locations',first)
        self.assertEqual([(r['reference'],r['number']) for r in swapped['locations']],[('J7','1'),('J7','2')])
        single = ask('Check J7 against 1=Tx, 2=Reset')
        self.assertEqual(single['locations'],swapped['locations'][1:])
        wrong = ask(request,raw.replace(b'Pin_2',b'Unknown'))
        self.assertNotIn('labels match',wrong['summary'])
        self.assertIn('Example inherited finding',wrong['details'])
        unreadable = worker.sheet_diagnosis(sheet,raw,data,json.dumps(report).encode(),b'bad',
                                            connector=wire_review._saved_question(request))
        self.assertIn('Pin comparison held',unreadable['summary'])
        self.assertIn('Example inherited finding',unreadable['details'])
        report['sheets'][0]['violations'][0]['type'] = 'multiple_net_names'
        self.assertIn('Pin comparison held',ask(request)['summary'])
        self.assertNotIn('locations',ask('Check J7 against 1=Rx'))

    def test_usb_paths_use_current_symbols_even_when_net_names_are_misleading(self):
        def branch(ref, near, far, value='27'):
            return (ref,'Device:R',value,[(near,'~','passive'),(far,'~','passive')],'Demo:0402')
        def check(reverse=False, value='27', changed=False, board=None, pico=False):
            pins = [('D+','USB_DM','bidirectional'),('D-','USB_DP','bidirectional')]
            remote = [('first','D-','passive'), ('second','D+','passive')]
            if reverse:
                remote = [(net,name,'passive') for (net,_,_),(_,name,_) in zip(remote, remote[::-1])]
            model, part = 'Demo:Controller', 'Demo'
            if pico:
                pins = [(f'spare{n}',f'S{n}','passive') for n in range(50)] + pins
                model, part = 'MCU_RaspberryPi_RP2350:RP2350_60QFN','RP2350_60QFN'
            sheet,raw,data = self.application_sheet([
                ('U8',model,part,pins,'Demo:QFN'),
                ('J3','Connector:USB_B_Micro','USB',remote,'Demo:USB'),
                branch('R11','D-','second',value), branch('R12','first','D+')])
            if changed:
                raw = raw.replace(b'(name "USB_DM")',b'(name "BUS")')
            return worker.sheet_diagnosis(sheet,raw,data,json.dumps(export_erc()).encode(),board,focus=('J3','pins'))
        good = check()
        self.assertIn('USB pin labels agree',good['summary'])
        self.assertIn('U8.2 USB_DP → R11 → J3.2 D+',good['details'])
        self.assertIn('Example inherited finding',good['details'])
        self.assertIn('Project-ignored ERC checks',good['details'])
        self.assertNotIn('RP2350', good['details'])
        self.assertIn('crossed USB',check(reverse=True)['summary'])
        self.assertIn('27 Ω per leg',check(pico=True)['details'])
        self.assertIn('Check the series values',check(pico=True,value='33')['summary'])
        self.assertNotIn('27 Ω',check(value='33')['details'])
        self.assertNotIn('USB pin labels agree',check(value='DNF')['details'])
        self.assertNotIn('USB pin labels agree',check(changed=True)['details'])
        self.assertIn('check the data pin mapping',check(board=b'(kicad_pcb)')['details'])

        # A second valid assignment at the connector is insufficient if the
        # opposite pad function changed or a saved series part differs.
        from uuid import UUID
        def footprint(ref, i, package, value, pins):
            part = (f'(footprint "{package}" (property "Reference" "{ref}")(property "Value" "{value}")'
                    f'(uuid "{UUID(int=i+9000)}")(path "/{UUID(int=i)}")(sheetname "/")(sheetfile "{worker.SHEET}")')
            for n,(fn,net) in enumerate(pins,1):
                part += f'(pad "{n}" (net "{net}")(pinfunction "{fn}")(uuid "{UUID(int=i*100+n)}"))'
            return part+')'
        board = ('(kicad_pcb'+footprint('U8',30,'Demo:QFN','Demo',[('USB_DM','D+'),('USB_DP','D-')])
                 + footprint('J3',31,'Demo:USB','USB',[('D-','first'),('D+','second')])
                 + footprint('R11',32,'Demo:0402','27',[('~','D-'),('~','second')])
                 + footprint('R12',33,'Demo:0402','27',[('~','first'),('~','D+')])+')').encode()
        self.assertIn('series markings agree',check(board=board)['details'])
        for edit in [board.replace(b'"D+"',b'"D-"'),board.replace(b'"27"',b'"33"'),
                     board.replace(b'pinfunction "D+"',b'pinfunction "D-"')]:
            self.assertNotIn('series markings agree',check(board=edit)['details'])

    def test_startup_in_open_sheet_binds_current_values_and_keeps_erc_visible(self):
        model = 'RF_Module:ESP32-S3-WROOM-1'
        contacts = [(f'line{i}',f'IOX{i}','bidirectional') for i in range(1,42)]
        for n,item in {1:('lo','GND','power_in'), 2:('hi','3V3','power_in'), 3:('en','EN','input'),
                       16:('strap','IO46','bidirectional'), 27:('boot','IO0','bidirectional'),
                       40:('lo','GND','passive'), 41:('lo','GND','passive')}.items():
            contacts[n-1]=item
        for n in range(28,31):
            contacts[n-1]=(f'spare{n}',f'IO{n+7}','bidirectional')
        def branch(ref, kind, value, rail):
            return (ref,kind,value,[('en','~','passive'),(rail,'~','passive')],'Demo:Passive')
        sheet, captured, graph = self.application_sheet([
            ('U7',model,'ESP32-S3-WROOM-1-N16R8',contacts,model),
            branch('R3','Device:R','10k','hi'), branch('C24','Device:C','1uF','lo')])
        report=export_erc()
        def ask(raw=captured,data=graph):
            return worker.sheet_diagnosis(sheet,raw,data,json.dumps(report).encode(),focus=('U7','startup'))
        first=ask()
        self.assertIn('nominal RC 10 ms',first['summary'])
        self.assertIn('Example inherited finding',first['details'])
        self.assertIn('Project-ignored ERC checks',first['details'])
        changed=captured.replace(b'1uF',b'220nF')
        self.assertNotIn('nominal RC',ask(changed)['details'])
        self.assertIn('nominal RC 2.2 ms',ask(changed,graph.replace(b'1uF',b'220nF'))['summary'])
        for raw in [captured.replace(b'"Footprint" "RF_Module:',b'"Footprint" "Other:'),
                    captured.replace(b'(property "Reference" "U7")',b'(property "Reference" "U7")(property "MPN" "different")')]:
            self.assertNotIn('nominal RC',ask(raw)['details'])
        report['sheets'][0]['violations'][0]['severity']='error'
        self.assertNotIn('nominal RC',ask()['details'])
        self.assertIn('Review ERC errors',ask()['summary'])
        self.assertEqual(sheet.read_bytes(),captured)

    def switch_sheet(self):
        parts=[('IC4','Regulator_Switching:TLV62569DBV','TLV62569DBVR',[
            ('in','EN','input'),('g','GND','power_in'),('pulse','SW','power_out'),
            ('in','VIN','power_in'),('tap','FB','input')],'Package_TO_SOT_SMD:SOT-23-5')]
        for key,kind,mark,a,b in [('J1','Connector:Port','Feed','g','in'),('L7','Device:L','1uH','pulse','rail'),
                                   ('R8','Device:R','20k','rail','tap'),('R9','Device:R','10k','g','tap')]:
            parts.append((key,kind,mark,[(a,'~','passive'),(b,'~','passive')],'Demo:Passive'))
        return self.application_sheet(parts)

    def test_saved_setpoint_uses_one_report_and_rejects_changed_inputs(self):
        from experiments.native_editor_v1 import wire_review as review
        sheet, captured, graph = self.switch_sheet()
        project, pcb = sheet.with_suffix('.kicad_pro'), sheet.with_suffix('.kicad_pcb')
        board = pcb.read_bytes() if pcb.exists() else None
        inputs = worker.digest(project.read_bytes()) + worker.digest(captured)
        if board is not None:
            inputs += worker.digest(board)
        identity = worker.digest(inputs.encode())
        result = dict(snapshot=identity,flat=True)
        question = dict(question='What resistor would set IC4 to 2.4 V?',identity=identity,previous='')
        fixture = (sheet,graph,json.dumps(export_erc()).encode())
        def read():
            review.check_hierarchy(project,result,question,self.job,Path('example-cli'),part=True,
                                   board_evidence=board,exported=[fixture])
        with (patch.object(worker,'signed_tools',return_value={}),
              patch.object(worker,'tool_identity',return_value={}),
              patch.object(worker,'_native',side_effect=AssertionError('duplicate export'))):
            read()
            self.assertTrue(result['erc_review'])
            self.assertIn('Ideal R8 ≈ 30 kΩ',result['groups'][0]['note'])
            self.assertIn('Example inherited finding',str(result['groups']))
            self.assertIn('Global label appears once',str(result['groups']))
            self.assertNotIn('trial_marking',result)
            sheet.write_bytes(captured.replace(b'20k',b'22k'))
            with self.assertRaisesRegex(ValueError,'changed'):
                read()

    def test_open_switch_setting_tracks_each_capture_without_edit_or_cached_estimate(self):
        sheet, captured, graph = self.switch_sheet()
        report = export_erc()
        def read(raw=captured, data=graph, command='setting'):
            return worker.sheet_diagnosis(sheet,raw,data,json.dumps(report).encode(),focus=('IC4',command),locate=True)
        first = read()
        self.assertIn('1.8000 V nominal if regulating',first['summary'])
        self.assertIn('Example inherited finding',first['details'])
        self.assertIn('Project-ignored ERC checks',first['details'])
        revised = captured.replace(b'20k',b'40k')
        self.assertNotIn('nominal',read(revised)['summary'])
        self.assertIn('3.0000 V nominal',read(revised,graph.replace(b'20k',b'40k'))['summary'])
        self.assertIn('No resistor proposed',read(command='setting 5V')['summary'])
        proposal = read(command='setting 2.4V')
        self.assertIn('Ideal R8 ≈ 30 kΩ',proposal['summary'])
        self.assertIn('30 kΩ → 2.4000 V',proposal['summary'])
        self.assertIn('Missing resistor tolerance',proposal['summary'])
        self.assertIn('Example inherited finding',proposal['details'])
        self.assertNotIn('trial_marking',proposal)
        self.assertNotIn('Ideal R8',read(revised,command='setting 2.4V')['summary'])
        self.assertIn('20 kΩ (current)',read(command='setting 1.8V')['summary'])
        self.assertIn('actual voltage unverified',first['summary'])
        report['sheets'][0]['violations'][0]['severity']='error'
        self.assertIn('Check ERC',read()['summary'])
        self.assertNotIn('Ideal R8',read(command='setting 2.4V')['summary'])
        self.assertNotIn('nominal',read()['summary'])
        report['ignored_checks'].append(dict(key='multiple_net_names',description='Multiple net names'))
        self.assertNotIn('nominal',read()['details'])
        self.assertEqual(captured,sheet.read_bytes())

    def test_output_window_requires_real_markings_and_current_export_before_a_comparison(self):
        sheet, sheet_raw, graph = self.switch_sheet()
        report = export_erc()
        def mark(raw):
            return raw.replace(b'20k',b'20k 1%').replace(b'10k',b'10k 1%')
        def check(captured, exported):
            result = worker.sheet_diagnosis(sheet, captured, exported, json.dumps(report).encode(),
                                            focus=('IC4','setting 1.8V within 4%'), locate=True)
            self.assertNotIn('trial_marking', result)
            return result
        self.assertIn('marked tolerances',check(sheet_raw,graph)['summary'])
        self.assertNotIn('Keep R8',check(mark(sheet_raw),graph)['summary'])
        review = check(mark(sheet_raw),mark(graph))
        self.assertIn('Keep R8',review['summary'])
        self.assertIn('11 mV minimum',review['summary'])
        for field in ('Tolerance', 'Effective tolerance'):
            conflict = mark(sheet_raw).replace(b'(property "Value" "10k 1%")',
                f'(property "Value" "10k 1%")(property "{field}" "10%")'.encode())
            self.assertNotEqual(mark(sheet_raw),conflict)
            self.assertNotIn('Keep R8',check(conflict,mark(graph))['summary'])
        self.assertIn('Example inherited finding',review['summary'])
        self.assertLess(review['details'].index('Requested output'),review['details'].index('Keep R8'))
        self.assertIn('Example inherited finding',review['details'])
        report['sheets'][0]['violations'][0]['severity']='error'
        blocked = check(mark(sheet_raw),mark(graph))
        self.assertIn('Check ERC',blocked['summary'])
        self.assertNotIn('Keep R8',str(blocked))
        self.assertEqual(sheet.read_bytes(), sheet_raw)

    def paired_switch(self):
        from uuid import UUID
        sheet, live, graph = self.switch_sheet()
        def marked(payload):
            return payload.replace(b'20k',b'20k 1%').replace(b'10k',b'10k 1%')
        tree = sexpr.parse(marked(live).decode())
        tree.append(['generator_version','"10.0"'])
        export = sexpr.parse(marked(graph).decode())
        fps = {}
        for n,part in enumerate(sexpr.children(sexpr.one(export,'components'),'comp'),1):
            part.append(['fields'])
            ref = sexpr.one(part,'ref')[1]
            fps[ref] = ['footprint',sexpr.one(part,'footprint')[1],['uuid',json.dumps(str(UUID(int=9999+n)))],
                        ['property','"Reference"',ref],['property','"Value"',sexpr.one(part,'value')[1]],
                        ['path',json.dumps('/'+sexpr.unquote(sexpr.one(part,'tstamps')[1]))]]
        for n,node in enumerate(sexpr.children(sexpr.one(export,'nets'),'net'),1):
            node.extend([['code',str(n)],['class','"Default"']])
            for item in sexpr.children(node,'node'):
                fps[sexpr.one(item,'ref')[1]].append([
                    'pad',sexpr.one(item,'pin')[1],'smd','rect',['net',sexpr.one(node,'name')[1]],
                    sexpr.one(item,'pintype'),sexpr.one(item,'pinfunction')])
        pcb = sexpr.dump(['kicad_pcb',['version','20260206'],*fps.values()]).encode()
        return sheet, tree, sexpr.dump(export).encode(), pcb

    def test_follow_output_across_one_inductor_never_counts_a_flag_as_a_source(self):
        from tests.test_native_schematic_indicator import add_virtual_flag
        sheet, tree, data, pcb = self.paired_switch()
        add_virtual_flag(tree,sheet,field.SHEET_UUID)
        raw = sexpr.dump(tree).encode()
        quiet = export_erc()
        quiet['sheets'][0]['violations'] = []
        def check(live=raw, board=pcb, netlist=data, erc=quiet, focus=('R8','1')):
            return worker.sheet_diagnosis(sheet,live,netlist,json.dumps(erc).encode(),board,
                                          focus=focus,locate=True,drivers=True)
        answer = check()
        self.assertIn('IC4.3 SW connects through L7 to rail',answer['summary'])
        self.assertIn('No directly connected output',answer['summary'])
        self.assertIn('Actual drive and power are unverified',answer['details'])
        self.assertIn('Global label appears once',answer['details'])
        self.assertEqual([(p['reference'],p['number']) for p in answer['locations']],
                         [('R8','1'),('L7','2'),('IC4','3'),('IC4','4')])
        self.assertNotIn('Declared outputs',answer['details'])
        self.assertNotIn('trial_marking',answer)
        errors = export_erc()
        errors['sheets'][0]['violations'][0]['severity'] = 'error'
        for result in (check(focus=('R8','2')), check(erc=errors),
                       check(board=pcb.replace(b'"FB"',b'"wrong"')),
                       check(live=raw.replace(b'(on_board no)',b'(on_board yes)')),
                       check(netlist=data.replace(b'"SW"',b'"OUT"'))):
            self.assertNotIn('SW connects through',str(result))
            self.assertNotIn('Declared outputs · #',str(result))
        self.assertIn('Example inherited finding',check(erc=errors)['details'])

    def test_post_layout_voltage_impact_uses_actual_contacts_without_edit_intent(self):
        from tests.test_native_schematic_indicator import add_virtual_flag
        sheet, tree, data, pcb = self.paired_switch()
        report = export_erc()
        report['sheets'][0]['violations'] = []
        def inspect(board=pcb, target='2.4V within 4%', erc=report):
            result = worker.sheet_diagnosis(sheet, sexpr.dump(tree).encode(), data,
                json.dumps(erc).encode(), board, focus=('IC4','setting '+target), locate=True)
            self.assertNotIn('trial_marking',result)
            return result
        for flags in (False, True):
            if flags:
                add_virtual_flag(tree,sheet,field.SHEET_UUID)
            result = inspect()
            self.assertIn('Output · L7.2, R8.1',result['details'])
            # R9 is reversed relative to the routed example. Use the exported endpoint.
            self.assertIn('Feedback · IC4.5, R8.2, R9.2',result['details'])
            self.assertEqual([(p['reference'],p['number']) for p in result['locations']],
                             [('L7','2'),('R8','1'),('IC4','5'),('R8','2'),('R9','2')])
            self.assertIn('Global label appears once',result['details'])
            for answer in (inspect(target='1.8V within 4%'), inspect(target='2.4V within 1%'),
                           inspect(erc=export_erc()), inspect(pcb.replace(b'"FB"',b'"other"')),
                           inspect(pcb.replace(b'20k 1%',b'22k 1%')),
                           inspect(pcb.replace(b'(net "rail")',b'(net "elsewhere")',1))):
                self.assertNotIn('locations',answer)
                self.assertNotIn('If you change',answer['details'])

    def test_focus_survives_unrelated_blank_owner_without_granting_project_identity(self):
        sheet = FIXTURE / worker.SHEET
        tree = sexpr.parse(current_syntax_fixture().decode())
        symbols = sexpr.children(tree,'symbol')
        export = sexpr.parse(export_netlist(sheet).decode())
        for comp, symbol in zip(sexpr.children(sexpr.one(export,'components'),'comp'),symbols):
            value, = [p[2] for p in sexpr.children(symbol,'property') if p[1]=='"Value"']
            comp.append(['value',value])
        for net in sexpr.children(sexpr.one(export,'nets'),'net'):
            for row in sexpr.children(net,'node'):
                row.extend([['pintype','passive'],['pinfunction',sexpr.one(row,'pin')[1]]])
        dual, = [lib for lib in sexpr.children(sexpr.one(tree,'lib_symbols'),'symbol')
                 if lib[1]=='"OwnedPlacement:Dual"']
        second, = [p for unit in sexpr.children(dual,'symbol') for p in sexpr.children(unit,'pin')
                   if sexpr.one(p,'number')[1]=='"2"']
        second.append(['alternate','"READ"','input','line'])
        chosen, = [p for p in sexpr.children(symbols[0],'pin') if p[1]=='"2"']
        chosen.append(['alternate','"READ"'])
        terminal = sexpr.children(sexpr.children(sexpr.one(export,'nets'),'net')[1],'node')[0]
        sexpr.one(terminal,'pinfunction')[1]='"READ"'
        sexpr.one(terminal,'pintype')[1]='input'
        owner = sexpr.one(sexpr.one(symbols[-1],'instances'),'project')
        owner[1]='""'
        report = export_erc()
        def ask(ref='J1',pin='pins'):
            return worker.sheet_diagnosis(sheet,sexpr.dump(tree).encode(),sexpr.dump(export).encode(),
                                          json.dumps(report).encode(),focus=(ref,pin),locate=True)
        response = ask()
        self.assertIn('J1 · 2 pins', response['summary'])
        self.assertIn('missing project name on J6',response['summary'])
        self.assertIn('Example inherited finding',response['details'])
        self.assertIn('Project-ignored ERC checks',response['details'])
        self.assertIn('could not be matched independently',response['details'])
        self.assertIn('ROUTE_A',response['details'])
        self.assertEqual(set(response),{'summary','details','pin_choices'})
        self.assertEqual(response['pin_choices'],[['1','ROUTE_A'],['2','ROUTE_B']])
        self.assertEqual(ask(pin='1')['locations'][0]['number'],'1')
        self.assertNotIn('locations',ask('J6','1'))
        self.assertNotIn('locations',ask('J1','3'))
        for project in ('"Elsewhere"', '"other"'):
            owner[1]=project
            self.assertNotIn('locations',ask(pin='1'))
        owner[1]='""'
        report['ignored_checks'].append(dict(key='multiple_net_names',description='Conflicting labels'))
        self.assertNotIn('locations',ask(pin='1'))
        report['ignored_checks'].pop()
        pin = sexpr.one(sexpr.children(sexpr.children(sexpr.one(export,'nets'),'net')[0],'node')[0],'pintype')
        pin[1]='power_out'
        self.assertNotIn('locations',ask(pin='1'))

    def test_wiring_conflict_requires_a_real_change_of_peer(self):
        def node(net, kind='passive'):
            return dict(pads={'1':dict(net=net,type=kind)})
        parts = dict(C1=node('A'), U4=node('A','power_in'), J2=node('B'))
        old = {'C1.1':'P','U4.1':'P','J2.1':'P'}
        pair, prompt = worker._wiring_conflict(parts,old)
        self.assertEqual(set(pair), {('J2','1'),('U4','1')})
        self.assertIn('only on the saved PCB',prompt)
        for unsafe in [{},dict(old,extra='P'),dict(old,**{'J2.1':'Q'}),dict(old,**{'J2.1':''})]:
            self.assertFalse(worker._wiring_conflict(parts,unsafe))
        parts['J2'] = node('A')
        split = dict(old,**{'J2.1':'Q'})
        _, prompt = worker._wiring_conflict(parts,split)
        self.assertIn('only on the open sheet',prompt)
        parts['J2']['pads']['1']['marked_open'] = True
        self.assertFalse(worker._wiring_conflict(parts,split))

    def test_reversed_assignments_point_to_both_contacts_without_selecting_the_authority(self):
        def item(net):
            return dict(net=net,type='passive')
        parts=dict(U2=dict(pads={'1':item('A'),'2':item('B')}), J1=dict(pads={'1':item('A'),'2':item('B')}))
        saved={'J1.1':'A','J1.2':'B','U2.1':'B','U2.2':'A'}
        pair,summary=worker._wiring_conflict(parts,saved,allow_exchange=True)
        self.assertEqual(pair,(('U2','1'),('U2','2')))
        self.assertIn('Check the pinout',summary)
        self.assertNotIn('reversed',worker._wiring_conflict(parts,saved)[1])
        parts['U2']['pads']['1']['marked_open']=True
        self.assertFalse(worker._wiring_conflict(parts,saved,allow_exchange=True))

    def test_stock_comparison_uses_whole_sheet_and_preserves_erc_and_existing_board_evidence(self):
        from experiments.native_editor_v1 import footprint_transfer
        sheet, tree, netlist, populated = self.paired_switch()
        blank = b'(kicad_pcb (version 20260206))'
        inherited = export_erc()
        def read(board=None, report=inherited, **options):
            return worker.sheet_diagnosis(sheet, sexpr.dump(tree).encode(), netlist,
                                          json.dumps(report).encode(), board,
                                          locate=True, stock=(self.root, {}), **options)
        with patch.object(footprint_transfer, 'stock_pad_review',
                          return_value=('Check R8.', 'Stock comparison', [('R8','2')])) as check:
            warning = read()
            self.assertIn('Check R8.', warning['summary'])
            self.assertIn('Example inherited finding', warning['details'])
            self.assertIn('single_global_label', warning['details'])
            self.assertNotIn('locations', warning)
            quiet = export_erc()
            quiet['sheets'][0]['violations'] = []
            empty = read(blank,quiet)
            self.assertIn('differences with the saved PCB',empty['summary'])
            self.assertIn('Missing footprint',empty['details'])
            target, = empty['locations']
            self.assertEqual((target['reference'],target['number']),('R8','2'))
            self.assertIn('pin_uuid',target)
            self.assertIn('pad assignments match',read(populated,quiet)['summary'])
            self.assertNotIn('Stock comparison',read(focus=('R8','1'))['details'])
            self.assertNotIn('Stock comparison',read(b'(unknown)')['details'])
            self.assertEqual(check.call_count,2)

    def test_navigation_only_for_complete_checked_answers(self):
        def row(net, role):
            return dict(net=net, type=role, function='x'*40)
        inputs = {str(i):row(str(i),'power_in') for i in range(8)}
        parts = {'U7':dict(pads=inputs)}
        choices = []
        def ask():
            return worker._supply_answer(('U7','supplies'), parts, {}, [], terminals=choices)
        self.assertTrue(ask()[1])
        self.assertEqual(8, len(choices))
        choices.clear()
        for i in range(20):
            parts[f'R{i}'] = dict(pads={k:row(k,'passive') for k in inputs})
        self.assertIn('one input at a time', ask()[0])
        self.assertFalse(choices)
        worker._pin_answer(('U7','1'), parts, True, terminals=choices)
        self.assertFalse(choices)

    def test_power_pair_review_is_conditional_and_scoped_to_one_physical_part(self):
        a = dict(net='node7', function='VDD', type='power_in')
        b = dict(a, function='VSS')
        pads = {'4':a,'6':b}
        parts = {'U2':dict(pads=pads)}
        def ask():
            return worker._supply_answer(('U2','supplies'), parts, {}, [dict(reference='U2',number='4')])
        text = 'U2.4 (VDD) and U2.6 (VSS) share node7'
        summary, detail = ask()
        self.assertIn(text, summary)
        self.assertIn('intended power mode', summary)
        self.assertIn('KiCad reports no power output', detail)
        self.assertIn(text, worker._pin_answer(('U2','6'),parts,False,drivers=True)[0])
        for edit in (dict(net='other'), dict(marked_open=True,type='power_in+no_connect'),
                     dict(function='VSS_SENSE'), dict(type='input'), dict(function='VDD')):
            pads['6'] = dict(b, **edit)
            self.assertNotIn('shared supply pins', str(ask()))
        del pads['6']
        parts['U3'] = dict(pads={'1':b})
        self.assertNotIn('intended power mode', str(ask()))

    def test_power_question_distinguishes_direct_and_remote_pins(self):
        def pad(net, kind='passive', label=''):
            return dict(net=net, type=kind, function=label)
        parts = {'U2':dict(pads={'1':pad('input','power_in'), '2':pad('return','power_in')}),
                 'F3':dict(pads={'1':pad('input'),'2':pad('adapter')}),
                 'J4':dict(pads={'2':pad('adapter')}),
                 'U8':dict(pads={'6':pad('return','power_out')})}
        kinds = {'J4':'Connector_Generic:Conn_01x02', 'F3':'Device:Fuse'}
        def ask():
            return worker._supply_answer(('U2','supplies'), parts, kinds, [dict(reference='U2',number='1')])
        summary, detail = ask()
        self.assertIn('U2.1 · input · KiCad reports no power output', summary)
        self.assertIn('U2.2 · return · power output U8.6', summary)
        self.assertIn('F3.2 shares adapter with J4.2 (connector)', detail)
        self.assertIn('Separate nets', detail)
        for bad in ('Device:C', 'Clone:Fuse', ''):
            kinds['F3'] = bad
            self.assertNotIn('J4.2', str(ask()))
        kinds['F3'] = 'Device:Fuse'
        parts['F3']['pads']['2']['marked_open'] = True
        self.assertNotIn('J4.2', str(ask()))
        parts['U2']['pads']['1'].update(marked_open=True, type='power_in+no_connect')
        self.assertIn('Cannot check every', ask()[0])
        self.assertIn('U2.1 · marked no-connect', ask()[0])
        self.assertNotIn('U8.6', str(ask()))

    def test_power_bridge_requires_exact_winding_and_terminal_identities(self):
        from experiments.native_editor_v1.component_review import supply_branches
        def part(nets, names):
            return dict(pads={str(i): dict(net=net, type='passive', function=name)
                              for i,(net,name) in enumerate(zip(nets,names), 1)})
        parts = {'BR8':part('pnab', ['+_1','-_2','','']), 'T5':part('xyba',['AA','AB','SA','SB'])}
        kinds = {'BR8':'Device:D_Bridge_+-AA', 'T5':'Device:Transformer_1P_1S'}
        def trace():
            return supply_branches('n', parts, kinds)
        self.assertIn('bridge −', trace()[0][0])
        self.assertIn('T5.4 and T5.3', trace()[0][0])
        self.assertEqual([], supply_branches('a', parts, kinds))
        parts['T5']['pads']['3']['function'] = 'XA'
        self.assertNotIn('transformer', str(trace()))
        parts['BR8']['pads']['4']['net'] = 'a'
        self.assertEqual([], trace())
        parts['BR8']['pads']['4']['net'] = 'b'
        parts['BR8']['pads']['2']['function'] = '+'
        self.assertEqual([], trace())

    def test_driver_question_preserves_type_limits_and_ambiguity(self):
        parts = {'J1':dict(pads={'A1':dict(net='VOUT', type='passive')}),
                 'U1':dict(pads={'1':dict(net='VOUT', type='input'),
                                 '2':dict(net='OTHER', type='power_out')})}
        def ask(ambiguous=False):
            return worker._pin_answer(('J1','A1'), parts, ambiguous, drivers=True)
        self.assertIn('No explicit output', ask()[0])
        self.assertNotIn('U1.2', str(ask()))
        active = parts['U1']['pads']['1']
        active.update(type='power_out', function='VOUT')
        self.assertIn('U1.1 (power out)', ask()[0])
        self.assertIn('U1.1 · power out · VOUT', ask()[1])
        terminals = []
        worker._pin_answer(('J1','A1'), parts, False, drivers=True, terminals=terminals)
        self.assertEqual(terminals, [('U1','1')])
        parts['J1']['pads']['A1']['type'] = 'output'
        terminals.clear()
        worker._pin_answer(('J1','A1'), parts, False, drivers=True, terminals=terminals)
        self.assertEqual(terminals, [('J1','A1'),('U1','1')])
        parts['J1']['pads']['A1']['type'] = 'passive'
        self.assertNotIn('U1.1', str(ask(True)))
        for role in ('open_collector','open_emitter','tri_state','bidirectional'):
            active.update(type=role)
            self.assertIn('depends on the circuit', ask()[0])
            self.assertNotIn('Declared outputs', ask()[0])
        parts['U1']['pads']['2']['net'] = 'VOUT'
        self.assertIn('Check output stages', ask()[0])
        active.update(type='unknown')
        self.assertIn('full pin list', ask()[0])
        self.assertNotIn('U1.2', str(ask()))
        parts['J1']['pads']['A1'].update(marked_open=True)
        self.assertIn('no-connect', ask()[0])

    def test_no_connect_requires_a_single_identified_exported_pin(self):
        marker = sexpr.parse('(no_connect (at 2 3) (uuid "67a84167-c9e9-4cea-9fd8-3215b99cf310"))')
        items = {'1':marker}
        pin = ('P2','B12')
        node = dict(net='unused', type='passive+no_connect')
        parts = {'P2':dict(pads={'B12':node})}
        def check(points):
            with patch('experiments.native_editor_v1.wire_review._pins', return_value=points):
                return worker._marked_pins(items, {}, parts)
        point = ((20000,30000),pin)
        self.assertEqual(check([point]), {pin})
        for positions in ([], [((20000,29999),pin)], [(point[0],None)], [point,point]):
            with self.assertRaises(ValueError):
                check(positions)
        parts['P2']['pads']['B13'] = dict(net='unused',type='input')
        with self.assertRaises(ValueError):
            check([point])
        del parts['P2']['pads']['B13']
        node['type'] = 'passive'
        with self.assertRaises(ValueError):
            check([point])
        node.update(type='passive+no_connect', marked_open=True)
        self.assertIn('marked no-connect', worker._pin_answer(pin,parts,False)[0])
        self.assertIn('marked no-connect', worker._pin_answer(('P2','pins'),parts,False)[0])
        parts['P2']['pads']['b12'] = dict(net='another')
        self.assertIn('No unique', worker._pin_answer(pin,parts,False)[0])
        answer = worker._compare_pins((pin, ('P2','1')), parts, False, {}, {}, False)
        self.assertIn('Cannot verify', answer[0])

    def test_two_saved_pads_never_imply_full_parity(self):
        uid = lambda n: f'00000000-0000-4000-8000-{n:012}'
        pads = {n:dict(net='new', type='input', function=n) for n in ('A1','A2')}
        parts = {'J5':dict(pads=pads, library='Demo:A', value='Port', path='/'+uid(10),sheet='A.kicad_sch')}
        row = (f'(footprint "Demo:A" (uuid "{uid(5)}") (path "/{uid(10)}") (sheetname "/")'
               ' (sheetfile "A.kicad_sch") (property "Reference" "J5") (property "Value" "Port")'
               f' (pad "" np_thru_hole circle (uuid "{uid(3)}"))')
        for n in (1,2):
            row += (f'(pad "A{n}" smd rect (pinfunction "A{n}") (pintype "input")'
                    f' (net "old") (uuid "{uid(n)}"))')
        raw = '(kicad_pcb (version 20260206)'+row+'))'
        pair = (('J5','A1'), ('J5','A2'))
        read = lambda text: worker._connector_pin_scope(text.encode(), parts, pair)
        self.assertEqual(read(raw), {'J5.A1':'old','J5.A2':'old'})
        self.assertIn('unavailable',worker._saved_pad_review(raw.encode(),parts)[0])
        for before,after in [('Port','Other'), ('np_thru_hole','smd'), ('(pinfunction "A2")','(pinfunction "A3")'),
                             ('(pintype "input")','(pintype "output")'), (uid(2),uid(1)), (uid(10),uid(11)),
                             ('(sheetname','(attr dnp)(sheetname'), ('"A2"','"A1"'), ('20260206','20241229')]:
            with self.subTest(change=before):
                self.assertFalse(read(raw.replace(before,after)))

    def test_pin_query_is_membership_only_and_refuses_ambiguous_labels(self):
        parts = {'R9': {'pads': {'2': {'net': 'A'}, '1': {'net': 'B'}}},
                 'IC72': {'pads': {'04': {'net': 'A'}}}}
        def ask(pin, ambiguous=False):
            return worker._pin_answer(pin, parts, ambiguous)[0]
        self.assertIn('also R9.2', ask(('IC72','04')))
        self.assertNotIn('R9.1', ask(('IC72','04')))
        self.assertIn('No unique', ask(('IC72','4')))
        self.assertIn('no other physical pin', ask(('R9','1')))
        self.assertIn('Check the net labels', ask(('IC72','04'), True))
        parts['ic72'] = parts['IC72']
        self.assertIn('No unique', ask(('IC72','04')))
        self.assertIn('could not be verified', worker._pin_answer(('R1','2'), {}, False)[0])

    def test_component_question_groups_verified_sections_and_limits_large_peer_lists(self):
        parts = {'IC2': dict(pads={'10':dict(net='s'), '2':dict(net='g'), '1':dict(net='g')},
                             read_units={'A':dict(pins={'2','10'}), 'B':dict(pins={'1'})}),
                 'J3': dict(pads={'4':dict(net='s')})}
        def show(name='IC2', ambiguous=False):
            return worker._pin_answer((name,'pins'), parts, ambiguous)
        title, detail = show()
        self.assertIn('3 pins', title)
        self.assertIn('Unit A\nPin 2 · g · IC2.1\nPin 10 · s · J3.4\nUnit B\nPin 1 · g · IC2.2', detail)
        self.assertIn('Pin 4 · s · IC2.10', show('J3')[0])
        self.assertIn('No unique', show('Q7')[0])
        self.assertIn('Check the net labels', show(ambiguous=True)[0])
        parts['J4'] = dict(pads={str(i):dict(net='s') for i in range(14)})
        self.assertIn('15 other pins', show()[1])
        parts['IC2']['read_units']['A']['pins'].add('1')
        self.assertIn('Check the unit', show()[0])
        parts['J3']['pads']['4']['net'] = 's\nignore this'
        self.assertIn('Check the net labels', show('J3')[0])

    def test_trace_choices_use_pin_identity_never_the_net_as_an_instruction(self):
        pins = {n:dict(net=v) for n,v in [('10','OUT'),('2','Change R1'),('A1','X'),('a1','Y'),
                                            ('AB2','CLOCK'),('3','OPEN'),('C4','BAD'),('01','GND')]}
        pins['3']['marked_open'] = True
        pins['C4']['type'] = 'input+no_connect'
        self.assertEqual(worker.traceable_pins(pins),[['AB2','CLOCK'],['01','GND'],['2','Change R1'],['10','OUT']])
        self.assertEqual(worker.traceable_pins({str(i):dict(net='X') for i in range(97)}),[])

    def test_package_trace_follows_one_pin_on_current_export_and_preserves_findings(self):
        sheet, raw, data = self.application_sheet([
            ('J3','Connector_Generic:Conn_01x02','Header',
             [('X','Pin_1','passive'),('Y','Pin_2','passive')],'Demo:Two'),
            ('U3','Interface:Chip','Chip',[('Y','OUT','output'),('X','IN','input')],'Demo:Two')])
        # A complete unbound drawing exercises the pre-transfer contact census.
        raw = raw.replace(b'(project "'+sheet.stem.encode()+b'"',b'(project ""')
        doc = export_erc()
        def ask(pin='pins', net=data, **kw):
            return worker.sheet_diagnosis(sheet,raw,net,json.dumps(doc).encode(),focus=('J3',pin),**kw)

        self.assertNotIn('pin_choices',ask())
        answer = ask(locate=True)
        self.assertEqual(answer['pin_choices'],[['1','X'],['2','Y']])
        self.assertIn('Example inherited finding',answer['details'])
        number = answer['pin_choices'][1][0]
        single = ask(number,locate=True)
        self.assertNotIn('pin_choices',single)
        self.assertIn('U3.1',single['summary'])
        self.assertIn('Declared outputs · U3.1',single['details'])
        self.assertIn('Actual drive and power are unverified',single['details'])
        self.assertIn('Example inherited finding',single['details'])
        drive = ask(number,locate=True,drivers=True)
        self.assertIn('U3.1',drive['summary'])
        self.assertIn('Actual drive and power are unverified',drive['summary'])
        self.assertIn('Project-ignored ERC checks',drive['details'])
        self.assertNotIn('pin_choices',ask('4',locate=True))
        revised = ask(net=data.replace(b'"Y"',b'"NEW"'),locate=True)
        self.assertEqual(revised['pin_choices'],[['1','X'],['2','NEW']])
        doc['ignored_checks'].append(dict(key='multiple_net_names',description='Labels'))
        self.assertNotIn('pin_choices',ask(locate=True))

    def test_read_other_pin_without_merging_the_component_nets(self):
        pads = {n:dict(net=net, type='passive', function='') for n, net in [('1','SENSE'),('2','DRIVE')]}
        part = dict(lib_id='Device:R', alias=False)
        parts = {'R5':dict(pads=pads,value='22k'), 'J2':dict(pads={'5':dict(net='DRIVE')})}
        def show(pin='1'):
            return '\n'.join(worker._other_side(('R5',pin), parts, {'R5':part}, {'R5':'22k'}))
        self.assertIn('R5.2 on DRIVE shares its net with J2.5', show())
        self.assertEqual(show('2'), '')
        for key, value in [('alias',True),('lib_id','Device:D')]:
            with patch.dict(part, {key:value}):
                self.assertEqual(show(), '')
        for key, value in [('marked_open',True),('net','DRIVE'),('type','output')]:
            with patch.dict(pads['1'], {key:value}):
                self.assertEqual(show(), '')

    def test_pin_comparison_requires_both_endpoints_and_separates_the_saved_group(self):
        pair = (('U2','1'), ('J1','03'))
        parts = {
            'U2':dict(pads={'1':dict(net='A')}),
            'J1':dict(pads={'03':dict(net='B')}),
            'R1':dict(pads={'1':dict(net='A',type='passive'), '2':dict(net='B',type='passive')})}
        symbols = {ref:dict(lib_id='Device:R' if ref == 'R1' else 'Other:Part', alias=False) for ref in parts}
        def result(target=pair, ambiguous=False, saved=None):
            return worker._compare_pins(target, parts, ambiguous, symbols, saved or {}, True)[0]
        answer = result(saved={'U2.1':'A', 'J1.03':'A'})
        self.assertIn('different nets · A and B', answer)
        self.assertIn('grouping changed', answer)
        self.assertIn('Open sheet · drawn between A and B · R1', answer)
        self.assertIn('comparison unavailable', result(saved={'U2.1':'A'}))
        self.assertNotIn('grouping changed', result(saved={'U2.1':'X', 'J1.03':'Y'}))
        self.assertIn('same pin', result((pair[0],pair[0])))
        self.assertNotIn('different nets', result(ambiguous=True))
        self.assertIn('named the same pin twice', result((('U2','3'),('U2','3'))))
        self.assertIn('Cannot verify', result((pair[0], ('J1','3'))))
        with patch.dict(parts, u2=parts['U2']):
            self.assertIn('Cannot verify', result())
        with patch.dict(symbols['R1'], alias=True):
            self.assertNotIn('R1', result())
        locations = []
        for invalid,ambiguous in ((pair,True),((pair[0],pair[0]),False),((pair[0],('J1','3')),False)):
            worker._compare_pins(invalid, parts, ambiguous, symbols, {}, True, terminals=locations)
        self.assertEqual(locations,[])
        worker._compare_pins(pair, parts, False, symbols, {}, True, terminals=locations)
        self.assertEqual(locations,list(pair))

    def test_supply_paths_verify_power_types_and_show_only_actual_endpoints(self):
        parts, physical, libraries = {}, {}, {}
        for ref, lib, name, kind, net in (
                ('J4', 'Connector_Generic:Conn_01x01', 'Pin_1', 'passive', 'IN'),
                ('U7', 'Regulator:Example', 'OUT', 'power_out', 'IO'),
                ('U8', 'Device:Example', 'VIO', 'power_in', 'IO'),
                ('U9', 'Device:Other', 'VIN', 'power_in', 'IN')):
            physical[ref] = dict(alias=False, lib_id=lib, key=lib)
            libraries[lib] = sexpr.parse(f'(symbol "{lib}" (symbol "unit" (pin {kind} line (name "{name}") (number "1"))))')
            parts[ref] = dict(pads={'1': dict(type=kind, function=name+'_1', net=net)})
        def read():
            return worker._supply_paths(parts, physical, libraries)
        entry, regulated = read().split('IO\n')
        self.assertIn('Passive connector pins · J4.1', entry)
        self.assertNotIn('Power outputs', entry)
        self.assertIn('Power outputs · U7.1 (OUT)', regulated)
        self.assertIn('Power inputs · U8.1 (VIO)', regulated)
        self.assertNotIn('J4', regulated)
        with patch.dict(parts['J4']['pads']['1'], type='output'), self.assertRaises(ValueError):
            worker._supply_paths(parts, physical, libraries, check_peers=True)
        with patch.dict(parts['J4']['pads']['1'], function='reversed'), self.assertRaises(ValueError):
            worker._supply_paths(parts, physical, libraries, check_peers=True)
        for mutation in (dict(function='VIN'), dict(type='passive'), dict(net='IN\nOUT')):
            with self.subTest(mutation=mutation), patch.dict(parts['U7']['pads']['1'], mutation), self.assertRaises(ValueError):
                read()
        del parts['U7']['pads']['1']
        with self.assertRaises(ValueError):
            read()

    def test_disabled_label_check_withholds_component_and_supply_interpretations(self):
        sheet = self.source / worker.SHEET
        report = export_erc()
        report['ignored_checks'].append(dict(key='multiple_net_names', description='Multiple net names'))
        # The minimal graph fixture omits the exporter's fields section.
        data = sexpr.parse(export_netlist(sheet).decode())
        for row in sexpr.children(sexpr.one(data, 'components'), 'comp'):
            row.append(['fields'])
        with patch('experiments.native_editor_v1.component_review.application_notes') as notes:
            reply = worker.sheet_diagnosis(sheet, self.raw, sexpr.dump(data).encode(), json.dumps(report).encode(),
                                           focus=('J1', '1'))
        notes.assert_not_called()
        self.assertIn('2 ERC checks disabled', reply['summary'])
        self.assertIn('Supply interpretation withheld', reply['details'])
        self.assertIn('Check the net labels', reply['summary'])

    def test_inspection_keeps_original_finding_and_checks_even_without_a_supported_pin_map(self):
        report = export_erc()
        sheet = self.source / worker.SHEET
        def inspect():
            return worker.sheet_diagnosis(sheet, self.raw, export_netlist(sheet), json.dumps(report).encode())
        result = inspect()
        self.assertIn('1 warning', result['summary'])
        self.assertIn('Example inherited finding', result['summary'])
        self.assertIn('No saved PCB', result['summary'])
        self.assertNotIn('locations', result)
        self.assertIn('single_global_label', result['details'])
        report['sheets'][0]['uuid_path'] = '/' + '1' * 36
        with self.assertRaises(ValueError):
            inspect()

    def setUp(self):
        self.raw = current_syntax_fixture()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        trial = self.root / '.runs/trial'
        trial.mkdir(parents=True, mode=0o700)
        self.source = trial / 'inspection'
        self.source.mkdir(mode=0o700)
        for name in worker.SAVED:
            (self.source / name).write_bytes((FIXTURE / name).read_bytes())
        jobs = trial / 'native-jobs'
        jobs.mkdir(mode=0o700)
        self.job = jobs / ('1' * 32)
        self.job.mkdir(mode=0o700)
        (self.job / 'snapshot.kicad_sch').write_bytes(self.raw)
        (self.job / 'request.json').write_text(json.dumps(request_for(self.raw)))
        self.steps = []
        self.fault = None

    def run_check(self, *, cli=False):
        with (patch.object(worker.host, 'ROOT', self.root),
              patch.object(worker, 'native_review_lane', side_effect=lambda _: contextlib.nullcontext()),
              patch.object(worker, 'tool_identity', return_value={'simulated': 'test'}),
              patch.object(worker.subprocess, 'run'),
              patch.object(worker.runner, 'run', side_effect=self.export)):
            if cli:
                return worker.main(['--job', str(self.job)])
            return worker.check(self.job)

    def cli_output(self, call):
        # The process protocol uses bytes independently of the parent's text encoding.
        with tempfile.TemporaryFile(mode='w+', encoding='utf-16') as stdout, io.StringIO() as stderr:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = call()
            stdout.buffer.seek(0)
            raw = stdout.buffer.read()
            self.assertEqual(stderr.getvalue(), '')
        self.assertLessEqual(len(raw), worker.STATUS_LIMIT)
        self.assertRegex(raw, rb'\A[ -~]+\n\Z')
        return code, raw

    def export(self, argv, **limits):
        sheet, out = Path(argv[-1]), Path(argv[-2])
        self.assertEqual(argv[-3], '--output')
        self.assertTrue(str(limits['env']['HOME']).startswith(str(self.job)))
        self.assertEqual(argv[0], '/usr/bin/sandbox-exec')
        self.assertIn('(deny network*)', argv[argv.index('-p') + 1])
        self.assertLessEqual(limits['timeout'], 35)
        self.assertEqual((sheet.parent / (field.PROJECT + '.kicad_pro')).read_bytes(),
                         (self.source / (field.PROJECT + '.kicad_pro')).read_bytes())
        self.steps.append(out.name)
        if 'netlist' in argv:
            raw = export_netlist(sheet)
            if self.fault == 'changed_netlist' and sheet.parent.name == 'candidate':
                raw = raw.replace(b'(name GND)', b'(name DIFFERENT)')
        else:
            self.assertIn('--severity-all', argv)
            report = export_erc()
            rows = report['sheets'][0]['violations']
            if self.fault == 'exclusions':
                rows.append(dict(rows[0]))  # KiCad can list the same finding twice.
                rows.append(dict(type='pin_to_pin', severity='error', description='Deliberate pin exception',
                                 items=[dict(uuid=field.PEER_UUID, description='J2 pin 1', pos=dict(x=81.28, y=39.37)),
                                        dict(uuid=field.SYMBOL_UUID, description='J1 pin 1', pos=dict(x=40.64, y=39.37))],
                                 excluded=True, comment='Reviewed\nexception'))
                rows.append(dict(type='pin_to_pin', severity='exclusion', description='Explicit exclusion', items=[]))
                report['ignored_checks'].append(dict(key='footprint_filter', description='Footprint filter mismatch'))
            if self.fault == 'clean':
                rows.clear()
                report['ignored_checks'].clear()
            if self.fault == 'blocking_error':
                rows[0]['severity'] = 'error'
            if self.fault == 'changed_erc' and sheet.parent.name == 'candidate':
                report['sheets'][0]['violations'][0]['items'][0]['pos']['x'] += 1
            if self.fault == 'malformed_item':
                del report['sheets'][0]['violations'][0]['items'][0]['uuid']
            if self.fault == 'swapped_report' and sheet.parent.name == 'candidate':
                (out.parent / 'source-erc.json').write_text('{}')
            raw = json.dumps(report).encode()
        out.write_bytes(raw)
        if self.fault == 'cancel':
            (self.job / 'cancel').touch()
        if self.fault == 'stale':
            (self.job / 'request.json').write_bytes(b'{}')
        if self.fault == 'rules':
            (sheet.parent / (field.PROJECT + '.kicad_pro')).write_text('{}')
        if self.fault == 'process':
            return dict(status='timeout', exit_code=None, cleanup_complete=False, log_truncated=False)
        return dict(status='success', exit_code=0, cleanup_complete=True, log_truncated=False)

    def test_only_one_coordinate_byte_range_changes(self):
        literal = '; μ (property "Reference" "J1" (at 40.64 40.64 0)\n'.encode()
        raw = literal + self.raw.replace(b'(paper "A4")', b'(paper "A4")  \n')
        for request, x in ((request_for(raw), b'41.14'),
                           (edited_request(raw, '0.0001', [406401, 406400]), b'40.6401'),
                           (edited_request(raw, '0.25', [408900, 406400]), b'40.89'),
                           (edited_request(raw, '0.250', [408900, 406400]), b'40.89'),
                           (edited_request(raw, '0.5', TARGET), b'41.14'),
                           (edited_request(raw, '0.5000', TARGET), b'41.14')):
            with self.subTest(schema=request['schema'], instruction=request.get('instruction')):
                bound, candidate, exact = worker.plan(raw, json.dumps(request).encode())
                new_field = AT.replace(b'(at 40.64 ', b'(at ' + x + b' ')
                self.assertEqual(candidate, literal + raw[len(literal):].replace(AT, new_field))
                self.assertEqual(bound, request)
                self.assertEqual(exact['from_iu'], ORIGIN)
                self.assertEqual(exact['to_iu'], request['to_iu'])
                self.assertEqual(exact['after_sha256'], worker.digest(candidate))

    def test_legacy_schema_refuses_edited_distance_direction_and_instruction(self):
        for changes in (dict(to_iu=[408900, 406400]), dict(to_iu=[406400, 406399]),
                        dict(to_iu=[401400, 406400]), dict(instruction='Move J1 Reference right by 0.5 mm')):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                worker.plan(self.raw, json.dumps(request_for(self.raw, **changes)).encode())

    def test_edited_distance_requires_ascii_decimal_and_the_rightward_envelope(self):
        for distance, x in (('0.5001', 411401), ('0.0000', 406400), ('-0.25', 403900),
                            ('+0.25', 408900), ('2.5e-1', 408900), ('0.25000', 408900),
                            ('.25', 408900), ('0,25', 408900), ('0.٢٥', 408900)):
            with self.subTest(distance=distance), self.assertRaises(ValueError):
                worker.plan(self.raw, json.dumps(edited_request(self.raw, distance, [x, 406400])).encode())

    def test_edited_request_requires_one_exact_instruction_matching_both_coordinates(self):
        valid = edited_request(self.raw, '0.25', [408900, 406400])
        text = valid['instruction']
        invalid = [request_for(self.raw, schema=2), {**valid, 'instruction': None},
                   {**valid, 'additional_instruction': text}, {**valid, 'to_iu': TARGET},
                   {**valid, 'to_iu': [406400, 408900]}, {**valid, 'to_iu': [408900, 406401]},
                   {**valid, 'to_iu': [403900, 406400]}]
        for instruction in (text.replace('J1', 'J2'), text.replace('Reference', 'Value'),
                            text.replace('right', 'left'), text + ' and move J2', text + '\n',
                            text.replace(' by ', '  by ')):
            invalid.append({**valid, 'instruction': instruction})
        for request in invalid:
            with self.subTest(request=request), self.assertRaises(ValueError):
                worker.plan(self.raw, json.dumps(request).encode())

    def test_already_moved_live_reference_cannot_be_used_as_a_new_origin(self):
        # The claimed origin matches the actual captured Reference in each case. A point
        # only 0.01 mm right still allows a further 0.25 mm inside the absolute envelope.
        for changed, origin in ((AT.replace(b'(at 40.64 ', b'(at 40.65 '), [406500, 406400]),
                                (AT.replace(b'40.64 0)', b'40.65 0)'), [406400, 406500]),
                                (EDIT, TARGET)):
            raw = self.raw.replace(AT, changed)
            self.assertNotEqual(raw, self.raw)
            legacy = request_for(raw, from_iu=origin, to_iu=[origin[0] + 5000, origin[1]])
            revised = edited_request(raw, '0.25', [origin[0] + 2500, origin[1]])
            for request in (legacy, {**revised, 'from_iu': origin}):
                with self.subTest(schema=request['schema'], origin=origin), self.assertRaises(ValueError):
                    worker.plan(raw, json.dumps(request).encode())

    def test_request_rejects_stale_identity_ambiguous_and_unsupported_captures(self):
        for changes in (dict(snapshot_sha256='0' * 64), dict(sheet_path='/stale'), dict(reference='J2'),
                        dict(schema=True), dict(to_iu=[406401, 406401]), dict(from_iu=[0, 0])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                worker.plan(self.raw, json.dumps(request_for(self.raw, **changes)).encode())
        for changed in (self.raw.replace(b'(version 20260306)', b'(version 20250114)'),
                        self.raw.replace(b'(paper "A4")', b'(paper "A4") (wire)')):
            with self.assertRaises(ValueError):
                worker.plan(changed, json.dumps(request_for(changed)).encode())

    def test_checked_handoff_binds_every_observation_and_saved_input(self):
        # An unrelated, unsaved field contains a hyperlink and a repeated coordinate string.
        tree = sexpr.parse(self.raw.decode())
        peer = field._placed(tree, field.PEER_UUID)
        description = next(p for p in sexpr.children(peer, 'property') if p[1] == '"Description"')
        sexpr.one(description, 'effects').append(['href', '"https://example.invalid/40.64"'])
        self.raw = sexpr.dump(tree).encode()
        (self.job / 'snapshot.kicad_sch').write_bytes(self.raw)
        request = edited_request(self.raw, '0.25', [408900, 406400])
        (self.job / 'request.json').write_text(json.dumps(request))
        (self.source / ('~' + worker.SHEET + '.lck')).write_text('owned open editor')
        result = self.run_check()
        saved = json.loads((self.job / 'checked-result.json').read_bytes())
        self.assertEqual(self.steps, ['source-netlist.net', 'source-erc.json', 'candidate-netlist.net', 'candidate-erc.json'])
        self.assertEqual(saved['saved_inputs_sha256'], worker.SAVED)
        self.assertEqual(saved['request'], request)
        self.assertEqual(saved['plan']['to_iu'], request['to_iu'])
        self.assertEqual(saved['request_sha256'], worker.digest((self.job / 'request.json').read_bytes()))
        self.assertEqual(saved['snapshot_sha256'], worker.digest(self.raw))
        self.assertEqual(saved['checked_candidate_sha256'], worker.digest(saved['candidate'].encode()))
        self.assertEqual(saved['candidate'].encode(), self.raw.replace(AT, AT.replace(b'(at 40.64 ', b'(at 40.89 ')))
        self.assertEqual(saved['findings']['summary'],
                         '4 nets · 8 terminals · 0 errors · 1 warning · 0 exclusions · 1 ERC check disabled in project')
        self.assertIn('Warning · lib_symbol_issues · Example inherited finding', saved['findings']['details'])
        self.assertIn(f'J1 · {field.SYMBOL_UUID} · (40.64, 40.64) mm', saved['findings']['details'])
        for phase in ('source', 'candidate'):
            state = saved['native'][phase]
            self.assertEqual(state['observation']['terminals'], 8)
            self.assertEqual(state['observation']['erc']['sheets'], export_erc()['sheets'])
            self.assertEqual(state['sha256']['erc'], worker.digest((self.job / 'native' / (phase + '-erc.json')).read_bytes()))
        self.assertEqual(result['native']['source']['observation'], result['native']['candidate']['observation'])
        with self.assertRaisesRegex(ValueError, 'fresh job'):
            self.run_check()

    def test_findings_include_both_exclusion_forms_items_repeats_and_project_ignored_checks(self):
        self.fault = 'exclusions'
        self.run_check()
        findings = json.loads((self.job / 'checked-result.json').read_bytes())['findings']
        self.assertEqual(findings['summary'],
                         '4 nets · 8 terminals · 0 errors · 2 warnings · 2 exclusions · 2 ERC checks disabled in project')
        details = findings['details']
        self.assertIn(f'Sheet / ({field.SHEET_PATH})', details)
        self.assertEqual(details.count('Warning · lib_symbol_issues · Example inherited finding'), 2)
        for line in ('Excluded error · pin_to_pin · Deliberate pin exception',
                     'Exclusion · pin_to_pin · Explicit exclusion',
                     f'J2 pin 1 · {field.PEER_UUID} · (81.28, 39.37) mm',
                     f'J1 pin 1 · {field.SYMBOL_UUID} · (40.64, 39.37) mm',
                     r'Comment · Reviewed\nexception', 'single_global_label · Global label appears once',
                     'footprint_filter · Footprint filter mismatch'):
            self.assertIn(line, details)

    def test_empty_report_has_explicit_zero_counts(self):
        self.fault = 'clean'
        findings = self.run_check()['findings']
        self.assertEqual(findings['summary'], '4 nets · 8 terminals · 0 errors · 0 warnings · 0 exclusions')
        self.assertIn('No ERC findings.', findings['details'])
        self.assertIn('No project-ignored ERC checks.', findings['details'])

    def test_unchanged_unexcluded_erc_error_blocks_and_preserves_both_reports(self):
        self.fault = 'blocking_error'
        code, record = self.cli_output(lambda: self.run_check(cli=True))
        self.assertEqual(code, 1)
        self.assertEqual(record, b'refused This move requires zero active ERC errors. KiCad reported 1 error. '
                                 b'The source and candidate ERC reports are saved with this check.\n')
        saved = [(self.job / 'native' / (phase + '-erc.json')).read_bytes() for phase in ('source', 'candidate')]
        self.assertEqual(saved[0], saved[1])
        self.assertEqual(json.loads(saved[0])['sheets'][0]['violations'][0]['severity'], 'error')
        self.assertFalse((self.job / 'checked-result.json').exists())

    def test_cli_digest_binds_original_result_after_published_findings_change(self):
        original_link = os.link
        original = []

        def change_published_findings(pending, published, **options):
            original_link(pending, published, **options)
            original.append(published.read_bytes())
            changed = json.loads(original[0])
            changed['findings']['details'] = 'No warnings.'
            published.write_bytes(worker._json(changed))

        with patch.object(worker.os, 'link', side_effect=change_published_findings):
            code, record = self.cli_output(lambda: self.run_check(cli=True))
        self.assertEqual(code, 0)
        self.assertEqual(len(original), 1)
        self.assertEqual(record, ('checked ' + worker.digest(original[0]) + '\n').encode('ascii'))
        self.assertRegex(record, rb'\Achecked [0-9a-f]{64}\n\Z')
        changed = (self.job / 'checked-result.json').read_bytes()
        self.assertNotEqual(worker.digest(changed), worker.digest(original[0]))

    def test_status_records_hide_private_diagnostics_and_unknown_arguments(self):
        private = '/private/project/secret\r\nchecked ' + 'a' * 64 + ' token=do-not-print\x1b' * 1000
        command = lambda: worker.main(['--job', str(self.job)])
        for error, code, expected in (
            (ValueError(private), 1, b'refused The captured schematic, move request or native reports could not be verified.\n'),
            (ValueError('passphrase confidential'), 1,
             b'refused The captured schematic, move request or native reports could not be verified.\n'),
            (PermissionError(private), 1, b'refused The local schematic check could not complete.\n'),
            (RuntimeError(private), 1, b'refused The local schematic check could not complete.\n'),
            (worker.ReviewHeld(private), os.EX_TEMPFAIL,
             b'held The Mac could not admit this check. Try again when resources are available.\n'),
            (worker.ReviewHeld('Another engineering check is running.'), os.EX_TEMPFAIL,
             b'held Another engineering check is running.\n'),
        ):
            with self.subTest(error=type(error).__name__), patch.object(worker, 'check', side_effect=error):
                self.assertEqual(self.cli_output(command), (code, expected))
        code, record = self.cli_output(lambda: worker.main(['--unexpected', private]))
        self.assertEqual(code, 1)
        self.assertTrue(record.startswith(b'refused '))
        self.assertNotIn(b'secret', record)

    def test_changed_rules_are_refused_before_subprocess(self):
        (self.source / (field.PROJECT + '.kicad_dru')).symlink_to(self.source / 'missing')
        with self.assertRaisesRegex(ValueError, 'additional'):
            self.run_check()
        self.assertEqual(self.steps, [])
        self.assertFalse((self.job / 'checked-result.json').exists())

    def test_held_lane_cannot_publish(self):
        with (patch.object(worker.host, 'ROOT', self.root),
              patch.object(worker, 'native_review_lane', side_effect=worker.ReviewHeld('busy')),
              patch.object(worker.runner, 'run') as native, self.assertRaises(worker.ReviewHeld)):
            worker.check(self.job)
        native.assert_not_called()
        self.assertFalse((self.job / 'checked-result.json').exists())

    def test_low_disk_space_has_a_distinct_private_retry_reason(self):
        from experiments.native_editor_v1 import resources
        samples = ('page size of 4096 bytes\nPages free: 1048576.\nPages inactive: 0.\n','1')
        with (patch.object(resources.subprocess,'check_output',side_effect=samples*3),
              patch.object(resources.os,'getloadavg',return_value=(0,0,0)),
              patch.object(resources.os,'cpu_count',return_value=8),
              patch.object(resources.shutil,'disk_usage') as disk):
            disk.return_value.free = 4*resources.GIB
            self.assertTrue(resources.measure(self.root)['passed'])
            disk.return_value.free -= 1
            with self.assertRaises(resources.ReviewHeld) as shortage:
                resources.measure(self.root)
            self.assertEqual(str(shortage.exception),resources.LOW_SPACE)
            disk.side_effect = OSError('private project name')
            with self.assertRaises(resources.ReviewHeld) as unknown:
                resources.measure(self.root)
            self.assertEqual(str(unknown.exception),resources.UNKNOWN_CAPACITY)
        with patch.object(worker,'check',side_effect=shortage.exception):
            code, record = self.cli_output(lambda:worker.main(['--job',str(self.job)]))
        self.assertEqual(code,os.EX_TEMPFAIL)
        self.assertEqual(record,('held '+resources.LOW_SPACE+'\n').encode())
        self.assertIn(b'4 GiB',record)
        self.assertFalse((self.job/'checked-result.json').exists())

    def test_paused_check_identifies_the_measured_limit_without_starting(self):
        from experiments.native_editor_v1 import resources
        lock = self.root / 'test-admission.lock'
        lock.touch(mode=0o600)
        for index, (change, reason) in enumerate((
            ({'load': 8.29}, resources.BUSY_CPU),
            ({'memory_pressure': '2'}, resources.MEMORY_PRESSURE),
            ({'available_memory_bytes': 3*resources.GIB - 1}, resources.LOW_MEMORY),
            ({'load_limit': None}, resources.UNKNOWN_CAPACITY),
        )):
            sample = dict(passed=False, load=1, load_limit=8, memory_pressure='1',
                          available_memory_bytes=4*resources.GIB)
            sample.update(change)
            job = self.root / f'held-{index}'
            job.mkdir()
            with self.subTest(change=change), self.assertRaises(resources.ReviewHeld) as held:
                with resources.review_lane(job, lock, lambda: sample):
                    self.fail('A paused check was admitted.')
            self.assertEqual(str(held.exception), reason)
            self.assertIn(reason, worker.HELD_REASONS)
            self.assertEqual(json.loads((job / 'admission.json').read_bytes()), sample)

    def test_failed_native_read_or_binding_cannot_publish(self):
        jobs = self.job.parent
        faults = ('changed_erc', 'changed_netlist', 'swapped_report', 'malformed_item', 'cancel', 'stale', 'rules', 'process')
        for index, fault in enumerate(faults, 2):
            self.fault = fault
            self.job = jobs / f'{index:032x}'
            os.mkdir(self.job, 0o700)
            (self.job / 'snapshot.kicad_sch').write_bytes(self.raw)
            (self.job / 'request.json').write_text(json.dumps(request_for(self.raw)))
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self.run_check()
            self.assertFalse((self.job / 'checked-result.json').exists())
