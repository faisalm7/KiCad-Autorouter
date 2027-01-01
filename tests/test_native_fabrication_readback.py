"""Small serialized file controls. Installed KiCad export/DRC/ERC runs are separate."""
from __future__ import annotations

from decimal import Decimal
import json
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
from copy import deepcopy
from unittest.mock import patch
from uuid import UUID

from experiments.native_editor_v1 import fabrication, fabrication_readback as readback, project_symbols
from tests import test_native_project_symbols as symbol_fixture


GUID = "72657669-6577-42e6-9b69-6361645f7063"
LAYERS = {
    "F.Cu": ("Copper,L1,Top", "Copper,L1,Top", "Positive"),
    "In1.Cu": ("Copper,L2,Inr", "Copper,L2,Inr", "Positive"),
    "In2.Cu": ("Copper,L3,Inr", "Copper,L3,Inr", "Positive"),
    "B.Cu": ("Copper,L4,Bot", "Copper,L4,Bot", "Positive"),
    "F.Mask": ("SolderMask,Top", "Soldermask,Top", "Negative"),
    "B.Mask": ("SolderMask,Bot", "Soldermask,Bot", "Negative"),
    "F.Paste": ("SolderPaste,Top", "Paste,Top", "Positive"),
    "F.SilkS": ("Legend,Top", "Legend,Top", "Positive"),
    "Edge.Cuts": ("Profile", "Profile,NP", "Positive"),
}
BOARD = """(kicad_pcb
  (layers (0 "F.Cu" signal) (4 "In1.Cu" power "Ground") (6 "In2.Cu" mixed)
    (2 "B.Cu" signal) (1 "F.Mask" user) (3 "B.Mask" user) (13 "F.Paste" user)
    (5 "F.SilkS" user "F.Silkscreen") (25 "Edge.Cuts" user))
  (gr_rect (start 0 0) (end 20 30) (layer "Edge.Cuts"))
  (via (at 15 16) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu"))
  (segment (start 10 20) (end 15 16) (width .1) (layer "F.Cu"))
  (footprint "Lib:Header" (layer "B.Cu") (at 10 20 90)
    (property "Reference" "J1") (property "Value" "Header, 2")
    (pad "1" thru_hole circle (at 1 2) (size 1.4 1.4) (drill 0.8 (offset .1 0)) (layers "*.Cu" "*.Mask") (net "A") (pinfunction "Pin1"))
    (pad "2" thru_hole oval (at -2 0 90) (size 2 4) (drill oval 1 3) (layers "*.Cu" "*.Mask") (net "B"))
    (pad "" np_thru_hole circle (at 0 0) (size 1.5 1.5) (drill 1.5) (layers "*.Cu" "*.Mask"))
    (pad "" np_thru_hole oval (at 0 3) (size 1 3) (drill oval 1 3) (layers "*.Cu" "*.Mask")))
  (footprint "Lib:R" (layer "F.Cu") (at 1 2) (attr smd dnp)
    (property "Reference" "R1") (property "Value" "4k7")
    (pad "1" smd rect (at 1 0) (size .9 .6) (layers "F.Cu" "F.Mask" "F.Paste") (net "F,G%")))
  (footprint "Lib:H" (layer "F.Cu") (at 5 2) (attr exclude_from_bom)
    (property "Reference" "MH1") (property "Value" "Mount")
    (pad "1" smd oval (at 0 1 90) (size .8 1.1) (layers "B.Cu" "B.Mask")))
  (footprint "Mech:Fid" (layer "F.Cu") (at 5 15) (attr board_only exclude_from_bom)
    (property "Reference" "FID1") (property "Value" "Fid")))"""


def symbol(ref, value, footprint, unit=1, in_bom="yes", on_board="yes", dnp="no"):
    return (f'(symbol (lib_id "L:{ref}") (unit {unit}) (property "Reference" "{ref}") '
            f'(property "Value" "{value}") (property "Footprint" "{footprint}") '
            f'(in_bom {in_bom}) (on_board {on_board}) (dnp {dnp}) '
            f'(instances (project "review" (path "/root" (unit {unit}) (reference "{ref}")))))')


def drill_header(kind):
    plated = "Plated" if kind == "PTH" else "NonPlated"
    return ["M48", "; FORMAT={-:-/ absolute / metric / decimal}",
            "; #@! TF.GenerationSoftware,Kicad,Pcbnew,10.0.8",
            f"; #@! TF.FileFunction,{plated},1,4,{kind}", "FMAT,2", "METRIC"]


PTH = drill_header("PTH") + [
    "; #@! TA.AperFunction,Plated,PTH,ViaDrill", "T1C0.400",
    "; #@! TA.AperFunction,Plated,PTH,ComponentDrill", "T2C0.800",
    "; #@! TA.AperFunction,Plated,PTH,ComponentDrill", "T3C1.000",
    "%", "G90", "G05", "T1", "X15.0Y-16.0", "T2", "X12.0Y-19.0", "T3",
    "G00X9.0Y-22.0", "M15", "G01X11.0Y-22.0", "M16", "G05", "M30"]
NPTH = drill_header("NPTH") + [
    "; #@! TA.AperFunction,NonPlated,NPTH,ComponentDrill", "T1C1.500",
    "; #@! TA.AperFunction,NonPlated,NPTH,ComponentDrill", "T2C1.000",
    "%", "G90", "G05", "T1", "X10.0Y-20.0", "T2", "G00X13.0Y-19.0",
    "M15", "G01X13.0Y-21.0", "M16", "G05", "M30"]
PROFILE = ["D10*", "X0Y0D02*", "X20000000Y0D01*", "X20000000Y-30000000D01*",
           "X0Y-30000000D01*", "X0Y0D01*"]
FLASH = ["D10*", "X10000000Y-20000000D03*"]
TRACE = ["D10*", "X10000000Y-20000000D02*", "X15000000Y-16000000D01*"]


def copper_payload(layer):
    outer = layer in ("F.Cu", "B.Cu")
    pad1 = "%TO.P,J1,1,Pin1*%" if outer else "%TO.C,J1*%"
    pad2 = ["%TO.P,J1,2*%"] if outer else []  # inner TO.C,J1 is modal
    payload = ["D11*", pad1, "%TO.N,A*%", "X12100000Y-19000000D03*", "D12*", *pad2, "%TO.N,B*%",
               "X10000000Y-22000000D03*", "%TD*%", "D13*", "%TO.N,*%", "X15000000Y-16000000D03*", "%TD*%"]
    if layer == "F.Cu":
        payload.extend(["D14*", "%TO.P,R1,1*%", r"%TO.N,F\u002CG\u0025*%", "X2000000Y-2000000D03*", "%TD*%",
                        "%TO.N,*%", *TRACE, "%TD*%"])
    elif layer == "B.Cu":
        payload.extend(["D15*", "%TO.P,MH1,1*%", "%TO.N,N/C*%", "X5000000Y-3000000D03*", "%TD*%"])
    return payload


def artwork(layer, body):
    _, function, polarity = LAYERS[layer]
    header = ["%TF.GenerationSoftware,KiCad,Pcbnew,10.0.8*%", f"%TF.ProjectId,review,{GUID},rev?*%",
              "%TF.SameCoordinates,Original*%", f"%TF.FileFunction,{function}*%"]
    if layer != "Edge.Cuts":
        header.append(f"%TF.FilePolarity,{polarity}*%")
    header += ["%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G01*", "G04 APERTURE LIST*"]
    header += (["%TA.AperFunction,Conductor*%", "%ADD10C,0.100000*%", "%TD*%"]
               if layer.endswith(".Cu") else ["%ADD10C,0.100000*%"])
    if layer.endswith(".Cu"):
        for role, definition in [("ComponentPad", "11C,1.400000"), ("ComponentPad", "12O,4.000000X2.000000"),
                                 ("ViaPad", "13C,0.800000"), ("SMDPad,CuDef", "14R,0.900000X0.600000"),
                                 ("SMDPad,CuDef", "15O,1.100000X0.800000")]:
            header += [f"%TA.AperFunction,{role}*%", f"%ADD{definition}*%", "%TD*%"]
    header.append("G04 APERTURE END LIST*")
    return "\n".join([*header, *body, "M02*", ""])


