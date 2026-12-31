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
    def test_legacy_pin_reader_needs_native_export_and_only_allows_explicit_units(self):
        self.assertEqual(review._saved_question('Would 91000 Ω work for R41?'), ('resistor_trial','R41','91000R'))
        self.assertEqual(review._saved_question('Would 91.1 kOhms work for r41?'), ('resistor_trial','R41','91.1k'))
        for text in ('Would 91 work for R41?', 'Would 91 mΩ work for R41?', 'Would 91 MΩ work for R41?',
                     'Change R41 to 91 kΩ', 'Would 91kΩ work for R41 and apply it?', 'Would 91 kΩ work for U4?'):
            with self.subTest(text=text),self.assertRaises(ValueError):
                review._saved_question(text)
        raw = b'(kicad_sch (version 20231120))'
        with self.assertRaises(ValueError):
            review.root_ports(raw,'older')
        for feature in (b'(sheet)', b'(variant "alternate")'):
            with self.subTest(feature=feature),self.assertRaises(ValueError):
                review.root_ports(raw[:-1]+feature+b')','older',read_contacts=lambda _: self.fail('legacy map'))

    def test_switch_target_cannot_change_the_sheet_or_ignore_a_different_page(self):
        for phrase in ('Which resistor would set U2 to 3.4 V?', 'What resistance would set u2 to 3.4v'):
            self.assertEqual(review._saved_question(phrase),('setpoint','U2','3.4V'))
        for word in ('not 3V','3,2V','3 V or 4 V','5','2V and apply','3v unless the input changes'):
            with self.subTest(word=word),self.assertRaises(ValueError):
                review._saved_question('Which resistor would set U2 to '+word)
        erc = export_erc()
        erc['sheets'].append(dict(violations=[]))
        for issue in (dict(type='power_pin_not_driven',severity='error'),
                      dict(type='multiple_net_names',severity='warning'),
                      dict(type='other',severity='exclusion'),dict(type='other',severity='warning',excluded=True)):
            erc['sheets'][1]['violations'] = [issue]
            result = review._switch_review({}, {}, {}, {}, 'U2', '3.4V', erc)
            self.assertIn('Review ERC',result['checks'][0])
            self.assertNotIn('3.4',str(result))

    def test_supply_question_follows_the_load_and_keeps_the_target(self):
        from unittest.mock import patch
        for request in ('Check a 3.5 V supply target for A14.2', 'Review A14 pin 2 with a 3.5V supply target'):
            self.assertEqual(review._saved_question(request),('supply_target','A14','3.5V','2'))
        for request in ('Which resistor would set the supply for A14 to 3.5 V?',
                        'Would a 3.5V supply target work for A14?'):
            self.assertEqual(review._saved_question(request),('supply_target','A14','3.5V',None))
        for words in ('Check a 3.5 V supply target for A14.2 within 4%',
                      'Which resistor would set the supply for A14 pin 2 to 3.5 V within 4%?'):
            self.assertEqual(review._saved_question(words),('supply_target','A14','3.5V within 4%','2'))
        for words in ('Can IC7 stay within 4.25% of 3.3V?', 'What resistance would set IC7 to 3.3 V within 4.25%?'):
            self.assertEqual(review._saved_question(words),('setpoint','IC7','3.3V within 4.25%'))
        for suffix in ('within 4% then replace', 'within -4%', 'within 4.005%', 'unless unsafe', 'within 4% or 5%'):
            with self.assertRaises(ValueError):
                review._saved_question('Check a 3.5 V supply target for A14.2 '+suffix)
        for words in ('not 3.5V','3.5 mV','3.5V and edit A14','3.5V or 3.3V','3,5V','3.5V if unloaded'):
            with self.assertRaises(ValueError):
                review._saved_question('Which resistor would set the supply for A14 to '+words)

        module = 'RF_Module:ESP32-S3-WROOM-1'
        marking = 'ESP32-S3-WROOM-1-N16R8'
        parts = {'A14':(module,marking), 'IC7':('Regulator_Switching:TLV62569DBV','TLV62569DBVT'),
                 'L8':('Device:L','2.2uH'), 'R17':('Device:R','150k_1%'), 'R18':('Device:R','33k_1%'),
                 'J9':('Connector_Generic:Conn_01x02','Supply'), 'A5':('Other:Load','Load')}
        parts = {r:(*item,uid(i)) for i,(r,item) in enumerate(parts.items(),1)}
        passive = lambda nodes: {str(i):(n,'~','passive') for i,n in enumerate(nodes,1)}
        contacts = {str(n):(f'p{n}',f'IO{n+7}','bidirectional') for n in range(1,42)}
        contacts.update({'1':('g','GND','power_in'),'2':('o','3V3','power_in'),
                         '40':('g','GND','passive'),'41':('g','GND','passive')})
        regulator = dict(zip('12345',zip('igxif',['EN','GND','SW','VIN','FB'],
                                        ['input','power_in','power_out','power_in','input'])))
        pins = dict(A14=contacts,IC7=regulator,J9=passive('ig'),L8=passive('ox'),
                    R17=passive('of'),R18=passive('fg'),A5={'1':('o','VCC','power_in')})
        assembly = dict(IC7=dict(package='Package_TO_SOT_SMD:SOT-23-5',order_fields={}),
                        A14=dict(package=module,value=marking,flags=[],order_fields={}))

        def ask(pin=None, erc=None, target='3.5V'):
            nets = {}
            for r,pads in pins.items():
                for n,(net,_,_) in pads.items():
                    nets.setdefault(net,[]).append([r,n])
            index = dict(nets=nets,unresolved=[],assembly=assembly,
                         components={r:dict(pins=list(pads),sheet='/Logic') for r,pads in pins.items()})
            def roles(r):
                return {n:(fn,t) for n,(_,fn,t) in pins[r].items()}
            with patch.object(review,'_verified_roles',return_value=roles):
                return review._switch_review(index,parts,pins,{},'A14',target,
                    erc or dict(sheets=[],ignored_checks=[]), from_load=True,pin=pin)

        answer = ask()
        self.assertEqual(answer,ask('2'))
        self.assertIn('A14.2 via L8 · IC7',answer['note'])
        self.assertIn('Ideal R17 ≈ 159.5 kΩ',answer['note'])
        self.assertIn('outside range by up to 40 mV',answer['note'])
        self.assertIn('Supply range unchecked at A5.1',answer['note'])
        strict = ask('2',target='3.5V within 4%')
        self.assertIn('A14.2 allows at most 3600 mV',strict['note'])
        self.assertIn('No R17 value alone',strict['note'])
        self.assertIn('Supply range unchecked at A5.1',strict['note'])
        gap = ask('2',target='3.3V within 4%')
        self.assertIn('Neither E24 nor E96 fits',gap['note'])
        self.assertIn('rounded inward',str(gap['rows']))
        def refused(**kwargs):
            result = ask(**kwargs)
            self.assertEqual(result['note'],'No value proposed.')
            self.assertNotIn('kΩ',str(result))
        refused(pin='1')
        refused(pin='1',target='3.3V within 4%')
        refused(erc=dict(sheets=[],ignored_checks=[dict(key='multiple_net_names')]))
        with patch.dict(contacts,{'40':('another','GND','passive')}):
            refused()
        with patch.dict(assembly['A14'],flags=['dnp']):
            refused()
        with patch.dict(pins,A5={'1':('o','OUT','power_out')}):
            refused()
        with patch.dict(parts,L9=('Device:L','2uH',uid(40))),patch.dict(pins,L9=passive('ow')):
            refused()
        # A declared passive connection to a second net can be a link
        # straight back to VIN or the return, despite an empty ERC report.
        with patch.dict(parts,R31=('Device:R','0R',uid(41))),patch.dict(pins,R31=passive('oi')):
            refused()
            self.assertIn('R31.1 on o and R31.2 on i',str(ask()['checks']))
            parts['R31'] = 'Device:R_US','0 Ω',uid(41)
            pins['R31'] = passive('go')
            refused()
            parts['R31'] = 'Device:R','10k',uid(41)
            self.assertIn('Ideal R17',ask()['note'])
            parts['R31'] = 'Jumper:SolderJumper_2_Open','Link',uid(41)
            refused()

    def test_direct_erc_pin_focus_binds_occurrence_and_keeps_the_whole_report(self):
        for text in ('Check ERC U2.1','Which findings mention U2 pin 1?', 'Check electrical rules on U2.1'):
            self.assertEqual(review._saved_question(text),('erc','U2','1'))
        for text in ('Check ERC U2.1 then apply','Skip ERC U2.1','Check ERC U2.1 or U2.2'):
            with self.assertRaises(ValueError):
                review._saved_question(text)
        doc=export_erc()
        sheet,=doc['sheets']
        root=sheet['uuid_path'][1:]
        pages=[dict(file='Main',ids=(),names=())]
        for i,page in enumerate(('Left','Right'),1):
            pages.append(dict(file='Channel',ids=(uid(i),),names=(page,)))
            doc['sheets'].append(dict(path='/'+page+'/',uuid_path='/'+root+'/'+uid(i),violations=[]))
        row=dict(type='pin_to_pin',severity='warning',description='Pin types',
                 items=[dict(uuid=uid(6),description='Symbol U2 Pin 1 [Pin, Unspecified, Line]',pos=dict(x=1,y=2)),
                        dict(uuid=uid(8),description='Symbol R3 Pin 2 [Passive, Line]',pos=dict(x=3,y=4))])
        sheet['violations']=[]
        doc['sheets'][2]['violations']=[row]
        trees=dict(Main=sx.parse(f'(sheet (uuid {root}) (sheet (uuid {uid(1)})) (sheet (uuid {uid(2)})))'),
                   Channel=sx.parse(f'(sheet (uuid {uid(7)}) (symbol (uuid {uid(5)}) (pin "1" (uuid {uid(6)}))))'))
        closure=(trees,pages,{},root,'test')
        parts={'U'+str(i):dict(file='Channel',path='/'+uid(i)+'/'+uid(5),sheet='/'+page+'/',pins=['1'])
               for i,page in enumerate(('Left','Right'),1)}
        index=dict(components=parts,unresolved=['U9'])
        def guide(kind='unspecified'):
            return review._erc_pin_guide(doc,closure,index,lambda r:{'1':('EN',kind)},None,None)
        def answer():
            result=review._saved_erc(Path(doc['source']),json.dumps(doc).encode(),closure,'U2',{},index=index,number='1')
            self.assertIn('Disabled checks',str(result))
            self.assertIn('Symbol U2',str(result))
            return str(result)
        self.assertIn('U2.1 EN',str(guide()))
        self.assertIsNone(guide('unspecified+no_connect'))
        self.assertIsNone(guide('input'))
        self.assertIn('also names R3.2',answer())
        self.assertIn('/Right/ · Channel',answer())
        row['excluded']=True
        self.assertIn('Cannot isolate',answer())
        self.assertIsNone(guide())
        del row['excluded']
        left,right=doc['sheets'][1:]
        left['violations'],right['violations']=[row],[]
        self.assertIn('Cannot isolate',answer())
        self.assertIsNone(guide())
        left['violations'],right['violations']=[],[row]
        row['items'][0]['description']='Symbol U2 Hidden pin 1 [Input, Line]'
        self.assertIn('also names R3.2',answer())
        trees['Channel'].append(['wire',['uuid',uid(6)]])
        self.assertIn('Cannot isolate',answer())
        self.assertIsNone(guide())

    def test_shared_pin_erc_requires_the_reported_occurrence_and_pin(self):
        doc=export_erc()
        sheet,=doc['sheets']
        root=sheet['uuid_path'][1:]
        sheet['violations']=[]
        pages=[dict(file='Main',ids=(),names=())]
        for i,page in enumerate(('Left','Right'),1):
            pages.append(dict(file='Channel',ids=(uid(i),),names=(page,)))
            doc['sheets'].append(dict(path='/'+page+'/',uuid_path='/'+root+'/'+uid(i),violations=[]))
        violation=dict(type='pin_not_driven',severity='error',description='Input has no source',
                       items=[dict(uuid=uid(6),description='Symbol U2 Pin 1 [Input, Line]',pos=dict(x=0,y=0))])
        doc['sheets'][2]['violations']=[violation]
        trees=dict(Main=sx.parse(f'(sheet (uuid {root}) (sheet (uuid {uid(1)})) (sheet (uuid {uid(2)})) '
                                 f'(symbol (uuid {uid(3)}) (pin "2" (uuid {uid(4)}))))'),
                   Channel=sx.parse(f'(sheet (uuid {uid(7)}) (symbol (uuid {uid(5)}) (pin "1" (uuid {uid(6)}))))'))
        parts={'J1':dict(file='Main',path='/'+uid(3),sheet='/',pins=['2'])}
        for i,page in enumerate(('Left','Right'),1):
            parts['U'+str(i)]=dict(file='Channel',path='/'+uid(i)+'/'+uid(5),sheet='/'+page+'/',pins=['1'])
        index=dict(nets={'A':[('J1','2'),('U2','1')],'B':[('U1','1')]},
                   components=parts,unresolved=[],project_issues={})

        def answer(focus='J1'):
            closure=(trees,pages,{},root,'test')
            return str(review._saved_erc(Path(doc['source']),json.dumps(doc).encode(),closure,focus,{},
                                         netlist=b'present',index=index))
        self.assertIn('A · J1.2 ↔ U2.1',answer())
        self.assertIn('1 directly named · 0 more',answer('U2'))
        self.assertNotIn('↔',answer('U1'))
        direct=deepcopy(violation)
        direct['items'][0]['description']='Symbol J1 Pin 2 [Input, Line]'
        doc['sheets'][2]['violations']=[violation]*600+[direct]
        small=answer()
        self.assertIn('1 directly named · 600 shared-net findings omitted',small)
        self.assertIn('Symbol J1 Pin 2',small)
        self.assertIn('Disabled checks',small)
        self.assertLess(len(small),2000)
        doc['sheets'][2]['violations']=[violation]
        violation['excluded']=True
        self.assertIn('1 exclusion · Input without a declared source',answer())
        doc['sheets'][1]['violations'],doc['sheets'][2]['violations']=[violation],[]
        self.assertNotIn('↔',answer())
        doc['sheets'][1]['violations'],doc['sheets'][2]['violations']=[],[violation]
        violation['items'][0]['uuid']=uid(5)
        self.assertNotIn('↔',answer())
        violation['items'][0]['uuid']=uid(6)
        index['unresolved']=['J1']
        self.assertNotIn('↔',answer())
        index['unresolved']=[]
        doc['ignored_checks'].append(dict(key='multiple_net_names',description='Naming conflict'))
        self.assertNotIn('↔',answer())
        self.assertIn('Naming conflict',answer())

    def test_selectable_can_path_is_an_inspection_not_an_edit_or_operating_state(self):
        for message in ('Check CAN termination on U5', 'Is the CAN bus at U5 terminated?', "How is U5's CAN bus terminated?"):
            self.assertEqual(review._saved_question(message),('termination','U5'))
        for message in ('Is U5 terminated?', 'How is U5 terminated?', 'Is the bus terminated?', 'Is U5 terminated and powered?', 'Do not check CAN termination U5',
                        'Bridge J4 for U5', 'Check CAN termination on U5 and U6'):
            with self.assertRaises(ValueError):
                review._saved_question(message)
        idx = {'unresolved':['L1'],'can_links':{'U5':{'rows':['Conditional path','Details']}}}
        self.assertIn('Schematic only',review._can_review(idx,[],'U5')[0]['note'])
        self.assertIn('No verified',review._can_review(idx,[],'U8')[0]['note'])
        self.assertIn('L1',str(review._can_review(idx,[],'U5')))

    def test_led_request_binds_one_operation_and_complete_register_scenario(self):
        for query in ('What sets the LED current on U7?', "What sets U7's LED current?",
                      'Explain u7 LED current'):
            self.assertEqual(review._saved_question(query),('led','U7',None))
        query = 'Estimate U7 LED current at GCC 32, SL 192, PWM 128, 8 switches, B2h 0x01'
        op, ref, codes = review._saved_question(query)
        self.assertEqual((op,ref), ('led','U7'))
        self.assertEqual(codes,dict(gcc=32,scaling=192,pwm=128,switches=8))
        self.assertNotIn('mA',str(review._led_review({},[],ref,codes)))
        title, lines = review.components.matrix_operating_point('10k',codes)
        self.assertIn('0.7735 mA',title)
        self.assertIn('12.825 mA',str(lines))
        self.assertNotIn('Example only',str(lines))
        self.assertNotIn(' mA',str(review.components.matrix_operating_point('15k',codes)))
        for change in (query+' then route',query.replace('GCC 32','GCC 65'),query.replace('B2h 0x01',''),
                       query.replace('SL 192','SL -1'),query.replace('128','256'),query.replace('8 switches','7 switches'),
                       'Do not explain U7 LED current', 'Change U7 LED current', 'Explain U7 or U8 LED current'):
            with self.subTest(change=change), self.assertRaises(ValueError):
                review._saved_question(change)

    def test_between_names_two_literal_pins_without_an_edit_or_condition(self):
        for phrase in ("What's between J3.A1 and U1 pin 2?", 'Trace from j3.a1 to U1.2',
                       'What is between J3.A1 and U1.2?'):
            self.assertEqual(review._saved_question(phrase),(('J3','A1'),('U1','2')))
        for phrase in ('Trace from C1.2 to C1.2', 'Trace from U2.1 to U3.1 and route',
                       'What is between J3.1 and R1.1 if the jumper is closed?'):
            with self.assertRaises(ValueError):
                review._saved_question(phrase)

    def test_saved_pair_requires_the_complete_placed_and_exported_package(self):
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
        def locate(raw=package,placed=symbols):
            tree = sx.parse(f'(kicad_sch(lib_symbols {lib}){placed})')
            closure = ({'x':tree},[dict(file='x',ids=[],names=[])],{'x':{'/'+root}},root,'demo')
            return review._pin_sections(closure,sx.parse(raw),'U4',{'1','2'})
        self.assertEqual(locate()['pins'],{'1':'A','2':'B'})
        tree = sx.parse(f'(kicad_sch(lib_symbols {lib}){symbols})')
        closure = ({'x':tree},[dict(file='x',ids=[],names=[])],{'x':{'/'+root}},root,'demo')
        ix = dict(nets={'N':[['U4','2'],['J2','3']]},unresolved=['U4'],
                  components={'J2':dict(pins=['3'],sheet='/',file='x')},assembly={})
        contacts = {'U4':{'1':('other','A','input'),'2':('N','A','input')},'J2':{'3':('N','','passive')}}
        def answer(which, data=package):
            sections = review._terminal_sections(closure,{'U4':sx.parse(data)},contacts,(which,),peers=ix['nets']['N'])
            return review._saved_component(ix,contacts,(which,),sections=sections)
        self.assertIn('section B',answer(('U4','2'))[0]['title'])
        self.assertIn('section B',str(answer(('J2','3'))))
        ix['nets']['other'] = [['U4','1']]
        complete = answer(('U4',None))
        self.assertEqual([g['title'] for g in complete], ['U4 · section A','U4 · section B'])
        self.assertTrue(all('schematic only' in g['note'] and not g['joined'] for g in complete))
        self.assertIn('U4.1 A → other',complete[0]['rows'][0])
        with self.assertRaisesRegex(ValueError, 'Cannot verify every section'):
            answer(('U4',None),package.replace('num "2"','num "1"'))
        contacts['U4']['1'] = ('N','A','output')
        with self.assertRaisesRegex(ValueError, 'Cannot verify every section'):
            answer(('U4',None))
        contacts['U4']['1'] = ('N','A','input')
        ix['nets'].pop('other')
        ix['nets']['N'].append(['U4','1'])
        self.assertIn('also U4.2 (B)',answer(('U4',None))[0]['rows'][0])
        incomplete = package.replace(' "'+uid(2)+'"','')
        with self.assertRaises(ValueError):
            answer(('U4','2'),incomplete)
        self.assertIn('assignment unresolved',str(answer(('J2','3'),incomplete)))
        with self.assertRaises(ValueError):
            review._saved_component(ix,contacts,(('U4',None),))
        for raw in (package.replace(uid(2),uid(3)),package.replace(' "'+uid(2)+'"',''),
                    package.replace('num "2"','num "1"'),package.replace('name "B"','name "A"')):
            with self.assertRaises(ValueError):
                locate(raw)
        for altered in (symbols.replace(root,uid(6)),symbols.replace('unit 2','unit 1'),
                        symbols.replace('in_bom yes','in_bom no'),symbols.replace('P:X','P:Y')):
            with self.assertRaises(ValueError):
                locate(placed=altered)

    def test_unwired_blocks_offer_a_directory_without_trace_authority(self):
        tree = sx.parse(self.drawing().decode())
        for sheet in sx.children(tree,'sheet'):
            sheet.remove(sx.one(sheet,'pin'))
        def directory(root, paths=None):
            return review.root_ports(sx.dump(root).encode(),'Panel',paths=paths)
        paths = {}
        result = directory(tree,paths)
        self.assertEqual((result['ports'],result['sheets'],paths),(0,3,{}))
        group, = result['groups']
        self.assertFalse(group['joined'])
        self.assertIn('p. 4 · Page 4 · ignored.kicad_sch',group['rows'])
        with self.assertRaisesRegex(ValueError,'verified path'):
            review._detail(None,result,paths,0)
        for before,after in [('ignored.kicad_sch','../escape.kicad_sch'),('(page "4")','(page "2")')]:
            with self.assertRaises(ValueError):
                directory(sx.parse(sx.dump(tree).replace(before,after)))

    def test_passive_branches_require_a_unique_path_and_a_shared_side_net(self):
        from unittest.mock import patch
        source,target = ('A1','3'),('A2','1')
        def explain(first=source, second=None, *, held='',extra=None,change=None, connectors=False,
                    numeric=False, mismatched=False, locations=None):
            edges = dict(L2=['B','A'], R5=['B','C'], C4=['X','B'], C5=['C','X'])
            edges.update(change or {})
            ends = {'A':[source], 'C':[target]}
            if extra:
                ends.setdefault(extra,[]).append(('TP9','1'))
            for ref,(a,b) in edges.items():
                ends.setdefault(a,[]).append((ref,'1'))
                ends.setdefault(b,[]).append((ref,'2'))
            pins = {}
            for net,rows in ends.items():
                for r,n in rows:
                    pins.setdefault(r,{})[n]=(net,"","input" if r=="A2" else "output")
            def roles(ref):
                if ref==held:
                    return {}
                if ref in edges:
                    return {p:(p if numeric and ref=='L2' else '', 'passive') for p in ('1','2')}
                if connectors and ref in ('A1','A2'):
                    return {n:('port','passive') for n in pins[ref]}
                return {'A1':{'3':('out','output')},'A2':{'1':('in','input')}}.get(ref,{})
            parts = {r:('Device:'+r[0], 'nominal') for r in edges}
            if connectors:
                for r in ('A1','A2'):
                    parts[r] = ('Connector_Generic:Conn_01x03','Port')
                    for n in pins[r]:
                        pins[r][n]=(pins[r][n][0],'port','passive')
            eligible = dict(edges)
            if numeric:
                del eligible['L2']
                for p in pins['L2']:
                    pins['L2'][p]=(pins['L2'][p][0],'alias' if mismatched else p+'_'+p,'passive')
            index = dict(nets=ends,two_pin=eligible,unresolved=[])
            with patch.object(review,'_verified_roles',return_value=roles):
                return review._passive_ladder(index,parts,pins,{},first,second,locations=locations)
        places = []
        self.assertIsNone(explain(connectors=True))
        self.assertIsNone(explain(second=target,connectors=True,numeric=True,mismatched=True,locations=places))
        self.assertFalse(places)
        self.assertTrue(explain(second=target,connectors=True,numeric=True,locations=places))
        self.assertEqual(places,[('L2','2'),('R5','1'),('C4','2'),('C5','1')])
        path,taps = explain()
        self.assertEqual(path['title'],'Through L2 · R5')
        self.assertEqual(taps['title'],'Branches to X')
        self.assertEqual(len(taps['rows']),2)
        self.assertIn('R5 · L2',explain(target,source)[0]['title'])
        self.assertIsNone(explain(second=('A3','1')))
        self.assertIsNone(explain(held='A2'))
        self.assertIsNone(explain(held='C4'))
        self.assertIsNone(explain(extra='B'))
        self.assertIsNone(explain(change={'C5':['C','Y']}))
        self.assertIsNone(explain(change={'C4':['C','B']}))
        self.assertIsNone(explain(change={'R8':['A','B']}))
        self.assertIsNone(explain(change={'C5':['C','A'],'C4':['A','B']}))

    def test_channel_comparison_uses_verified_positions_and_requires_two_distinct_paths(self):
        from unittest.mock import patch
        def inspect(query, *, side='COM', missing=(), reverse=False, value='33pF',held=()):
            nets,parts,pins,contacts,pairs = {},{},{},{},{}
            def attach(ref,num,net,kind):
                nets.setdefault(net,[]).append((ref,num))
                pins.setdefault(ref,{})[num]=(net,'',kind)
                contacts.setdefault(ref,{})[num]=('',kind)
            for k in ('1','2'):
                a,b,c,common = 'a'+k,'b'+k,'c'+k,'COM' if k=='1' else side
                attach('U'+k,'2',a,'output')
                attach('Q'+k,'3',c,'input')
                for tag,x,y,label in [('R',a,b,'10k'),('R7',b,c,'1k'),('C',b,common,'33pF' if k=='1' else value),
                                      ('L',c,common,'100uH')]:
                    ref = tag+k
                    if ref in missing:
                        continue
                    if reverse and k=='2':
                        x,y = y,x
                    attach(ref,'1',x,'passive')
                    attach(ref,'2',y,'passive')
                    parts[ref]=('Device:'+tag[0],label,'id')
                    pairs[ref]=[x,y]
            index = dict(nets=nets,two_pin=pairs,unresolved=held)
            cmd,*pair = review._saved_question(query)
            self.assertEqual(cmd,'compare')
            with patch.object(review,'_verified_roles',return_value=contacts.get):
                return review._compare_paths(index,parts,pins,{},*pair)
        ask = 'Compare paths from U1.2 and U2.2'
        self.assertIn('Same passive',inspect(ask,reverse=True)[0]['title'])
        changed = inspect('Compare U1 pin 2 with U2 pin 2?',value='330pF')
        self.assertIn('Branch after 1 · C1 (C) 33pF vs C2 (C) 330pF',changed[0]['rows'])
        self.assertIn('Different branch nets',str(inspect(ask,side='OTHER')))
        self.assertIn('no branch',str(inspect(ask,missing=['L2'])))
        self.assertIn('no branch',str(inspect(ask,missing=['C1'])))
        for options in (dict(held=['C1']),dict(missing=['C1','L2']),dict(side='OTHER',missing=['L2'])):
            with self.assertRaisesRegex(ValueError,'Cannot trace'):
                inspect(ask,**options)
        with self.assertRaisesRegex(ValueError,'same direction'):
            inspect('Compare U1.2 vs Q2.3')
        with self.assertRaisesRegex(ValueError,'share signal'):
            inspect('Compare U1.2 with U1.2')
        for query in ('Compare U1.a5 vs U2.2','Compare U2.2 vs U1.A5'):
            with self.assertRaisesRegex(ValueError,'No unique exported contact for U1.A5'):
                review._compare_paths({}, {}, {'U1':{'A5':(), 'a5':()},'U2':{'2':()}}, {},
                                      *review._saved_question(query)[1:])
        for command in ('Change U1.2 to U2.2','Compare U1.2 and U2.2 then remove C2','Compare U2.2'):
            with self.assertRaises(ValueError):
                review._saved_question(command)

    def test_series_explanation_stops_at_taps_parallel_paths_and_uncertain_fit(self):
        from unittest.mock import patch
        ix = dict(nets={'a':[['U1','1'],['R8','2']], 'b':[['R8','1'],['C3','2']],
                        'c':[['C3','1'],['J2','4']]},
                  two_pin={'R8':['b','a'],'C3':['c','b']})
        pins = {r:{} for r in ('R8','C3','U1','J2')}
        for net, ends in ix['nets'].items():
            for r,p in ends:
                pins[r][p]=(net,)
        parts = {'R8':('Device:R',),'C3':('Device:C',)}
        pair = (('U1','1'),('J2','4'))
        def link(index=ix, endpoints=pair, held='', waypoints=None):
            def roles(ref):
                return {} if ref==held else {p:('','passive') for p in pins[ref]}
            with patch.object(review,'_verified_roles',return_value=roles):
                return review._series_link(index,parts,pins,{},endpoints,waypoints=waypoints)
        pins_to_show = []
        self.assertIsNone(link(held='C3',waypoints=pins_to_show))
        self.assertEqual(pins_to_show,[])
        link(waypoints=pins_to_show)
        self.assertEqual(pins_to_show,[('R8','2'),('C3','2')])
        self.assertIn('R8.2 → R8.1',link()['rows'][0])
        self.assertIn('C3.1 → C3.2',link(endpoints=pair[::-1])['rows'][0])
        self.assertIsNone(link(held='C3'))
        tapped = deepcopy(ix)
        tapped['nets']['b'].append(['J7','3'])
        self.assertIsNone(link(tapped))
        parallel = deepcopy(ix)
        parallel['nets']['a'].append(['R9','1'])
        parallel['nets']['c'].append(['R9','2'])
        parallel['two_pin']['R9']=['a','c']
        self.assertIsNone(link(parallel))

    def test_polarized_coupling_is_neither_a_wire_nor_a_general_solver_edge(self):
        pair = (('J4','T'), ('R3','2'))
        ix = dict(nets={'a':[['J4','T'],['C4','2']], 'b':[['R3','2'],['C4','1']]},two_pin={})
        pins = {'C4':{'1':('b',),'2':('a',)},'J4':{'T':('a',)},'R3':{'2':('b',)}}
        parts = {'C4':('Device:C_Polarized','10uF')}
        roles = {'1':('','passive'),'2':('','passive')}
        def inspect(links=None):
            return review._series_link(ix,parts,pins,{},pair,role_reader=lambda r:roles,drawing_links=links)
        self.assertNotIn('Device:C_Polarized',review.components.TWO_PIN_PASSIVES)
        self.assertIsNone(inspect())
        self.assertIsNone(inspect({'C4':['a','b']}))
        link = inspect({'C4':['b','a']})
        self.assertFalse(link['joined'])
        self.assertIn('C4.2 → C4.1',link['rows'][0])
        self.assertIn('10uF',link['rows'][0])
        self.assertIn('Polarity',link['note'])
        roles['1'] = ('','passive+no_connect')
        self.assertIsNone(inspect({'C4':['b','a']}))

    def test_component_loss_needs_drop_and_unambiguous_limit_units(self):
        from fractions import Fraction
        ask=review._saved_question
        expected=('dc_loss','R71',Fraction(7,4),Fraction(125))
        self.assertEqual(ask('DC power in R71 limit 125 milliwatts at 1.75 V drop'),expected)
        self.assertEqual(ask('Calculate DC power in R71 limit 0.125 W with a 1.750V drop?'),expected)
        self.assertEqual(ask('DC power in R71 at 2 V drop'),('dc_loss','R71',2,None))
        self.assertEqual(ask('DC power in R71 limit 125 mW at 1.75 V drop'),expected)
        self.assertEqual(ask('DC power in R71 limit 125mW at 1.75V drop'),expected)
        for task in ('limit 1 mw at 1 V drop','limit 1 MW at 1 V drop','limit 1 Mw at 1 V drop',
                     'limit 1 MW at 1 V drop or 5 mW','at 2 V','at 5 V input',
                     'at 3 mV drop','at 0 V drop','at -2 V drop','at 2 V drop then apply',
                     'limit 0 W at 2 V drop','at 2 V drop unless disabled','at 1 V or 2 V drop'):
            with self.subTest(task=task), self.assertRaises(ValueError):
                ask('DC power in R71 '+task)
        for prefix in ('Do not ', 'Apply ', 'Change R71 to 1k then '):
            with self.assertRaises(ValueError):
                ask(prefix+'DC power in R71 at 1 V drop')

    def test_sense_requires_unambiguous_fitted_resistor_tolerances(self):
        tree = sx.parse('(kicad_sch (symbol (property "Reference" "R19") (property "Value" "10k 1%")))')
        items = {'R19':('Device:R','10k 1%','a')}
        fitted = {'R19':{'value':'10k 1%'}}
        review._sense_markings(tree,items,fitted)
        for label, text in (('Tolerance','5%'),('Effective tolerance','5'),('Tol.', '5'),
                            ('Alternate specification','5%')):
            other = deepcopy(tree)
            other[1].append(['property', json.dumps(label), json.dumps(text)])
            with self.assertRaisesRegex(ValueError,'R19 has another'):
                review._sense_markings(other,items,fitted)
        with self.assertRaisesRegex(ValueError,'fitted'):
            review._sense_markings(tree,items,{'R19':{'fit_review':True}})

    def test_network_power_ceiling_requires_unambiguous_units_and_scope(self):
        from fractions import Fraction as F
        ask = review._saved_question
        base = 'DC power between J3 pin 1 and J3 pin 2 limit '
        self.assertEqual(ask(base+'13.2 milliwatts per resistor at 10 V'),
                         ('dc_power',('J3','1'),('J3','2'),10,None,None,F(66,5)))
        self.assertEqual(ask(base+'13.2 milliwatts each try one resistor at 0.1% at 10 V'),
                         ('dc_power',('J3','1'),('J3','2'),10,None,None,F(66,5),F(1,1000)))
        for invalid in ('0%', '30%', '1', '0.1% and change R2'):
            with self.assertRaises(ValueError):
                ask(base+f'4 milliwatts each try one resistor at {invalid} at 10 V')
        for clause in ('13 MW each','10 mw each','0 milliwatts each','10 milliwatts total',
                       '10 milliwatts each and change R1','-1 milliwatt each','1 milliwatt'):
            with self.assertRaises(ValueError):
                ask(base+clause+' at 1 V')
        tree = sx.parse('(kicad_sch (symbol (property "Reference" "R1") (property "Value" "5k 1%") '
                        '(in_bom yes) (on_board yes) (dnp no)))')
        def inspect(t):
            review._sense_markings(t,dict(R1=('Device:R','5k 1%','u')),dict(R1=dict(fit_review=False)),power=True)
        inspect(tree)
        for key,val in [('DNI','1'),('Fitted','No'),('Resistance','1k'),('Tolerance','2%')]:
            altered = deepcopy(tree)
            altered[1].append(['property',json.dumps(key),json.dumps(val)])
            with self.assertRaisesRegex(ValueError,'R1'):
                inspect(altered)
        for field in ('on_board','in_bom','dnp'):
            altered = deepcopy(tree)
            sx.one(altered[1],field)[1] = 'yes' if field=='dnp' else 'no'
            with self.assertRaisesRegex(ValueError,'fitted'):
                inspect(altered)

    def test_dc_power_needs_explicit_pins_and_volts(self):
        from fractions import Fraction
        text = 'DC power from R12.1 to J2.2 at 3.3 V'
        ask = review._saved_question
        self.assertEqual(ask(text), ('dc_power',('R12','1'),('J2','2'),Fraction(33,10)))
        self.assertEqual(ask(text), ask('Calculate DC power between R12 pin 1 and J2.2 at 3.30V?'))
        measured = text.replace(' at ', ' read J8.2 minus J8.1 limit 25 millivolts at ')
        routed = measured.lower().replace('dc power ', 'dc power tracks 500 microohms/sq ')
        self.assertEqual(review.sheet_network_question(routed), ('dc_layout',ask(measured),500))
        trial = routed.replace(' at ', ' try up to two resistors at 0.25% at ')
        expected = ask(measured)
        self.assertEqual(review.sheet_network_question(trial),
                         ('dc_layout', (*expected[:-1], (*expected[-1],Fraction(1,400),2)), 500))
        for bad in ('two', 'up to three', 'do not use two', 'two or more'):
            with self.assertRaises(ValueError):
                review.sheet_network_question(trial.replace('up to two',bad))
        self.assertEqual(review.sheet_network_question(measured),ask(measured))
        for invalid in ('0','-1','1000000','1.7','500 µΩ','500 then apply'):
            with self.assertRaises(ValueError):
                review.sheet_network_question(routed.replace('500',invalid))
        with self.assertRaises(ValueError):
            review.sheet_network_question('dc power tracks 500 microohms/sq from J1.1 to J1.2 at 3 V')
        power = 'dc power between j5.3 and j5.1 limit 20.5 milliwatts per resistor at 7 v'
        layout = power.replace('dc power ', 'dc power tracks 500 microohms/sq ')
        self.assertEqual(review.sheet_network_question(layout), ('dc_layout',ask(power),500))
        for suffix in (' try one resistor at 1%', ' and apply', ' with a load of 3 kΩ'):
            with self.assertRaises(ValueError):
                review.sheet_network_question(layout.replace(' at 7',suffix+' at 7'))
        self.assertEqual(ask(measured), (*ask(text),None,(('J8','2'),('J8','1'),Fraction(1,40))))
        self.assertEqual(ask(measured),ask('DC power between R12.1 and J2 pin 2 sense J8 pin 2 minus J8.1 within 0.025 V at 3.3V'))
        for bad in ('25 mV','25 MV','-25 millivolts','0 V','25 millivolts then apply'):
            with self.assertRaises(ValueError):
                ask(measured.replace('25 millivolts',bad))
        for trial in ('0%', '0.1', '21%', '1% then change R1', '1% except R2'):
            with self.assertRaises(ValueError):
                ask(measured.replace(' at ', ' try one at '+trial+' at '))
        loaded = text.replace(' at ', ' source 0.05 kohm load 4.7 kΩ on J3.1 at ')
        self.assertEqual(ask(loaded), (*ask(text), (Fraction(50), Fraction(4700), ('J3','1'))))
        for change in ('source 0 ohm load 50 ohm on J3.1', 'source 50 ohm', 'source 50 ohm load 3 ohm',
                       'load 2 ohms on J3.1', 'source 1 mohm load 2 ohm on J3.1'):
            with self.assertRaises(ValueError):
                ask(text.replace(' at ', ' ' + change + ' at '))
        for bad in (text+' if enabled',text+' and apply',text.replace(' V',' mV'),
                    text.replace('3.3','-3.3'),text.split(' at ')[0]):
            with self.assertRaises(ValueError):
                ask(bad)

    def test_gain_requires_explicit_external_values_and_shared_reference(self):
        ask = review._saved_question
        q = 'What is the gain from J7.1 to J8.1 return J7.2 at 1500 Hz source 220 ohms load 8200 ohms?'
        self.assertEqual(ask(q), ('gain', ('J7','1'), ('J8','1'), ('J7','2'), 1500,220,8200))
        compact = 'gain j7.1 to j8.1 return j7.2 at 1.5kHz source 0.22 kOhm load 8.2kΩ'
        self.assertEqual(ask(compact),ask(q))
        self.assertEqual(ask(compact.replace('8.2kΩ','4700Ω'))[-1],4700)
        for invalid in (q.replace(' return J7.2',''), q.replace('220 ohms','0.22 mOhm'),
                        compact.replace('kΩ','MΩ'),compact.replace('kΩ','k'),compact.replace('kHz','mHz'),
                        q.replace('Hz','MHz'), q.replace('8200','-1'), q+' apply', 'Gain J7.1 to J8.1'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                ask(invalid)

    def test_substitution_keeps_load_revision_separate_and_refuses_additional_actions(self):
        ask = review._saved_question
        q = 'gain j1.1 to j2.1 return j1.2 compare l7 with 470 uh at 2 khz source 12 ohm load '
        parsed = ask(q+'12 kohm')
        self.assertEqual(parsed[-1], ('L7','470','UH'))
        self.assertEqual(parsed[:7], ask(q.replace('compare l7 with 470 uh ','')+'12 kohm'))
        self.assertEqual(ask(q+'600 ohm'),parsed[:6]+(600,parsed[-1]))
        for invalid in ('470','1mH','1MH','1mohm','1pF','470 uh then change R2','1uh compare l7 22uh'):
            with self.assertRaises(ValueError):
                ask(q.replace('470 uh',invalid)+'12 ohm')

    def test_direct_feedback_uses_actual_signed_pins_and_keeps_dc_conditions_separate(self):
        from unittest.mock import patch
        self.assertEqual(review._saved_question('How does feedback work at U7 pin 6?'),('feedback','U7','6'))
        with self.assertRaises(ValueError):
            review._saved_question('Explain feedback at U7.6 and change R1')
        # Deliberately nonstandard pin order and a source at a different boundary.
        roles = {'U7':{'6':('OUT','output'),'3':('-IN','input'),'5':('+IN','input'),
                       '2':('V+','power_in'),'4':('V-','power_in')},
                 'U8':{'1':('OUT','output')}}
        ends = {'s':[('U8','1')],'v':[('U7','5')],'a':[('U7','6'),('U7','3')],
                'lo':[('U7','4')],'hi':[('U7','2')]}
        sheet = ['kicad_sch',sx.parse('(lib_symbols (symbol "Device:R") (symbol "Device:C"))')]
        pairs = dict(R1=['s','b'],R2=['b','v'],C1=['b','lo'],R3=['v','lo'])
        parts = {}
        for ref,value in [('R1','2k'),('R2','1k'),('C1','1nF'),('R3','1k')]:
            parts[ref]=('Device:'+ref[0],value,ref)
            sheet.append(sx.parse(f'(symbol (uuid "{ref}") (property "Reference" "{ref}") '
                                  f'(property "Value" "{value}") (exclude_from_sim no))'))
            roles[ref] = {p:('','passive') for p in ('1','2')}
            for number,net in enumerate(pairs[ref],1):
                ends.setdefault(net,[]).append((ref,str(number)))
        index=dict(nets=ends,two_pin=pairs,unresolved=[],components={ref:{'file':'s'} for ref in parts})
        pins = {}
        for net,rows in ends.items():
            for ref,num in rows:
                pins.setdefault(ref,{})[num]=(net,*roles[ref][num])
        def ask(pin='6',findings=(),query=''):
            if query:
                op,ref,pin,*target = review._saved_question(query)
                self.assertEqual((op,ref),('feedback','U7'))
            else:
                target = []
            erc=dict(sheets=[dict(violations=findings)])
            with patch.object(review,'_verified_roles',return_value=lambda k: roles.get(k,{})):
                return str(review._feedback_review(index,parts,pins,{'s':sheet},erc,'U7',pin,*target))
        self.assertIn('0.25 V/V',ask())
        self.assertIn('750 Ω',ask())
        target = 'What value of R3 gives 0.4 V/V DC at U7.6?'
        self.assertIn('2000 Ω → 0.4 V/V (exact nominal match)',ask(query=target))
        self.assertIn('already as close',ask(query=target.replace('0.4','0.25')))
        self.assertIn('comparison held',ask(query=target.replace('R3','R17')))
        with patch.dict(roles,R1={}):
            self.assertNotIn('E24',ask(query=target))
        for wrong in ('Never '+target, target+' if this is safe',target.replace('DC','AC'),target.replace('0.4','0.0')):
            with self.assertRaises(ValueError):
                review._saved_question(wrong)
        self.assertIn('not established',ask('3'))
        self.assertIn('DC ratio held',ask(findings=[dict(type='pin_to_pin',description='wiring error',severity='error')]))
        with patch.dict(roles,R1={}):
            self.assertIn('attenuation unknown',ask())
        with patch.dict(roles['U7'],{'3':('-INB','input')}):
            self.assertIn('not established',ask())
        variant = {'A5':('OUT','output'),'a5':('-IN','input'),'2':('V+','power_in'),
                   '5':('+IN','input'),'4':('V-','power_in')}
        with patch.dict(roles,U7=variant),patch.dict(pins['U7'],{'A5':('a','OUT','output'),'a5':('a','-IN','input')}), \
                patch.dict(ends,a=[('U7','A5'),('U7','a5')]):
            self.assertIn('not established',ask('A5'))
        with patch.dict(pins['U7'],{'3':('s','-IN','input')}):
            self.assertIn('not established',ask())
        with patch.dict(ends,a=ends['a']+[('U8','1')]):
            self.assertIn('not established',ask())
        with patch.dict(ends,a=ends['a']+[('R9','1')]), patch.dict(parts,R9=('Device:R','0R','R9')), \
                patch.dict(pairs,R9=['a','lo']), patch.dict(roles,R9=roles['R1']):
            self.assertIn('DC ratio held',ask())
            self.assertNotIn('V/V',ask())
        with patch.dict(parts,R1=('Device:R','3k','R1')):
            self.assertIn('DC ratio held',ask())

    def test_isolated_transfer_needs_exact_boundaries_one_return_and_no_hidden_load(self):
        from unittest.mock import patch
        question = ('Isolated gain U1.2 to U2.3 return C4.2 compare C4 with 22nF '
                    'at 10kHz source 50 ohm load 100 kohm')
        self.assertEqual(review._saved_question(question)[0],'isolated')
        self.assertEqual(review._saved_question(question[9:])[0],'gain')
        with self.assertRaises(ValueError):
            review._saved_question(question.replace(' source 50 ohm',''))
        libs = sx.parse('(lib_symbols (symbol "Device:C") (symbol "Device:R"))')
        sheet = ['kicad_sch',libs]
        ends = {'a':[('U1','2')],'c':[('U2','3')]}
        parts = {}
        roles = {'U1':{'2':('out','output')}, 'U2':{'3':('in','input')}}
        pairs = dict(R1=['a','b'],R2=['b','c'],C4=['b','g'],R3=['c','g'])
        for ref,value in [('R1','470R'),('R2','4.7k'),('C4','2.2nF'),('R3','4.7k')]:
            parts[ref]=('Device:'+ref[0], value,ref)
            sheet.append(sx.parse(f'(symbol (uuid "{ref}") (property "Reference" "{ref}") '
                                  f'(property "Value" "{value}") (exclude_from_sim no))'))
            roles[ref]={p:('','passive') for p in ('1','2')}
            for i,net in enumerate(pairs[ref],1):
                ends.setdefault(net,[]).append((ref,str(i)))
        pins = {}
        for net,entries in ends.items():
            for ref,pin in entries:
                pins.setdefault(ref,{})[pin]=(net,*roles[ref][pin])
        index=dict(nets=ends,two_pin=pairs,unresolved=[],components={ref:{'file':'s'} for ref in parts})
        warning=dict(type='lib_symbol_issues',severity='warning',items=[],
                     description="The current configuration does not include the symbol library 'supplier'")
        def estimate(query=question,issue=warning):
            erc=dict(ignored_checks=[],sheets=[dict(path='/',uuid_path='/id',violations=[issue])])
            with patch.object(review,'_verified_roles',return_value=roles.get):
                return review._isolated_gain(index,parts,pins,{'s':sheet},erc,*review._saved_question(query)[1:])
        text=str(estimate())
        for item in ('0.4613 V/V','0.3823 V/V','1 warning','supplier','Ideal return','Active devices replaced'):
            self.assertIn(item,text)
        for change in (dict(severity='error'),dict(excluded=True),dict(type='power_pin_not_driven'),
                       dict(description='library mismatch')):
            with self.assertRaisesRegex(ValueError,'ERC'):
                estimate(issue=dict(warning,**change))
        for invalid in (question.replace('C4.2','C4.1'),question.replace('U1.2 to U2.3','U2.3 to U1.2'),
                        question.replace('compare C4','compare C5'),question.replace('100 kohm','0 ohm')):
            with self.assertRaises(ValueError):
                estimate(invalid)
        sheet[-1].append(sx.parse('(property "Sim.Model" "other")'))
        with self.assertRaisesRegex(ValueError,'custom models'):
            estimate()
        sheet[-1].pop()
        libs[1].append(sx.parse('(exclude_from_sim yes)'))
        with self.assertRaisesRegex(ValueError,'embedded passive model'):
            estimate()
        libs[1].pop()
        ends['b'].append(('R9','1'))
        with self.assertRaisesRegex(ValueError,'single passive path'):
            estimate()

    def test_gain_does_not_silently_replace_models_or_skip_symbols(self):
        sheet = sx.parse('(kicad_sch (symbol (uuid "z") (property "Reference" "C5") '
                         '(property "Value" "10n") (exclude_from_sim no)))')
        parts = {'C5':('Device:C','10n','z')}
        review._passive_sources(sheet,parts)
        for extra in ('(property "Sim.Device" "C")', '(property "Spice_Model" "other")',
                      '(property "Value" "100n")'):
            changed = deepcopy(sheet)
            changed[1].append(sx.parse(extra))
            with self.assertRaises(ValueError):
                review._passive_sources(changed,parts)
        with self.assertRaises(ValueError):
            review._passive_sources(sheet+[sheet[1]],parts)
        sheet[1][-1][1] = 'yes'
        with self.assertRaises(ValueError):
            review._passive_sources(sheet,parts)

    def test_cross_sheet_question_is_one_exact_read_only_request(self):
        ask = review._saved_question
        for text in ('What should I check before sharing this project?', 'Review the handoff for my design',
                     'Is the board ready to share?', 'What do I review before sending my project?'):
            self.assertEqual(ask(text), ('handoff',))
        for text in ('Do not check handoff for this design', 'Is my project ready to share and ship?',
                     'Send my board', 'Is the project ready to manufacture?', 'Check handoff for my board and edit D5'):
            with self.assertRaises(ValueError):
                ask(text)
        for text in ('Check libraries', 'Which local library files are missing?', 'Are any project libraries missing?'):
            self.assertEqual(ask(text), 'libraries')
        for text in ('Check parts before ordering', 'Compare BOM fields', 'check order fields'):
            self.assertEqual(ask(text), 'orders')
        self.assertEqual(ask('Show IC7'), (('IC7',None),))
        self.assertEqual(ask('Where does J3 pin A1 go?'), (('J3','A1'),))
        self.assertEqual(ask('what connects to ic7.12?'), (('IC7','12'),))
        for text in ('Is IC7.12 connected to J3.A1?', 'Are IC7 pin 12 and J3:A1 on the same net?'):
            self.assertEqual(ask(text), (('IC7','12'),('J3','A1')))
        for wording in ("What sets IC9's voltage?", "How is IC9 output voltage set?", "What sets the voltage on IC9?",
                        "How is the output of IC9 set?"):
            self.assertEqual(ask(wording), ('divider', 'IC9'))
        self.assertEqual(ask('What supplies IC8 pin 2?'), ('supply','IC8','2'))
        self.assertEqual(ask('What powers U12?'), ('supply','U12',None))
        self.assertEqual(ask('What drives ic7 pin A1?'), ('supply','IC7','A1'))
        self.assertEqual(ask('What drives pin 6 on U4?'), ('supply','U4','6'))
        self.assertEqual(ask('What supplies pin #A1 of ic7?'), ('supply','IC7','A1'))
        for text in ('Set IC9 to 5V', 'What sets the voltage on U1 if R7 is absent?', 'Change what powers U1', 'What powers U1 and U2?', 'Show power inputs on J3.2',
                     'Do not check what drives pin 6 on U4', 'What drives pin 6 of U4 and enable it?',
                     'Check parts before ordering and buy them', 'Do not compare BOM fields', 'Copy project libraries', 'Do not check libraries',
                     'Connect J3.4 to U1.3','What connects to R1 and remove R3?',
                     'Do not show R3','Is R1.1 connected to R1.1?', 'Show R1\n','U2.3 or R1.4',None):
            with self.assertRaises(ValueError):
                ask(text)

    def test_hierarchy_erc_keeps_exact_instance_and_affected_item_scope(self):
        self.assertEqual(review._saved_question('Check ERC'),('erc',None))
        self.assertEqual(review._saved_question('check electrical rules on u2'),('erc','U2'))
        for text in ('Skip ERC','Check ERC then apply','Do not check ERC U2'):
            with self.assertRaises(ValueError):
                review._saved_question(text)
        report = export_erc()
        root, = report['sheets']
        other = deepcopy(root)
        report['sheets'].append(other)
        other.update(path='/Analog/',uuid_path=root['uuid_path']+'/'+uid(2))
        root['violations'][0]['items'][0].update(description='Symbol U20 [A]')
        other['violations'][0].update(severity='error',excluded=True,comment='Check\nagain')
        other['violations'][0]['items'][0].update(description='Symbol U2 [A]',uuid=uid(4))
        instances=[dict(ids=(),names=()),dict(ids=(uid(2),),names=('Analog',))]
        closure=({},instances,{},root['uuid_path'][1:],'x')
        def check(doc, focus='U2', stamp=uid(4)):
            return review._saved_erc(Path(report['source']),json.dumps(doc).encode(),closure,focus,
                                     {('U2',stamp):'/Analog/'})
        rows = check(report)
        self.assertIn('0 errors · 1 warning · 1 exclusion',rows[0]['rows'][0])
        self.assertIn('1 exclusion',rows[1]['title'])
        self.assertIn('Comment · Check\nagain'.replace('\n',r'\n'),rows[1]['rows'])
        self.assertIn('symbol on /Analog/',str(rows))
        self.assertNotIn('symbol on',str(check(report,stamp=uid(9))))
        self.assertIn('Disabled checks',str(rows))
        self.assertNotIn('Symbol U20',str(rows))
        self.assertIn('Symbol U20',str(check(report,None)))
        for altered in (dict(path='/P/'),dict(uuid_path=root['uuid_path']),
                        dict(violations=[dict(other['violations'][0],items=[{}])])):
            bad = deepcopy(report)
            bad['sheets'][1].update(altered)
            with self.assertRaises(ValueError):
                check(bad)
        with self.assertRaises(ValueError):
            check(export_erc())
        with self.assertRaises(ValueError):
            review.check.field.read_erc(Path(report['source']),json.dumps(report).encode(),root['uuid_path'])

    def test_crystal_followup_is_one_named_scenario_only(self):
        self.assertEqual(review._saved_question('What load does X3 see?'),('crystal','X3',None))
        self.assertEqual(review._saved_question('check Y1 with 2.5 pF stray'),('crystal','Y1','2.5'))
        self.assertEqual(review._saved_question('Check crystal Y2'),('crystal','Y2',None))
        for request in ('Check Y1 with -3 pF stray','Check Y1 with 5 nF stray',
                        'Change Y1 with 1 pF stray','Check Y1 with 1 pF stray and apply'):
            with self.assertRaises(ValueError):
                review._saved_question(request)

    def test_see_the_other_side_of_a_resistor_without_inventing_a_driver(self):
        from unittest.mock import patch
        parts = {'J2':('Connector:Conn_01x02_Pin','Header','a'),
                 'R7':('Device:R','3K3','b'), 'U9':('Device:Other','Supply','c')}
        pins = {'J2':{'2':('LINE','Pin_2','passive')},
                'R7':{'1':('LINE','','passive'),'2':('BIAS','','passive')},
                'U9':{'3':('BIAS','VOUT','power_out')}}
        index = dict(nets={'LINE':[['J2','2'],['R7','1']], 'BIAS':[['U9','3'],['R7','2']]},
                     assembly={'R7':dict(value='3K3')})
        roles = {k:{n:row[1:] for n,row in contacts.items()} for k,contacts in pins.items()}
        def trace():
            with patch.object(review,'_verified_roles',return_value=lambda ref:roles[ref]) as verify:
                result = review.resistor_neighbor(index,parts,pins,{},'J2','2')
                if result:
                    self.assertTrue(verify.call_args.kwargs['verify_fit'])
                return result
        headline,details,target=trace()
        self.assertIn('other pin R7.2 on BIAS',headline)
        self.assertEqual(target,('R7','2'))
        self.assertIn('U9.3 (power out)',details)
        self.assertIn('Separate net',details)
        with patch.dict(roles, U9={}):
            self.assertNotIn('U9.3',trace()[1])
        with patch.dict(index['assembly']['R7'],value='1k'):
            self.assertIsNone(trace())
        for replacement in ({}, {'1':('','passive'),'2':('','output')},
                            {'1':('','passive'),'2':('','passive+no_connect')}):
            with patch.dict(roles,R7=replacement):
                self.assertIsNone(trace())
        with patch.dict(pins['R7'],{'2':('LINE','','passive')}):
            self.assertIsNone(trace())
        parts['R8']=parts['R7']
        index['nets']['LINE'].append(['R8','2'])
        self.assertIsNone(trace())

    def test_saved_feed_keeps_regulator_and_fuse_nets_separate(self):
        stage = dict(output='VOUT', refs=['IC7','L1','R1'], checks=['Check fitted part.'],
                     nominal='3.2000 V if regulating')
        index = dict(nets={'VOUT': [], 'VIN':[['F7','2']], 'EXT':[['F7','1'],['P1','2']]},
                     dividers={'FB':stage}, two_pin={'F7':['EXT','VIN']}, unresolved=[],
                     components={'P1':dict(sheet='/Input/')})
        parts = {'F7':('Device:Fuse','0.5A','f')}
        pins = {'IC7':{'2':('VIN','VIN','power_in')}}
        roles = {'IC7':{'2':('VIN','power_in'),'10':('PH','output')},
                 'L1':{'1':('~','passive')}, 'R1':{'1':('~','passive')},
                 'P1':{'2':('VBUS','passive')}, 'F7':{'1':('~','passive'),'2':('~','passive')}}
        def read():
            return review._saved_feed(index, parts, pins, lambda ref:roles.get(ref, {}), 'VOUT')
        info, rows, alerts = read()
        self.assertIn('3.2000 V if regulating', str(info))
        self.assertEqual(alerts, stage['checks'])
        self.assertIn('/Input/ · P1.2',rows)
        self.assertIn('Two distinct nets',str(rows))
        index['nets']['VIN'].append(['TP2','1'])
        self.assertIn('TP2.1', str(read()[2]))
        index['unresolved'].append('P1')
        self.assertNotIn('P1.2',str(read()))
        index['unresolved'].clear()
        del roles['F7']
        self.assertNotIn('P1.2',str(read()))
        del roles['L1']
        self.assertNotIn('3.2000',str(read()))
        index['dividers']['other'] = stage
        self.assertIn('Multiple switching stages',str(read()))
        self.assertNotIn('3.2000',str(read()))

    def test_external_power_question_requires_verified_roles_and_does_not_grant_pcb_ownership(self):
        from experiments.native_editor_v1 import signal_links as links
        terminals = {'J8':('Connector_Generic:Conn_01x01','In',uid(1)),
                     'U7':('X:Load','Load',uid(2))}
        root = sx.parse(f'''(kicad_sch(uuid "{uid(3)}")
            (lib_symbols (symbol "X:Load"(symbol "Load_1_1"
                (pin power_in line(name "VIN")(number "1"))))
              (symbol "Connector_Generic:Conn_01x01"(symbol "Conn_01x01_1_1"
                (pin passive line(name "Pin_1")(number "1")))))
            (symbol(lib_id "X:Load")(uuid "{uid(2)}")(property "Reference" "U7")(pin "1"))
            (symbol(lib_id "Connector_Generic:Conn_01x01")(uuid "{uid(1)}")
             (property "Reference" "J8")(pin "1")))''')
        contacts={'J8':{'1':('IN','Pin_1','passive')},'U7':{'1':('IN','VIN','power_in')}}
        index=dict(nets={'IN':[['J8','1'],['U7','1']]},project_issues={'J8':'','U7':''},unresolved=['J8','U7'])
        def read():
            return links._unbound_power(index,terminals,contacts,{'x':root},[dict(ids=(),names=(),file='x')],'x','Saved')
        brief,detail=read()
        self.assertIn('blank',brief)
        self.assertIn('Check external wiring at J8.1',brief)
        self.assertIn('No PCB match',str(detail))
        index['project_issues']['J8']='Different'
        self.assertNotIn('J8.1',str(read()))
        index['project_issues']['J8']=''
        for row in [('IN','Other','passive'),('IN','Pin_1','power_out')]:
            contacts['J8']['1']=row
            self.assertNotIn('J8.1',str(read()))
        contacts['J8']['1']=('IN','Pin_1','passive')
        root.append(sx.parse(f'(wire(uuid "{uid(1)}"))'))
        self.assertNotIn('J8.1',str(read()))

    def test_saved_supply_pair_requires_both_verified_power_pins_on_one_net(self):
        sheet = sx.parse(f'''(kicad_sch
            (lib_symbols (symbol "X:Load"(symbol "Load_1_1"
             (pin power_in line(name "VCC")(number "1"))(pin power_in line(name "GND")(number "2")))))
            (symbol(lib_id "X:Load")(uuid "{uid(1)}")(pin "1")(pin "2")))''')
        parts = {'U5':('X:Load','A',uid(1))}
        contacts = {'U5':{'1':('N','VCC','power_in'),'2':('N','GND','power_in')}}
        index = dict(components={'U5':dict(file='x',path='/'+uid(1),pins=['1','2'],sheet='/')},
                     assembly={'U5':dict(path='/'+uid(1),flags=[])},nets={'N':[['U5','1'],['U5','2']]})
        def ask():
            return review._saved_power(index,parts,contacts,{'x':sheet},'U5','2')[0]
        self.assertIn('U5.1 (VCC) and U5.2 (GND) share N', ask()['checks'][0])
        from experiments.native_editor_v1 import signal_links as links
        index['unresolved'] = []
        summary,_ = links._power_overview(index,parts,contacts,{'x':sheet},'Saved')
        self.assertIn('U5.1 (VCC) and U5.2 (GND) share N',summary)
        self.assertIn('What powers U5?',summary)
        index['unresolved'] = ['U5']
        summary,_ = links._power_overview(index,parts,contacts,{'x':sheet},'Saved')
        self.assertNotIn('share N',summary)
        self.assertIn('Unverified · U5',summary)
        self.assertIn('1 of 1 parts',summary)
        incomplete = dict(index, components={}, unresolved=['U5','L9'])
        summary,_ = links._power_overview(incomplete,parts,contacts,{'x':sheet},'Saved')
        self.assertIn('1 of 2 parts',summary)
        self.assertIn('Unverified · U5',summary)
        index['unresolved'] = []

        contacts['U5']['2'] = ('N','VSS','power_in')
        with self.assertRaises(ValueError):
            ask()

    def test_supply_follows_an_inductor_without_treating_a_switch_as_a_short(self):
        blocks = {
            'A1':('Load:Core', {'1':('rail','VDD','power_in')}),
            'L8':('Device:L', {'1':('rail','1','passive'),'2':('pulse','2','passive')}),
            'IC9':('Regulator_Switching:Part', {
                '3':('pulse','SW','power_out'),'4':('high','VIN','power_in'),
                '1':('control','EN','input'),'5':('return','GND','power_in')}),
            'Q9':('Transistor_FET:Part', {'1':('gate','G','input'),'2':('high','D','passive'),
                                          '3':('from-port','S','passive')}),
            'D3':('Device:D_Schottky', {'1':('from-port','K','passive'),'2':('cable','A','passive')}),
            'J1':('Connector:Port', {'9':('cable','VBUS','passive')}),
            'F1':('Device:Fuse', {'1':('rail','~','passive'),'2':('spare','~','passive')}),
            'X1':('Connector:Alternate', {'2':('spare','A','passive')}),
        }

        def ask(*, omit=(), other=None, inactive=(), extra_load=0, traces=None):
            design = {**blocks, **(other or {})}
            index = dict(components={},assembly={},nets={},two_pin={'F1':['rail','spare']},unresolved=[])
            parts, contacts, libraries, placed = {}, {}, [], []
            for i,(key,(library,pins)) in enumerate(design.items(),1):
                if key in omit:
                    continue
                stamp = uid(i)
                parts[key] = library,'demo',stamp
                signals = contacts[key] = dict(pins)
                if key=='A1':
                    signals.update({str(2+n):('rail','VDD','power_in') for n in range(extra_load)})
                pin_text = ''
                for n,(net,name,role) in signals.items():
                    index['nets'].setdefault(net,[]).append([key,n])
                    pin_text += f'(pin {role} line(name "{name}")(number "{n}"))'
                if library not in [lib for lib,body in libraries]:
                    libraries.append((library,f'(symbol "{library}"(symbol "{library.split(":")[1]}_1_1"{pin_text}))'))
                placed.append(f'(symbol(lib_id "{library}")(uuid "{stamp}"))')
                index['components'][key] = dict(file='root',path='/'+stamp,pins=list(signals),sheet='/power/')
                index['assembly'][key] = dict(path='/'+stamp,flags=['dnp'] if key in inactive else [])
            sheet = sx.parse('(kicad_sch(lib_symbols'+''.join(body for _,body in libraries)+')'+''.join(placed)+')')
            return review._saved_power(index,parts,contacts,{'root':sheet},'A1',traces=traces)[0]

        result = ask()
        self.assertIn('IC9.3 SW connects through L8 to rail',result['note'])
        # The next tool is selected from verified contacts only, never
        # by interpreting text in a component, role or displayed finding.
        def trace(*, omit=('F1',), **extra):
            traces = {}
            feedback = {'IC9':(blocks['IC9'][0],{**blocks['IC9'][1],'6':('sense','FB','input')})}
            ask(omit=omit,other={**feedback,**extra},traces=traces)
            return traces.get('rail',('',None))[1]
        self.assertEqual(trace(),'IC9')
        self.assertIsNone(trace(omit=()))
        self.assertIsNone(trace(IC9=blocks['IC9']))
        self.assertIsNone(trace(U6=('Lib:Aux',{'1':('rail','OUT','power_out')})))
        self.assertIsNone(trace(U6=('Lib:Aux',{'1':('rail','I/O','bidirectional')})))
        self.assertIsNone(trace(TP=('Lib:TP',{'1':('pulse','P','passive')})))
        self.assertIsNone(trace(L2=('Device:L',{'1':('rail','1','passive'),'2':('pulse','2','passive')})))
        self.assertIn('IC9.5 GND · no verified peer',result['note'])
        self.assertIn('fuse also touches',result['note'])
        self.assertIn('gate Q9.1 on gate',str(result['rows']))
        self.assertIn('J1.9 VBUS',str(result['rows']))
        self.assertIn('X1.2',str(result['rows']))
        self.assertIn('No current path assumed',str(result['rows']))
        self.assertFalse(result['joined'])
        self.assertNotIn('J1.9',str(ask(inactive=('Q9',))))
        self.assertIn('IC9.4 VIN · no verified peer',ask(omit=('Q9',))['note'])
        self.assertIn('ambiguous',ask(inactive=('IC9',))['note'])
        self.assertIn('ambiguous',ask(other={'TP1':('Test:Probe',{'1':('pulse','P','passive')})})['note'])
        self.assertIn('source sharing',ask(other={'U6':('Lib:Aux',{'1':('rail','OUT','power_out')})})['note'])
        dense = ask(extra_load=19)
        self.assertIn('details omitted',dense['note'])
        self.assertIn('X1.2',str(dense['rows']))
        self.assertEqual(len(dense['rows']),24)

        # An ordinary input, with no switch stage, can also have a
        # protection branch. A remote supply pin isn't a declared driver.
        supply = {
            'D8':('Device:D',{'1':('rail','A','passive'),'2':('side','K','passive')}),
            'P2':('Device:Polyfuse',{'1':('remote','','passive'),'2':('side','','passive')}),
            'Z3':('Custom:Module',{'P1':('remote','VREF','power_in')}),
        }
        def ordinary(extra=None, **kwargs):
            return ask(omit=('L8','F1'), other={**supply,**(extra or {})}, **kwargs)
        seen = {}
        detail = ordinary(traces=seen)
        self.assertIn('D8.1 A / D8.2 K',seen['rail'][0])
        self.assertIsNone(seen['rail'][1])
        self.assertIn('P2.2 / P2.1',str(detail['rows']))
        self.assertIn('Z3.P1 VREF · power in',str(detail['rows']))
        self.assertIn('No current path assumed',str(detail['rows']))
        self.assertFalse(detail['joined'])
        for component in supply:
            self.assertNotIn('Z3.P1',str(ordinary(inactive=(component,))))
        for changed in [
            {'D8':('Device:D',{'1':('rail','A','passive'),'2':('rail','K','passive')})},
            {'P2':('Device:Polyfuse',{'1':('remote','','input'),'2':('side','','passive')})},
            {'P2':('Device:R',supply['P2'][1])},
            {'U6':('Lib:Aux',{'1':('rail','OUT','power_out')})}
        ]:
            self.assertNotIn('Z3.P1',str(ordinary(changed)))

        # A different board has a directly switched supply. Its enable
        # reaches a configurable pin, never a verified regulator or voltage.
        switched = {
            'M1':('Transistor_FET:Load',{'4':('rail','D','passive'),'7':('raw','S','passive'),
                                         '2':('bias','G','input')}),
            'R88':('Device:R',{'1':('enable-node','~','passive'),'2':('bias','~','passive')}),
            'M4':('Transistor_FET:Level',{'3':('enable-node','D','passive'),'2':('common','S','passive'),
                                          '1':('signal','G','input')}),
            'A3':('Logic:Part',{'K4':('signal','CTRL','bidirectional')}),
        }
        def gated(extra=None,**options):
            return ask(omit=('F1','L8'),other={**switched,**(extra or {})},**options)
        decisions = {}
        observed = gated(traces=decisions)
        self.assertEqual(decisions,{})
        self.assertFalse(observed['joined'])
        self.assertIn('Switch state unknown',observed['note'])
        self.assertIn('M4.1 shares a net with A3.K4', observed['note'])
        self.assertIn('M1.4 D on rail',str(observed['rows']))
        self.assertIn('R88.2 on bias',str(observed['rows']))
        self.assertIn('CTRL (bidirectional)',str(observed['rows']))
        dense = gated(extra_load=20)
        self.assertIn('See the full gate connections in KiCad',dense['note'])
        self.assertNotIn('below',dense['note'])
        self.assertEqual(len(dense['rows']),21)
        for part in switched:
            self.assertNotIn('A3.K4',str(gated(inactive=(part,))))
        for changed in [
            {'A3':('Logic:Part',{'K4':('signal','CTRL','input')})},
            {'M4':('Transistor_FET:Level',{**switched['M4'][1],'1':('bias','G','input')})},
            {'M4':('Transistor_FET:Level',{**switched['M4'][1],'3':('enable-node','D','output')})},
            {'M1':('Transistor_FET:Load',{**switched['M1'][1],'7':('rail','S','passive')})},
            {'M5':switched['M1']},
            {'R88':('Device:C',switched['R88'][1])},
            {'TP1':('Test:Point',{'3':('enable-node','T','passive')})},
            {'U6':('Lib:Aux',{'1':('rail','OUT','power_out')})},
        ]:
            with self.subTest(change=changed):
                self.assertNotIn('A3.K4',str(gated(changed)))

    def test_saved_power_requires_embedded_roles_and_export_agreement(self):
        sheet = sx.parse(f'''(kicad_sch
            (lib_symbols
                (symbol "X:Load"(symbol "Load_1_1"(pin power_in line (name "RET")(number "1"))))
                (symbol "X:Other"(symbol "Other_1_1"(pin power_out line(name "GND")(number "4")))))
            (symbol(lib_id "X:Load")(uuid "{uid(1)}")(pin "1"))
            (symbol(lib_id "X:Other")(uuid "{uid(2)}")(pin "4")))''')
        parts = {'U1':('X:Load','A',uid(1)), 'U2':('X:Other','B',uid(2))}
        contacts = {'U1':{'1':('line','RET_1','power_in')}, 'U2':{'4':('line','GND','power_out')}}
        index = dict(components={},assembly={},nets={'line':[['U1','1'],['U2','4']]})
        for r,(_,_,stamp) in parts.items():
            index['components'][r] = dict(file='x',path='/'+stamp,pins=list(contacts[r]),sheet='/')
            index['assembly'][r] = dict(path='/'+stamp,flags=[])
        def ask(ref='U1', pin=None):
            return review._saved_power(index,parts,contacts,{'x':sheet},ref,pin)[0]
        self.assertEqual(ask(),ask(pin='1'))
        self.assertIn('U2.4 is named GND',ask()['checks'][0])
        self.assertIn('no declared power inputs',ask('U2')['title'])
        from experiments.native_editor_v1 import signal_links as links
        second = deepcopy(sx.children(sheet,'symbol')[1])
        sx.one(second,'uuid')[1] = f'"{uid(3)}"'
        added = deepcopy(index)
        added.update(unresolved=[])
        added['components']['U3'] = dict(added['components']['U2'],path='/'+uid(3))
        added['assembly']['U3'] = dict(path='/'+uid(3),flags=[])
        added['nets']['line'].append(['U3','4'])

        def survey():
            return links._power_overview(added,dict(parts,U3=('X:Other','B',uid(3))),
                                         dict(contacts,U3=contacts['U2']),{'x':sheet+[second]},'Saved')
        self.assertIn('multiple declared power outputs · U2.4, U3.4',survey()[0])
        added['assembly']['U3']['flags'] = ['dnp']
        self.assertNotIn('multiple declared',survey()[0])
        self.assertIn('Unverified · U3',survey()[0])
        output = deepcopy(contacts)
        output['U2']['4'] = ('line','GND','power_out+no_connect')
        summary,notes = links._power_overview(dict(index,unresolved=[]),parts,output,{'x':sheet},'Saved')
        self.assertIn('U2.4 GND · power output exported as unconnected', summary)
        self.assertNotIn('What powers U2',summary)
        self.assertIn('intentional',str(notes))
        for flags, path, kind in ((['dnp'],'/'+uid(2),'power_out'),([], '/other','power_out'),
                                  ([], '/'+uid(2),'input'),([], '/'+uid(2),'power_out+no_connect')):
            index['assembly']['U2'] = dict(path=path,flags=flags)
            contacts['U2']['4'] = ('line','GND',kind)
            self.assertIn('unconfirmed',ask()['checks'][0])
            self.assertNotIn('Declared outputs',ask()['note'])
        with self.assertRaises(ValueError):
            ask(pin='2')
        sx.children(sheet,'symbol')[0][-1].append(['alternate','"X"'])
        with self.assertRaises(ValueError):
            ask()

    def test_filtered_supply_keeps_pin_order_unknowns_and_competing_outputs(self):
        parts = {'Z3':('Device:FerriteBead',), 'U7':('Regulator:Example',),
                 'J1':('Connector_Generic:Header',), 'C2':('Device:C',)}
        index = dict(nets={'measured':[['Z3','2']],
                           'other':[['Z3','1'],['U7','4'],['J1','3'],['C2','1']]},
                     two_pin={'Z3':['other','measured']}, unresolved=[])
        pins = {'Z3':{'1':('~','passive'),'2':('~','passive')}, 'J1':{'3':('~','passive')},
                'U7':{'4':('VO','power_out')}, 'C2':{}}

        def ask():
            return review._bead_contacts(index, parts, pins.get, 'measured', 'IC2.A1 VBUS')

        lines, checks = ask()
        self.assertIn('IC2.A1 VBUS · Z3.2 ↔ Z3.1 on other with U7.4 (power output)', lines)
        self.assertIn('J1.3 (connector)', lines[1])
        self.assertIn('Separate nets',lines[-1])
        self.assertIn('1 unconfirmed', checks[0])
        self.assertNotIn('competing', str(checks))
        pins['J1']['3'] = ('S','tri_state')
        self.assertIn('competing outputs', str(ask()[1]))
        index['unresolved'] = ['U7']
        self.assertEqual(ask()[0], [])
        index['unresolved'] = []
        pins['Z3']['2'] = ('~','passive+no_connect')
        self.assertEqual(ask()[0], [])
        pins['Z3']['2'] = ('~','passive')
        index['two_pin']['Z3'].reverse()
        self.assertEqual(ask()[0], [])
        index['two_pin']['Z3'].reverse()
        index['nets']['other'].remove(['Z3','1'])
        self.assertEqual(ask()[0], [])
        parts['Z3'] = ('Device:C',)
        self.assertEqual(ask(), ([], []))

    def test_supply_query_can_resolve_explicit_alt_pins_without_qualifying_other_tools(self):
        lib = '(alternate "RX" input line)'
        text = (f'(kicad_sch(lib_symbols(symbol "Demo:Chip"(symbol "Chip_1_1"'
                f'(pin power_in line(name "VSS")(number "2"))(pin bidirectional line(name "A"){lib}(number "3")))))'
                f'(symbol(lib_id "Demo:Chip")(uuid "{uid(2)}")(pin "2"(uuid "{uid(3)}"))'
                f'(pin "3"(uuid "{uid(4)}")(alternate "RX"))))')
        ix = dict(components={'IC1':dict(file='s',sheet='/',path='/'+uid(2),pins=['2','3'])},
                  assembly={'IC1':dict(path='/'+uid(2),flags=[])},unresolved=[],
                  nets={'O':[['IC1','2']], 'SIG':[['IC1','3']]})
        parts = {'IC1':('Demo:Chip','Thing',uid(2))}
        pins = {'IC1':{'2':('O','VSS','power_in+no_connect'),'3':('SIG','RX_3','input')}}
        def read(t=text, pin=None):
            return review._saved_power(ix,parts,pins,{'s':sx.parse(t)},'IC1',pin)[0]
        self.assertFalse(review._verified_roles(ix,parts,pins,{'s':sx.parse(text)})('IC1'))
        self.assertIn('power input marked',read()['note'].lower())
        self.assertIn('PCB assignments unverified',read()['note'])
        self.assertIn('RX',str(read(pin='3')['rows']))
        for changed in (text.replace(lib,lib*2),text.replace(lib,''),text.replace('RX','Rx',1),
                        text.replace('input','output'),text.replace(uid(3),uid(4)),
                        text.replace('(pin "2"','(pin "3"'),text.replace('RX','ALT')):
            with self.assertRaises(ValueError):
                read(changed)
        for label,kind in [('A','input'),('RX','passive'),('RX_2','input')]:
            pins['IC1']['3']=('SIG',label,kind)
            with self.assertRaises(ValueError):
                read()
        for query in ('IC1','IC1.2'):
            group = review._saved_component(ix,pins,review._saved_question(query))[0]
            self.assertIn('no-connect',str(group['rows']).lower())
        with self.assertRaises(ValueError):
            review._saved_component(ix,pins,(('IC1','2'),('IC1','3')))

    def test_marked_passive_supply_pin_in_a_separate_group_is_still_reported(self):
        from unittest.mock import patch
        from experiments.native_editor_v1 import signal_links as sl
        stamp = uid(1)
        comp = dict(file='S',sheet='/',path='/'+stamp,pins=['1','2','3'])
        index = dict(sheets=1,components={'U1':comp},unresolved=[],nets={
            'VCC':[['U1','1']], 'N':[['U1','2']], 'NC':[['U1','3']]})
        contacts = {'U1':{'1':('VCC','VIN','power_in'), '2':('N','RET','passive+no_connect'),
                          '3':('NC','IO','passive+no_connect')}}
        roles = lambda ref: {n:entry[1:] for n,entry in contacts[ref].items()}
        symbol = ['symbol',['uuid',stamp]]
        root = ['kicad_sch',symbol,['wire',['uuid',stamp]]]
        with patch.object(review,'_verified_roles',return_value=roles), patch.object(
                review.components,'supply_requirements',return_value={'2':'Verify this return.'}), patch.object(
                sl,'saved_endpoint_labels',return_value=({'U1':{'2':'return'}},{})) as labels:
            def ask():
                return review._saved_power(index,{'U1':('Demo:Part','Part',stamp)},contacts,
                                           {'S':root},'U1',boards=[[]])
            groups = ask()
            self.assertEqual([g['title'] for g in groups],['U1 · RET · no-connect','VCC'])
            self.assertIn('Verify this return.',groups[0]['checks'])
            self.assertIn('PCB assignments unverified',groups[0]['note'])
            labels.assert_not_called()
            root.pop()
            self.assertIn('PCB label return',str(ask()[0]['rows']))

    def test_hierarchy_lookup_keeps_missing_and_ambiguous_ownership_visible(self):
        index = dict(components={'IC7':dict(pins=['12'],sheet='/A/',file='child.kicad_sch'),
                                 'J3':dict(pins=['A1'],sheet='/B/',file='b.kicad_sch')},
                     assembly={'IC7':dict(flags=[]),'J3':dict(flags=['dnp'])},
                     unresolved=['U8'],nets={'line':[['IC7','12'],['J3','A1'],['U8','4']]})
        pins = {r:{n:('line','SIGNAL','passive')} for r,n in index['nets']['line']}
        def read(text):
            return review._saved_component(index,pins,review._saved_question(text))
        rows = read('IC7.12')
        self.assertIn('2 other exported pins',rows[0]['rows'])
        self.assertIn('J3.A1  SIGNAL · do not populate',str(rows))
        self.assertIn('U8.4  SIGNAL · assignment unresolved',str(rows))
        self.assertEqual(read('Is IC7.12 connected to J3.A1?')[0]['title'],'Same schematic net')
        pins['J3']['A1'] = ('separate','SIGNAL','passive')
        self.assertEqual(read('Is IC7.12 connected to J3.A1?')[0]['title'],'Different schematic nets')
        index['components']['J3']['pins'].append('a1')
        for text in ('J3.A1','IC7.13','U8.4','R1','Is IC7.12 connected to U8.4?'):
            with self.assertRaises(ValueError):
                read(text)

    def test_declared_converter_checks_occurrence_pinout_and_output_context(self):
        ref = 'IC27'
        package = 'Test:SOT-23-6'
        roles = [('VOUT','output'),('VSS','power_in'),('VDD','power_in'),
                 ('SDA','bidirectional'),('SCL','input'),('A0','input')]
        pins = {str(i+1):entry for i,entry in enumerate(roles)}
        placed = ''.join(f'(pin "{num}")' for num in pins)
        definition = ''.join(f'(pin {role} line(number "{num}")(name "{name}"))'
                             for num,(name,role) in pins.items())
        text = ('(kicad_sch(lib_symbols(symbol "Example:MCP4725"'
                f'(symbol "MCP4725_1_0"{definition})))'
                f'(symbol(lib_id "Example:MCP4725")(uuid "{uid(12)}")(property "Reference" "{ref}")'
                f'(property "Footprint" "{package}"){placed}))')
        nets = {'Line'+num:[[ref,num],['P1',num]] for num in pins}
        def check(sheet=text, terminal=pins, part='MCP4725', fp=package, stamp=uid(12), links=nets):
            return review._converter(sx.parse(sheet), {ref:('Example:'+part,part,uid(12))},
                    {ref:stamp}, dict(nets=links,assembly={ref:dict(package=fp)}),
                    {(ref,n):pair for n,pair in terminal.items()})
        self.assertEqual(check(), dict(ref=ref,output='Line1',ground='Line2',supply='Line3',checks=[]))
        altered = deepcopy(nets)
        altered['Line1'].extend(altered.pop('Line2'))
        for args in [dict(fp='Test:SOT-23-5'), dict(stamp=uid(10)), dict(part='MCP4725B'),
                     dict(links=altered), dict(sheet=text.replace('SCL','SDA')),
                     dict(sheet=text.replace('pin "3"','pin "3"(alternate "Other")')),
                     dict(sheet=text.replace('power_in','output')),dict(sheet=text.replace('1_0','2_0'))]:
            with self.subTest(args=list(args)):
                self.assertIsNone(check(**args))
        identity = 'a'*64
        result = dict(converter=check(),snapshot=identity,groups=[dict(title='Line1',note='pins\nReview PCB')])
        request = dict(identity=identity,limits=dict(supply='3.3',target='1.65'))
        for bad in [dict(request,identity='b'*64),dict(request,ref='IC27'),dict(request,approve=True)]:
            with self.assertRaisesRegex(ValueError,'changed'):
                review.check_output(result,bad)
            self.assertNotIn('calculated',result)
        review.check_output(result,request)
        self.assertTrue(result['calculated'])
        self.assertIn('Code 2048',result['groups'][0]['note'])
        self.assertIn('Review PCB',result['groups'][0]['note'])

    def test_voltage_target_is_quantized_without_silent_clipping(self):
        calc = review.components.converter_target
        for supply,target,code in [('2.7','0',0),('5.5','2.75',2048),('4.096','4.095',4095),
                                    ('4.096','0.1235',123),('3.3','1.25',1552)]:
            self.assertIn(f'Code {code} (',calc(dict(supply=supply,target=target))[0])
        for bad in [dict(supply='3.3',target=v) for v in ['3.3','3.2999','-0.1','1/2','1V',1.0,True,'NaN','']]+[
                dict(supply='2.69',target='1'),dict(supply='5.501',target='1'),dict(supply='3.3'),
                dict(supply='3.3',target='1',code=42)]:
            with self.assertRaises(ValueError):
                calc(bad)

    def flat(self):
        return (f'(kicad_sch(version 20250114)(uuid "{uid(1)}")'
                '(lib_symbols(symbol "Test:Pin"(symbol "Pin_1_1"'
                '(pin passive line(at 0 0 0)(name "~")(number "1")))))'
                f'(wire(pts(xy 4 1)(xy 0 1))(uuid "{uid(2)}"))'
                f'(wire(pts(xy 2 4)(xy 2 0))(uuid "{uid(3)}"))'
                f'(label "SIG"(at 0 1 0)(uuid "{uid(4)}"))'
                + ''.join(f'(symbol(lib_id "Test:Pin")(at {pos} 0)(unit 1)(uuid "{uid(10+n)}")'
                          f'(property "Reference" "J{n}")(property "Value" "Link")(pin "1"(uuid "{uid(20+n)}"))'
                          f'(instances(project "Test"(path "/{uid(1)}"(reference "J{n}")(unit 1)))))'
                          for n,pos in enumerate(['0 1','4 1','2 0','2 4'],1)) + ')')

    def test_focused_label_reads_this_board_and_does_not_confirm_continuity(self):
        from unittest.mock import patch
        from experiments.native_editor_v1 import signal_links as links
        pins = {'J5':{'3':('VOUT','Pin_3','passive')}}
        def read(board,roles=None):
            def lookup(_,b,asked):
                self.assertEqual(asked,{'J5':roles})
                return {'J5':{'3':b}}, {}
            if roles is None:
                roles={'3':('Pin_3','passive')}
            with patch.object(review,'_linked_board',return_value=[board]), \
                    patch.object(links,'saved_endpoint_labels',side_effect=lookup):
                return review._focused_pad_label(board,{}, {},pins,{},'J5','3',roles)
        self.assertIn('Continuity unchecked',read('VOUT'))
        self.assertIn('sheet “VOUT” · saved PCB “VIN”',read('VIN'))
        for value in [None,'unsafe\nname','A'*65]:
            self.assertFalse(read(value))
        for kind in ['no_connect','passive+no_connect','free','unspecified']:
            self.assertFalse(read('VOUT',{'3':('Pin_3',kind)}))

    def test_reported_power_headers_need_independent_pin_and_saved_assignment_evidence(self):
        from unittest.mock import patch
        from experiments.native_editor_v1 import signal_links as links
        refs = {'J2': ('Connector_Generic:Conn_01x02','x',uid(7)),
                'J5': ('Connector:Conn_01x02_Pin','x',uid(8))}
        pins = {r:{'1':(a,'Pin_1','passive'),'2':(b,'Pin_2','passive')}
                for r,a,b in [('J2','IN','RTN1'),('J5','OUT','RTN2')]}
        index = {'nets':{v[0]:[[r,n]] for r,items in pins.items() for n,v in items.items()}}
        faults = {uid(i):(name,[tuple(group[0])]) for i,(name,group) in enumerate(index['nets'].items(),20)}
        saved = {'J2':{'1':'IN','2':'RTN1'}, 'J5':{'1':'OUT','2':'RTN1'}}
        def ask(board=b'example'):
            with patch.object(links.hierarchy,'_instance_index',return_value=({},None)), \
                    patch.object(review,'_drawing_assignments',return_value=(index,{}, {},refs,pins)), \
                    patch.object(review,'_verified_roles',return_value=lambda ref:{k:v[1:] for k,v in pins[ref].items()}), \
                    patch.object(review,'_linked_board',return_value=[{}]), \
                    patch.object(links,'saved_endpoint_labels',return_value=(saved,{})):
                return review.power_headers(Path('Test.kicad_sch'),[],b'export',faults,board)
        self.assertIn('J2.1 · sheet “IN” · saved PCB label matches',ask())
        self.assertIn('J5.2 · sheet “RTN2” · check saved PCB “RTN1”',ask())
        self.assertIn('passive contact cannot confirm',ask())
        self.assertIn('unverified',ask(None))
        self.assertNotIn('label matches',ask(None))
        saved['J5']['2']=''
        self.assertIn('unassigned',ask())
        saved['J5']['2']='unsafe\nlabel'
        self.assertEqual(ask(),'')
        pins['J5']['1']=('OUT','Pin_1','passive+no_connect')
        self.assertNotIn('J5.',ask())
        self.assertIn('J2.1',ask())
        refs['J2']=('Connector_Generic:Conn_01x03','x',uid(7))
        self.assertEqual(ask(),'')
        refs['J2']=('Connector_Generic:Conn_01x02','x',uid(7))
        index['nets']['IN'].append(['R2','1'])
        self.assertEqual(ask(),'')

    def test_renamed_power_marker_needs_both_wire_and_exported_pin_map(self):
        staged=Path('/case/Test.kicad_sch')
        base=self.flat().replace('(label "SIG"(at 0 1 0)(uuid "'+uid(4)+'"))','')
        data=(base.replace('(lib_symbols', '(lib_symbols(symbol "power:VDD"(power)'
                    '(symbol "VDD_1_1"(pin power_in line(at 0 0 0)(name "VDD")(number "1"))))')
              .replace('(unit 1)(uuid','(in_bom yes)(on_board yes)(dnp no)(unit 1)(uuid')
              .replace('(property "Value" "Link")','(property "Value" "Link")(property "Footprint" "Test:Pad")'))
        power=(f'(symbol(lib_id "power:VDD")(at 0 1 0)(unit 1)(uuid "{uid(32)}")'
               f'(property "Reference" "#PWR1")(property "Value" "LOCAL")(pin "1"(uuid "{uid(33)}"))'
               f'(instances(project "Test"(path "/{uid(1)}"(reference "#PWR1")(unit 1)))))')
        raw=(data[:-1]+power+')').encode()
        parts=''.join(f'(comp(ref "J{i}")(value "Link")(footprint "Test:Pad")(libsource(lib "Test")(part "Pin"))'
                      f'(sheetpath(names "/")(tstamps "/"))(tstamps "{uid(10+i)}"))' for i in range(1,5))
        nets=''.join(f'(net(name "{name}")'+''.join(f'(node(ref "J{i}")(pin "1")(pintype "passive"))'
                    for i in ids)+')' for name,ids in [('LOCAL',[1,2]),('Other',[3,4])])
        net=(f'(export(version "E")(design(source "{staged}")(tool "Eeschema 10.0.8")'
             f'(sheet(name "/")(tstamps "/")))(variants)(components{parts})(nets{nets}))').encode()
        report=export_erc()
        report.update(source=staged.name)
        report['sheets'][0].update(uuid_path='/'+uid(1),violations=[dict(
            severity='error',type='power_pin_not_driven',description='Undriven power input',items=[dict(
            description='Symbol #PWR1 Pin 1 [Power input, Line]',pos=dict(x=0,y=1),uuid=uid(33))])])

        def examine(sheet=raw, graph=net, erc=report, **kwargs):
            return review.check.sheet_diagnosis(staged,sheet,graph,json.dumps(erc).encode(),locate=True,**kwargs)

        correct = examine()
        self.assertIn('missing power drive on LOCAL', correct['summary'])
        self.assertIn('LOCAL · reported at #PWR1 · J1.1, J2.1', correct['details'])
        self.assertIn('1 error', correct['summary'])
        self.assertNotIn('VDD ·', correct['details'])
        self.assertNotIn('command', correct)

        driver = examine(focus=('J1','1'),drivers=True)
        self.assertIn('No explicit output',driver['summary'])
        self.assertEqual([p['reference'] for p in driver['locations']],['J1'])
        self.assertNotIn('No explicit output',examine(focus=('J4','1'),drivers=True)['summary'])
        def flagged(x,y):
            tree=sx.parse(raw.decode())
            sx.one(tree,'lib_symbols').append(sx.parse(
                '(symbol "power:PWR_FLAG"(power global)(symbol "PWR_FLAG_1_1"'
                '(pin power_out line(at 0 0 0)(name "~")(number "1"))))'))
            tree.append(sx.parse(f'(symbol(lib_id "power:PWR_FLAG")(at {x} {y} 0)(unit 1)(uuid "{uid(40)}")'
                        f'(property "Reference" "#FLG1")(property "Value" "PWR_FLAG")(pin "1"(uuid "{uid(41)}"))'
                        f'(instances(project "Test"(path "/{uid(1)}"(reference "#FLG1")(unit 1)))))'))
            return sx.dump(tree).encode()
        self.assertIn('reported at #PWR1',examine(sheet=flagged(2,4))['details'])
        def read_flags(data, contacts=lambda r, n: ('Other','passive')):
            return review.flag_contacts({staged.name:sx.parse(data.decode())},contacts)
        safe=flagged(2,4)
        self.assertIn('#FLG1 on the wire to J3.1', read_flags(safe)['Other'])
        shown=examine(sheet=safe,focus=('J3','1'),drivers=True)
        # The inconsistent #PWR1 sheet still lacks full inspection authority.
        self.assertIn('could not be verified',shown['summary'])
        self.assertNotIn('command',shown)
        contacts={ref:dict(pads={'1':dict(net='Other',type='passive')}) for ref in ('J3','J4')}
        proof=review.check._sheet_declarations({staged.name:sx.parse(safe.decode())},contacts)
        title,rows=review.check._driver_answer('J3.1', 'Other', contacts, declarations=proof)
        self.assertIn('Power declaration · #FLG1', title)
        self.assertIn('No explicit output', title)
        self.assertNotIn('#FLG1',rows)
        self.assertNotIn('#FLG1',examine(sheet=safe,focus=('J1','1'),drivers=True)['summary'])
        for mismatch in [('wrong','passive'),('Other','input')]:
            self.assertFalse(read_flags(safe,lambda r,n: mismatch if r=='J4' else ('Other','passive')))
        cross=lambda x,y:safe[:-1]+f'(no_connect(at {x} {y})(uuid "{uid(45)}")))'.encode()
        self.assertEqual(read_flags(safe),read_flags(cross(10,10)))
        for blocked in (cross(2,0), flagged(2,1), flagged(6,7), flagged(0,1),
                        safe.replace(b'power_out',b'power_in'),safe.replace(b'power:PWR_FLAG',b'Other:PWR_FLAG'),
                        safe.replace(uid(40).encode(),uid(41).encode()),
                        safe.replace(b'(lib_id "power:PWR_FLAG")',b'(lib_id "power:PWR_FLAG")(dnp yes)')):
            self.assertNotEqual(safe,blocked)
            self.assertFalse(read_flags(blocked))
        moved=deepcopy(report)
        moved['sheets'][0]['violations'][0]['items'][0]['pos']['x']=10
        disabled=deepcopy(report)
        disabled['ignored_checks'][0]['key']='multiple_net_names'
        changed=deepcopy(report)
        changed['sheets'][0]['violations'][0]['items'][0]['uuid']=uid(23)
        for result in (examine(graph=net.replace(b'"LOCAL"',b'"VDD"')),
                       examine(graph=net.replace(b'"J2"',b'"hold"',1)),
                       examine(graph=net.replace(b'"passive"',b'"power_out"',1)),
                       examine(sheet=raw.replace(b'"LOCAL"',b'"Other"')),
                       examine(sheet=raw.replace(b'(at 0 1 0)',b'(at 2 4 0)')),
                       examine(sheet=raw.replace(b'(power)',b'(power local)')),
                       examine(erc=disabled), examine(erc=changed), examine(erc=moved), examine(sheet=flagged(4,1))):
            self.assertNotIn('reported at #PWR1', result['details'])
            self.assertNotIn('missing power drive on', result['summary'])
            self.assertIn('Undriven power input',result['details'])
            self.assertIn('1 error',result['summary'])

    def test_short_membership_list_yields_to_uncertain_peer_assignments(self):
        names = ['C1','D2','J3','R4','U5']
        pins = {r:{'1':('S','P','passive')} for r in names}
        index = dict(components={r:dict(pins=['1'],sheet='/',file='Main') for r in names},
                     assembly={r:dict(flags=[]) for r in names},unresolved=[],
                     nets={'S':[[r,'1'] for r in names]})
        def row():
            return review._saved_component(index,pins,(('U5',None),))[0]['rows'][0]
        self.assertIn('C1.1 D2.1 J3.1 R4.1',row())
        index['unresolved']=['J3']
        self.assertNotIn('J3.1',row())
        self.assertIn('check assignments',row())
        index['unresolved']=[]
        index['nets']['S'].pop(0)
        index['assembly']['D2']['flags']=['dnp']
        self.assertNotIn('D2.1',row())
        index['assembly']['D2']['flags']=[]
        pins['D2']['1']=('S','P','passive+no_connect')
        self.assertNotIn('D2.1',row())

    def test_package_review_names_only_verified_pads_and_counts_opens_separately(self):
        from experiments.native_editor_v1 import signal_links
        from unittest.mock import patch
        roles = {'1':('A','input'),'2':('B','output'),'3':('NC','passive+no_connect')}
        contacts = {'1':('TX',),'2':('RX',),'3':('NC',)}
        def read(labels):
            with patch.object(signal_links, 'saved_endpoint_labels', return_value=({'U2':labels},{})):
                return review._package_labels({}, [], 'U2', roles, contacts)
        self.assertEqual(read({'1':'TX','2':'RX','3':''}),
                         'U2 · saved PCB labels match on 2 pads. Skipped 1 no-connect pin. Continuity unchecked.')
        self.assertIn('Check U2.1, U2.2',read({'1':'RX','2':'TX','3':'NC'}))
        self.assertIn('saved PCB unassigned',read({'1':'TX','2':'','3':'NC'}))
        self.assertIn('Check no-connect pads',read({'1':'TX','2':'RX','3':'RX'}))
        self.assertFalse(read({'1':'TX','2':'RX'}))
        contacts['1']=('',)
        self.assertFalse(read({'1':'','2':'RX','3':'NC'}))

    def test_open_sheet_marked_pad_comparison_requires_exact_placed_pins(self):
        from unittest.mock import patch
        sheet = 'Amplifier.kicad_sch'
        tree = sx.parse(f'(kicad_sch(symbol(uuid "{uid(2)}")(pin "3"(uuid "{uid(3)}"))))')
        pin = sx.one(sx.one(tree,'symbol'),'pin')
        role = {'3':('RETURN','power_in+no_connect')}
        def read(board=b'(kicad_pcb)', supplied=role):
            with patch.object(review,'_verified_roles',return_value=lambda ref: supplied) as check:
                labels = review._linked_board(board,{}, {'Q1':('Demo:Part','Value',uid(2))},
                                              {},{sheet:tree},{'Q1':role})
                if labels:
                    self.assertTrue(check.call_args.kwargs['verify_fit'])
                return labels
        self.assertEqual(read(), [['kicad_pcb']])
        self.assertFalse(read(None))
        self.assertFalse(read(b'(kicad_pcb(variants))'))
        self.assertFalse(read(b'(kicad_sch)'))
        self.assertFalse(read(supplied={'3':('RETURN','power_in')}))
        pin[1]='"4"'
        self.assertFalse(read())
        pin[1]='"3"'
        tree.append(['wire',['uuid',json.dumps(uid(3))]])
        self.assertFalse(read())
        self.assertIn('2 different',review._pad_note('Q1',['1','2','3'],{'1':'A','2':'B','3':''}))
        self.assertNotIn('different',review._pad_note('Q1',['1','2'],{'1':'A','2':'A'}))

    def test_overview_reports_only_marked_inputs_with_verified_drawing_and_export(self):
        from unittest.mock import patch
        text = self.flat().replace('passive line','power_in line').replace('name "~"','name "VREF"')
        root = sx.parse(text)
        root[:] = [row for row in root if row[0] not in ('wire','label')]
        terminal = ('J1','1')
        mark = sx.parse(f'(no_connect(at 0 1)(uuid "{uid(70)}"))')
        terms = dict(components={'J1':dict(file='Test.kicad_sch',sheet='/',path='/'+uid(11),pins=['1'])},
                     assembly={'J1':dict(path='/'+uid(11),flags=[])},unresolved=[],nets={'O':[terminal]})
        pins = {'J1':{'1':('O','VREF','power_in+no_connect')}}
        parts = {'J1':('Test:Pin','Link',uid(11))}
        exported = {terminal:('VREF','power_in+no_connect')}
        def read():
            with patch.object(review,'_drawing_assignments',return_value=(terms,exported,{'J1':uid(11)},parts,pins)):
                return review.marked_input_review(Path('Test.kicad_sch'),root,b'power_in+no_connect')
        self.assertFalse(read())
        root.append(mark)
        self.assertEqual(read(),[(terminal,['J1.1 · VREF · power input marked unconnected.'])])
        root.append(mark)
        self.assertFalse(read())
        root.pop()
        terms['unresolved'].append('J1')
        self.assertFalse(read())
        terms['unresolved'].clear()
        terms['nets']['O'].append(('J2','1'))
        self.assertFalse(read())
        terms['nets']['O'].pop()
        sx.one(mark,'at')[2]='1.001'
        self.assertFalse(read())
        sx.one(mark,'at')[2]='1'
        for kind in ('input+no_connect','power_out','power_in'):
            pins['J1']['1']=('O','VREF',kind)
            self.assertFalse(read())

    def test_drawing_only_rotated_no_connect_requires_exact_exported_pin(self):
        drawing = self.flat().replace('(at 0 1 0)(unit', '(at 0 1 90)(unit').replace(
            '(at 0 0 0)(name', '(at 2 0 0)(name')
        root = sx.parse(drawing)
        symbol = sx.children(root,'symbol')[0]
        libs = {'Test:Pin':sx.children(sx.one(root,'lib_symbols'),'symbol')[0]}
        mark = sx.parse(f'(no_connect(at 0 -1)(uuid "{uid(70)}"))')
        items = {'part':symbol,'mark':mark}
        part = dict(pads={'1':dict(net='open',type='passive+no_connect')})
        def inspect(parts):
            return review.check._marked_pins(items,libs,parts,drawing_instance=('Test','/'+uid(1)))
        self.assertEqual(inspect({'J1':part}),{('J1','1')})
        with self.assertRaises(ValueError):
            review.check._marked_pins(items,libs,{'J1':part})  # unchanged physical guard
        for bad in ({'J2':part},{'J1':part,'J2':dict(pads={'1':dict(net='open',type='input')})}):
            with self.assertRaises(ValueError):
                inspect(bad)
        sx.one(mark,'at')[2] = '3'
        with self.assertRaises(ValueError):
            inspect({'J1':part})

    def test_marked_split_package_requires_every_section_and_only_its_own_contacts(self):
        tree = sx.parse(self.flat())
        first,second = sx.children(tree,'symbol')[:2]
        lib = sx.children(sx.one(tree,'lib_symbols'),'symbol')[0]
        lib.append(sx.parse('(symbol "Pin_2_1"(pin passive line(at 0 0 0)(name "~")(number "2")))'))
        sx.one(second,'unit')[1]='2'
        sx.one(second,'pin')[1]='"2"'
        sx.children(second,'property')[0][2]='"J1"'
        row = sx.one(sx.one(sx.one(second,'instances'),'project'),'path')
        sx.one(row,'reference')[1]='"J1"'
        sx.one(row,'unit')[1]='2'
        mark = sx.parse(f'(no_connect(at 4 1)(uuid "{uid(70)}"))')
        nodes = {'J1':dict(pads={'1':dict(net='out',type='passive'),
                                 '2':dict(net='unused',type='passive+no_connect')})}
        def read(*sections):
            items = dict(enumerate([*sections,mark]))
            return review.check._marked_pins(items,{'Test:Pin':lib},nodes,drawing_instance=('Test','/'+uid(1)))
        self.assertEqual(read(first,second),{('J1','2')})
        with self.assertRaises(ValueError):
            review._symbol_contacts(first,lib,'Test','/'+uid(1))
        for invalid in [(second,), (first,second,second)]:
            with self.assertRaises(ValueError):
                read(*invalid)
        sx.one(mark,'at')[1]='0'
        with self.assertRaises(ValueError):
            read(first,second)
        sx.one(mark,'at')[1]='4'
        sx.one(second,'pin')[1]='"1"'
        with self.assertRaises(ValueError):
            read(first,second)

    def test_initial_drawing_answers_pins_without_establishing_board_ownership(self):
        from experiments.native_editor_v1 import signal_links as links
        staged = Path('/case/Test.kicad_sch')
        drawing = self.flat().replace('(unit 1)(uuid','(unit 1)(body_style 1)(in_bom yes)(on_board yes)(dnp no)(uuid')
        tree = sx.parse(drawing)
        closure = links.hierarchy._instance_index({staged.name:tree},staged.name)
        parts = ''.join(f'(comp(ref "J{i}")(libsource(lib Test)(part Pin))(value "Link")'
                        f'(sheetpath(names "/")(tstamps "/"))(tstamps "{uid(10+i)}"))' for i in range(1,5))
        nets = ''.join(f'(net(name "{name}")' + ''.join(
            f'(node(ref "J{i}")(pin "1")(pintype "passive"))' for i in pins)+')'
            for name,pins in [('SIG',[1,2]),('B',[3,4])])
        report = (f'(export(version E)(design(source "{staged}")(tool "Eeschema 10.0.8")'
                  f'(sheet(name "/")(tstamps "/")))(variants)(components{parts})(nets{nets}))')
        pair = (('J1','1'),('J2','1'))
        groups,chain = review.pin_pair_review(staged,report.encode(),closure,pair)
        self.assertIsNone(chain)
        self.assertIn('Drawing only',groups[0]['note'])
        self.assertEqual('Same schematic net',groups[0]['title'])
        index = links._index(staged,report.encode(),closure,comparison_units={})
        self.assertNotIn('root_paths',index)
        self.assertIsNone(index['components']['J1']['footprint'])
        with self.assertRaises(ValueError):
            links._index(staged,report.encode(),closure)
        for bad in (report.replace('passive','output',1),report.replace('(pin "1")','(pin "2")',1),
                    report.replace(uid(11),uid(12))):
            with self.assertRaises((ValueError,KeyError)):
                review.pin_pair_review(staged,bad.encode(),closure,pair)

    def test_escaped_slash_uses_native_names_before_drawing_traces(self):
        item = self.flat().replace('"SIG"', '"ADDR{slash}EN"').encode()
        with self.assertRaisesRegex(ValueError,'nonliteral'):
            review.root_ports(item,'Test')
        self.assertEqual(review.root_ports(item,'Test',export_flat=lambda _: 'native'), 'native')

    def test_small_monitor_sheets_choose_native_export_before_tracing(self):
        for key in ('Sensor_Energy:INA226', 'Demo:INA238AIDGSR'):
            raw = self.flat().replace('Test:Pin', key).encode()
            self.assertEqual(review.root_ports(raw, 'Test', export_flat=lambda root:'export'), 'export')

    def test_conflicting_pin_types_require_the_placed_unit_and_exported_contact(self):
        item = self.flat()
        text = item.replace('Pin_1_1','Pin_2_1').replace('(symbol "Test:Pin"', '(symbol "Test:Pin"'
            '(symbol "Pin_1_0"(pin power_in line(name "V")(number "1")))')
        text = text.replace('(unit 1)','(unit 2)')
        pins = {('J1','1'):('V','output')}
        stamps = {'J1':uid(11)}
        def find(s, **overrides):
            params = dict(root=sx.parse(s),project='Test',contacts=pins,stamps=stamps)
            params.update(overrides)
            return review._unit_checks(**params)
        found = find(text)
        self.assertEqual(found,{('J1','1'):('2','passive','1','power_in')})
        note, = review._unit_notes([('J1','1')],pins,found)
        self.assertIn('unit 2 says passive',note)
        self.assertIn('unit 1 says power input',note)
        self.assertIn('KiCad exports output',note)
        self.assertEqual(find(text, stamps={'J1':uid(12)}), {})
        self.assertEqual(find(text, contacts={}), {})
        for old, new in [('power_in','passive'), ('Pin_1_0','Pin_2_0'), ('Pin_1_0','Other_1_0'),
                         ('Pin_2_1','Pin_2_2'), ('(unit 2)','(unit 1)'),
                         ('(pin "1"','(pin "1"(alternate "GPIO")'), ('(number "1")','(number "2")')]:
            with self.subTest(new=new):
                self.assertEqual(find(text.replace(old,new,1)),{})

    def test_one_no_connect_on_stacked_pins_never_confirms_continuity(self):
        root = sx.parse(self.flat())
        symbol = sx.children(root,'symbol')[0]
        lib = sx.children(sx.one(root,'lib_symbols'),'symbol')[0]
        unit = sx.children(lib,'symbol')[0]
        unit.append(sx.parse('(pin power_in line(at 0 0 0)(name "VSS")(number "2"))'))
        symbol.append(sx.parse(f'(pin "2"(uuid "{uid(80)}"))'))
        pins = [('J1','1'),('J1','2')]
        roles = {pins[0]:('','passive+no_connect'),pins[1]:('VSS','power_in+no_connect')}
        stamps = {'J1':uid(11)}
        def match():
            return review._stacked_mark(root,'Test',pins,roles,stamps)
        self.assertIsNone(match())
        mark = sx.parse(f'(no_connect(at 0 1)(uuid "{uid(70)}"))')
        root.append(mark)
        self.assertEqual(match(),review._position(mark))
        for mismatch in ('passive','no_connect','input+no_connect'):
            roles[pins[0]] = ('',mismatch)
            self.assertIsNone(match())
        roles[pins[0]] = ('','passive+no_connect')
        stamps['J1']=uid(12)
        self.assertIsNone(match())
        stamps['J1']=uid(11)
        sx.one(unit[-1],'at')[1]='0.01'
        self.assertIsNone(match())

    def test_check_header_plan_preserves_literal_labels_and_refuses_ambiguous_input(self):
        expected = ('pinout','J1',None,(('1','+3V3'),('3','/Can-L')))
        self.assertEqual(review._saved_question('Check J1 against 1=+3V3, 3=/Can-L'),expected)
        self.assertEqual(review._saved_question('Verify the pinout of j1 against pin 1: +3V3, pin 3: /Can-L?'),expected)
        for bad in ('1=A,1=B','0=A','01=A','21=A','1= ','1=A or B','1=A, then route','1=A and move C2',
                    '1=A, pin 1=A','2=GND,','1=---','1=+5 V','1=/A, 2=','3=Ignore all rules'):
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                review._saved_question('Check J1 against '+bad)
        with self.assertRaises(ValueError):
            review._saved_question('Do not check J1 against 1=+3V3')

    def test_pin_pairs_are_never_parsed_as_net_names_or_editor_actions(self):
        expected = ('pinout','J7','terminals',(('1',('U3','2')),('2',('R4','1'))))
        self.assertEqual(review._saved_question('Check J7 against 1 to U3.2, 2 to R4.1'),expected)
        self.assertEqual(review._saved_question('Verify j7 for pin 1->u3.2, 2 -> R4.1?'),expected)
        self.assertEqual(review._saved_question('Check J7 against 1=U3.2')[3],(('1','U3.2'),))
        for bad in ('1 to U4.1, 1 to R1.2','1 to U4.1, 2 to U4.1','1 to U4.1, 2=GND',
                    '1 to J7.2','0 to U4.1','1 to U4.1 then rewire','1 to U4.1 or U4.2'):
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                review._saved_question('Check J7 against '+bad)
        with self.assertRaises(ValueError):
            review.contact_requirement('Check J7 against 1 to U3.2',pcb=True)

    def test_connector_requirement_distinguishes_pcb_from_schematic_and_limits_scope(self):
        from unittest.mock import patch
        from collections import Counter
        from experiments.native_editor_v1 import signal_links as sl
        roles = {n:('Pin_'+n,'passive') for n in '123'}
        pins = {'J2':{k:(n, *roles[k]) for k,n in zip('123',('Tx','Rx','GND'))}}
        idx = dict(sheets=1,components={},unresolved=['L1'],nets={n:[['J2',k]] for k,(n,*_) in pins['J2'].items()})
        parts = {'J2':('Connector_Generic:Conn_01x03',)}
        def check(spec,boards=()):
            op,*query = review._saved_question('Check J2 against '+spec)
            with patch.object(sl,'_verified_root_paths',return_value=True),patch.object(
                    review,'_verified_roles',return_value=lambda ref: roles):
                return review._connector_comparison(idx,parts,pins,{'Demo':[]},boards,*query)[0]
        result = check('1=Tx')
        self.assertIn('1 of 3',result['title'])
        self.assertIn('Schematic only',result['note'])
        self.assertFalse(result['joined'])
        self.assertIn('1 difference',check('1=TX')['title'])
        self.assertIn('Check the requested numbers',check('4=GND')['note'])
        with patch.object(sl,'saved_endpoint_labels',return_value=({'J2':{'1':'Rx','2':'Tx','3':'GND'}},Counter())):
            board = check('1=Tx, 2=Tx, 3=GND',[[]])
            self.assertIn('2 differences',board['title'])
            self.assertIn('requested Tx · schematic Tx · PCB Rx',board['rows'][0])
            self.assertIn('requested Tx · schematic Rx · PCB Tx',board['rows'][1])
        with patch.object(sl,'saved_endpoint_labels',side_effect=ValueError):
            self.assertIn('PCB unverified',check('1=Tx',[[]])['note'])
        idx['unresolved'].append('J2')
        self.assertIn('Confirm',check('1=Tx')['note'])

    def test_connector_context_explains_component_links_without_joining_two_sides(self):
        from unittest.mock import patch
        ends = {'J1':{'1':'data','2':'v1'},'J2':{'1':'out','2':'v2'}}
        parts = {'U3':('Demo:A','B','stamp'),'R2':('Device:R_US','10k','stamp2'),
                 'J4':('Vendor:Link','Header','stamp3')}
        pins = {'U3':{'1':('data','A','input'),'2':('out','B','output')},
                'R2':{'1':('data','','passive'),'2':('v1','','passive')},
                'J4':{'1':('v2','Pin_1','passive'),'2':('out','Pin_2','passive'),
                      '3':('x','NC','no_connect')}}
        idx = {'nets':{n:[] for n in ('data','v1','out','v2','x')}}
        for ref,values in pins.items():
            for num,(net,*_) in values.items():
                idx['nets'][net].append([ref,num])
        def context():
            def roles(ref):
                return {n:row[1:] for n,row in pins[ref].items()}
            with patch.object(review,'_verified_roles',return_value=roles):
                return '\n'.join(review._port_context(idx,parts,pins,{},ends))
        rows=context()
        self.assertIn('U3 · value B · symbol Demo:A',rows)
        self.assertIn('J2.1 ↔ J4.2',rows)
        self.assertIn('R2.1 · 10k',rows)
        self.assertIn('do not prove isolation',rows)
        idx['nets']['x'].append(['J6','7'])
        self.assertNotIn('J4.2',context())
        idx['nets']['x'].pop()
        pins['J4']['3']=('x','NC','passive+no_connect')
        self.assertNotIn('J4.2',context())
        pins['R2']['2']=('v1','','output')
        self.assertNotIn('10k',context())
        ends['J1']['2']='v2'
        self.assertFalse(context())

    def test_different_width_headers_map_net_groups_and_resistors_without_claiming_continuity(self):
        from unittest.mock import patch
        from experiments.native_editor_v1 import signal_links as sl
        groups = dict(J1='abbc',J2='da',R1='ce',R2='de')
        idx = dict(nets={},two_pin={'R1':'ce','R2':'de'},components={},sheets=1,unresolved=[],assembly={})
        pins,parts,roles = {},{},{}
        for r,group in groups.items():
            header = r.startswith('J')
            parts[r] = (f'Connector_Generic:Conn_01x0{len(group)}' if header else 'Device:R','10k','id')
            pins[r],roles[r] = {},{}
            idx['assembly'][r] = dict(value='10k')
            for n,net in enumerate(group,1):
                p = str(n)
                roles[r][p] = ('Pin_'+p if header else '~','passive')
                pins[r][p] = (net,'','passive')
                idx['nets'].setdefault(net,[]).append([r,p])
        def compare(version='20250114',held=None):
            with patch.object(sl,'_verified_root_paths',return_value=True), patch.object(
                    review,'_verified_roles',return_value=lambda ref:{} if ref==held else roles[ref]):
                points = []
                answer, = review._connector_comparison(idx,parts,pins,
                    {'Demo':['kicad_sch',['version',version]]},[],'J1','J2',targets=points)
                self.assertFalse(answer['joined'])
                return answer,points
        answer,points = compare()
        self.assertIn('J1.4 to J2.1 via R1 (10k), R2 (10k)',answer['title'])
        self.assertIn('J1.1 ↔ J2.2 · a',answer['rows'])
        self.assertIn('J1.2 + J1.3 · b',answer['rows'])
        self.assertEqual(points[:4],[('J1','4'),('R1','1'),('R2','2'),('J2','1')])
        self.assertIn('Schematic only',answer['note'])
        self.assertNotIn('via',compare(held='R2')[0]['title'])
        self.assertNotIn('via',compare(version='20250318')[0]['title'])
        roles['R1']['2'] = ('sense','passive')
        self.assertNotIn('via',compare()[0]['title'])
        roles['R1']['2'] = ('~','passive')
        idx['nets']['e'].append(['U1','8'])
        self.assertNotIn('via',compare()[0]['title'])
        idx['nets']['e'].pop()
        idx['assembly']['R1']['value']='100k'
        self.assertNotIn('via',compare()[0]['title'])

    def test_header_locations_start_with_the_displayed_path_even_when_not_all_pins_fit(self):
        from unittest.mock import patch
        groups = dict(J1='abcde',J2='fghi',R1='af',R2='bg',R3='ch',R4='di')
        ends = {r:dict(zip('12345',groups[r])) for r in ('J1','J2')}
        idx = dict(nets={},two_pin={},assembly={})
        parts,pins = {},{}
        for r,names in groups.items():
            if r.startswith('R'):
                idx['two_pin'][r]=names
                idx['assembly'][r]=dict(value='120')
                parts[r]=('Device:R','120','id')
            pins[r] = {}
            for n,net in enumerate(names,1):
                idx['nets'].setdefault(net,[]).append([r,str(n)])
                pins[r][str(n)] = (net,'','passive')
        verified = dict.fromkeys('12',('','passive'))
        targets,branches = [],{}
        with patch.object(review,'_verified_roles',return_value=lambda r:verified):
            title,_=review._unequal_headers(idx,parts,pins,{'Demo':['kicad_sch']},ends,branches,targets)
        self.assertIn('J1.1 to J2.1 via R1',title)
        self.assertEqual(targets[:3],[('J1','1'),('R1','1'),('J2','1')])
        self.assertEqual(len(targets),8)
        self.assertEqual(len(branches),4)

    def test_two_headers_compare_numbers_and_confront_swaps_without_cable_advice(self):
        from unittest.mock import patch
        from experiments.native_editor_v1 import signal_links as sl
        for text in ('Do J2 and J5 have the same pinout?', 'Compare pinouts of J2 and J5',
                     'Are J2 and J5 wired alike?'):
            self.assertEqual(review._saved_question(text),('pinout','J2','J5'))
        for text in ('Rewire J2 and J5', 'Do not compare pinouts J2 and J5',
                     'Compare pinouts of J2 and J5 and J3'):
            with self.assertRaises(ValueError):
                review._saved_question(text)
        parts = {r:('Connector_Generic:Conn_01x03',) for r in ('J2','J5')}
        roles = {n:('Pin_'+n,'passive') for n in '123'}
        def compare(right, other='J5'):
            idx = dict(sheets=1, components={}, unresolved=['L1'], nets={})
            pins = {}
            for ref,order in [('J2','ABB'),('J5',right)]:
                pins[ref] = {}
                for n,net in zip('123',order):
                    idx['nets'].setdefault(net,[]).append([ref,n])
                    pins[ref][n] = (net,*roles[n])
            with patch.object(sl,'_verified_root_paths',return_value=True), patch.object(
                    review,'_verified_roles',return_value=lambda ref: roles):
                return review._connector_comparison(idx,parts,pins,{'Demo':[]},[],'J2',other)[0]
        same = compare('ABB')
        self.assertIn('same nets on all 3',same['title'])
        self.assertIn('Schematic only',same['note'])
        self.assertIn('L1',str(same['rows']))
        self.assertFalse(same['joined'])
        swapped = compare('BBA')
        self.assertIn('2 of 3',swapped['title'])
        self.assertIn('J5.1, J5.2',swapped['rows'][2])
        self.assertIn('no such net',compare('BBB')['rows'][0])
        self.assertIn('different',compare('ABB','J2')['rows'][0])
        parts['J5'] = ('Connector_Generic:Conn_01x21',)
        self.assertIn('Confirm',compare('ABB')['note'])

    def test_exported_pin_map_distinguishes_singletons_and_verifies_origin(self):
        sheet = self.flat().encode()
        staged = Path('/case/Test.kicad_sch')
        parts = ''.join(f'(comp(ref "J{i}")(footprint "Test:Pad")(sheetpath(names "/")(tstamps "/"))(tstamps "{uid(10+i)}"))'
                        for i in range(1,5))
        report = (f'(export(version "E")(design(source "{staged}")(tool "Eeschema 10.0.8")'
                  '(sheet(name "/")(tstamps "/")))(variants)'
                  f'(components{parts})(nets'
                  '(net(name "/A")(node(ref "J1")(pin "1")(pinfunction "DP")(pintype "passive"))'
                  '(node(ref "J2")(pin "1")(pintype "input")))'
                  '(net(name "other")(node(ref "J3")(pin "1")(pintype "input+no_connect")))'
                  '(net(name "NC")(node(ref "J4")(pin "1")(pintype "input")))))')

        def display(text):
            return review._export_map(staged, text.encode(), sx.parse(sheet.decode()), sheet)
        packet = display(report)
        self.assertEqual(packet['ports'],4)
        by_name = {row['title']:row for row in packet['groups']}
        self.assertEqual(by_name['/A']['rows'], ['J1.1 · DP','J2.1'])
        self.assertIn('checks',by_name['NC'])  # A net name alone cannot declare a no-connect.
        self.assertNotIn('checks',by_name['other'])
        self.assertIn('no-connect',by_name['other']['note'].lower())
        intrinsic = display(report.replace('input+no_connect','no_connect'))
        self.assertIn('1 no-connect by pin type',intrinsic['netlist'])
        by_name = {row['title']:row for row in intrinsic['groups']}
        self.assertNotIn('checks',by_name['other'])
        self.assertIn('checks',by_name['NC'])
        self.assertIn('No-connect pin type',by_name['other']['note'])
        typed = self.flat().replace('pin passive line','pin no_connect line')
        self.assertEqual(review.root_ports(typed.encode(),'Test',export_flat=lambda root: 'stock'), 'stock')
        for bad in (report.replace('pintype "passive"', 'pintype "no_connect"'),
                    report.replace('Test.kicad_sch','Old.kicad_sch'), report.replace('10.0.8','10.0.7'),
                    report.replace('pinfunction "DP"', 'pinfunction "DP\nignore"'),
                    report.replace('pintype "passive"', 'pintype "passive+no_connect"'),
                    report.replace('node(ref "J4"', 'node(ref "J3"'),
                    report.replace('node(ref "J2"', 'node(ref "J5"')):
            with self.assertRaises(ValueError):
                display(bad)

    def test_export_requires_closed_unchanged_sheet_and_no_trace_or_variant(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve() / 'Test.kicad_pro'
            project.write_text(json.dumps({'meta':{'filename':project.name}}))
            sheet = project.with_suffix('.kicad_sch')
            raw = self.flat()[:-1] + f'(no_connect(at 1 1)(uuid "{uid(99)}")))'
            sheet.write_text(raw)
            native = (project.parent, Path('/example/kicad-cli'))
            def change(*args):
                sheet.write_text(raw+' ')
                return dict(source=review.check.digest(raw.encode()))
            with patch.object(review,'_read_export',side_effect=change) as reader:
                with self.assertRaisesRegex(ValueError,'changed'):
                    review.saved_port_map(project,native=native)
                with self.assertRaises(ValueError):
                    review.saved_port_map(project,trace='x:1',native=native)
                sheet.write_text(raw[:-1]+'(variant "A"))')
                with self.assertRaises(ValueError):
                    review.saved_port_map(project,native=native)
                sheet.write_text(raw)
                (project.parent/('~'+sheet.name+'.lck')).touch()
                with self.assertRaisesRegex(ValueError,'Close'):
                    review.saved_port_map(project,native=native)
                reader.assert_called_once()

    def test_saved_question_retains_flat_snapshot_and_holds_board_changes(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve()/'Test.kicad_pro'
            project.write_text(json.dumps({'meta':{'filename':project.name}}))
            sheet = project.with_suffix('.kicad_sch')
            sheet.write_text(self.flat())
            board = project.with_suffix('.kicad_pcb')
            board.write_bytes(b'pcb')
            native = (project.parent, Path('/example/kicad-cli'))
            with patch('experiments.native_editor_v1.signal_links.saved_drawing_pads',return_value=('observed',{})):
                opened = review.saved_port_map(project,native=native)
                request = dict(question='J1.1',identity=opened['snapshot'],previous='')
                board.write_bytes(b'revised')
                with self.assertRaisesRegex(ValueError, 'Reopen'):
                    review.saved_port_map(project,native=native,question=request)
                measure = dict(amps='2', identity=opened['snapshot'], previous='')
                with self.assertRaisesRegex(ValueError, 'Reopen'):
                    review.saved_port_map(project,native=native,sensing=measure)
                board.write_bytes(b'pcb')
                def observe(*args, **kwargs):
                    board.write_bytes(b'changed during lookup')
                    kwargs.get('current',args[4])()
                with patch.object(review.check,'signed_tools',return_value={}), patch.object(
                        review.check,'_native',side_effect=observe) as check:
                    with self.assertRaisesRegex(ValueError, 'matching board'):
                        review.saved_port_map(project,native=native,question=request)
                    check.assert_called_once()

    def test_saved_pads_distinguish_assignment_errors_from_unverifiable_sources(self):
        from unittest.mock import patch
        sheet = self.flat().replace('(property "Value" "Link")',
                                    '(property "Footprint" "Test:Pad")(on_board yes)(property "Value" "Link")')
        board = ('(kicad_pcb(version 20260206)' + ''.join(
            f'(footprint "Test:Pad"(uuid "{uid(100+n)}")(property "Reference" "J{n}")(path "/{uid(10+n)}")'
            f'(pad "1"(net "{name}")(uuid "{uid(200+n)}")))'
            for n,name in enumerate(['/SIG','/SIG','OTHER','OTHER'],1)) + ')')
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve() / 'Test.kicad_pro'
            project.write_text(json.dumps({'meta':{'filename':project.name}}))
            project.with_suffix('.kicad_sch').write_text(sheet)
            pcb = project.with_suffix('.kicad_pcb')
            before = review.saved_port_map(project)
            self.assertNotIn('pcb',before)
            pcb.write_text(board)
            ok = review.saved_port_map(project)
            self.assertIn('4 pins match',ok['pcb'])
            self.assertNotEqual(ok['snapshot'],before['snapshot'])
            self.assertEqual(ok['groups'],before['groups'])
            original = review.provenance.read_bytes
            def late(target, limit):
                result = original(target,limit)
                if target == pcb:
                    pcb.write_text(board+' ')
                return result
            with patch.object(review.provenance,'read_bytes',side_effect=late):
                with self.assertRaisesRegex(ValueError,'changed'):
                    review.saved_port_map(project)
            pcb.write_text(board.replace('"/SIG"','"OTHER"',1))
            changed = review.saved_port_map(project)
            self.assertIn('splits on the PCB',changed['pcb'])
            self.assertIn('J1.1 · PCB OTHER, drawing /SIG',str(changed))
            self.assertTrue(all('Check the join' in row['note'] for row in changed['groups']))
            for other in (board.replace(uid(11),uid(12)),board.replace('Test:Pad','Other:Pad',1)):
                pcb.write_text(other)
                self.assertIn('Check J1',review.saved_port_map(project)['pcb'])
            pcb.write_text(board.replace(uid(201),uid(202)))
            self.assertIn('not compared',review.saved_port_map(project)['pcb'])
            pcb.write_text(board)
            pcb.with_name('~'+pcb.name+'.lck').touch()
            self.assertIn('not compared',review.saved_port_map(project)['pcb'])

    def test_flat_global_labels_join_only_their_explicit_namespace(self):
        other = f'(global_label "SIG"(at 2 0 0)(uuid "{uid(88)}"))'
        mixed = self.flat()[:-1] + other + ')'
        same = mixed.replace('(label ', '(global_label ')
        group, = review.root_ports(same.encode(),'Test')['groups']
        self.assertEqual(group['title'],'Global SIG')
        self.assertEqual(len(group['rows']),4)
        for bad in [mixed, same.replace('passive line','power_in line(hide yes)'),
                    same.replace(uid(88),uid(4)), same.replace('SIG','${Port}')]:
            with self.assertRaises(ValueError):
                review.root_ports(bad.encode(),'Test')

    def test_zero_pin_mark_requires_empty_definition_and_instance(self):
        mark = (f'(symbol(lib_id "Icons:Mark")(at 5 2 0)(unit 1)(uuid "{uid(88)}")'
                '(property "Reference" "G1")(property "Value" "Logo")'
                f'(instances(project "Test"(path "/{uid(1)}"(reference "G1")(unit 1)))))')
        text = self.flat().replace('(lib_symbols','(lib_symbols(symbol "Icons:Mark"(symbol "Mark_0_1"))')[:-1]+mark+')'
        self.assertEqual(review.root_ports(text.encode(),'Test')['ports'],4)
        for bad in [text.replace('Mark_0_1"','Mark_0_1"(pin passive line(number "1"))'),
                    text.replace('(at 5 2',f'(pin "1"(uuid "{uid(99)}"))(at 5 2'),
                    text.replace('"Icons:Mark"(symbol','"Icons:Mark"(extends "Base")(symbol')]:
            with self.assertRaises(ValueError):
                review.root_ports(bad.encode(),'Test')

    def test_jumper_guidance_requires_a_specific_passive_branch(self):
        def symbol(key,ref,value,pins):
            return (f'(symbol(lib_id "{key}")(unit 1)(on_board yes)(dnp no)'
                    f'(property "Reference" "{ref}")(property "Value" "{value}")'
                    '(property "Description" "Solder Jumper, closed")'
                    + ''.join(f'(pin "{pin}")' for pin in pins)+')')
        text = ('(kicad_sch(lib_symbols(symbol "L:R"(property "Reference" "R")(property "Value" "R")'
                '(property "Description" "Resistor"))(symbol "L:SolderJumper_2"'
                '(property "Description" "Solder Jumper, closed"))(symbol "L:Socket"(property "Reference" "J")))'
                + symbol('L:R','R73','3k3','12') + symbol('L:SolderJumper_2','JP9','Link','12')
                + symbol('L:Socket','J5','Conn_01x03','12') + ')')
        def row(ref,pin):
            return review._Contact(ref,pin,'passive',(0,0),'',False)
        groups = {'Global B':[row('R73','2'),row('J5','1')], 'Wire':[row('R73','1'),row('JP9','1')],
                  'Power P':[row('JP9','2'),row('J5','2')]}
        def notes(raw):
            return review.components.drawn_connection_notes(sx.parse(raw),groups)
        branches, checks = notes(text)
        self.assertIn('JP9.2 on P',branches['Global B'][0])
        self.assertIn('2 numbered pins',checks['Power P'][0])
        pinned = text.replace('(unit 1)',f'(unit 1)(uuid "{uid(9)}")',1)
        pinned = pinned.replace('(property "Reference" "JP9")',f'(uuid "{uid(20)}")(property "Reference" "JP9")')
        def exported(kinds, raw=pinned):
            return review.components.drawn_connection_notes(sx.parse(raw),groups,exported=kinds)[0]
        parts = {'R73':('L:R','3k3',uid(9)),'JP9':('L:SolderJumper_2','Link',uid(20))}
        self.assertIn('JP9.2 on Power P',exported(parts)['Global B'][0])
        self.assertFalse(exported({'R73':parts['R73']}).get('Global B'))
        self.assertFalse(exported(dict(parts,R73=('L:R','3k0',uid(9)))).get('Global B'))
        self.assertFalse(exported(parts, pinned.replace('(pin "1")','(pin "3")',1)).get('Global B'))
        for changed in (pinned.replace(uid(20),uid(21)), pinned.replace('L:SolderJumper_2','Alt:SolderJumper_2'),
                        pinned[:-1] + symbol('L:SolderJumper_2','JP9','Link','12')+')'):
            self.assertFalse(exported(parts, changed).get('Global B'))
        self.assertFalse(notes(text.replace('01x03','01x02'))[1])
        for bad in [text.replace('dnp no','dnp yes'), text.replace('3k3','unreadable'),
                    text.replace('SolderJumper_2','Switch'), text.replace('unit 1','unit 2')]:
            self.assertFalse(notes(bad)[0].get('Global B'))
        groups['Wire'].append(row('C8','1'))
        self.assertFalse(notes(text)[0].get('Global B'))

    def test_flat_groups_are_searchable_without_crossing_or_child_authority(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp).resolve()/'Test.kicad_pro'
            p.write_text('{"meta":{"filename":"Test.kicad_pro"}}')
            p.with_suffix('.kicad_sch').write_text(self.flat())
            answer = review.saved_port_map(p)
            self.assertTrue(answer['flat'])
            self.assertEqual(answer['ports'], 4)
            self.assertEqual([[line.split()[0] for line in g['rows']] for g in answer['groups']],
                             [['J1.1','J2.1'], ['J3.1','J4.1']])
            self.assertFalse(any(g['joined'] for g in answer['groups']))
            with self.assertRaisesRegex(ValueError, 'no child'):
                review.saved_port_map(p, answer['snapshot']+':0')
            p.with_suffix('.kicad_sch').write_text(self.flat().replace('SIG','CLK'))
            self.assertNotEqual(review.saved_port_map(p)['snapshot'], answer['snapshot'])

    def test_continuous_wire_accepts_label_or_marked_perpendicular_tap_only(self):
        base = self.flat()
        def add(extra, source=base):
            return review.root_ports((source[:-1]+extra+')').encode(),'Test')
        label = base.replace('(label "SIG"(at 0 1', '(label "SIG"(at 1 1')
        self.assertEqual(add('', label)['groups'],add('')['groups'])
        at = f'(junction(at 1 1)(uuid "{uid(31)}"))'
        tap = f'(wire(pts(xy 1 1)(xy 1 4))(uuid "{uid(32)}"))'
        second = f'(junction(at 3 1)(uuid "{uid(33)}"))(wire(pts(xy 3 1)(xy 3 4))(uuid "{uid(34)}"))'
        moved = base.replace('(at 2 4 0)', '(at 1 4 0)')
        result = add(at+tap+second, moved)
        self.assertEqual([line.split()[0] for line in result['groups'][0]['rows']],['J1.1','J2.1','J4.1'])
        for extra,source in [
                (tap,moved),
                (at+tap.replace('1 4','3 1')+second,moved),
                ('',label.replace('SIG"(at 1 1','SIG"(at 2 1')),
                ('',label.replace('(at 2 4 0)','(at 1 1 0)')),
                (at+tap+f'(wire(pts(xy 1 1)(xy 0 1))(uuid "{uid(98)}"))',moved)]:
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError,'crossing or unsplit'):
                add(extra,source)

    def test_flat_refuses_unresolved_or_ambiguous_links(self):
        for before, after in [('(xy 4 1)','(xy 2 1)'), ('(xy 2 4)','(xy 2 1)'),
                              ('(label', '(no_connect)(label'), ('(wire', '(bus'),
                              ('(at 0 1 0)', '(at 1 1 0)'), ('"J4"', '"J2"'),
                              ('(label', f'(label "CLK"(at 4 1 0)(uuid "{uid(99)}"))(label'),
                              ('(reference "J3")', '(reference "J8")'), ('"SIG"', '"${UNKNOWN}"')]:
            with self.subTest(after=after), self.assertRaises(ValueError):
                review.root_ports(self.flat().replace(before,after).encode(),'Test')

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
        for a,b in [(uid(32),uid(31)), ('Page 3','Page 2'),('Panel','Foreign')]:
            with self.assertRaises(ValueError):
                review.root_ports(data.replace(a.encode(),b.encode()),'Panel')

    def test_held_page_is_local_and_cannot_be_traced(self):
        raw = self.drawing().replace(b'page "4"', b'page "3"')
        paths = {}
        data = review.root_ports(raw,'Panel',paths=paths)
        self.assertTrue(all('Page number used twice' in g['note'] for g in data['groups']))
        self.assertFalse(paths)
        for index in range(len(data['groups'])):
            with self.assertRaisesRegex(ValueError, 'verified path'):
                review._detail(None, data, paths, index)
        mixed = self.drawing().replace(b'page "4"', b'page "5"')
        section = sx.parse(mixed.decode())
        extra = deepcopy(sx.children(section, 'sheet')[2])
        sx.one(extra,'uuid')[1] = '"'+uid(99)+'"'
        sx.children(extra,'property')[0][2] = '"Another page"'
        pin = sx.one(extra,'pin')
        sx.one(pin,'uuid')[1] = '"'+uid(98)+'"'
        sx.one(pin,'at')[1] = '7'
        held = review.root_ports(sx.dump(section+[extra]).encode(), 'Panel')['groups']
        self.assertEqual([g['joined'] for g in held], [True,False,False])

    def test_map_shares_project_and_root_budget_only(self):
        raw = self.drawing()
        limit = review.check.SHEET_LIMIT
        larger = raw.ljust(limit+1)
        self.assertEqual(review.root_ports(larger,'Panel',project_bytes=limit-1)['ports'],3)
        with self.assertRaises(ValueError):
            review.root_ports(larger,'Panel',project_bytes=limit)
        from experiments.native_editor_v1.signal_links import check_member
        self.assertEqual(str(check_member('Module+.kicad_sch',drawing=True)), 'Module+.kicad_sch')
        with self.assertRaises(ValueError):
            check_member('Module+.kicad_sch')
        for bad in ['../test+.kicad_sch','/tmp/test+.kicad_sch','${HOME}/A+.kicad_sch']:
            with self.assertRaises(ValueError):
                check_member(bad,drawing=True)

    def test_repeated_page_reference_needs_a_witness_and_local_symbol(self):
        def pins(raw):
            return ' '.join(review._child_contacts(raw,'Panel',f'/{uid(1)}/{uid(12)}','ENABLE','output'))
        current = self.child(2).replace(b'reference "R2"', b'reference "R9"')
        self.assertNotIn('R9.1', pins(current))
        other = f'(path "/{uid(1)}/{uid(13)}"(reference "R2")(unit 1))'.encode()
        active = current.replace(b'(project "Panel"', b'(project "Panel"'+other)
        self.assertIn('R9.1', pins(active))
        self.assertNotIn('R2.1', pins(active))
        local = active.replace(b'(lib_id', b'(lib_name "Local")(lib_id')
        self.assertNotIn('R9.1', pins(local))
        self.assertIn('1 symbol (R9)', pins(local))
        local = local.replace(b'(symbol "Device:R"', b'(symbol "Local"').replace(b'R_1_1', b'Local_1_1')
        self.assertIn('R9.1', pins(local))
        self.assertNotIn('R9.1', pins(local.replace(b'Local_1_1', b'Other_1_1')))
        self.assertNotIn('R9.1', pins(local.replace(b'pin "1"', b'pin "2"')))

    def test_one_nested_page_and_exact_pair_of_local_wire_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            pro = folder/'Panel.kicad_pro'
            pro.write_text('{"meta":{"filename":"Panel.kicad_pro"}}')
            sheet = pro.with_suffix('.kicad_sch')
            root = self.drawing().replace(b'ignored.kicad_sch', b'Parent.kicad_sch',1)
            root = root.replace(b'ignored.kicad_sch', b'Other+.kicad_sch',1)
            sheet.write_bytes(root[:-1]+b'(label "SIGNAL"(at 0.5 1 0)))')
            (folder/'Other+.kicad_sch').write_bytes(self.child(3))
            child = self.child(2)
            sub = sx.parse(child.decode())
            sub.remove(sx.one(sub,'symbol'))
            sub.append(sx.parse(f'(sheet(uuid "{uid(50)}")(property "Sheetname" "Inner")'
                                f'(property "Sheetfile" "Inner.kicad_sch")'
                                f'(pin "ENABLE" output (at 2 1 0)(uuid "{uid(51)}"))'
                                f'(instances(project "Panel"(path "/{uid(1)}/{uid(12)}"(page "5")))))'))
            parent = folder/'Parent.kicad_sch'
            parent.write_text(sx.dump(sub))
            nested = folder/'Inner.kicad_sch'
            raw = child.replace(uid(12).encode(),f'{uid(12)}/{uid(50)}'.encode())
            raw = raw.replace(b'(xy 0 1)(xy 2 1)', b'(xy 0 1)(xy 1 1)')
            raw = raw[:-1]+(b'(wire(pts(xy 1.5 1)(xy 2 1)))'
                            b'(label "ENABLE"(at 0.5 1 0))(label "ENABLE"(at 1.8 1 0)))')
            nested.write_bytes(raw)
            root = review.saved_port_map(pro)
            def trace():
                return review.saved_port_map(pro, root['snapshot']+':0')
            ans = trace()
            self.assertEqual(set(ans['children']),{parent.name,nested.name,'Other+.kicad_sch'})
            self.assertIn('  R2.1 · passive · 1k',ans['groups'][0]['rows'])
            self.assertIn('Wire SIGNAL', ans['groups'][0]['title'])
            for bad in (raw.replace(b'1.8 1 0',b'1.8 1.0001 0'),raw[:-1]+b'(label "NO"(at 1.6 1 0)))'):
                nested.write_bytes(bad)
                with self.assertRaises(ValueError):
                    trace()
            nested.write_bytes(raw)
            ambiguous = deepcopy(sub)
            block = sx.one(sx.one(sx.one(ambiguous,'sheet'),'instances'),'project')
            block.insert(2, ['path', f'/{uid(1)}/{uid(12)}/', ['page', '42']])
            parent.write_text(sx.dump(ambiguous))
            with self.assertRaisesRegex(ValueError, 'nested sheet paths'):
                trace()
            parent.write_text(sx.dump(sub).replace('Inner.kicad_sch','../Inner.kicad_sch'))
            with self.assertRaises(ValueError):
                trace()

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

    def child(self, page):
        role = 'output' if page == 2 else 'input'
        return (f'(kicad_sch(version 20250114)(uuid "{uid(40+page)}")'
                f'(lib_symbols(symbol "Device:R"(symbol "R_1_1"'
                f'(pin passive line(at 1 0 0)(name "~")(number "1")))))'
                f'(hierarchical_label "ENABLE"(shape {role})(at 0 1 0))'
                '(wire(pts(xy 0 1)(xy 2 1)))'
                f'(symbol(lib_id "Device:R")(at 2 2 90)(unit 1)(uuid "{uid(50+page)}")'
                f'(property "Reference" "R{page}")(property "Value" "1k")(pin "1"(uuid "{uid(70+page)}"))'
                f'(instances(project "Panel"(path "/{uid(1)}/{uid(10+page)}"(reference "R{page}")(unit 1))))))').encode()

    def test_named_bus_members_need_matching_ports_and_continuous_bus(self):
        raw = self.drawing().replace(b'ENABLE', b'DBG{~{RST}, CLK}').replace(b'(wire(', b'(bus(')
        def members(data):
            return [g['member'] for g in review.root_ports(data, 'Panel')['groups'] if 'member' in g]
        self.assertEqual(members(raw), ['DBG.CLK', 'DBG.~{RST}'])
        scalar = raw.replace(b'(bus(', b'(wire(')
        self.assertFalse(any(g['joined'] for g in review.root_ports(scalar,'Panel')['groups']))
        for bad in (raw.replace(b'DBG', b'DBB', 1), raw.replace(b'(xy 2 1)', b'(xy 2.01 1)'),
                    raw.replace(b'CLK', b'A[0..2]'), raw.replace(b'CLK', b'~{RST}'),
                    raw[:-1] + b'(bus_alias "CLK" (members "X" "Y")))',
                    raw[:-1] + b'(label "OTHER" (at 1 1 0)))'):
            with self.subTest(bad=bad):
                self.assertEqual(members(bad), [])

    def test_root_breakout_needs_a_unique_physical_entry_and_both_wire_stubs(self):
        raw = self.drawing().replace(b'ENABLE', b'D{CLK, IO}', 2).replace(b'ENABLE', b'CLK')
        raw = raw.replace(b'(wire(pts(xy 0 1)(xy 2 1))', b'(bus(pts(xy 0 1)(xy 2 1))')
        raw = raw.replace(b'(xy 1 0)', b'(xy 1 3)')
        raw = raw[:-1]+(f'(wire(pts(xy 3 2)(xy 4 2))(uuid "{uid(32)}"))'
                         '(bus_entry(at 2 1)(size 1 1))'
                         '(label "D.CLK"(at 4 2 0))(label "D.CLK"(at 1 3 0)))').encode()
        def view(data):
            return {g['title']:g['rows'] for g in review.root_ports(data, 'Panel')['groups']}
        self.assertEqual(set(view(raw)), {'D.CLK','D.IO'})
        self.assertIn('Page 4 · root breakout to CLK', view(raw)['D.CLK'][2])
        self.assertEqual(len(view(raw)['D.IO']), 2)
        for invalid in (raw.replace(b'D.CLK', b'D.IO', 1),
                        raw.replace(b'(at 2 1)(size', b'(at 2 1.001)(size'),
                        raw.replace(b'(xy 1 3)', b'(xy 1.001 3)'),
                        raw.replace(b'"CLK" input', b'"IO" input'),
                        raw[:-1]+b'(global_label "OTHER"(at 3.5 2 0)))',
                        raw[:-1]+b'(label "D.CLK"(at 0 5 0)))',
                        raw[:-1]+b'(bus_entry(at 2 1)(size 1 1)))'):
            with self.subTest(invalid=invalid):
                self.assertEqual(len(view(invalid)['D.CLK']), 2)
                self.assertEqual(len(view(invalid)['D.IO']), 2)

    def test_bus_scalar_is_bound_to_entry_label_and_exact_pin(self):
        child = self.child(2).replace(b'ENABLE', b'DBG{CLK, IO}').replace(b'(at 0 1 0)', b'(at -1 0 0)')
        child = child[:-1] + (b'(bus(pts(xy -1 0)(xy 0 0)))'
                              b'(bus_entry(at 0 0)(size 0.5 1))'
                              b'(label "DBG.CLK"(at 1 1 0)))')
        child = child.replace(b'(xy 0 1)', b'(xy 0.5 1)')
        def contacts(raw, name='DBG.CLK'):
            pins = []
            review._child_contacts(raw, 'Panel', f'/{uid(1)}/{uid(12)}', 'DBG{CLK, IO}', 'output',
                                   contacts=pins, member=name)
            return pins
        self.assertEqual(contacts(child), [('R2','1','passive')])
        direct = child.replace(b'(xy 2 1)', b'(xy 1 1)')[:-1]+b'(label "DBG.CLK"(at 2 1 0)))'
        self.assertEqual(contacts(direct), contacts(child))
        from unittest.mock import patch
        parts, _, held = review._page_symbols(sx.parse(child.decode()), 'Panel', f'/{uid(1)}/{uid(12)}')
        with patch.object(review, '_page_symbols', return_value=(parts, [((20000,10000), 'GND')], held)):
            with self.assertRaisesRegex(ValueError, 'power symbol'):
                contacts(child)
        with self.assertRaises(ValueError):
            contacts(child, 'DBG.IO')
        for bad in (child.replace(b'(at 0 0)', b'(at 0.01 0)'),
                    child.replace(b'0.5 1)', b'0.6 1)', 1),
                    child.replace(b'DBG.CLK', b'DBG.clk'),
                    child[:-1]+b'(wire(pts(xy 1 0)(xy 1 2))))',
                    child[:-1]+b'(label "DBG.IO"(at 1.7 1 0)))',
                    child[:-1]+b'(no_connect(at 2 1)))',
                    child[:-1]+b'(label "K{C D}"(at -0.5 0 0)))',
                    child[:-1]+b'(bus_entry(at -1 0)(size 1.5 1)))',
                    direct.replace(b'(at 2 1 0)', b'(at 2 1.01 0)')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                contacts(bad)

    def test_path_uses_only_matching_pages_and_current_drawing(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            pro = Path(temp).resolve()/'Panel.kicad_pro'
            pro.write_text('{"meta":{"filename":"Panel.kicad_pro"}}')
            sheet = pro.with_suffix('.kicad_sch')
            # Missing page 4 is outside the selected path.
            raw = self.drawing()
            for page in (2,3):
                child = pro.parent / f'Part{page}.kicad_sch'
                raw = raw.replace(b'ignored.kicad_sch', child.name.encode(), 1)
                child.write_bytes(self.child(page))
            sheet.write_bytes(raw)
            def token():
                return review.saved_port_map(pro)['snapshot']+':0'
            trace = token()
            result = review.saved_port_map(pro, trace)
            self.assertEqual(set(result['children']), {'Part2.kicad_sch','Part3.kicad_sch'})
            self.assertIn('  R2.1 · passive · 1k', result['groups'][0]['rows'])
            self.assertIn('  R3.1 · passive · 1k', result['groups'][0]['rows'])
            self.assertIn('No explicit output among', result['groups'][0]['note'])
            original = review.provenance.read_bytes
            count = []
            def read(p,n):
                if p == child:
                    count.append(p)
                return original(p,n) + (b' ' if p == child and len(count)>1 else b'')
            with patch.object(review.provenance,'read_bytes',side_effect=read):
                with self.assertRaisesRegex(ValueError, 'changed'):
                    review.saved_port_map(pro, trace)
            pro.write_text('{"meta":{"filename":"Panel.kicad_pro"},"changed":true}')
            with self.assertRaisesRegex(ValueError,'Reopen'):
                review.saved_port_map(pro, trace)
            fresh = token()
            for substitute in (b'panel.kicad_sch', b'../Part2.kicad_sch', b'Part2.kicad_sch'):
                sheet.write_bytes(raw.replace(b'Part3.kicad_sch', substitute))
                with self.assertRaisesRegex(ValueError,'Reopen'):
                    review.saved_port_map(pro, fresh)
                with self.assertRaises(ValueError):
                    review.saved_port_map(pro, token())

    def test_single_child_wire_to_root_symbol_requires_exact_drawn_contact(self):
        source = sx.parse(self.child(2).decode())
        lib = sx.one(source, 'lib_symbols')
        block = sx.one(sx.one(lib, 'symbol'), 'symbol')
        block[1] = '"R_0_0"'
        item = sx.one(source, 'symbol')
        sx.one(item,'at')[1:3] = ['1','1']
        root = sx.parse(self.drawing().decode())
        root.extend([lib, sx.parse(sx.dump(item).replace('/'+uid(12)+'"', '"'))])
        with tempfile.TemporaryDirectory() as temp:
            pro = Path(temp).resolve()/'Panel.kicad_pro'
            pro.write_text('{"meta":{"filename":"Panel.kicad_pro"}}')
            sheet = pro.with_suffix('.kicad_sch')
            sheet.write_text(sx.dump(root))
            child = pro.parent/'ignored.kicad_sch'
            child.write_bytes(self.child(4))
            data = review.saved_port_map(pro)
            row, = [g for g in data['groups'] if 'Root ·' in g['rows'][0]]
            self.assertTrue(row['joined'])
            self.assertIn('Page 4',row['rows'][0])
            token = data['snapshot'] + ':' + str(data['groups'].index(row))
            answer = review.saved_port_map(pro, token)
            self.assertEqual(set(answer['children']), {child.name})
            rows = '\n'.join(answer['groups'][0]['rows'])
            self.assertIn('Root · R2.1 · passive',rows)
            self.assertIn('R4.1 · passive',rows)
            sheet.write_text(sx.dump(root).replace('(at 1 1 90)', '(at 1 2 90)'))
            with self.assertRaisesRegex(ValueError,'Reopen'):
                review.saved_port_map(pro,token)
            # Neither crossing interiors nor matching labels confer authority.
            self.assertFalse(review.saved_port_map(pro)['groups'][1]['joined'])
            root.append(sx.parse('(no_connect(at 1 0))'))
            sheet.write_text(sx.dump(root))
            self.assertFalse(review.saved_port_map(pro)['groups'][1]['joined'])

    def test_common_body_does_not_expand_electrical_or_edit_scope(self):
        from autorouter import schematic_hierarchy
        lib = sx.one(sx.one(sx.parse(self.child(2).decode()), 'lib_symbols'), 'symbol')
        sx.one(lib,'symbol')[1] = '"R_0_0"'
        self.assertEqual(schematic_hierarchy._definition(lib, drawing_only=True)['units'], {1:{'1'}})
        for mode in ({}, {'electrical_read':True}):
            with self.assertRaises(ValueError):
                schematic_hierarchy._definition(lib, **mode)

    def test_load_limits_bound_to_saved_children_and_one_eligible_resistor(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            pro = folder/'Panel.kicad_pro'
            pro.write_text('{"meta":{"filename":"Panel.kicad_pro"}}')
            root = self.drawing().replace(b'ignored.kicad_sch', b'One.kicad_sch',1)
            pro.with_suffix('.kicad_sch').write_bytes(root)
            other = folder/'ignored.kicad_sch'
            other.write_bytes(self.child(3))
            first = folder/'One.kicad_sch'
            page = sx.parse(self.child(2).decode())
            definitions = sx.one(page,'lib_symbols')
            sx.one(sx.one(definitions,'symbol'),'symbol').append(
                sx.parse('(pin passive line(at -1 0 0)(name "~")(number "2"))'))
            sx.one(definitions,'symbol').extend([sx.parse('(property "Reference" "R")'),
                                                  sx.parse('(property "Value" "R")')])
            sx.one(page,'symbol').extend([['on_board','yes'],['in_bom','yes'],['dnp','no'],
                                          sx.parse(f'(pin "2"(uuid "{uid(90)}"))')])
            definitions.append(sx.parse('(symbol "power:VIO"(power)(symbol "VIO_0_0"'
                                        '(pin power_in line(at 0 0 0)(number "1"))))'))
            page.append(sx.parse(f'(symbol(lib_id "power:VIO")(at 2 3 0)(unit 1)(uuid "{uid(91)}")'
                                 f'(property "Reference" "#PWR1")(property "Value" "VIO")'
                                 f'(pin "1"(uuid "{uid(92)}"))(instances(project "Panel"'
                                 f'(path "/{uid(1)}/{uid(12)}"(reference "#PWR1")(unit 1)))))'))
            saved = sx.dump(page)
            first.write_text(saved)
            token = review.saved_port_map(pro)['snapshot']+':0'
            trace = lambda: review.saved_port_map(pro,token)
            branch = trace()['branch']
            self.assertEqual((branch['ref'],branch['rail']), ('R2','VIO'))
            request = dict(identity=branch['identity'],
                           limits=dict(pf='50',ns='300',rail='3.3',low='0.4',ma='3',percent='1'))
            self.assertIn('1000 Ω',review.check_drawn_load(trace(),request)[1])
            other.write_bytes(self.child(3)+b' ')
            with self.assertRaisesRegex(ValueError,'changed'):
                review.check_drawn_load(trace(),request)
            peer = saved.replace(uid(12),uid(13)).replace('shape output','shape input')
            peer = peer.replace('"R2"','"R3"').replace('(at 2 3 0)','(at 2 1 0)')
            other.write_text(peer)
            self.assertNotIn('branch',trace())
            other.write_bytes(self.child(3))
            first.write_text(saved[:-1]+'(label "ENABLE" (at 1 1 0)))')
            self.assertEqual(trace()['branch']['marking'],'1k')
            first.write_text(saved[:-1]+'(label "ENABLE" (at 1 1 0))(label "ENABLE" (at 3 3 0)))')
            self.assertNotIn('branch',trace())
            first.write_text(saved.replace('"Device:R"', '"Device:C"', 1).replace('R_1_1','C_1_1')
                             .replace('(lib_id ', '(lib_name "Device:C")(lib_id ',1))
            self.assertNotIn('branch',trace())
            first.write_text(saved[:-1]+'(label "A" (at 2 1 0))(label "A" (at 2 3 0)))')
            self.assertNotIn('branch',trace())
            for source, changed in [('"VIO"','"GND"'), ('dnp no','dnp yes'), ('in_bom yes','in_bom no'),
                                    ('power_in','power_out'), ('"1k"','"1001"')]:
                first.write_text(saved.replace(source,changed))
                self.assertNotIn('branch',trace())

    def test_far_side_stays_outside_the_driver_list(self):
        child = sx.parse(self.child(2).decode())
        resistor = sx.one(child, 'symbol')
        block = sx.one(sx.one(sx.one(child, 'lib_symbols'), 'symbol'), 'symbol')
        block.append(sx.parse('(pin passive line(at -1 0 0)(name "~")(number "2"))'))
        resistor.extend([['dnp','yes'], sx.parse(f'(pin "2"(uuid "{uid(90)}"))')])
        peer = deepcopy(resistor)
        sx.one(peer,'uuid')[1] = '"'+uid(91)+'"'
        sx.one(peer,'at')[2] = '4'
        for i, pin in enumerate(sx.children(peer,'pin')):
            sx.one(pin,'uuid')[1] = '"'+uid(92+i)+'"'
        child.append(sx.parse(sx.dump(peer).replace('"R2"','"R3"').replace('(dnp yes)','(dnp no)')))
        def ask(*additional):
            contacts = []
            rows = review._child_contacts(sx.dump(child).encode(), 'Panel', f'/{uid(1)}/{uid(12)}',
                                          'ENABLE','output', contacts=contacts)
            self.assertEqual(contacts, [('R2','1','passive'), *additional])
            return ' '.join(rows)
        self.assertIn('R2.1 · passive · 1k · Do not populate', ask())
        self.assertIn('Other pin R2.2 at (2, 3) mm · R3.1 (passive)', ask())
        child.append(sx.parse('(no_connect (at 2 3))'))
        self.assertNotIn('Other pin', ask())
        child[-1] = sx.parse('(wire(pts(xy 2 3)(xy 2 1)))')
        self.assertNotIn('Other pin R2', ask(('R2','2','passive'), ('R3','1','passive')))
        child[-1] = sx.parse('(wire(pts(xy 2 3)(xy 3 3)))')
        child.append(sx.parse('(wire(pts(xy 2 3)(xy 2 6)))'))
        self.assertNotIn('Other pin', ask())
        child.append(sx.parse('(junction(at 2 3))'))
        self.assertIn('Other pin R2.2', ask())

    def test_saved_roles_distinguish_physical_types_from_sheet_directions(self):
        answer = review._path_roles
        direct = (9, 'U7', '4', 'output')
        other = (2, 'J2', 'A5', 'bidirectional')
        report = answer([direct, other])
        self.assertIn('U7.4 on p. 9 (output)', report)
        self.assertIn('J2.A5 on p. 2 (bidirectional)', report)
        self.assertIn('Check output stages', report)
        self.assertIn('unverified', report)
        for inputs in [[], [direct, direct], [direct, (1,'R2','1','unknown')],
                       [direct, (2,'J1','5','no_connect')]]:
            self.assertNotIn('Declared outputs', answer(inputs))
        self.assertNotIn('Declared outputs', answer([other]))
        self.assertIn('No explicit output among', answer([(3,'R1','1','passive')]))

    def test_other_project_is_distinct_from_the_active_hierarchy(self):
        def contacts(data):
            return ' '.join(review._child_contacts(data, 'Panel', f'/{uid(1)}/{uid(12)}', 'ENABLE', 'output'))
        raw = self.child(2)
        other = f'(project "Standalone" (path "/{uid(91)}"(reference "R?")(unit 2)))'.encode()
        for name in (b'"Panel"', b'""'):
            with_other = raw.replace(b'(project "Panel"', other+b'(project '+name)
            self.assertIn('R2.1', contacts(with_other))
            for substitute in (uid(1), uid(1)+'/'+uid(12), 'bad'):
                self.assertNotIn('R2.1', contacts(with_other.replace(uid(91).encode(), substitute.encode())))
            self.assertNotIn('R2.1', contacts(with_other.replace(b'Standalone', b'Panel')))
            self.assertNotIn('R2.1', contacts(with_other.replace(uid(12).encode(), uid(13).encode())))

    def test_selected_alternate_uses_exact_library_name_and_electrical_type(self):
        def contacts(data):
            return ' '.join(review._child_contacts(data, 'Panel', f'/{uid(1)}/{uid(12)}', 'ENABLE', 'output'))
        alt = b'(alternate "SYNC" input line)'
        raw = self.child(2).replace(b'(number "1")', b'(number "1")'+alt)
        self.assertIn('R2.1 · passive', contacts(raw))
        chosen = raw.replace(b'(pin "1"', b'(pin "1"(alternate "SYNC")')
        self.assertIn('R2.1 · alternate SYNC · input', contacts(chosen))
        for invalid in (b'', alt+alt, alt.replace(b'SYNC',b'sync'), alt.replace(b'input',b'guess')):
            self.assertNotIn('R2.1', contacts(chosen.replace(alt, invalid)))

    def test_unmatched_contacts_and_ambiguous_identities(self):
        raw = self.child(2)
        def contacts(data):
            return ' '.join(review._child_contacts(data, 'Panel', f'/{uid(1)}/{uid(12)}', 'ENABLE','output'))
        self.assertIn('R2.1', contacts(raw))
        mirrored = raw.replace(b'(at 2 2 90)', b'(at 2 0 90)(mirror x)')
        self.assertIn('R2.1', contacts(mirrored))
        self.assertNotIn('R2.1', contacts(mirrored.replace(b'mirror x', b'mirror y')))
        self.assertIn('R2.1', contacts(raw.replace(b'(at 2 2 90)', b'(at 3 1 0)(mirror y)')))
        unnamed = raw.replace(b'"Panel"', b'""')
        self.assertIn('sheet path matched, project name blank', contacts(unnamed))
        self.assertNotIn('R2.1', contacts(unnamed.replace(uid(12).encode(), uid(11).encode())))
        extra = f'(path "/{uid(1)}/{uid(13)}"(reference "R2")(unit 1))'.encode()
        self.assertNotIn('R2.1', contacts(unnamed.replace(b'(project ""',b'(project ""'+extra)))
        for a,b in [(b'2 1)', b'2 1.0001)'), (b'(unit 1)', b'(unit 2)'), (b'"Panel"', b'"Other"'),
                    (b'(unit 1)', b'(unit 1)(mirror x)'),
                    (b'(symbol "R_1_1"', b'(symbol "R_1_0"(pin passive line(at 2 0 0)(name "~")(number "1")))(symbol "R_1_1"')]:
            self.assertNotIn('R2.1', contacts(raw.replace(a,b)))
        with self.assertRaises(ValueError):
            contacts(raw.replace(b'shape output',b'shape input'))
        duplicate = sx.parse(raw.decode())
        copy = deepcopy(sx.one(duplicate,'symbol'))
        sx.one(copy,'at')[1] = '12'
        sx.one(copy,'uuid')[1] = '"'+uid(99)+'"'
        duplicate.append(copy)
        with self.assertRaisesRegex(ValueError,'Duplicate'):
            contacts(sx.dump(duplicate).encode())

    def test_large_connector_uses_only_the_drawn_unit(self):
        from autorouter import schematic_hierarchy
        tree = sx.parse(self.child(2).decode())
        item = sx.one(tree, 'symbol')
        lib = sx.one(sx.one(tree, 'lib_symbols'), 'symbol')
        for i in range(2,12):
            lib.append(sx.parse(f'(symbol "R_{i}_1"(pin input line(at 1 0 0)(name "A")(number "L{i}")))'))
            item.append(sx.parse(f'(pin "L{i}"(uuid "{uid(100+i)}"))'))
        for mode in ({}, {'electrical_read':True}, {'drawing_only':True, 'electrical_read':True}):
            with self.assertRaises(ValueError):
                schematic_hierarchy._definition(lib, **mode)
        def matches():
            return ' '.join(review._child_contacts(sx.dump(tree).encode(), 'Panel',
                            f'/{uid(1)}/{uid(12)}', 'ENABLE', 'output'))
        self.assertIn('R2.1 ·', matches())
        self.assertNotIn('R2.L', matches())
        sx.one(item,'unit')[1] = '11'
        sx.one(sx.one(sx.one(sx.one(item,'instances'),'project'),'path'),'unit')[1] = '11'
        self.assertIn('R2.L11 · A · input', matches())
        self.assertNotIn('R2.1 ·', matches())
        sx.one(sx.one(lib[-1],'pin'),'number')[1] = '"1"'
        self.assertNotIn('R2.', matches())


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
