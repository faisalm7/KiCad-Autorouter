"""Controlled native conversation with a synthetic checked indicator and three library footprints."""
from contextlib import nullcontext
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from experiments.native_editor_v1 import assistant_job, native_intent, schematic_indicator as indicator
from tests import test_native_editor_intent as controls


class FirstBoardHandoff(unittest.TestCase):
    def setUp(self):
        self.session = controls.ControlledAssistantJob()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        self.prior = self.session.prior_with_preview()
        self.cli = self.session.root / 'Contents/MacOS/kicad-cli'
        self.question = 'What do I need before transferring these footprints to my first PCB?'

    def followup(self, text, *, flag=True, consent=None):
        session = self.session
        request = assistant_job.read_json(session.jobs / self.prior['job'] / 'request.json')
        session.job_number += 1
        job = session.jobs / f'{session.job_number:032x}'
        job.mkdir(mode=0o700)
        phase = 'prepare' if consent is None else 'send'
        request.update(phase=phase, message=text, previous=self.prior, preparation=consent)
        if flag:
            request['inspectable_handoff'] = True
        (job / 'request.json').write_text(json.dumps(request))
        (job / 'snapshot.kicad_sch').write_bytes(session.board)
        pin = assistant_job.run(job, session.config, session.document, session.root/'unused-engineering-lane',
                                sys.executable, stock_cli=self.cli)
        link = dict(job=job.name, sha256=pin)
        return link, assistant_job.linked_result(session.root, link, phase)

    def add_pad_evidence(self):
        session = self.session
        record = assistant_job.linked_file(session.root, self.prior['engineering'])
        check = assistant_job.read_json(record, assistant_job.MAX_REVIEW)
        native = check['native']
        support = self.cli.parents[1] / 'SharedSupport'
        table_entries, components = [], []
        for ref, (_, fp) in indicator.indicator_block.PARTS.items():
            lib, name = fp.split(':')
            table_entries.append(f'(lib(name "{lib}")(uri "${{KICAD10_FOOTPRINT_DIR}}/{lib}.pretty"))')
            module = support / 'footprints' / (lib + '.pretty') / (name + '.kicad_mod')
            module.parent.mkdir(parents=True)
            module.write_text(f'(footprint "{name}"(pad "1" smd rect(layers "F.Cu"))(pad "2" smd rect(layers "F.Cu")))')
            components.append(f'(comp(ref "{ref}")(footprint "{fp}"))')
        table = ('(fp_lib_table' + ''.join(table_entries) + ')').encode()
        (support / 'template').mkdir()
        (support / 'template/fp-lib-table').write_bytes(table)
        pins = {'fp-lib-table': assistant_job.digest(table)}
        tables = patch.dict(indicator.pcb_label_validation.TABLES, pins)
        tables.start()
        self.addCleanup(tables.stop)
        netlist = ('(export(components' + ''.join(components) + '))').encode()
        (record.parent / 'native/candidate-netlist.net').write_bytes(netlist)
        native['candidate']['sha256']['netlist'] = assistant_job.digest(netlist)
        native['candidate']['shipped_tables_sha256'] = pins
        check['pcb_handoff'] = indicator.pcb_handoff(support, check['action'], native, netlist,
                                                    session.board, session.document, None)
        record.write_text(json.dumps(check))
        self.prior['engineering']['sha256'] = assistant_job.digest(record.read_bytes())
        return module

    def test_electrical_followup_keeps_both_original_bindings(self):
        _, earlier = self.followup(self.session.revised, flag=False)
        _, current = self.followup(self.session.revised)
        for key in ('body_sha256', 'context_sha256', 'disclosure'):
            self.assertEqual(current[key], earlier[key])
        self.assertNotIn(native_intent.HANDOFF, json.loads(current['disclosure'])['editor_facts']['offered'])

    def test_saved_pcb_keeps_its_identity_without_requiring_a_transfer_checker_for_current(self):
        session = self.session
        board = session.document.with_suffix('.kicad_pcb')
        board_bytes = b'(kicad_pcb (version 20260206) (generator pcbnew) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)))'
        board.write_bytes(board_bytes)
        session.hashes[board.name] = assistant_job.digest(board_bytes)
        self.prior = session.prior_with_preview()
        self.cli = None
        replies = session.root/'controlled-replies.json'
        choices = json.loads(replies.read_bytes())
        choices[1] = dict(tool=native_intent.READ_INDICATOR, arguments={})
        replies.write_text(json.dumps(choices))
        question = 'What current margin does the checked indicator have?'

        with patch.object(indicator, 'pcb_handoff', wraps=indicator.pcb_handoff) as physical:
            consent, prepared = self.followup(question)
            self.assertNotIn(native_intent.HANDOFF, json.loads(prepared['disclosure'])['editor_facts']['offered'])
            _, answer = self.followup(question, consent=consent)
            self.assertEqual((answer['decision']['status'], answer['decision']['command']), ('answered', None))
            self.assertEqual(answer['decision']['parameters']['minimum_margin_ua'], 35)
            self.assertEqual(physical.call_count, 0)
            with self.assertRaisesRegex(ValueError, 'could not verify this preview for PCB transfer'):
                self.followup(self.question)
        board.write_bytes(board_bytes+b' ')
        with self.assertRaisesRegex(ValueError, 'document changed'):
            self.followup(question, consent=consent)
        board.write_bytes(board_bytes)
        report = assistant_job.linked_file(session.root, self.prior['engineering']).parent/'native/candidate-netlist.net'
        report.write_bytes(report.read_bytes()+b' ')
        with self.assertRaisesRegex(ValueError, 'earlier engineering preview'):
            self.followup(question)
        self.assertFalse((session.root/'assistant-ledgers').exists())

    def test_read_uses_current_library_and_absent_board_without_execution(self):
        module = self.add_pad_evidence()
        session = self.session
        replies = session.root / 'controlled-replies.json'
        saved = json.loads(replies.read_bytes())
        saved[1] = dict(tool='inspect_indicator_handoff', arguments={})
        replies.write_text(json.dumps(saved))
        link, prepared = self.followup(self.question)
        self.assertIn(native_intent.HANDOFF, json.loads(prepared['disclosure'])['editor_facts']['offered'])
        _, answer = self.followup(self.question, consent=link)
        decision = answer['decision']
        self.assertEqual((decision['status'], decision['parameters'], decision['command']),
                         ('answered', {'status': 'no_board'}, None))
        self.assertEqual(answer['metrics']['request_count'], 0)
        prepare = native_intent.prepare

        def replace_footprint(*args, **kwargs):
            result = prepare(*args, **kwargs)
            module.write_bytes(module.read_bytes() + b'\n')
            return result

        with patch.object(native_intent, 'prepare', side_effect=replace_footprint), self.assertRaisesRegex(
                ValueError, 'changed during this turn'):
            self.followup(self.question)
        module.unlink()
        with self.assertRaisesRegex(ValueError, 'could not verify this preview for PCB transfer'):
            self.followup(self.question, consent=link)

    def test_modern_or_legacy_board_or_declaration_withholds_first_board_status(self):
        doc = self.session.document
        inputs = {doc.with_suffix('.kicad_pro').name: b'{"boards":[]}'}
        for suffix in ('.kicad_pcb', '.brd'):
            board = doc.with_suffix(suffix)
            for entry in (board, board.with_name('~' + board.name + '.lck')):
                with self.subTest(name=entry.name):
                    entry.symlink_to(entry.parent/'missing-board')
                    try:
                        self.assertIn('PCB or its editor lock', indicator.first_board_issue(doc, inputs))
                    finally:
                        entry.unlink()
        self.assertIn('conflicting PCB', indicator.first_board_issue(
            doc, {doc.with_suffix('.kicad_pro').name: b'{"boards":["other"]}'}))

    def test_paired_sheet_review_requires_the_same_single_closed_board(self):
        doc = self.session.document
        board = doc.with_suffix('.kicad_pcb')
        inputs = {doc.with_suffix('.kicad_pro').name: b'{"boards":[]}', board.name: b'layout'}
        issue = lambda: indicator._board_issue(doc, inputs, paired=True)
        self.assertTrue(issue())
        board.write_bytes(inputs[board.name])
        self.assertIsNone(issue())
        self.assertTrue(indicator.first_board_issue(doc, inputs))
        for extra in (board.with_name('~'+board.name+'.lck'), board.with_suffix('.brd')):
            extra.touch()
            self.assertTrue(issue())
            extra.unlink()
        board.write_bytes(b'different layout')
        self.assertTrue(issue())

    def test_ordinary_preview_rechecks_board_state_before_publishing(self):
        footprint = self.add_pad_evidence()
        footprint_source = footprint.read_bytes()
        s = self.session
        proof = assistant_job.linked_file(s.root, self.prior['engineering'])
        recorded = assistant_job.read_json(proof, assistant_job.MAX_REVIEW)
        netlist = (proof.parent/'native/candidate-netlist.net').read_bytes()
        block = next((Path(indicator.__file__).resolve().parents[2]/'examples/indicator-design-block').rglob('*.kicad_sch'))
        doc = s.root/'inspection'/s.document.name
        doc.parent.mkdir(mode=0o700)
        doc.write_bytes(s.board)
        project = doc.with_suffix('.kicad_pro')
        board = doc.with_suffix('.kicad_pcb')
        lock = board.with_name('~' + board.name + '.lck')

        def controlled_native(work, *args, verify_pair, **kwargs):
            work.mkdir()
            (work/'candidate-netlist.net').write_bytes(netlist)
            # The live netlist reader supplies terminal tuples; JSON records them as lists.
            def observation(phase):
                saved = recorded['native'][phase]['observation']
                return dict(saved, graph={net: list(map(tuple, pads)) for net, pads in saved['graph'].items()})
            verify_pair(observation('source'), observation('candidate'))
            return recorded['native']

        for case in ('clean', 'declared', 'late_lock', 'changed_library', 'changed_project'):
            with self.subTest(case=case):
                footprint.write_bytes(footprint_source)
                project.write_bytes(b'{"boards":["other"]}' if case == 'declared' else b'{}')
                pins = {doc.name: indicator.sha(s.board), project.name: indicator.sha(project.read_bytes())}
                s.job_number += 1
                job = s.jobs/f'{s.job_number:032x}'
                job.mkdir(mode=0o700)
                request = recorded['request']
                request['context'].update(document=str(doc), instance=f'{doc}@100', saved_sha256=pins)
                (job/'request.json').write_text(json.dumps(request))
                (job/'snapshot.kicad_sch').write_bytes(s.board)
                (job/'proposed.kicad_sch').write_text(recorded['candidate'])

                def final_tool_check(cli):
                    if case == 'late_lock':
                        lock.touch()
                    elif case == 'changed_library':
                        footprint.write_bytes(footprint_source + b'\n')
                    elif case == 'changed_project':
                        project.write_bytes(b'{"boards":["other"]}')
                    return {}

                with (patch.object(indicator.resources, 'review_lane', return_value=nullcontext()),
                      patch.object(indicator.worker, '_native', side_effect=controlled_native),
                      patch.object(indicator.worker, 'signed_tools', return_value={}),
                      patch.object(indicator.worker, 'tool_identity', side_effect=final_tool_check)):
                    args = job, dict(saved_sha256=pins), doc, self.cli, s.root/'unused-engineering-lane', block
                    if case == 'changed_project':
                        with self.assertRaisesRegex(ValueError, 'current project.*changed'):
                            indicator.check_indicator(*args)
                        self.assertFalse((job/'checked-result.json').exists())
                        continue
                    pin = indicator.check_indicator(*args)
                raw = (job/'checked-result.json').read_bytes()
                self.assertEqual(indicator.sha(raw), pin)
                checked = json.loads(raw)
                self.assertEqual((checked['status'], checked['candidate'], checked['native']),
                                 ('checked', recorded['candidate'], recorded['native']))
                self.assertIn('1 warning', checked['findings']['summary'])
                self.assertEqual(doc.read_bytes(), s.board)
                if case == 'clean':
                    self.assertEqual(checked['pcb_handoff'], recorded['pcb_handoff'])
                else:
                    reason = {'declared':'conflicting PCB','late_lock':'PCB or its editor lock',
                              'changed_library':'library evidence changed'}[case]
                    self.assertEqual(checked['pcb_handoff']['status'], 'unverified')
                    self.assertIn(reason, checked['findings']['summary'])
                    self.assertNotIn('no PCB yet', checked['findings']['summary'])
                    self.assertNotIn('Update PCB from Schematic', checked['findings']['details'])
                if case == 'late_lock':
                    lock.unlink()