class CheckedLimitFollowup(unittest.TestCase):
    def test_unmatched_ambiguous_and_different_assignments_have_no_frames(self):
        location = lambda ref:dict(component=dict(reference=ref),label='Modelled passive')
        a,b,c = map(location,['C2','R4','R7'])
        fitted = {'C2':'C2 low','R7':'R7 high'}
        project = lambda rows:fabrication._tolerance_frames(rows,fitted)
        self.assertEqual(project([a,b,c]),[dict(a,label='C2 low'),dict(c,label='R7 high')])
        for rows in ([a,b],[a,a,c],[a,dict(c,label='Footprint mismatch')],[]):
            self.assertEqual(project(rows),[])
        self.assertEqual(a['label'],'Modelled passive')

    def setUp(self):
        from experiments.native_editor_v1.installed_entry import _PcbChannel
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.session = Path(area.name).resolve()
        self.previous = self.session/'native-jobs'/('a'*32)
        self.current = self.previous.with_name('b'*32)
        self.previous.mkdir(mode=0o700, parents=True)
        self.current.mkdir(mode=0o700)
        self.digest = lambda data: sha256(data).hexdigest()
        def save(name, data):
            raw = data if isinstance(data,bytes) else json.dumps(data).encode()
            (self.previous/name).write_bytes(raw)
            return self.digest(raw)
        self.board = b'captured board'
        snap = save('snapshot.kicad_pcb', self.board)
        self.context = dict(revision_sha256=snap, document='test', selection=['pad'],instance='test@1',
                            sheet=None,operation=fabrication.native_action.PCB_FABRICATION_REVIEW,
                            saved_sha256={'Board.kicad_pcb':snap})
        self.command = fabrication.native_action.FABRICATION_REVIEW_COMMAND
        root = 'Compare track effects J1.1/J1.2 to J2.1/J2.2 at 100 Hz source 50ohm load 30kohm R1% C2% 503uohm/sq'
        asked = save('request.json',dict(request=self.command,context=dict(self.context,track_effects=root)))
        report = save('checked-result.json',dict(schema=fabrication.SCHEMA,track_effects='checked',
                      snapshot_sha256=snap,request_sha256=asked,members={},can_save=False,
                      measurements={'100':dict(box=['1/4','9/16'],probes=[])},locations=[dict(label='example')],
                      details='Original checks',model_limits='2 PCB checks disabled.',operating_basis=None))
        self.link = dict(job=self.previous.name,sha256=report)
        self.effects = dict(reading=self.link,question='What if the minimum gain is 0.5?')
        self.channel = object.__new__(_PcbChannel)
        self.channel.allow_credentials = True
        self.channel.session = self.session
        stat = self.previous.stat()
        self.channel.measured = (self.previous.name,report,(stat.st_dev,stat.st_ino))

    def answer(self, **changed):
        packet = dict(request=self.command,context=dict(self.context,track_effects=self.effects,**changed))
        raw = json.dumps(packet).encode()
        self.channel.snapshot_limit(raw)
        digest = fabrication.review(self.current,{},'Board.kicad_pcb',self.board,raw,packet,None,
                                    lambda:True,saved_board=self.board)
        result=(self.current/'checked-result.json').read_bytes()
        self.assertEqual(digest,self.digest(result))
        self.assertEqual(list(self.current.iterdir()),[self.current/'checked-result.json'])
        return json.loads(result)

    def test_open_board_power_starts_fresh_and_cannot_create_a_trial_or_files(self):
        question = 'dc power tracks 490 microohms/sq between j2.1 and j2.2 limit 17 milliwatts each at 6 v'
        self.effects = dict(resistor_power=question)
        with self.assertRaisesRegex(ValueError, 'saved schematic'):
            self.answer()
        self.assertFalse(self.channel.taking_measurement)
        self.assertIsNone(self.channel.measured)
        for bad in ({'reading': self.link}, {'apply': True}, {'basis': {}}, {'resistor_power': []},
                    {'resistor_power': 'dc power between j2.1 and j2.2 at 6 v'},
                    {'resistor_power': question.replace('490 ', '0 ')}, {'resistor_power': question+' and apply'}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.channel.snapshot_limit(json.dumps(dict(context=dict(track_effects={**self.effects,**bad}))).encode())
        with self.assertRaisesRegex(ValueError, 'board state'):
            self.answer(revision_sha256='f'*64)
        with self.assertRaisesRegex(ValueError, 'saved board'):
            self.answer(saved_sha256={})
        self.assertFalse(list(self.current.iterdir()))

    def test_power_binds_open_board_to_saved_sheet_and_rechecks_reports(self):
        question = 'dc power tracks 490 microohms/sq between j2.1 and j2.2 limit 17 milliwatts each at 6 v'
        files = {'Board.kicad_sch':b'saved sheet', 'Board.kicad_pro':b'policy'}
        saved = {**files, 'Board.kicad_pcb':b'different board on disk'}
        context = dict(self.context,track_effects=dict(resistor_power=question),
                       saved_sha256={k:self.digest(v) for k,v in saved.items()})
        packet = dict(request=self.command,context=context)
        def inspect(job, inputs, document, drawing, cli, current, pins, *, gain, open_board):
            self.assertTrue(open_board)
            self.assertEqual(inputs, {**files,'Board.kicad_pcb':self.board})
            self.assertEqual(drawing, files[document.name])
            self.assertTrue(current())
            self.assertEqual(gain[2],490)
            report = job/'native/source-erc.json'
            report.parent.mkdir()
            report.write_bytes(b'changed')
            pins[report] = (64,self.digest(b'original'))
            return {}
        with patch.object(fabrication.schematic,'inspect_sheet',side_effect=inspect), self.assertRaisesRegex(ValueError,'evidence changed'):
            fabrication.review(self.current,files,'Board.kicad_pcb',self.board,json.dumps(packet).encode(),packet,None,
                               lambda:True,saved_board=saved['Board.kicad_pcb'])
        self.assertFalse((self.current/'checked-result.json').exists())

    def test_sheet_switch_uses_the_checked_target_and_carries_no_approval(self):
        from experiments.native_editor_v1 import installed_entry as entry
        dispatch = self.session/entry.channel.DISPATCHES
        dispatch.mkdir(mode=0o700)
        board = self.session/'Stage.kicad_pcb'
        source = {'Stage.kicad_sch':b'drawing',board.name:self.board}
        ctx = dict(self.context, document=str(board), saved_sha256=entry.worker.source_pins(source))
        focus = dict(sheet='Stage.kicad_sch',sheet_sha256=self.digest(b'drawing'),reference='R7')
        draft = dict(focus=focus,message='Change R7 from 3k3 to 4k7')
        def checked(job, query, **extra):
            req = json.dumps(dict(request=self.command, context=dict(ctx,track_effects=query))).encode()
            (job/'request.json').write_bytes(req)
            (job/'snapshot.kicad_pcb').write_bytes(self.board)
            (dispatch/job.name).write_bytes(b'1\n')
            raw = json.dumps(dict(schema=fabrication.SCHEMA,track_effects='checked',members={},can_save=False,
                                  request_sha256=self.digest(req),snapshot_sha256=self.digest(self.board),**extra)).encode()
            (job/'checked-result.json').write_bytes(raw)
            st=job.stat()
            return job.name,self.digest(raw),(st.st_dev,st.st_ino)
        root=checked(self.previous,'Measure')
        final=checked(self.current,dict(reading=dict(job=root[0],sha256=root[1]),question=dict(test_value='Try')),
                      sheet_draft=draft, assessment=dict(Fitted=dict(verified=False),Trial=dict(verified=True)),
                      fitted_parts=[dict(component=dict(reference='R7'))])
        history=[dict(request='Why?',context='Board',title='Analysis',body='Review',details='Do not apply')]
        def read(identity=final, files=source, **extra):
            packet=json.dumps(dict(job=final[0],sha256=final[1],history=history,**extra)).encode()
            (self.session/'part-switch.json').write_bytes(packet)
            (self.session/'open-part-sheet').write_text(self.digest(packet))
            return entry._target_draft(self.session,board,files,identity,root)
        self.assertEqual(read(),(focus,dict(history=history,requirements={},draft=draft['message'])))
        for bad in [dict(identity=root),dict(files={**source,board.name:b'other'}),
                    dict(draft='Apply'),dict(approval=True)]:
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                read(**bad)
        for job in (self.current,self.previous):
            for name in ('request.json','snapshot.kicad_pcb','checked-result.json'):
                path=job/name
                raw=path.read_bytes()
                path.write_bytes(raw+b' ')
                with self.subTest(name=name),self.assertRaises(ValueError):
                    read()
                path.write_bytes(raw)
        (self.previous/'cancel').touch()
        with self.assertRaises(ValueError):
            read()

    def test_saved_measurement_fit_keeps_original_limits_and_no_authority(self):
        from experiments.native_editor_v1 import installed_entry as entry
        from experiments import passive_layout
        dispatch = self.session/entry.channel.DISPATCHES
        dispatch.mkdir(mode=0o700)
        board = self.session/'Stage.kicad_pcb'
        files = {board.name:self.board,'Stage.kicad_sch':b'drawing','Stage.kicad_pro':b'project'}
        pins = entry.worker.source_pins(files)
        ctx = dict(self.context, document=str(board), saved_sha256=pins)
        basis = dict(track_question='Compare track effects J1.1/J1.2 to J2.1/J2.2 at 80 and 1600 Hz '
                     'source 50ohm load 30kohm R1% C5% 490uohm/sq',
                     trial_question='Try R7 at 3 kohm on these tracks for min 0.6 at 80 Hz and max 0.13 at 1.6 kHz',
                     reference='R7', value='3k3', board=pins[board.name], sheet=pins['Stage.kicad_sch'],
                     project=pins['Stage.kicad_pro'])
        focus = dict(sheet='Stage.kicad_sch',sheet_sha256=basis['sheet'],reference='R7',value='3k3',symbol_uuid='uid')
        draft = dict(focus=focus,message='Change R7 from 3k3 to 4k7')
        def checked(folder, question, **extra):
            payload = json.dumps(dict(request=self.command,context=dict(ctx,track_effects=question))).encode()
            (folder/'request.json').write_bytes(payload)
            (folder/'snapshot.kicad_pcb').write_bytes(self.board)
            (dispatch/folder.name).write_bytes(b'1\n')
            record = json.dumps(dict(schema=fabrication.SCHEMA,track_effects='checked',members={},can_save=False,
                request_sha256=self.digest(payload),snapshot_sha256=self.digest(self.board),**extra)).encode()
            (folder/'checked-result.json').write_bytes(record)
            st = folder.stat()
            return folder.name, self.digest(record), (st.st_dev,st.st_ino)
        measurement = dict(basis=basis, question='Does the layout meet my limits?')
        root = checked(self.previous,measurement)
        link = dict(job=root[0],sha256=root[1])
        trial = self.previous.with_name('c'*32)
        trial.mkdir(mode=0o700)
        def transfer(text, attached=basis):
            check = checked(trial,dict(reading=link, question=dict(test_value=text)))
            receipt = checked(self.current,dict(reading=link,question=dict(fit_for=dict(job=check[0],sha256=check[1]))),
                sheet_draft=draft,assessment=dict(Fitted=dict(verified=False),Trial=dict(verified=True,sampled=True)),
                fitted_parts=[dict(component=dict(reference='R7'))])
            ticket = json.dumps(dict(job=receipt[0],sha256=receipt[1],history=[])).encode()
            (self.session/'part-switch.json').write_bytes(ticket)
            (self.session/'open-part-sheet').write_text(self.digest(ticket))
            return entry._target_draft(self.session,board,files,receipt,root,reviewed=attached)
        text = 'Compare R7 at 3.9 kohm on this layout'
        selected, context, conditions = transfer(text)
        self.assertEqual(context,dict(history=[],requirements={},draft=draft['message']))
        self.assertEqual(conditions,dict(track_question=basis['track_question'],trial_question=basis['trial_question'],
                          board=basis['board'],draft=draft['message'],symbol='uid'))
        def envelope(facts=files, part=selected, message=context, inputs=conditions):
            return json.loads(entry._sheet_sample_inputs(facts,board.with_suffix('.kicad_sch'),
                                                         (part,message,inputs)))
        sealed = envelope()
        self.assertEqual(sealed,dict(passive_layout.gain_context(basis,pins),symbol='uid'))
        self.assertNotIn('4k7',json.dumps(sealed))
        self.assertIn('Gain ≥ 0.6 at 80 Hz',sealed['label'])
        self.assertIn('≤ 0.13 at 1600 Hz',sealed['label'])
        from experiments.native_editor_v1 import schematic_indicator as indicator
        payload = entry._sheet_sample_inputs(files,board.with_suffix('.kicad_sch'),(selected,context,conditions))
        path = self.session/'sample-conditions.json'
        path.write_bytes(payload)
        plan = dict(reference='R7',symbol_uuid='uid',old='3k3',new='3k9')
        def reopen(captured=pins, candidate=plan):
            return indicator._sampled_change(self.session,self.digest(payload),captured,candidate)
        self.assertEqual(reopen(), passive_layout.revision_scenario(basis,pins))
        for key in pins:
            with self.assertRaises(ValueError):
                reopen({**pins, key:'f'*64})
        for key in ('reference','symbol_uuid','old'):
            with self.assertRaises(ValueError):
                reopen(candidate={**plan,key:'other'})
        path.write_bytes(payload+b' ')
        with self.assertRaises(ValueError):
            reopen()
        for changes in (dict(facts={**files,board.name:b'changed'}),
                        dict(facts={**files,'Stage.kicad_sch':b'changed'}),
                        dict(part=dict(selected,symbol_uuid='other')),dict(part=dict(selected,value='3k4')),
                        dict(message=dict(context,draft='Change R7 from 3k3 to 4k8')),
                        dict(inputs=dict(conditions,approved=True)),
                        dict(inputs=dict(conditions,trial_question=text))):
            with self.assertRaises(ValueError):
                envelope(**changes)
        self.assertEqual(transfer(text+' for min 0.60 at 80 Hz and max 0.13 at 1600 Hz')[2], conditions)
        for request in (text.replace('R7','R8'), text+' for min 0.62 at 80 Hz and max 0.13 at 1600 Hz'):
            with self.assertRaises(ValueError):
                transfer(request)
        for stale in (None,dict(basis,value='3k4')):
            with self.assertRaises(ValueError):
                transfer(text,stale)
        for saved in (dict(basis,board='0'*64),dict(basis,value='3k4')):
            with self.assertRaises(ValueError):
                passive_layout.transfer_samples(dict(measurement,basis=saved),pins,text,focus)
        (trial/'cancel').touch()
        with self.assertRaises(ValueError):
            transfer(text)

    def test_local_reference_is_scoped_to_one_sheet_and_one_unchanged_receipt(self):
        with tempfile.TemporaryDirectory() as area:
            root=Path(area).resolve()
            sessions=root/'sessions'
            sessions.mkdir(mode=0o700)
            session=sessions/('d'*32)
            session.mkdir(mode=0o700)
            jobs=session/'native-jobs'
            jobs.mkdir(mode=0o700)
            a=jobs/self.previous.name
            b=jobs/self.current.name
            for folder in (a,b):
                folder.mkdir(mode=0o700)
            report=json.loads((self.previous/'checked-result.json').read_bytes())
            report.update(layout={'circuit':'test'},can_pin_layout=True)
            for file in ('request.json','snapshot.kicad_pcb'):
                (a/file).write_bytes((self.previous/file).read_bytes())
            source=a/'checked-result.json'
            source.write_bytes(json.dumps(report).encode())
            link=dict(job=a.name,sha256=self.digest(source.read_bytes()))
            drawing=f'(kicad_sch (uuid "{GUID}"))'.encode()
            slot=fabrication._layout_slot(b,drawing)
            def reference(sheet=drawing,saved=None):
                return fabrication._layout_reference(b,sheet,saved or {},lambda:20)
            with self.assertRaisesRegex(ValueError,'No reference'):
                reference()
            with self.assertRaisesRegex(ValueError,'cancelled'):
                fabrication._pin_layout(slot,session,link,lambda: (_ for _ in ()).throw(ValueError('cancelled')))
            self.assertFalse(slot.exists())
            fabrication._pin_layout(slot,session,link,lambda:20)
            pinned=slot.read_bytes()
            for guard,bad in [('session','../other'),('root','other'),('reading',dict(job='../sheet',sha256='3'*64))]:
                slot.write_bytes(json.dumps({**json.loads(pinned),guard:bad}).encode())
                with self.assertRaises(ValueError):
                    reference()
                with self.assertRaises(ValueError):
                    fabrication._pin_layout(slot,session,link,lambda:20)
                slot.write_bytes(pinned)
            with self.assertRaisesRegex(ValueError,'No reference'):
                reference(drawing.replace(GUID.encode(),str(UUID(int=50)).encode()))
            with self.assertRaisesRegex(ValueError,'rules differ'):
                reference(saved={'x.kicad_dru':'5'*64})
            previous,scenario,current=reference()
            self.assertEqual(previous,report)
            self.assertEqual(scenario['source'],50)
            self.assertEqual(current(),20)
            source.write_bytes(source.read_bytes()+b' ')
            with self.assertRaisesRegex(ValueError,'expired'):
                current()
            with self.assertRaisesRegex(ValueError,'expired'):
                reference()

    def test_invalid_listing_cannot_turn_into_a_draft_or_a_search(self):
        self.effects['question'] = {'test_value': 'Compare C2 at 77 nF on these tracks; part X, 77 nF, apply it'}
        result = self.answer()
        self.assertIn('To check a listing', result['summary'])
        self.assertEqual(result['track_effects'], 'held')
        self.assertFalse(result['can_save'] or result['members'])
        self.assertTrue({'can_find_fit', 'sheet_draft', 'value_trial'}.isdisjoint(result))

    def test_only_checked_measurements_not_files_or_a_delivery_action_are_reused(self):
        result=self.answer()
        self.assertIn('Entire calculated range fits',result['summary'])
        self.assertIn('2 PCB checks disabled',result['summary'])
        self.assertFalse(result['can_save'])
        self.assertEqual(result['members'],{})
        self.assertNotIn('measurements',result)

    def test_unmeasured_sample_has_no_action(self):
        self.effects['question']='What if the minimum gain is 0.5 at 125 Hz?'
        result=self.answer()
        self.assertEqual(result['track_effects'],'held')
        self.assertEqual(result['locations'],[])
        self.assertFalse(result['can_save'])

    def test_no_search_when_no_miss_or_ambiguous_intent(self):
        self.effects['question']={'test_tolerances':'Check minimum gain 0.5'}
        with self.assertRaisesRegex(ValueError,'passing nominal'):
            self.answer()
        self.effects['question']['save']=True
        held=self.answer()
        self.assertEqual(held['track_effects'],'held')
        self.assertFalse(held['can_save'])
        self.assertNotIn('tolerance_trials',held)

    def test_fit_needs_the_last_part_receipt_the_same_snapshot_and_the_original_measurement(self):
        folder=self.previous.with_name('c'*32)
        folder.mkdir(mode=0o700)
        def request(data):
            target=dict(reading=self.link,question=dict(test_value='Try R7 at 100 ohm on these tracks'))
            trial=dict(request=self.command,context=dict(self.context,track_effects=target))
            raw=json.dumps(trial).encode()
            (folder/'request.json').write_bytes(raw)
            (folder/'snapshot.kicad_pcb').write_bytes(self.board)
            receipt=dict(schema=fabrication.SCHEMA,track_effects='checked',
                         request_sha256=self.digest(raw),snapshot_sha256=self.digest(self.board),
                         can_find_fit=True,can_save=False,members={})
            receipt.update(data)
            encoded=json.dumps(receipt).encode()
            (folder/'checked-result.json').write_bytes(encoded)
            self.effects['question']=dict(fit_for=dict(job=folder.name,sha256=self.digest(encoded)))
            st=folder.stat()
            return folder.name,self.digest(encoded),(st.st_dev,st.st_ino)
        latest=request({})
        with self.assertRaisesRegex(ValueError,'latest'):
            self.answer()
        self.channel.checked=latest
        (folder/'snapshot.kicad_pcb').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'changed or expired'):
            self.answer()
        for bad in [dict(can_find_fit=False),dict(can_save=True),dict(snapshot_sha256='1'*64)]:
            self.channel.checked=request(bad)
            with self.assertRaisesRegex(ValueError,'changed or expired'):
                self.answer()
        self.channel.checked=request({})
        (folder/'cancel').touch()
        with self.assertRaisesRegex(ValueError,'changed or expired'):
            self.answer()
        self.assertFalse(list(self.current.iterdir()))

    def test_selection_instance_cancellation_and_replaced_proof_refused(self):
        from autorouter.native_action import SelectionRefusal
        for update in (dict(selection=[]),dict(instance='test@2')):
            with self.assertRaises(ValueError):
                self.answer(**update)
        for name in ('cancel','request.json','snapshot.kicad_pcb','checked-result.json'):
            path = self.previous/name
            original = path.read_bytes() if path.exists() else None
            path.write_bytes(b'changed')
            with self.assertRaises((ValueError, SelectionRefusal)):
                self.answer()
            if original is None:
                path.unlink()
            else:
                path.write_bytes(original)
        self.channel.measured=None
        with self.assertRaises(ValueError):
            self.answer()
        self.assertEqual(list(self.current.iterdir()),[])


class RefusedComponentLocations(unittest.TestCase):
    def test_listing_needs_matching_measured_board_and_sheet_component(self):
        from fractions import Fraction
        symbol = symbol_fixture.placed('C8', 'Device:C').replace('"Value" "R"', '"Value" "57n"')
        sheet = symbol_fixture.sheet([symbol], [])
        uid = str(UUID(int=13))
        board = (f'(kicad_pcb (footprint "Local:Header" (uuid "{uid}") (path "/{UUID(int=1)}") '
                 '(at 10 12) (property "Reference" "C8") (property "Value" "57000p")))').encode()
        def package(pcb=board, drawing=sheet, footprint=uid):
            return fabrication._listing_package(pcb, drawing, Path('Demo.kicad_sch'),
                dict(reference='C8', footprint=footprint), dict(reference='C8', original=Fraction(57,10**9)))
        self.assertEqual(package(), 'Local:Header')
        for bad in (dict(footprint=str(UUID(int=14))), dict(pcb=board.replace(b'57000p',b'68000p')),
                    dict(drawing=sheet.replace(b'57n', b'56n')), dict(drawing=sheet.replace(b'Device:C', b'Device:R')),
                    dict(drawing=sheet.replace(b'Local:Header', b'Other:Header'))):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'capacitor'):
                package(**bad)

    def setUp(self):
        chips = ('GateA', 'GateB')
        self.source = symbol_fixture.library(*(symbol_fixture.definition(chip, units=(1, 2)) for chip in chips))
        drawings = [symbol_fixture.definition(chip, embedded='Device:' + chip, units=(1, 2)) for chip in chips]
        symbols, footprints = [], []
        for index, ref in enumerate(('U1', 'U2')):
            for unit, chip in enumerate(chips, 1):
                symbols.append(symbol_fixture.placed(ref, 'Device:' + chip, unit=unit, uid=2*index + unit))
            # Like Sonde, the physical footprint links the second unit.
            linked = UUID(int=2*index + 2)
            library = 'Board:Package' if index == 0 else 'Local:Header'
            footprints.append(f'(footprint "{library}" (uuid "{UUID(int=11+index)}") (path "/{linked}") '
                              f'(at {10+8*index} 20 {90 if index == 0 else 0}) (property "Reference" "{ref}") '
                              '(sheetfile "Demo.kicad_sch") (pad "1" smd rect (at 0 0)) (pad "2" smd rect (at 6 2)))')
        self.board = ('(kicad_pcb ' + ' '.join(footprints) + ')').encode()
        self.sheet = symbol_fixture.sheet(symbols, drawings)

    def refusal(self, raw=None):
        with self.assertRaises(project_symbols.ProjectSymbolRefusal) as held:
            project_symbols.verify(self.sheet, symbol_fixture.TABLE, self.source if raw is None else raw)
        return held.exception

    def locate(self, error, board=None, sheet=None):
        return fabrication.refusal_locations(error, self.board if board is None else board,
                                            self.sheet if sheet is None else sheet, 'Demo.kicad_sch')

    def test_multiunit_components_use_their_own_pad_span_and_actual_board_and_sheet_assignments(self):
        error = self.refusal()
        self.assertIsInstance(error, project_symbols.MultiUnitProjectSymbols)
        self.assertEqual(error.references, ('U1', 'U2'))
        self.assertEqual(self.locate(error), [
            dict(label='PCB footprint Board:Package\nSchematic footprint Local:Header',
                 bounds_nm=[10000000, 14000000, 12000000, 20000000],
                 component=dict(reference='U1', footprint=str(UUID(int=11)))),
            dict(label=error.summary, bounds_nm=[18000000, 20000000, 24000000, 22000000],
                 component=dict(reference='U2', footprint=str(UUID(int=12))))])
        changed = self.refusal(self.source.replace(b'pin passive', b'pin input', 1))
        self.assertEqual(changed.references, ('U1',))
        self.assertEqual([row['component']['reference'] for row in self.locate(changed)], ['U1'])

    def test_untyped_ambiguous_or_unlinked_source_never_frames_another_component(self):
        error = self.refusal()
        self.assertEqual(self.locate(ValueError(error.summary)), [])
        self.assertEqual(self.locate(project_symbols.ProjectSymbolRefusal(error.summary)), [])
        duplicate = f'(gr_text "Other" (uuid "{str(UUID(int=11)).upper()}"))'.encode()
        self.assertEqual(self.locate(error, board=self.board[:-1] + duplicate + b')'), [])
        for old, new in ((str(UUID(int=11)), str(UUID(int=12))), ('"U2"', '"u1"'),
                         ('/' + str(UUID(int=4)), '/' + str(UUID(int=1))),
                         ('Demo.kicad_sch', 'Other.kicad_sch'), ('(at 18 20 0)', '(at 901 20 0)')):
            with self.subTest(old=old):
                self.assertEqual(self.locate(error, board=self.board.replace(old.encode(), new.encode())), [])
        for old, new in ((b'(project "Demo"', b'(project "Other"'), (b'(reference "U2")', b'(reference "U1")'),
                         (b'"Footprint" "Local:Header"', b'"Footprint" "Other:Part"')):
            with self.subTest(old=old):
                self.assertEqual(self.locate(error, sheet=self.sheet.replace(old, new, 1)), [])

    def test_refused_receipt_preserves_summary_and_empty_members_and_binds_the_saved_sheet(self):
        error = self.refusal()
        support = {'Demo.kicad_sch': self.sheet, 'Demo.kicad_pro': b'{}'}
        for bound in (True, False):
            with self.subTest(bound=bound), tempfile.TemporaryDirectory() as directory:
                job = Path(directory)
                context = dict(document='Demo.kicad_pcb', operation=fabrication.native_action.PCB_FABRICATION_REVIEW,
                               instance='one editor', sheet=None, selection=[], revision_sha256=sha256(self.board).hexdigest(),
                               saved_sha256={'Demo.kicad_sch': sha256(self.sheet if bound else b'older sheet').hexdigest()})
                req = dict(request=fabrication.native_action.FABRICATION_REVIEW_COMMAND, context=context)
                raw = json.dumps(req).encode()
                with patch.object(fabrication.pcb, 'observe_pcb_reports', side_effect=error):
                    digest = fabrication.review(job, support, 'Demo.kicad_pcb', self.board, raw, req, None, lambda: True)
                result = (job/'checked-result.json').read_bytes()
                self.assertEqual(sha256(result).hexdigest(), digest)
                receipt = json.loads(result)
                self.assertFalse(receipt['can_save'])
                self.assertEqual(receipt['members'], {})
                self.assertEqual(receipt['summary'], error.summary)
                self.assertEqual(receipt['locations'], self.locate(error) if bound else [])
                self.assertFalse((job/'reviewed-files').exists())


class OpenConnectionLocations(unittest.TestCase):
    def setUp(self):
        self.j, self.r, self.track = (str(UUID(int=i)) for i in (21,22,23))
        self.board = f'''(kicad_pcb
          (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
          (footprint "Lib:Header" (layer "F.Cu") (uuid "{UUID(int=11)}") (at 36 38 -90)
            (property "Reference" "J1")
            (pad "1" thru_hole circle (at 0 0) (layers "*.Cu" "*.Mask") (net "VDD") (uuid "{self.j}")))
          (footprint "Lib:R" (layer "F.Cu") (uuid "{UUID(int=12)}") (at 27.755 32.05 90)
            (property "Reference" "R1")
            (pad "1" smd roundrect (at -.775 0) (layers "F.Cu" "F.Mask") (net "VDD") (uuid "{self.r}")))
          (segment (start 36 38) (end 37 38) (width .2) (layer "F.Cu") (net "VDD") (uuid "{self.track}")))'''.encode()
        self.rpad = dict(uuid=self.r, description='Pad 1 [VDD] of R1 on F.Cu', pos=dict(x=27.755, y=32.825))
        self.jpad = dict(uuid=self.j, description='PTH pad 1 [VDD] of J1', pos=dict(x=36.0, y=38.0))
        self.row = dict(type='unconnected_items', severity='error', description='Missing connection between items',
                        items=[self.rpad, self.jpad])
        self.trow = dict(self.row, items=[self.rpad, dict(uuid=self.track, pos=dict(x=36.0,y=38.0),
            description='Track [VDD] on F.Cu, length 1.0000 mm')])
        self.location = dict(label='VDD · J1 pad 1 ↔ R1 pad 1', bounds_nm=[27755000,32825000,36000000,38000000],
                             pad_pair=dict(net='VDD', pads=[dict(uuid=self.j,reference='J1',number='1'),
                                                          dict(uuid=self.r,reference='R1',number='1')]))
        self.track_location = dict(label='VDD · R1 pad 1 and F.Cu track', bounds_nm=[27755000,32825000,37000000,38000000],
                                   track_gap=dict(net='VDD', pad=dict(uuid=self.r,reference='R1',number='1'),
                                                  track=dict(uuid=self.track,layer='F.Cu')))

    def test_connection_answer_keeps_unresolved_and_excluded_rows_visible(self):
        excluded = dict(self.trow, excluded=True)
        unresolved = deepcopy(self.row)
        unresolved['items'][1]['uuid'] = str(UUID(int=24))
        raw = json.dumps(dict(unconnected_items=[self.row,excluded,unresolved])).encode()
        summary, matched = fabrication.connection_summary(self.board, raw, dict(blocking=1,warnings=4,exclusions=1,
                                                  ignored_checks=[{},{}]), None)
        self.assertFalse(matched)
        self.assertIn(self.location['label'], summary)
        self.assertNotIn('F.Cu track',summary)
        self.assertIn('pad count is unavailable',summary)
        self.assertIn('2 could not be matched',summary)
        self.assertIn('Other errors 1 · Warnings 4 · Exclusions 1 · Disabled checks 2',summary)

    def test_last_gap_shows_only_verified_existing_front_crossings_without_changing_output_locations(self):
        segment = (f'(segment (start 30 32) (end 30 39) (width .2) (layer "F.Cu") '
                   f'(net "/RETURN") (uuid "{UUID(int=49)}"))').encode()
        board = self.board[:-1] + segment + b')'
        def answer(data=board, row=None, count=1, **options):
            raw = json.dumps(dict(unconnected_items=[row or self.row])).encode()
            return fabrication.connection_summary(data, raw, dict(opens=1, blocking=0, warnings=2,
                    exclusions=0, ignored_checks=[{}]), count, **options)
        summary, matched = answer()
        self.assertTrue(matched)
        self.assertIn('Straight line crosses existing /RETURN on F.Cu.', summary)
        self.assertIn('detour', summary)
        self.assertIn('Warnings 2', summary)
        self.assertNotIn('proposed', summary)
        self.assertEqual(fabrication.open_connection_locations(board, [self.row]), [self.location])
        for change in (self.board, board.replace(segment, segment + segment),
                       board.replace(b'/RETURN', b'VDD'), board.replace(b'30 39', b'30 33'),
                       board.replace(b'30 32', b'36 38'), board.replace(segment, segment.replace(b'F.Cu', b'B.Cu'))):
            with self.subTest(board=change[-125:]):
                text, same_pair = answer(change)
                self.assertTrue(same_pair)
                self.assertNotIn('crosses', text)
        for options in (dict(preflight=True), dict(supply_nets={'VDD'}), dict(count=2),
                        dict(row=self.trow), dict(row=dict(self.row, excluded=True)),
                        dict(row=dict(self.row, severity='warning')),
                        dict(row=dict(self.row, items=[self.rpad, dict(self.jpad, pos=dict(x=37,y=38))]))):
            with self.subTest(options=options):
                self.assertNotIn('crosses', answer(**options)[0])

    def test_track_gap_names_exact_surface_landmark_without_changing_kicad_witness(self):
        cross = (f'(segment (start 30 32) (end 30 39) (width .2) (layer "F.Cu") '
                 f'(net "/RETURN") (uuid "{UUID(int=49)}"))').encode()
        board = self.board[:-1].replace(b'36 38) (end 37 38', b'27.755 33.825) (end 27.755 32.825') + cross + b')'
        track = dict(self.trow['items'][1], pos=dict(x=27.755, y=33.825))
        row = dict(self.row, items=[track, self.jpad])
        def answer(data, finding=row, **options):
            return fabrication.connection_summary(data, json.dumps(dict(unconnected_items=[finding])).encode(),
                    dict(opens=1, blocking=0, warnings=0, exclusions=0, ignored_checks=[{}]), 1, **options)[0]
        text = answer(board)
        self.assertIn('J1 pad 1 and F.Cu track', text)
        self.assertIn('Track endpoint at R1 pad 1 centre.', text)
        self.assertIn('Straight line crosses existing /RETURN on F.Cu.', text)
        self.assertNotIn('↔', text)
        self.assertEqual(answer(board, dict(row, items=row['items'][::-1])), text)
        site, = fabrication.open_connection_locations(board, [row])
        self.assertEqual(site['track_gap']['track']['uuid'], self.track)
        self.assertNotIn('landmark', site)
        self.assertNotIn('crossing', site)
        reverse = board.replace(b'27.755 33.825) (end 27.755 32.825', b'27.755 32.825) (end 27.755 33.825')
        self.assertEqual(answer(reverse, dict(row, items=[dict(track, pos=self.rpad['pos']), self.jpad])), text)
        self.assertNotIn('endpoint at', answer(reverse))
        self.assertNotIn('endpoint at', answer(board, preflight=True))
        for change in [board.replace(b'-.775 0', b'-.7751 0'), board.replace(b'F.Cu" "F.Mask', b'B.Cu" "B.Mask'),
                       board.replace(b'VDD', b'OTHER', 2).replace(b'OTHER', b'VDD', 1),
                       board.replace(b'"R1"', b'"J1"'), board.replace(b'-.775 0', b'-.825 0'),
                       board.replace(b'(pad "1" smd', b'(pad "2" smd rect (at -.775 0) (layers "F.Cu") '
                                     b'(uuid "00000000-0000-0000-0000-000000000099")) (pad "1" smd')]:
            with self.subTest(board=change):
                self.assertNotIn('endpoint at', answer(change))
                self.assertNotIn('crosses', answer(change))

    def test_whole_track_and_pad_frame_without_selecting_a_pad_at_the_reported_track_start(self):
        self.assertEqual(fabrication.open_connection_locations(self.board, [self.trow, self.row]),
                         [self.track_location, self.location])
        self.assertEqual(fabrication.open_connection_locations(self.board, [dict(self.trow, items=self.trow['items'][::-1])]),
                         [self.track_location])
        self.assertEqual(fabrication.open_connection_locations(self.board, [dict(self.row, items=self.row['items'][::-1])]),
                         [self.location])
        self.assertEqual(fabrication.open_connection_locations(self.board, [dict(self.row, severity='warning')]), [self.location])
        # Reversing the saved segment changes the stock position to the other end, but preserves the framed geometry.
        reversed_board = self.board.replace(b'(start 36 38) (end 37 38)', b'(start 37 38) (end 36 38)')
        other_start = dict(self.trow['items'][1], pos=dict(x=37, y=38))
        self.assertEqual(fabrication.open_connection_locations(reversed_board, [dict(self.trow, items=[other_start,self.rpad])]),
                         [self.track_location])
        self.assertEqual(fabrication.open_connection_locations(reversed_board, [self.trow]), [])

    def test_track_locations_require_both_exact_distinct_objects_and_original_stock_description(self):
        track = self.trow['items'][1]
        for item in (dict(track, uuid=self.j), dict(track, description='Track [VDD] on F.Cu, length 1.0001 mm'),
                     dict(track, description='Track [GND] on F.Cu, length 1.0000 mm'),
                     dict(track, description='Track [VDD] on B.Cu, length 1.0000 mm'),
                     dict(track, pos=dict(x=Decimal('36.00000000000000001'),y=38)),
                     dict(track, pos=dict(x=37,y=38))):
            with self.subTest(item=item):
                self.assertEqual(fabrication.open_connection_locations(self.board, [dict(self.trow, items=[self.rpad,item])]), [])
        for bad in (dict(self.trow, description='Different violation'), dict(self.trow, excluded=True),
                    dict(self.trow, items=[track,track]), dict(self.trow, items=[track,self.jpad]),
                    dict(self.trow, items=[dict(self.rpad, pos=dict(x=27.755,y=32.824999)),track])):
            with self.subTest(bad=bad):
                self.assertEqual(fabrication.open_connection_locations(self.board, [bad]), [])
        duplicate = dict(self.trow, items=self.trow['items'][::-1])
        self.assertEqual(fabrication.open_connection_locations(self.board, [self.trow,duplicate,self.row]), [self.location])
        self.assertIn('Choose Show findings', str(fabrication._OpenConnections(1, [])))

    def test_stale_or_unsupported_track_geometry_withholds_just_that_location(self):
        for before, after in ((b'(width .2)',b''), (b'(width .2)',b'(width 0)'),
                              (b'(end 37 38)',b'(end 36 38)'), (b'(end 37 38)',b'(end 37 38) (end 38 38)'),
                              (b'(start 36 38)',b'(start 36.000001 38)'), (b'(end 37 38)',b'(end 36.9 38)'),
                              (b'(segment ', b'(arc '), (b'(width .2) (layer "F.Cu")',b'(width .2) (layer "B.Cu")'),
                              (b'(width .2) (layer "F.Cu") (net "VDD")', b'(width .2) (layer "F.Cu") (net "VSS")'),
                              (b'(0 "F.Cu" signal)',b'(0 "F.Cu" signal) (1 "F.Cu" signal)'),
                              (b'(0 "F.Cu" signal)',b'(0 "Other" signal)'),
                              (b'(segment ', f'(via (uuid "{self.track}")) (segment '.encode()),
                              (b'(at -.775 0)',b'(remove_unused_layers yes) (at -.775 0)')):
            with self.subTest(after=after):
                edited = self.board.replace(before, after)
                self.assertNotEqual(edited, self.board)
                self.assertEqual(fabrication.open_connection_locations(edited, [self.trow,self.row]), [self.location])

    def test_ambiguous_wrong_or_rounded_witnesses_have_no_locations(self):
        for item in (dict(self.rpad, uuid=self.track), dict(self.rpad, description='Pad 2 [VDD] of R1 on F.Cu'),
                     dict(self.rpad, description='Pad 1 [GND] of R1 on F.Cu'),
                     dict(self.rpad, pos=dict(x=27.755001, y=32.825)),
                     dict(self.rpad, pos=dict(x=Decimal('27.75500000000000000001'), y=32.825))):
            with self.subTest(item=item):
                self.assertEqual(fabrication.open_connection_locations(self.board, [dict(self.row, items=[item,self.jpad])]), [])
        for rows in ([self.row,dict(self.row, items=self.row['items'][::-1])], [dict(self.row,excluded=True)],
                     [dict(self.row,severity='exclusion')], [dict(self.row,items=[self.rpad,self.rpad])]):
            self.assertEqual(fabrication.open_connection_locations(self.board, rows), [])
        for edited in (
                self.board.replace(self.track.encode(), self.r.encode()), self.board.replace(b'"J1"',b'"r1"'),
                self.board.replace(b'(at -.775 0)', b'(at -.775000001 0)'),
                self.board.replace(b'(at 27.755 32.05 90)',b'(at 27.755001 32.05 90)'),
                self.board.replace(b'(at 27.755 32.05 90)',b'(at 27.755 32.05 89)'),
                self.board.replace(b'(layers "F.Cu" "F.Mask")',b'(layers "B.Cu" "B.Mask")'),
                self.board.replace(b'(layers "F.Cu" "F.Mask") (net "VDD")',b'(layers "F.Cu" "F.Mask") (net "GND")'),
                self.board.replace(b'(pad "1" smd roundrect',f'(pad "1" smd rect (at 2 2) (layers "F.Cu") '
                                   f'(net "VDD") (uuid "{UUID(int=45)}")) (pad "1" smd roundrect'.encode())):
            with self.subTest(edited=edited):
                self.assertNotEqual(edited, self.board)
                self.assertEqual(fabrication.open_connection_locations(edited, [self.row]), [])
        at_j = self.board.replace(b'(at 27.755 32.05 90)',b'(at 36 37.225 90)')
        both_at_j = dict(self.row, items=[dict(self.rpad, pos=self.jpad['pos']), self.jpad])
        self.assertEqual(fabrication.open_connection_locations(at_j, [both_at_j]), [])

    def test_refusal_keeps_every_native_finding_and_cannot_publish_or_frame_a_stale_report(self):
        def digest(b):
            return sha256(b).hexdigest()
        name = 'Demo.kicad_pcb'
        report = dict(source=name, date='2026-12-05T23:10:00', kicad_version='10.0.8', coordinate_units='mm',
                      included_severities=['error','warning','exclusion'], schematic_parity=[],
                      violations=[dict(type='silk_edge_clearance', severity='warning',
                                       description='Original silkscreen clearance', items=[self.rpad])],
                      ignored_checks=[dict(key='missing_courtyard', description='Footprint courtyard disabled')],
                      unconnected_items=[self.row, self.trow])
        report['$schema'] = 'https://schemas.kicad.org/drc.v1.json'
        support = {'Demo.kicad_sch': b'(kicad_sch)', 'Demo.kicad_pro': b'{}'}
        context = dict(operation=fabrication.native_action.PCB_FABRICATION_REVIEW, document=name,
                       instance='one editor', sheet=None, revision_sha256=digest(self.board), selection=[],
                       saved_sha256={n:digest(v) for n,v in {**support,name:self.board}.items()})
        req = dict(request=fabrication.native_action.FABRICATION_REVIEW_COMMAND, context=context)
        for case in ('mixed','track only','changed board pin','changed report pin','changed observation','hidden opens'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d:
                job = Path(d).resolve()
                location = job/'native/source/drc.json'
                location.parent.mkdir(parents=True)
                raw = json.dumps(dict(report, unconnected_items=[self.trow]) if case=='track only' else report).encode()
                location.write_bytes(raw)
                normalized = fabrication.pcb._normalized(raw, name)
                if case == 'changed observation':
                    normalized['unconnected_items'][0]['items'][0]['description'] = 'Different object'
                if case == 'hidden opens':
                    normalized.update(unconnected_items=[], opens=0)
                native = dict(source=dict(normalized=normalized,
                                board_sha256=digest(b'older board' if case=='changed board pin' else self.board),
                                report_sha256=digest(b'older report' if case=='changed report pin' else raw)))
                with (patch.object(fabrication.pcb,'observe_pcb_reports',return_value=native),
                      patch.object(fabrication,'_export',side_effect=AssertionError('Started plotting a refused board')),
                      patch.object(fabrication.footprint_transfer,'read_parts',side_effect=AssertionError('Unexpected ERC'))):
                    fabrication.review(job,support,name,self.board,json.dumps(req).encode(),req,None,lambda:True)
                receipt = json.loads((job/'checked-result.json').read_bytes())
                self.assertFalse(receipt['can_save'])
                self.assertEqual(receipt['members'], {})
                self.assertFalse((job/'reviewed-files').exists())
                expected = {'mixed': [self.location,self.track_location], 'track only': [self.track_location]}
                self.assertEqual(receipt['locations'], expected.get(case, []))
                if case in ('mixed','track only'):
                    self.assertIn('Inspect J1 pad 1 and R1 pad 1 on VDD' if case=='mixed' else 'Inspect R1 pad 1 and the F.Cu track on VDD',
                                  receipt['summary'])
                    self.assertIn('Schematic electrical checks and manufacturing files are pending.', receipt['details'])
                    for text in ('Track [VDD] on F.Cu, length 1.0000 mm','Original silkscreen clearance',
                                 'missing_courtyard','Footprint courtyard disabled'):
                        self.assertEqual(receipt['details'].count(text), 1)


def power_sheet_report(name, markings=('GND', 'VDD')):
    root = '/' + str(UUID(int=80))
    placed, errors, pins = [], [], []
    for i, marking in enumerate(markings, 1):
        ref, symbol, pin = f'#PWR0{i}', str(UUID(int=80+i)), str(UUID(int=80+len(markings)+i))
        pins.append(dict(reference=ref, number='1', value=marking, symbol_uuid=symbol, pin_uuid=pin))
        placed.append(f'(symbol (lib_id "power:{marking}") (at {i} 1 0) (property "Reference" "{ref}") '
                      f'(property "Value" "{marking}") (unit 1) (uuid "{symbol}") (pin "1" (uuid "{pin}")) '
                      f'(instances (project "" (path "{root}" (reference "{ref}") (unit 1)))))')
        errors.append(dict(type='power_pin_not_driven', severity='error', description='Undriven input',
                           items=[dict(description=f'Symbol {ref} Pin 1 [Power input, Line]', uuid=pin, pos=dict(x=i,y=1))]))
    sheet = f'(kicad_sch (uuid "{root[1:]}") {" ".join(placed)})'.encode()
    report = dict(source=name, date='2026-12-05T23:09:00', kicad_version='10.0.8', coordinate_units='mm',
                  included_severities=['error','warning','exclusion'],
                  ignored_checks=[dict(key='single_global_label', description='A disabled check')],
                  sheets=[dict(path='/', uuid_path=root, violations=errors)])
    report['$schema'] = 'https://schemas.kicad.org/erc.v1.json'
    return sheet, report, pins


class ElectricalRuleRefusals(unittest.TestCase):
    def test_mixed_erc_navigation_never_supplies_release_targets(self):
        report = deepcopy(self.report)
        errors = report['sheets'][0]['violations']
        errors.insert(0, dict(errors[0], type='pin_not_connected', description='Separate fault', items=[]))
        counts, display = fabrication.schematic.describe_erc(report)
        args = report, counts, self.name, self.sheet
        self.assertEqual([p['pin_uuid'] for p in fabrication.diagnostic_power_pins(*args)], self.pins)
        self.assertEqual((counts, display), fabrication.schematic.describe_erc(report))
        self.assertFalse(fabrication._power_pin_targets(*args))
        self.assertFalse(fabrication._power_pin_targets(*args, read_only_sheet=True))
        self.assertFalse(fabrication.diagnostic_power_pins(report, dict(counts, error=2), self.name, self.sheet))
        altered = dict(report, ignored_checks=[dict(key='multiple_net_names', description='Disabled')])
        self.assertFalse(fabrication.diagnostic_power_pins(altered, *args[1:]))
        errors[1]['items'][0]['uuid'] = self.pins[1]
        self.assertFalse(fabrication.diagnostic_power_pins(*args))

    def test_mixed_supply_anchors_preserve_device_value_and_net_identity(self):
        from autorouter import sexpr
        sheet, report, _ = power_sheet_report(self.name, ('GND','VDD'))
        sheet = (sheet.replace(b'#PWR02', b'U4').replace(b'power:VDD', b'Regulator:Linear')
                 .replace(b'"VDD"', b'"Part123"')
                 .replace(b'(kicad_sch', b'''(kicad_sch (lib_symbols (symbol "power:GND" (power)
                      (symbol "GND_1_1" (pin power_in line (at 0 0 270) (name "GND") (number "1")))))'''))
        row = report['sheets'][0]['violations'][1]['items'][0]
        row['description'] = 'Symbol U4 Pin 1 [VI, Power input, Line]'
        counts, _ = fabrication.schematic.describe_erc(report)
        parts = {'U4':dict(pads={'1':dict(net='/rect', type='power_in')}),
                 'D2':dict(pads={'2':dict(net='GND',type='passive'), '1':dict(net='/rect',type='passive')})}
        kinds = {'U4':'Regulator:Linear','D2':'Device:D'}
        def result(raw=sheet, links=None):
            targets = fabrication._power_pin_targets(report,counts,self.name,raw,read_only_sheet=True)
            return fabrication.schematic._supply_findings(Path(self.name),sexpr.parse(raw.decode()),targets,parts,kinds,links=links)
        links = {}
        result(links=links)
        self.assertEqual(links[row['uuid']], ('/rect',[('D2','1'),('U4','1')]))
        links.clear()
        self.assertFalse(result(sheet.replace(b'(name "GND")',b'(name "VEE")'),links))
        self.assertFalse(links)
        self.assertIn('GND · reported at #PWR01.1 · exported pins D2.2',result())
        self.assertIn('/rect · reported at U4.1 · exported pins D2.1, U4.1',result())
        # A common return can outgrow the text excerpt. Preserve every member
        # for focused questions, and reject invalid pins even beyond the excerpt.
        extra = {f'R{i}':dict(pads={'2':dict(net='GND',type='passive')}) for i in range(20)}
        parts.update(extra)
        kinds.update(dict.fromkeys(extra, 'Device:R'))
        links = {}
        note = result(links=links)
        self.assertIn('and 5 more', note)
        self.assertIn('/rect · reported at U4.1', note)
        self.assertEqual(len(links[self.pins[0]][1]), 21)
        parts['R9']['pads']['2']['type'] = 'power_out'
        self.assertFalse(result())
        for key in extra:
            del parts[key], kinds[key]
        self.assertNotIn('Part123',result())
        self.assertFalse(result(sheet.replace(b'(power)',b'(power local)')))
        self.assertFalse(result(sheet.replace(b'(name "GND")',b'(name "VEE")')))
        self.assertFalse(result(sheet.replace(b'(at 0 0 270)',b'(at 0 1 270)')))
        self.assertFalse(result(sheet.replace(b'Regulator:Linear',b'Other:Alias')))
        for bad in ('power_out','power_in+no_connect'):
            parts['D2']['pads']['1']['type']=bad
            self.assertFalse(result())
        parts['D2']['pads']['1']['type']='passive'
        parts['U4']['pads']['1']['type']='input'
        self.assertFalse(result())
        parts['U4']['pads']['1']['type']='power_in'
        row['uuid']=str(UUID(int=11))
        self.assertFalse(result())

    def test_hidden_power_symbol_only_for_diagnosis_with_matching_pin(self):
        sheet, report, _ = power_sheet_report(self.name)
        item = report['sheets'][0]['violations'][0]['items'][0]
        item['description'] = 'Symbol #PWR01 Hidden pin 1 [GND, Power input, Line]'
        counts, _ = fabrication.schematic.describe_erc(report)
        args = report, counts, self.name, sheet
        self.assertFalse(fabrication._power_pin_targets(*args))
        self.assertEqual(2, len(fabrication._power_pin_targets(*args, read_only_sheet=True)))
        item['uuid'] = str(UUID(int=42))
        self.assertFalse(fabrication._power_pin_targets(*args, read_only_sheet=True))

    def test_distinct_rail_names_remain_visible_without_loosening_output_policy(self):
        sheet, report, _ = power_sheet_report(self.name, ('GND', '+1V8', '+1V8A'))
        counts, _ = fabrication.schematic.describe_erc(report)
        self.assertEqual([], fabrication._power_pin_targets(report, counts, self.name, sheet))
        targets = fabrication._power_pin_targets(report, counts, self.name, sheet, read_only_sheet=True)
        self.assertEqual(['GND', '+1V8', '+1V8A'], [target['value'] for target in targets])
        report['sheets'][0]['violations'][2]['items'][0]['uuid'] = str(UUID(int=42))
        self.assertEqual([], fabrication._power_pin_targets(report, counts, self.name, sheet, read_only_sheet=True))

    def test_shared_device_rail_needs_review_before_a_connector_can_be_suggested(self):
        def node(net, label='', kind='power_in'):
            return dict(net=net,function=label,type=kind)
        physical = dict(J1=dict(alias=False,lib_id='Connector_Generic:Conn_01x02'),
                        U1=dict(alias=False,lib_id='Test:IC'))
        pins = {'1':node('A','VDD'), '2':node('B','GND'), '3':node('B','VSS')}
        parts = dict(U1=dict(pads=pins), J1=dict(pads={'1':node('A','','passive'),'2':node('B','','passive')}))
        targets = [dict(number='1',value=s,lib_id='power:'+s) for s in ('A','B')]
        def observe():
            return fabrication._rail_inventory(targets, parts, physical, {'power:A','power:B'})
        self.assertIn('J1 pin',observe()[0])
        pins['3']['net']='A'
        title, details = observe()
        self.assertFalse(title)
        self.assertIn('U1.1 (VDD) and U1.3 (VSS) share A',details)
        self.assertIn('No physical pin',details)

    def test_supply_question_needs_one_unambiguous_connector_and_load_on_both_rails(self):
        rails = {'GND': [('X7','9','passive'), ('U3','5','power input')],
                 'VDD': [('X7','2','passive'), ('U3','6','power input')]}
        connector = dict(lib_id='Connector_Generic:Conn_01x09', alias=False)
        inventory = {'X7':connector, 'U3':dict(lib_id='IC:Example', alias=False), 'J1':connector}
        question = fabrication._connector_question(rails, inventory)
        self.assertIn('X7 pin 9 (GND)', question)
        self.assertIn('X7 pin 2 (VDD)', question)
        for extra in [('X7','8','passive'), ('J1','1','passive')]:
            self.assertEqual(fabrication._connector_question(dict(rails, GND=rails['GND']+[extra]), inventory), '')
        for invalid in (dict(connector, alias=True), dict(connector, lib_id='Device:R')):
            self.assertEqual(fabrication._connector_question(rails, dict(inventory, X7=invalid)), '')
        self.assertEqual(fabrication._connector_question(dict(rails, GND=[('X7','9','passive')]), inventory), '')

    def setUp(self):
        self.name = 'Example.kicad_sch'
        self.sheet, self.report, self.targets = power_sheet_report(self.name)
        self.root = self.report['sheets'][0]['uuid_path']
        self.pins = [p['pin_uuid'] for p in self.targets]

    def test_only_unambiguous_active_power_pins_receive_named_guidance(self):
        def summary(report, sheet):
            counts, _ = fabrication.schematic.describe_erc(report)
            targets = fabrication._power_pin_targets(report, counts, self.name, sheet)
            return fabrication._electrical_refusal(counts, self.name, targets)
        single = deepcopy(self.report)
        single['sheets'][0]['violations'].pop()
        message = summary(single, self.sheet)
        self.assertIn('an undriven power input on Example.kicad_sch', message)
        self.assertIn('#PWR01 pin 1 (symbol value GND)', message)
        changed = summary(single, self.sheet.replace(b'"GND"', b'"VSS_SENSE"'))
        self.assertIn('#PWR01 pin 1 (symbol value VSS_SENSE)', changed)
        unresolved = summary(single, self.sheet.replace(b'"GND"', b'"${LABEL}"'))
        self.assertIn('#PWR01 pin 1', unresolved)
        self.assertNotIn('symbol value', unresolved)
        long_values = self.sheet.replace(b'"GND"', b'"' + b'G'*24 + b'"').replace(b'"VDD"', b'"' + b'V'*24 + b'"')
        compact = summary(self.report, long_values)
        self.assertLessEqual(len(compact), 192)
        self.assertIn('#PWR01 pin 1 and #PWR02 pin 1', compact)

        root = self.report['sheets'][0]
        first, second = root['violations']
        def amended(**changes):
            return dict(self.report, sheets=[dict(root, **changes)])
        wrong_id = dict(first['items'][0], uuid=self.pins[1])
        unknown = dict(first['items'][0], description='Unidentified pin')
        for case, report, sheet in (
                ('different error', amended(violations=[dict(first, type='pin_not_connected'), second]), self.sheet),
                ('excluded', amended(violations=[dict(first, excluded=True), second]), self.sheet),
                ('duplicate finding', amended(violations=[first, first]), self.sheet),
                ('wrong UUID', amended(violations=[dict(first, items=[wrong_id]), second]), self.sheet),
                ('wrong description', amended(violations=[dict(first, items=[unknown]), second]), self.sheet),
                ('other root', amended(uuid_path='/' + str(UUID(int=99))), self.sheet),
                ('multiple sheets', dict(self.report, sheets=[root, dict(path='/child',uuid_path='/child',violations=[])]), self.sheet),
                ('many errors', amended(violations=[first, second, first]), self.sheet),
                ('ambiguous pin', self.report, self.sheet.replace(self.pins[1].encode(), self.pins[0].encode())),
                ('wrong instance', self.report, self.sheet.replace(b'(reference "#PWR01")', b'(reference "#PWR09")'))):
            with self.subTest(case=case):
                message = summary(report, sheet)
                self.assertIn('before exporting', message)
                self.assertNotIn('undriven', message)
                self.assertNotIn('#PWR', message)
                counts, _ = fabrication.schematic.describe_erc(report)
                self.assertIsNone(fabrication.power_inputs(fabrication._power_pin_targets(report, counts, self.name, sheet), b''))
                if case == 'excluded': self.assertIn('1 ERC error and 1 excluded ERC finding', message)

    def test_projection_needs_safe_saved_values_and_library_ids_for_every_target(self):
        counts, _ = fabrication.schematic.describe_erc(self.report)
        self.report['sheets'][0]['violations'].reverse()
        raw = json.dumps(self.report).encode()
        def projection(sheet):
            return fabrication.power_inputs(fabrication._power_pin_targets(self.report, counts, self.name, sheet), raw)
        self.assertEqual(projection(self.sheet), dict(erc_sha256=sha256(raw).hexdigest(), pins=self.targets))
        for unsafe in (self.sheet.replace(b'"GND"', b'"GND rail"'), self.sheet.replace(b'(lib_id "power:VDD")', b''),
                       self.sheet.replace(b'"power:VDD"', b'"power:${ALIAS}"')):
            self.assertIsNone(projection(unsafe))

    def test_two_distinct_reported_pins_may_belong_to_one_root_symbol(self):
        tree = fabrication.sexpr.parse(self.sheet.decode())
        first, second = fabrication.sexpr.children(tree, 'symbol')
        tree.remove(second)
        pin, = fabrication.sexpr.children(second, 'pin')
        pin[1] = '"2"'
        first.append(pin)
        sheet = fabrication.sexpr.dump(tree).replace('#PWR01','U1').replace('power:GND','Demo:IC').replace('"GND"','"IC"').encode()
        for i, row in enumerate(self.report['sheets'][0]['violations'], 1):
            row['items'][0]['description'] = f'Symbol U1 Pin {i} [Power input, Line]'
        counts, _ = fabrication.schematic.describe_erc(self.report)
        targets = fabrication._power_pin_targets(self.report, counts, self.name, sheet)
        pins = fabrication.power_inputs(targets, json.dumps(self.report).encode())['pins']
        self.assertEqual([(p['reference'],p['number'],p['pin_uuid']) for p in pins], [('U1','1',self.pins[0]), ('U1','2',self.pins[1])])
        self.assertEqual({p['symbol_uuid'] for p in pins}, {self.targets[0]['symbol_uuid']})

    def test_net_members_require_the_checked_export_global_definition_and_matching_physical_pins(self):
        from tests.test_native_schematic_indicator import BLANK, UID, candidate, owned_power_sheet
        from tests.test_native_schematic_worker import export_netlist

        sx = fabrication.sexpr
        transfer = fabrication.footprint_transfer
        with tempfile.TemporaryDirectory() as scratch:
            folder = Path(scratch).resolve()
            staged = folder/'source'/self.name
            staged.parent.mkdir()
            sheet = sx.parse(owned_power_sheet(candidate(BLANK)[0]).decode())
            sx.one(sheet, 'version')[1] = '20250114'
            sheet.remove(sx.one(sheet, 'junction'))
            symbols = {fabrication.flat._properties(p)['Reference']: p for p in sx.children(sheet, 'symbol')}
            for ref, xy in (('#PWR01', ['71.12', '63.5']), ('#PWR02', ['71.12', '60.96'])):
                sx.one(symbols[ref], 'at')[1:3] = xy
            for label in sx.children(sheet, 'label'):
                if sx.unquote(label[1]) in ('VIN+', 'RETURN'):
                    sheet.remove(label)
            sheet_bytes = sx.dump(sheet).encode()
            staged.write_bytes(sheet_bytes)
            instances, physical, _ = transfer.sheet_parts(sheet_bytes, staged)
            self.report['sheets'][0]['uuid_path'] = '/' + UID
            for target, row in zip(self.targets, self.report['sheets'][0]['violations']):
                sym = symbols[target['reference']]
                row['items'][0].update(uuid=transfer.single(sx.one(sym, 'pin'), 'uuid'),
                                       pos=dict(zip(('x','y'), map(float, sx.one(sym, 'at')[1:3]))))
            counts, _ = fabrication.schematic.describe_erc(self.report)
            targets = fabrication._power_pin_targets(self.report, counts, self.name, sheet_bytes)
            self.assertEqual([p['value'] for p in targets], ['GND', 'VDD'])

            # A small native-format export for the owned three-part component graph.
            tree = sx.parse(export_netlist(staged).decode())
            comps = sx.one(tree, 'components')
            for comp in sx.children(comps, 'comp'):
                ref = transfer.single(comp, 'ref')
                if ref not in physical:
                    comps.remove(comp)
                else:
                    comp.extend([['fields'], ['value', json.dumps(fabrication.flat._properties(symbols[ref])['Value'])]])
            nets = sx.one(tree, 'nets')
            nets[1:] = []
            for code, (net, ends) in enumerate((('VDD', ('J1.1','R1.1')), ('/LED_A', ('R1.2','D1.2')),
                                                ('GND', ('J1.2','D1.1'))), 1):
                nodes = [['node', ['ref', ref], ['pin', number], ['pintype', 'passive']]
                         for ref, number in (end.split('.') for end in ends)]
                nets.append(['net', ['code', str(code)], ['name', net], ['class', 'Default'], *nodes])
            export = folder/'source-netlist.net'
            export.write_text(sx.dump(tree))
            parts = transfer.observations(export.read_bytes(), staged, physical, instances)
            pcb = ['kicad_pcb']
            for ref, part in parts.items():
                pads = [['pad', number, 'smd', 'rect', ['layers', '"F.Cu"'], ['net', pin['net']],
                         ['pintype', pin['type']]] for number, pin in part['pads'].items()]
                pcb.append(['footprint', part['library'], ['path', part['path']], ['property', '"Reference"', ref],
                            ['property', '"Value"', json.dumps(part['value'])], *pads])
            board = sx.dump(pcb).encode()
            erc = folder/'source-erc.json'
            erc.write_text(json.dumps(self.report))
            library = folder/'power.kicad_sym'
            library.write_bytes(b'controlled stock library pin')
            evidence = {p: (1024*1024, sha256(p.read_bytes()).hexdigest()) for p in (export, erc, library)}
            def details(want=targets, observed=parts, captured=board, raw=sheet_bytes, pins=evidence):
                return fabrication._power_net_details(want, observed, captured, staged, raw, pins, library)
            with patch.object(fabrication.schematic_indicator, 'POWER_LIBRARY_SHA256', evidence[library][1]):
                text = details()
                self.assertIn('GND — D1.1 passive, J1.2 passive.', text)
                self.assertIn('VDD — J1.1 passive, R1.1 passive.', text)
                self.assertEqual(text.count('No physical pin on this net is declared a power output.'), 2)
                self.assertIn('Verify the intended supply and return', text)
                self.assertNotIn('/LED_A', text)
                self.assertNotIn('R1.2', text)
                self.assertNotIn('VDD', details(want=targets[:1]))
                self.assertEqual(details(want=[dict(targets[0], lib_id='Other:GND')]), '')
                self.assertEqual(details(raw=sheet_bytes.replace(b'(power global)', b'(power local)')), '')
                self.assertEqual(details(captured=board.replace(b'(net VDD)', b'(net OTHER)', 1)), '')
                self.assertEqual(details(captured=board.replace(b'F.Cu', b'F.Mask')), '')
                self.assertEqual(details(captured=board.replace(b'(pintype passive)', b'(pintype output)')), '')
                for kind in ('', 'unspecified', 'power_out'):
                    wrong = deepcopy(parts)
                    for item in wrong.values():
                        for pin in item['pads'].values():
                            pin['type'] = kind
                    changed = board.replace(b'(pintype passive)', f'(pintype "{kind}")'.encode())
                    self.assertEqual(details(observed=wrong, captured=changed), '')
                for path in evidence:
                    self.assertEqual(details(pins={k:v for k,v in evidence.items() if k != path}), '')
                    original = path.read_bytes()
                    path.write_bytes(original + b' ')
                    self.assertEqual(details(), '')
                    path.write_bytes(original)

    def test_interrupted_board_check_does_not_publish_output_findings(self):
        from experiments.native_editor_v1 import resources
        board_name, board = 'Example.kicad_pcb', b'(kicad_pcb)'
        support = {self.name:self.sheet, 'Example.kicad_pro':b'{"board":{"design_settings":{}}}'}
        pins = {name:sha256(data).hexdigest() for name,data in {**support,board_name:board}.items()}
        context = dict(operation=fabrication.native_action.PCB_FABRICATION_REVIEW, document=board_name,
                       instance='editor', sheet=None, revision_sha256=pins[board_name], selection=[], saved_sha256=pins)
        request = dict(request=fabrication.native_action.FABRICATION_REVIEW_COMMAND, context=context)
        for failure in (resources.ReviewHeld, fabrication.pcb.PCBCheckDeadline):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as scratch, \
                 patch.object(fabrication.pcb, 'observe_pcb_reports', side_effect=failure('No verdict.')), \
                 patch.object(fabrication, '_export', side_effect=AssertionError('unexpected export')), \
                 patch.object(fabrication, '_publish_review', side_effect=AssertionError('unexpected publication')):
                job = Path(scratch).resolve()
                with self.assertRaisesRegex(failure, 'No verdict'):
                    fabrication.review(job, support, board_name, board, json.dumps(request).encode(), request,
                                       job/'runtime/Contents/MacOS/kicad-cli', lambda:True)

        for cause in ('expired', 'held', 'changed', 'cancelled'):
            now, fresh = 0, True
            def expire(job, *args, current, **kwargs):
                nonlocal now, fresh
                now = 48
                if cause == 'held':
                    raise resources.ReviewHeld('Paused mid-check')
                if cause == 'cancelled':
                    (job/'cancel').touch()
                fresh = cause != 'changed'
                current()
                self.fail('An expired output check continued')
            with self.subTest(cause=cause), tempfile.TemporaryDirectory() as scratch, \
                 patch.object(fabrication.runner, 'elapsed_time', side_effect=lambda:now), \
                 patch.object(fabrication.pcb, 'observe_pcb_reports', side_effect=expire):
                job = Path(scratch).resolve()
                with self.assertRaises(ValueError) as stopped:
                    fabrication.review(job, support, board_name, board, json.dumps(request).encode(), request,
                                       job/'runtime/Contents/MacOS/kicad-cli', lambda:fresh)
                if cause in ('expired', 'held'):
                    self.assertIs(type(stopped.exception), resources.ReviewHeld)
                    self.assertIn('File review ran out of time', str(stopped.exception))
                else:
                    self.assertNotIsInstance(stopped.exception, resources.ReviewHeld)
                    self.assertIn('design changed', str(stopped.exception))
                self.assertFalse((job/'checked-result.json').exists())

    def test_refused_output_preserves_pin_details_and_cannot_plot(self):
        board, board_name = b'(kicad_pcb)', 'Example.kicad_pcb'
        support = {self.name:self.sheet, 'Example.kicad_pro':b'{"board":{"design_settings":{}}}'}
        pins = {name:sha256(data).hexdigest() for name,data in {**support,board_name:board}.items()}
        context = dict(operation=fabrication.native_action.PCB_FABRICATION_REVIEW, document=board_name,
                       instance='editor', sheet=None, revision_sha256=pins[board_name], selection=[], saved_sha256=pins)
        request = dict(request=fabrication.native_action.FABRICATION_REVIEW_COMMAND,context=context)
        for state in ('verified', 'no stock power library', 'conflicting net names', 'disabled name check',
                      'oversize details', 'changed report', 'changed sheet'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as scratch:
                job = Path(scratch).resolve()
                cli = job/'runtime/Contents/MacOS/kicad-cli'
                report = deepcopy(self.report)
                if state == 'conflicting net names':
                    report['sheets'][0]['violations'].append(dict(type='multiple_net_names', description='Competing names',
                        severity='warning', items=deepcopy(report['sheets'][0]['violations'][0]['items'])))
                if state == 'disabled name check':
                    report['ignored_checks'].append(dict(key='multiple_net_names', description='Competing names'))
                drc = {k:v for k,v in self.report.items() if k not in ('source','sheets','ignored_checks')}
                drc.update(source=board_name, ignored_checks=[], violations=[], unconnected_items=[], schematic_parity=[])
                drc['$schema'] = 'https://schemas.kicad.org/drc.v1.json'
                raw = json.dumps(drc).encode()
                report_path = job/'native/source/drc.json'
                report_path.parent.mkdir(parents=True)
                report_path.write_bytes(raw)
                result = dict(fabrication.pcb._normalized(raw, board_name), font_diagnostics=[])
                observed = dict(source=dict(normalized=result, board_sha256=pins[board_name], report_sha256=sha256(raw).hexdigest()))
                if state != 'no stock power library':
                    observed['shipped_libraries_sha256'] = {'symbols/power.kicad_sym': fabrication.schematic_indicator.POWER_LIBRARY_SHA256}
                def checked_parts(folder, *args, source_erc, **kwargs):
                    staged = folder/'source'/self.name
                    staged.parent.mkdir(parents=True)
                    staged.write_bytes(self.sheet if state != 'changed sheet' else self.sheet + b' ')
                    erc = json.dumps(report).encode()
                    source_erc.update(fabrication.schematic.field.read_erc(staged, erc, self.root))
                    (folder/'source-erc.json').write_bytes(erc if state != 'changed report' else erc.replace(b'#PWR01',b'#PWR09'))
                with (patch.object(fabrication.pcb,'observe_pcb_reports',return_value=observed),
                      patch.object(fabrication.footprint_transfer,'read_parts',side_effect=checked_parts),
                      patch.object(fabrication,'_power_net_details',return_value='z'*4096 if state == 'oversize details'
                                   else 'Checked physical pins') as annotation,
                      patch.object(fabrication.pcb,'REPORT_LIMIT',4096),
                      patch.object(fabrication,'_export',side_effect=AssertionError('Plotted a refused project'))):
                    fabrication.review(job,support,board_name,board,json.dumps(request).encode(),request,cli,lambda:True)
                receipt = json.loads((job/'checked-result.json').read_bytes())
                self.assertFalse(receipt['can_save'])
                self.assertEqual(receipt['members'], {})
                self.assertEqual(receipt['locations'], [])
                self.assertFalse((job/'reviewed-files').exists())
                self.assertEqual(annotation.called, state in ('verified', 'oversize details'))
                self.assertEqual('Checked physical pins' in receipt['details'], state == 'verified')
                self.assertNotIn('zzzz', receipt['details'])
                if state not in ('changed report', 'changed sheet'):
                    self.assertEqual(receipt['power_inputs'], dict(erc_sha256=sha256(json.dumps(report).encode()).hexdigest(),
                                                                   pins=self.targets))
                    self.assertIn('#PWR01 pin 1 (symbol value GND) and #PWR02 pin 1 (symbol value VDD)', receipt['summary'])
                    self.assertIn('undriven power inputs on Example.kicad_sch', receipt['summary'])
                    self.assertIn('Electrical Rules Checker', receipt['summary'])
                    for needle in (*self.pins, self.root, 'A disabled check'):
                        self.assertEqual(receipt['details'].count(needle), 2 if state == 'conflicting net names' and needle == self.pins[0] else 1)
                else:
                    self.assertNotIn('power_inputs', receipt)
                    self.assertIn('changed before file review', receipt['summary'])
                    self.assertNotIn('#PWR', receipt['summary'])


class ManufacturingReadback(unittest.TestCase):
    def test_compact_output_counts_retain_parity_erc_and_disabled_checks(self):
        board = dict(violations=[], unconnected_items=[], schematic_parity=[], ignored_checks=[{},{}])
        erc = dict(ignored_checks=[{}]*4)
        counts = dict(error=0, warning=0, exclusion=0)
        def render():
            return fabrication._file_checks(board, counts, erc, dict(summary='Full ERC report'))
        self.assertEqual(render(), '0 PCB findings · 0 ERC findings\n2 PCB checks disabled · 4 ERC checks disabled')
        for key in ('violations', 'unconnected_items', 'schematic_parity'):
            board[key].append({})
            self.assertIn('1 PCB finding, 2 PCB checks disabled. Schematic: Full ERC report',render())
            board[key].clear()
        for key in counts:
            counts[key] = 1
            self.assertIn('Full ERC report',render())
            counts[key] = 0
        positions = dict(file='SMD-positions.csv', top=2, bottom=1, omitted={'through-hole':['J1']})
        summary, detail = fabrication._placement_note(positions)
        self.assertIn('2 top, 1 bottom · 1 omitted. Check rotation.',summary)
        self.assertIn('Through-hole · J1',detail)

    def test_exact_via_drill_centres_on_surface_pads_only(self):
        def report(point, raw=BOARD):
            return fabrication._via_note(raw.replace('(via (at 15 16)', '(via (at ' + point + ')').encode())
        self.assertEqual(report('2.000001 2'), ('', '', []))
        self.assertEqual(report('12 19'), ('', '', []))  # A plated pin, not an SMD land.
        summary, details, rows = report('2 2')
        self.assertIn('via-in-pad', summary)
        self.assertIn('R1 pad 1 · F.Cu · 0.4 mm drill', details)
        self.assertEqual(rows[0]['center_nm'], [2000000, 2000000])
        self.assertIn('MH1 pad 1 · B.Cu', report('5 3')[1])
        self.assertIn('R1 pad 1', report('1 1', BOARD.replace('(at 1 2) (attr', '(at 1 2 90) (attr'))[1])
        self.assertIsNone(report('2 2', BOARD.replace('(via (at', '(via micro (at'))[2])

    def test_order_questions_follow_populated_rows_and_same_record_sources(self):
        def entries(maker, number):
            return dict(Manufacturer=dict(source=maker), MPN=dict(source=number))
        bom = dict(references=['R1','R2','C1','C2'], assembly_fields={
            'R1':entries('both','PCB only'), 'R2':entries('schematic only','schematic only'),
            'C1':entries('PCB only','schematic only'), 'R3':entries('PCB only','schematic only')})
        board = dict(ignored_checks=[], violations=[])
        erc = dict(ignored_checks=[], sheets=[])
        summary, detail = fabrication._handoff_questions(bom, board, erc)
        self.assertIn('2 BOM parts', summary)
        self.assertIn('"C1", "C2"', detail)
        self.assertNotIn('R3', detail)
        self.assertIn('split',fabrication._order_gap(bom['assembly_fields']['C1']))
        self.assertEqual(fabrication._order_gap(bom['assembly_fields']['R1']), '')
        self.assertEqual(fabrication._order_gap({'Manufacturer':dict(source='both')}), 'Missing part number')
        bom['references'] = ['R1','R2']
        self.assertEqual(fabrication._handoff_questions(bom, board, erc), ('',''))
        board['ignored_checks'].append(dict(key='lib_footprint_mismatch'))
        erc['sheets'].append(dict(violations=[dict(type='lib_symbol_issues')]))
        summary, detail = fabrication._handoff_questions(bom, board, erc)
        self.assertIn('Footprint library comparison needs review', summary)
        self.assertIn('Symbol library comparison needs review', summary)
        self.assertIn('Board Setup', detail)
        self.assertNotIn('sourcing', summary)

    def test_project_footprint_comparison_must_run_and_match(self):
        report = dict(violations=[dict(type='silk_overlap', items=[])], ignored_checks=[])
        fabrication.check_project_footprint_findings(report)
        for name in ('lib_footprint_issues', 'lib_footprint_mismatch'):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, 'disables a footprint-library comparison'):
                    fabrication.check_project_footprint_findings(dict(report, ignored_checks=[dict(key=name)]))
                finding = dict(type=name, severity='warning', items=[dict(description='Footprint J1')])
                with self.assertRaisesRegex(ValueError, 'Footprint J1'):
                    fabrication.check_project_footprint_findings(dict(report, violations=[finding]))

    def test_local_symbol_export_requires_an_enabled_clean_library_check(self):
        source = dict(ignored_checks=[{'key': 'simulation_model_issue'}], sheets=[dict(violations=[])])
        fabrication.check_project_symbol_findings(source)
        for key in ('lib_symbol_issues', 'lib_symbol_mismatch'):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, 'disables a symbol-library comparison'):
                    fabrication.check_project_symbol_findings(dict(source, ignored_checks=[{'key': key}]))
                with self.assertRaisesRegex(ValueError, 'assigned symbol'):
                    fabrication.check_project_symbol_findings(dict(source, sheets=[
                        dict(violations=[dict(type=key, severity='warning', excluded=True)])]))

    def test_finding_locator_uses_native_positions_and_only_maps_supported_points(self):
        items = [{'pos': {'x': 12.5, 'y': -2.25}, 'description': 'Reference field of D1'},
                 {'pos': {'x': 12.2, 'y': -2.0}, 'description': 'Pad 1 of R1'}]
        issue = {'description': 'Silkscreen clearance', 'items': items}
        off_canvas = dict(issue, items=[dict(items[0], pos={'x': 905, 'y': 2})])
        result = {'violations': [issue, dict(issue, excluded=True), off_canvas]}
        self.assertEqual(fabrication.finding_locations(result), [
            {'label': 'Silkscreen clearance · Reference field of D1 · Pad 1 of R1',
             'bounds_nm': [12200000, -2250000, 12500000, -2000000]}])
        self.assertEqual(len(result['violations']), 3)

    def test_common_marking_guidance_requires_every_reported_warning_to_identify_the_same_field(self):
        issue = dict(type='silk_overlap', severity='warning')
        other = dict(type='silk_over_copper', severity='warning')
        location = dict(reference_text=dict(field='id1', footprint='parent', reference='D1'))
        info = fabrication.common_marking_guidance
        self.assertIn('All 2 PCB warnings involve the printed reference D1', info([issue, other], [location]*2))
        for kind, reason in (('silk_edge_clearance', 'board edge'), ('silk_overlap', 'other printing'),
                             ('silk_over_copper', 'mask opening')):
            explanation = info([dict(issue, type=kind)], [location])
            self.assertIn('printed reference D1', explanation)
            self.assertIn(reason, explanation)
            self.assertIn('Outputs again', explanation)
        for rows, locations in (([], []), ([issue], [{}]), ([issue, other], [location]),
                                ([issue, other], [location, {}]),
                                ([issue, other], [location, dict(reference_text=dict(location['reference_text'], field='id2'))]),
                                ([issue, dict(other, type='text_height')], [location]*2),
                                ([issue, dict(other, excluded=True)], [location]*2),
                                ([issue, dict(other, severity='error')], [location]*2)):
            self.assertEqual(info(rows, locations), '')

    def test_finding_selects_one_identified_front_reference_only(self):
        footprint = '10000000-0000-4000-8000-000000000001'
        field = '10000000-0000-4000-8000-000000000002'
        other = '10000000-0000-4000-8000-000000000003'
        second = '10000000-0000-4000-8000-000000000004'
        part = (f'(footprint "Test:LED" (uuid "{footprint}") (layer "F.Cu") '
                f'(property "Reference" "D1" (layer "F.SilkS") (uuid "{field}")) '
                f'(property "Value" "LED" (layer "F.Fab") (uuid "{other}")))')

        def locate(design, items):
            # Both descriptions deliberately say Reference. The board and the UUID decide eligibility.
            issue = dict(description='Silkscreen clearance',
                         items=[dict(uuid=uid, description='Reference field of D1', pos=dict(x=1, y=2))
                                for uid in items])
            row, = fabrication.finding_locations(dict(violations=[issue]), f'(kicad_pcb {design})'.encode())
            self.assertIn('bounds_nm', row)
            return row.get('reference_text')

        self.assertEqual(locate(part, [other, field]), dict(field=field, footprint=footprint, reference='D1'))
        self.assertIsNone(locate(part, [other]))
        for design in (part.replace('F.SilkS', 'B.SilkS'), part.replace('F.SilkS', 'F.Fab'),
                       part.replace('(layer "F.Cu")', '(layer "F.Cu") (locked yes)'),
                       part.replace('(layer "F.SilkS")', '(layer "F.SilkS") (hide yes)'),
                       part + f'(segment (uuid "{field}"))', part + f'(via (uuid "{footprint}"))'):
            with self.subTest(design=design):
                self.assertIsNone(locate(design, [field]))
        second_part = part.replace(footprint, other).replace(field, second).replace('D1', 'D2')
        self.assertIsNone(locate(part + second_part, [field, second]))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.board = self.root / "review.kicad_pcb"
        self.schematic = self.root / "review.kicad_sch"
        self.gerbers, self.drills = self.root / "gerbers", self.root / "drills"
        self.gerbers.mkdir()
        self.drills.mkdir()
        self.board.write_text(BOARD)
        parts = [symbol("J1", "Header, 2", "Lib:Header", i) for i in (1, 2)]
        parts += [symbol("R1", "4k7", "Lib:R", dnp="yes"), symbol("MH1", "Mount", "Lib:H", in_bom="no"),
                  symbol("DOC1", "Cable", "", on_board="no"), symbol("#PWR01", "GND", "")]
        self.schematic.write_text('(kicad_sch (uuid "root") ' + " ".join(parts) + ")")
        self.bom = self.root / "bom.csv"
        self.bom.write_text('"Reference","Value","Footprint","Quantity"\n"J1","Header, 2","Lib:Header","1"\n"DOC1","Cable","","1"\n')
        rows = []
        for layer, (function, _, polarity) in LAYERS.items():
            path = self.plot(layer)
            payload = PROFILE if layer == "Edge.Cuts" else [] if layer == "F.SilkS" else FLASH
            if layer.endswith(".Cu"):
                payload = copper_payload(layer)
            path.write_text(artwork(layer, payload))
            rows.append({"Path": path.name, "FileFunction": function, "FilePolarity": polarity})
        self.job = self.gerbers / "review-job.gbrjob"
        self.job.write_text(json.dumps({"Header": {"GenerationSoftware": {
            "Vendor": "KiCad", "Application": "Pcbnew", "Version": "10.0.8"}},
            "GeneralSpecs": {"LayerNumber": 4, "Size": {"X": 20, "Y": 30},
                             "ProjectId": {"Name": "review", "GUID": GUID, "Revision": "rev?"}}, "FilesAttributes": rows,
                             "MaterialStackup": [{"Type": "Copper", "Name": name} for name in ("F.Cu", "Ground", "In2.Cu", "B.Cu")]}))
        self.pth = self.drills / "review-PTH.drl"
        self.npth = self.drills / "review-NPTH.drl"
        self.pth.write_text("\n".join(PTH) + "\n")
        self.npth.write_text("\n".join(NPTH) + "\n")

    def verify(self):
        return readback.verify_outputs(self.board, self.schematic, self.gerbers, self.drills, self.bom)

    def plot(self, layer):
        return self.gerbers / ("review-" + layer.replace(".", "_") + ".gbr")

    def corrupt(self, path, before, after, reason):
        old = path.read_text()
        self.assertIn(before, old)
        path.write_text(old.replace(before, after))
        try:
            with self.assertRaisesRegex(ValueError, reason):
                self.verify()
        finally:
            path.write_text(old)

    def test_complete_mixed_holes_slots_components_and_disabled_layer(self):
        self.assertEqual(readback.plot_layers(self.board), list(LAYERS))
        summary = self.verify()
        self.assertEqual(summary["copper_layers"], ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
        self.assertEqual((summary["drills"]["PTH"]["round"], summary["drills"]["PTH"]["slots"]), (2, 1))
        self.assertEqual((summary["drills"]["NPTH"]["round"], summary["drills"]["NPTH"]["slots"]), (1, 1))
        self.assertEqual(summary["bom"], {"file": "bom.csv", "references": ["DOC1", "J1"], "quantity": 2,
                         "dnp": ["R1"], "excluded_from_bom": ["MH1"], "excluded_from_board": ["DOC1"], "board_only": ["FID1"]})
        self.assertEqual(summary["gerbers"][-1]["draws"], 4)
        self.assertEqual(summary["gerbers"][0]["verified_straight_tracks"], 1)
        self.assertEqual([g["verified_through_via_lands"] for g in summary["gerbers"]], [1] * 4 + [0] * 5)
        self.assertEqual([(g["verified_external_pad_identities"], g["verified_inner_pad_registrations"])
                          for g in summary["gerbers"]], [(3,0),(0,2),(0,2),(3,0)] + [(0,0)] * 5)

    def test_source_drill_transform_and_plating_are_independent_of_filenames(self):
        for target, before, after, reason in [
            (self.pth, "T2C0.800", "T2C0.850", "diameters"),
            (self.pth, "X12.0Y-19.0", "X11.0Y-19.0", "positions"),
            (self.pth, "TF.FileFunction,Plated", "TF.FileFunction,NonPlated", "plating"),
            (self.pth, "TA.AperFunction,Plated,PTH,ViaDrill", "TA.AperFunction,Plated,PTH,ComponentDrill", "roles"),
            (self.pth, "X15.0Y-16.0\n", "", "drill hits"),
            (self.npth, "X13.0Y-21.0", "X13.0Y-20.0", "slots"),
            (self.npth, "M16\n", "", "routed slot"),
            (self.npth, "T1\nX10", "T9\nX10", "undefined drill"),
            (self.pth, "M30", "G90", "termination"),
            (self.npth, "M15", "M15\nM15", "routed slot"),
            (self.pth, "G90", "G91", "format"),
        ]:
            with self.subTest(before=before):
                self.corrupt(target, before, after, reason)

    def test_slot_and_round_are_different_even_when_tool_and_midpoint_match(self):
        self.corrupt(self.npth, "G00X13.0Y-19.0\nM15\nG01X13.0Y-21.0\nM16\nG05", "X13.0Y-20.0", "slots")

    def test_native_layer_census_and_job_map(self):
        self.corrupt(self.job, '"LayerNumber": 4', '"LayerNumber": 2', "layer count")
        self.corrupt(self.job, 'Copper,L3,Inr', 'Copper,L2,Inr', "function or polarity")
        self.corrupt(self.job, 'review-In2_Cu.gbr', '../review-In2_Cu.gbr', "unexpected")
        self.corrupt(self.job, '"X": 20', '"X": 20, "X": 20', "Duplicate key")
        self.corrupt(self.job, '"Name": "Ground"', '"Name": "In2.Cu"', "material stack")
        self.corrupt(self.plot("B.Cu"), "Copper,L4,Bot", "Copper,L2,Bot", "X2 file function")
        self.corrupt(self.plot("B.Cu"), "%TF.ProjectId,review,", "%TF.ProjectId,other,", "project identity")
        self.corrupt(self.plot("F.Mask"), "Negative", "Positive", "X2 file polarity")
        self.corrupt(self.plot("F.Cu"), "%TF.FileFunction,Copper,L1,Top*%", "G04 #@! TF.FileFunction,Copper,L1,Top*", "X2 file function")
        self.corrupt(self.plot("F.Cu"), "%MOMM*%", "%MOIN*%", "format")
        self.corrupt(self.plot("F.Cu"), "M02*", "M02*\nD10*", "unterminated")
        self.corrupt(self.plot("F.Cu"), "\nD10*", "\nD20*", "undefined aperture")
        self.corrupt(self.plot("F.Cu"), "\n".join(copper_payload("F.Cu")), "G01*", "no artwork")
        self.corrupt(self.plot("F.Cu"), "X15000000Y-16000000D01*", "X15000000Y-16050000D01*", "straight copper track")
        self.corrupt(self.plot("F.Cu"), "%ADD10C,0.100000", "%ADD10C,0.120000", "straight copper track")
        self.corrupt(self.plot("In2.Cu"), "\n".join(copper_payload("In2.Cu")), "G01*", "no artwork")
        self.corrupt(self.plot("F.Mask"), "X10000000Y-20000000D03*\n", "", "no artwork")
        self.corrupt(self.board, '"In2.Cu"', '"In3.Cu"', "contiguous")

    def test_external_dnp_smd_and_plated_pad_flash_are_bound_to_identity_net_center_and_aperture(self):
        front, back = self.plot("F.Cu"), self.plot("B.Cu")
        smd = "X2000000Y-2000000D03*"
        plated = "X12100000Y-19000000D03*"  # Copper is offset 0.1 mm from this plated hole.
        for target, before, after, reason in [
            (front, smd, "X2100000Y-2000000D03*", "misregistered"),
            (front, smd + "\n", "", "omits a captured copper pad flash"),
            (front, smd, smd + "\n" + smd, "duplicate"),
            (front, "%TO.P,R1,1*%", "%TO.P,R9,1*%", "misregistered"),
            (front, "%TO.P,R1,1*%", "%TO.P,R1,2*%", "misregistered"),
            (front, "%TO.P,R1,1*%", "%TO.C,R1*%", "unattributed"),
            (front, r"%TO.N,F\u002CG\u0025*%", "%TO.N,B*%", "misregistered"),
            (front, smd, "%LPC*%\n" + smd, "clear copper"),
            (front, plated, "X12000000Y-19000000D03*", "misregistered"),
            (back, plated + "\n", "", "omits a captured copper pad flash"),
            (back, "%TO.P,J1,1,Pin1*%", "%TO.P,J1,1,Other*%", "misregistered"),
            (back, "%TO.N,N/C*%", "%TO.N,*%", "misregistered"),
            (back, "14R,0.900000X0.600000", "14C,0.900000", None),
            (front, "14R,0.900000X0.600000", "14C,0.900000", "misregistered"),
            (back, "15O,1.100000X0.800000", "15O,0.800000X1.100000", "misregistered"),
            (back, "%TA.AperFunction,ComponentPad*%\n%ADD11C", "%TA.AperFunction,ViaPad*%\n%ADD11C", "unattributed"),
        ]:
            with self.subTest(target=target.name, before=before):
                if reason:
                    self.corrupt(target, before, after, reason)
                else:
                    # This aperture is never selected on the bottom layer.
                    original = target.read_text()
                    target.write_text(original.replace(before, after))
                    try:
                        self.verify()
                    finally:
                        target.write_text(original)

    def test_inner_registration_and_separate_via_flashes(self):
        inner = self.plot("In1.Cu")
        first = "X12100000Y-19000000D03*"
        second = "X10000000Y-22000000D03*"
        via = "X15000000Y-16000000D03*"
        for old, new, why in [
            ("%TO.C,J1*%", "%TO.C,J2*%", "misregistered"),
            ("%TO.C,J1*%", "%TO.P,J1,1*%", "unattributed"),
            ("%TO.N,B*%", "%TO.N,A*%", "misregistered"),
            (second, second.replace("10000000", "11000000"), "misregistered"),
            (first + "\n", "", "omits a captured copper pad flash"),
            (second, second + "\n" + second, "duplicate"),
            (second + "\n%TD*%", second, "unattributed"),
            (via, via + "\n" + via, "unregistered copper via"),
            (via + "\n", "", "omits a through-via"),
            ("13C,0.800000", "13C,0.600000", "land diameter"),
            ("13C,0.800000", "13C,0.800000X0.400000", "solid circular aperture"),
            ("%TO.N,*%", "%TO.N,B*%", "unregistered copper via"),
        ]:
            with self.subTest(old=old):
                self.corrupt(inner, old, new, why)

    def test_unverified_device_pads_and_clear_erasure_refuse(self):
        for old, new, why in [
            ('"1" smd rect', '"1" smd custom', 'unsupported copper pad'),
            ('"1" smd rect (at', '"1" smd rect (padstack (mode custom)) (at', 'per-layer padstack'),
            ('"1" thru_hole circle (at', '"1" thru_hole circle (remove_unused_layers yes) (at', 'connectivity-dependent'),
            ('(via (at', '(via (remove_unused_layers yes) (at', 'connectivity-dependent via'),
            ('(size 1.5 1.5)', '(size 1.8 1.8)', 'Unplated copper washer'),
        ]:
            with self.subTest(old=old):
                self.corrupt(self.board, old, new, why)
        smd = "X2000000Y-2000000D03*"
        region = "G36*\nX0Y0D02*\nX1Y1D01*\nG37*"
        self.corrupt(self.plot("F.Cu"), smd, smd + "\n" + region, "region-based device pad")
        self.corrupt(self.plot("F.Cu"), "M02*", "%LPC*%\n" + region + "\nM02*", "clear copper")

    def roundrect_pad(self, size, angle, ratio, parameters):
        field = "" if ratio is None else f" (roundrect_rratio {ratio})"
        original = 'smd rect (at 1 0) (size .9 .6)'
        self.board.write_text(BOARD.replace(original, f'smd roundrect (at 1 0 {angle}) (size {size}){field}'))
        # Nine geometric primitives from the stock 10.0.8 R1 copper macro.
        macro = """%AMRoundRect*
0 Four corner centers*
4,1,4,$2,$3,$4,$5,$6,$7,$8,$9,$2,$3,0*
1,1,$1+$1,$2,$3*
1,1,$1+$1,$4,$5*
1,1,$1+$1,$6,$7*
1,1,$1+$1,$8,$9*
20,1,$1+$1,$2,$3,$4,$5,0*
20,1,$1+$1,$4,$5,$6,$7,0*
20,1,$1+$1,$6,$7,$8,$9,0*
20,1,$1+$1,$8,$9,$2,$3,0*%"""
        front = self.plot("F.Cu")
        plot = artwork("F.Cu", copper_payload("F.Cu")).replace("G04 APERTURE LIST*", "G04 APERTURE LIST*\n" + macro)
        front.write_text(plot.replace("14R,0.900000X0.600000", "14RoundRect," + parameters))
        return front

    def test_roundrect_flash_requires_radius_ordered_centers_and_all_stock_primitives(self):
        params = "0.200000X-0.200000X-0.275000X0.200000X-0.275000X0.200000X0.275000X-0.200000X0.275000X0"
        front = self.roundrect_pad(".8 .95", 0, ".25", params)
        self.verify()
        values = params.split("X")
        bow_tie = "X".join(values[i] for i in (0, 1, 2, 5, 6, 3, 4, 7, 8, 9))
        for before, after, reason in [
            (params, params.replace("0.200000X", "0.020000X", 1), "R1 pad 1.*radius or corners"),
            (params, params.replace("0.275000", "0.027500"), "R1 pad 1.*radius or corners"),
            (params, bow_tie, "R1 pad 1.*radius or corners"),
            (params, params + "X0", "four corner centers and final zero"),
            (params, params[:-1] + "45", "four corner centers and final zero"),
            ("$1+$1", "$1/10", "differs from KiCad's rounded pad primitives"),
            ("4,1,4,", "4,0,4,", "differs from KiCad's rounded pad primitives"),
            ("1,1,$1+$1,$4,$5*\n", "", "differs from KiCad's rounded pad primitives"),
            ("20,1,$1+$1,$8,$9,$2,$3,0*%", "0 Last stroke removed*%", "omits a rounded pad primitive"),
            ("0 Four corner centers*", "0 Four corner centers*\n1,0,1,0,0*", "differs from KiCad's rounded pad primitives"),
            ("0 Four corner centers*", "0 Four corner centers*1,0,1,0,0*", "compound or unterminated primitive"),
        ]:
            with self.subTest(change=after):
                self.corrupt(front, before, after, reason)
        self.corrupt(self.board, "(roundrect_rratio .25)", "(roundrect_rratio .125)", "R1 pad 1.*radius or corners")

    def test_roundrect_stock_angles_integer_halves_and_ten_nm_minimum(self):
        for size, angle, ratio, parameters in [
            (".8 .95", 90, ".25",
             "0.200000X0.275000X-0.200000X0.275000X0.200000X-0.275000X0.200000X-0.275000X-0.200000X0"),
            (".8 .95", -45, None,
             "0.200000X-0.335876X-0.053033X-0.053033X-0.335876X0.335876X0.053033X0.053033X0.335876X0"),
            (".800001 .950003", 0, ".25",
             "0.200000X-0.200000X-0.275001X0.200000X-0.275001X0.200000X0.275001X-0.200000X0.275001X0"),
            (".800001 .800003", 0, ".5",
             "0.400001X-0.000010X-0.000010X0.000010X-0.000010X0.000010X0.000010X-0.000010X0.000010X0"),
        ]:
            with self.subTest(size=size, angle=angle):
                front = self.roundrect_pad(size, angle, ratio, parameters)
                self.verify()
                # Footprint rotation moves the pad origin; the stored pad angle already includes its orientation.
                self.board.write_text(self.board.read_text().replace('(at 1 2) (attr smd', '(at 1 2 90) (attr smd'))
                front.write_text(front.read_text().replace('X2000000Y-2000000D03*', 'X1000000Y-1000000D03*'))
                self.verify()

    def test_conductors_match_source_net_endpoints_solid_width_and_exact_multiplicity(self):
        net = r"%TO.N,F\u002CG\u0025*%"
        self.board.write_text(BOARD.replace('(segment (start', '(segment (net "F,G%") (start'))
        front, back = self.plot("F.Cu"), self.plot("B.Cu")
        stroke = "\n".join(TRACE)
        front.write_text(front.read_text().replace("%TO.N,*%\n" + stroke, net + "\n" + stroke))
        self.verify()
        for before, after, message in [
            (net + "\n" + stroke, "%TO.N,B*%\n" + stroke, "straight copper track"),
            (net + "\n" + stroke, stroke, "net attribute"),
            ("%TA.AperFunction,Conductor*%", "%TA.AperFunction,NonConductor*%", "aperture role"),
            ("10C,0.100000", "10C,0.100000X0.050000", "aperture role"),
            (stroke, stroke + "\n" + stroke, "duplicate"),
            (stroke, stroke + "\nX5000000Y-3000000D01*", "unexpected straight copper"),
            (stroke, stroke + "\nX15000000Y-16000000D01*", "unsupported straight"),
            (net + "\n" + stroke + "\n", "", "omits a captured straight"),
            ("G04 APERTURE END LIST*", stroke + "\nG04 APERTURE END LIST*", "before its aperture table"),
            ("M02*", "G36*\nX0Y0D02*\nX1Y1D01*\nG37*\nM02*", "unregistered copper region"),
        ]:
            with self.subTest(change=after):
                self.corrupt(front, before, after, message)
        self.corrupt(back, "M02*", net + "\n" + stroke + "\nM02*", "unexpected straight copper")

    def test_exact_zone_contour_keeps_the_return_path_around_a_hole(self):
        # The doubled bridge connects the outer boundary to the hole and back.
        boundary = [(1, 1), (9, 1), (9, 9), (1, 9), (1, 4), (3, 4), (3, 6), (5, 6), (5, 2), (3, 2), (3, 4), (1, 4)]
        source = "(zone (net \"GND\") (layer \"F.Cu\") (filled_polygon (layer \"F.Cu\") (pts "
        shape = " ".join(f"(xy {x} {y})" for x, y in boundary)
        self.board.write_text(BOARD[:-1] + source + shape + "))))")
        front = self.plot("F.Cu")
        points = [f"X{x * 1000000}Y{-y * 1000000}D01*" for x, y in boundary]
        first = points[0].replace("D01", "D02")
        polygon = "\n".join(["%TA.AperFunction,Conductor*%", "%TO.N,GND*%", "G36*", first, "G01*",
                              *points[1:], points[0], "G37*", "%TD.AperFunction*%", "%TD*%"])
        front.write_text(front.read_text().replace("M02*", polygon + "\nM02*"))
        self.verify()
        recovery = r".*working PCB.*Fill All Zones.*inspect F\.Cu.*Check current PCB.*Save a Copy"
        extra = r"F\.Cu plot contains an additional copper fill contour" + recovery
        missing = r"F\.Cu Gerber omits a captured copper fill contour" + recovery
        for before, after, reason in [
            ("%TO.N,GND*%", "%TO.N,OTHER*%", "copper region differs"),
            (points[7] + "\n", "", "F.Cu copper region differs" + recovery),
            (points[5], points[5].replace("D01", "D02"), "multiple-path"),
            (polygon + "\n", "", missing),
            ("\n".join(copper_payload("F.Cu")) + "\n" + polygon + "\n", "", missing),
            (polygon, polygon + "\n" + polygon, extra),
        ]:
            with self.subTest(change=after):
                self.corrupt(front, before, after, reason)
        # A real zone outline without a stored fill can acquire a contour during stock plotting.
        self.corrupt(self.board, '(filled_polygon (layer "F.Cu")', '(polygon', extra)
        self.corrupt(self.board, "(pts (xy 1 1)", "(hole (pts (xy 2 2))) (pts (xy 1 1)", "boundary or hole")
        self.corrupt(self.board, "(xy 5 6)", "(arc (start 5 6) (mid 4 7) (end 3 6))", "straight-sided")

    def test_straight_profile_and_cutout_must_both_match(self):
        self.corrupt(self.plot("Edge.Cuts"), "X0Y0D01*", "X100Y0D01*", "open or branched")
        self.corrupt(self.plot("Edge.Cuts"), "X20000000", "X19000000", "differs from the captured")
        self.corrupt(self.board, '(gr_rect (start 0 0)', '(gr_rect (start 2 2) (end 3 3) (layer "Edge.Cuts")) (gr_rect (start 0 0)',
                     "differs from the captured")
        self.corrupt(self.board, "(gr_rect", "(gr_line", "Captured PCB outline")

    def test_circle_cutout_requires_both_directed_semicircles_at_the_source_radius(self):
        self.board.write_text(BOARD.replace("(gr_rect", '(gr_circle (center 10 10) (end 12 10) (layer "Edge.Cuts")) (gr_rect'))
        cutout = ["X12000000Y-10000000D02*", "G75*", "G02*", "X8000000Y-10000000I-2000000J0D01*", "G01*",
                  "X8000000Y-10000000D02*", "G75*", "G02*", "X12000000Y-10000000I2000000J0D01*", "G01*"]
        self.plot("Edge.Cuts").write_text(artwork("Edge.Cuts", PROFILE + cutout))
        self.assertEqual(self.verify()["gerbers"][-1]["draws"], 6)
        self.corrupt(self.plot("Edge.Cuts"), "I2000000J0", "I2000000J200000", "arc center")
        self.corrupt(self.plot("Edge.Cuts"), "G02*\nX8000000", "G03*\nX8000000", "Duplicate curved")

    def test_arc_and_chord_match_endpoints_midpoint_and_sweep(self):
        self.board.write_text(BOARD.replace('(gr_rect (start 0 0) (end 20 30) (layer "Edge.Cuts"))',
                              '(gr_arc (start 0 0) (mid 5 -5) (end 10 0) (layer "Edge.Cuts")) '
                              '(gr_line (start 0 0) (end 10 0) (layer "Edge.Cuts"))'))
        arc = ["D10*", "X0Y0D02*", "G75*", "G02*", "X10000000Y0I5000000J0D01*", "G01*", "X0Y0D01*"]
        self.plot("Edge.Cuts").write_text(artwork("Edge.Cuts", arc))
        self.assertEqual(self.verify()["gerbers"][-1]["draws"], 2)
        self.corrupt(self.plot("Edge.Cuts"), "G02*", "G03*", "differs from the captured")
        self.corrupt(self.plot("Edge.Cuts"), "I5000000J0", "I5000000J1000000", "arc center")

    def test_smd_positions_check_every_cell_and_footprint_membership(self):
        def component(ref, side, pose, value, flags='smd', pad='smd'):
            return f'''(footprint "Local:R_0603" (layer "{side}.Cu") (at {pose}) (attr {flags})
                (property "Reference" "{ref}") (property "Value" "{value}")
                (pad "1" {pad} rect (at 0 0) (size 1 2) (layers "{side}.Cu")))'''
        first = component("R7", "F", "23.001 19.000001 90", "1k, 1%")
        back = component("R9", "B", "-3 2 -45.5", "47k")
        ignored = [component("R2", "B", "0 0", "10k", "smd exclude_from_pos_files"),
                   component("Z1", "F", "0 0", "Z", "smd", "np_thru_hole")]
        pins = readback.sx.parse(BOARD) + [readback.sx.parse(s) for s in (first,back,*ignored)]
        bom = dict(references=['R7','R9','Z1','R2','J1'])
        target = self.root / 'SMD-positions.csv'
        header = 'Ref,Val,Package,PosX,PosY,Rot,Side\n'
        top = '"R7","1k, 1%","R_0603",23.001000,-19.000001,90.000000,top\n'
        bottom = '"R9","47k","R_0603",-3.000000,-2.000000,-45.500000,bottom\n'
        raw = header + bottom + top
        target.write_text(raw)
        info = readback._positions(pins, target, bom)
        self.assertEqual((info['top'],info['bottom'],info['file']), (1,1,target.name))
        self.assertEqual(info['omitted']['includes non-SMD pads'],['Z1'])
        self.assertEqual(info['omitted']['excluded from position files'],['R2'])
        self.assertEqual(info['omitted']['do not populate'],['R1'])
        summary, details = fabrication._placement_note(info)
        self.assertIn("1 top, 1 bottom", summary)
        self.assertIn("not mirrored", details)
        self.assertIn("Z1", details)
        with self.assertRaisesRegex(ValueError,'missing'):
            readback._positions(pins, None, bom)
        with self.assertRaisesRegex(ValueError,'BOM'):
            readback._positions(pins, target, dict(references=['R7']))
        with self.assertRaisesRegex(ValueError,'Unexpected position'):
            readback._positions(readback.sx.parse(BOARD), target, bom)
        for wrong in [raw+top,header+bottom,raw.replace('Val','Part'),raw.replace('R7','R1'),
                      raw.replace('1k, 1%','2k'), raw.replace('0603','0805'),raw.replace('-3.000000','3.000000'),
                      raw.replace('-19.000001','-19.000002'),raw.replace('90.000000','90.000001'),
                      raw.replace('bottom','top'),raw.replace('-45.500000','314.500000'),
                      raw.replace('23.001000','=23.001000')]:
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                target.write_text(wrong)
                readback._positions(pins, target, bom)
        variant = readback.sx.parse('(variants (variant (name "Production")))')
        with self.assertRaisesRegex(ValueError, "assembly variants"):
            readback._position_targets(pins + [variant])
        with self.assertRaisesRegex(ValueError, "assembly variants"):
            readback._part_data(pins, readback.sx.parse(self.schematic.read_text())+[variant])
        def offset_data(data):
            return readback._position_targets(readback.sx.parse(BOARD)+[readback.sx.parse(data)])
        offset = first.replace('(size 1 2)', '(size 1 2) (drill (offset 0.1 -0.2))')
        self.assertEqual(offset_data(first), offset_data(offset))
        for wrong in (offset.replace('(offset 0.1 -0.2)', '0.1'),
                      first.replace('(layers "F.Cu")','(layers "B.Cu")'),
                      first.replace('(layers "F.Cu")','(layers "F.Paste")')):
            with self.assertRaises(ValueError):
                offset_data(wrong)
        for attr in ('smd board_only','smd exclude_from_bom','smd through_hole'):
            with self.assertRaises(ValueError):
                readback._position_targets(readback.sx.parse(BOARD)+[readback.sx.parse(first.replace('attr smd','attr '+attr))])
        for problem in ('=1+1',' +2','@sum','${VALUE}'):
            with self.assertRaises(ValueError):
                readback._position_targets(readback.sx.parse(BOARD)+[readback.sx.parse(first.replace('1k, 1%',problem))])

    def test_schematic_and_board_position_exclusions(self):
        board = readback.sx.parse(BOARD)
        project = self.schematic.read_text()
        suppressed = '(in_pos_files no) (in_bom yes)'
        with self.assertRaisesRegex(ValueError,'Conflicting units'):
            readback._part_data(board, readback.sx.parse(project.replace('(in_bom yes)',suppressed,1)))
        sheet = readback.sx.parse(project.replace('(in_bom yes)',suppressed,2))
        with self.assertRaisesRegex(ValueError, 'J1 is excluded from positions'):
            readback._part_data(board,sheet)
        board = readback.sx.parse(BOARD.replace('(at 10 20 90)','(at 10 20 90) (attr exclude_from_pos_files)'))
        for drawing in (sheet, readback.sx.parse(project)):
            self.assertIn('J1',readback._part_data(board,drawing)[0])
        self.assertIn('J1',readback._position_targets(board)[1]['excluded from position files'])

    def test_no_smd_positions_does_not_invent_a_placement_file(self):
        positions = self.verify()['positions']
        self.assertIsNone(positions['file'])
        self.assertIn('No eligible', fabrication._placement_note(positions)[0])

    def test_assembly_fields_are_attributed_without_changing_stock_csv(self):
        csv = self.bom.read_bytes()
        self.assertEqual(fabrication._assembly_review(self.verify()['bom']), ('', ''))
        ref = '(property "Reference" "J1")'
        shared = '(property "Effective tolerance" "+/-50000 ppm")'
        schematic = self.schematic.read_text().replace(
            ref, ref + shared + '(property "MPN" "EXAMPLE-1")')
        schematic = schematic.replace('(property "Reference" "R1")',
                                      '(property "Reference" "R1")(property "Tolerance" "DNP")')
        self.schematic.write_text(schematic)
        self.board.write_text(BOARD.replace(
            ref, ref + shared + '(property "Voltage rating" "25 V")(property "Manufacturer Part Number" "EXAMPLE-1")'))
        bom = self.verify()['bom']
        self.assertEqual(bom['assembly_fields'], {'J1': {
            'Effective tolerance': {'source':'both', 'value':'+/-50000 ppm'},
            'MPN': {'source':'both', 'value':'EXAMPLE-1'},
            'Voltage rating': {'source':'PCB only', 'value':'25 V'}}})
        summary, detail = fabrication._assembly_review(bom)
        self.assertIn('1 BOM part before ordering', summary)
        self.assertIn('J1 · Effective tolerance · "+/-50000 ppm" (both)', detail)
        self.assertNotIn('DNP', detail)
        self.assertEqual(csv, self.bom.read_bytes())
        self.corrupt(self.board, 'EXAMPLE-1', 'OTHER', 'different MPN')
        self.corrupt(self.board, '25 V', '${RATING}', 'short, literal')
        self.corrupt(self.board, shared, shared + '(property "effective tolerance" "±1%")', 'Conflicting')
        self.board.write_text(BOARD)
        self.assertEqual(self.verify()['bom']['assembly_fields']['J1']['MPN']['source'], 'schematic only')
        self.schematic.write_text(schematic.replace(shared, '', 1))
        with self.assertRaisesRegex(ValueError, 'between schematic units'):
            self.verify()

    def test_part_number_aliases_cannot_hide_a_manufacturing_conflict(self):
        ref = '(property "Reference" "J1")'
        self.schematic.write_text(self.schematic.read_text().replace(ref,ref+'(property "MPN" "EXAMPLE-A")'))
        bom = self.bom.read_bytes()
        for key in ('Manufacturer_Part_Number', 'MFR. Part #', 'Manufacturer Part Number'):
            with self.subTest(key=key):
                text = BOARD.replace(ref,ref+f'(property "{key}" "EXAMPLE-B")')
                self.board.write_text(text)
                with self.assertRaisesRegex(ValueError,'different MPN'):
                    self.verify()
                same = text.replace('EXAMPLE-B','EXAMPLE-A')
                self.board.write_text(same.replace(ref,ref+'(property "MPN" "")'))
                self.assertEqual(self.verify()['bom']['assembly_fields']['J1']['MPN']['source'],'both')
                self.board.write_text(same.replace(ref,ref+'(property "MPN" "EXAMPLE-C")'))
                with self.assertRaisesRegex(ValueError,'Conflicting MPN'):
                    self.verify()
        self.board.write_text(BOARD.replace(ref,ref+'(property "MFR" "Example")'))
        self.assertEqual(self.verify()['bom']['assembly_fields']['J1']['MPN']['source'],'schematic only')
        self.assertEqual(self.bom.read_bytes(),bom)

    def test_bom_missing_extras_crossview_assembly_flags_and_units(self):
        for target, before, after, reason in [
            (self.bom, '"J1","Header, 2"', '"J1","Header"', "Exported BOM"),
            (self.bom, '"Lib:Header","1"', '"Lib:Header","2"', "quantity"),
            (self.bom, '"DOC1","Cable","","1"\n', '', "Exported BOM"),
            (self.bom, '"DOC1","Cable","","1"', '"DOC1","Cable","","1"\n"R1","4k7","Lib:R","1"', "Exported BOM"),
            (self.bom, '"DOC1","Cable","","1"', '"DOC1","Cable","","1"\n"DOC1","Cable","","1"', "Duplicate"),
            (self.board, '(attr smd dnp)', '(attr smd)', "assembly flags"),
            (self.board, '(footprint "Lib:Header"', '(footprint "Lib:Other"', "differs for J1"),
            (self.board, 'board_only exclude_from_bom', 'board_only', "board-only|Board-only"),
            (self.schematic, '(unit 2)', '(unit 1)', "Conflicting units"),
            (self.schematic, '(property "Value" "Cable")', '(property "Value" "${PART}")', "Expanded"),
            (self.schematic, '(uuid "root")', '(uuid "root") (sheet)', "single root"),
            (self.schematic, '(path "/root"', '(path "/root" (variant (name "X"))', "variant")
        ]:
            with self.subTest(before=before):
                self.corrupt(target, before, after, reason)

    def test_unsupported_drills_and_unexpected_files_refuse(self):
        self.corrupt(self.board, "(via (at", "(via micro (at", "microvias")
        self.corrupt(self.board, "(via (at", "(via (backdrill (size 0.5)) (at", "Backdrill")
        self.corrupt(self.board, "(drill oval 1 3)", "(drill oval 1 3 4)", "dimensions")
        extra = self.gerbers / "unreviewed.gbr"
        extra.symlink_to(self.bom)
        with self.assertRaisesRegex(ValueError, "Unexpected"):
            self.verify()

    def test_two_layer_board_without_holes_uses_two_legitimate_empty_drill_files(self):
        reduced = '(kicad_pcb (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user)))'
        self.board.write_text(reduced)
        self.assertEqual(readback.plot_layers(self.board), ["F.Cu", "B.Cu", "Edge.Cuts"])
        for path, plated in ((self.pth, "PTH"), (self.npth, "NPTH")):
            text = "\n".join(drill_header(plated) + ["%", "G90", "G05", "M30"]) + "\n"
            path.write_text(text.replace(",1,4,", ",1,2,"))
            self.assertEqual(readback._drill_file(path, plated, 2, {})["hits"], 0)


if __name__ == "__main__":
    unittest.main()
