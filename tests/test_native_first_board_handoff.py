"""Controlled native conversation with a synthetic checked indicator and three library footprints."""
import json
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

        def replace_footprint(*args):
            result = prepare(*args)
            module.write_bytes(module.read_bytes() + b'\n')
            return result

        with patch.object(native_intent, 'prepare', side_effect=replace_footprint), self.assertRaisesRegex(
                ValueError, 'changed during this turn'):
            self.followup(self.question)

    def test_modern_or_legacy_board_or_declaration_withholds_first_board_status(self):
        doc = self.session.document
        inputs = {doc.with_suffix('.kicad_pro').name: b'{"boards":[]}'}
        for suffix in ('.kicad_pcb', '.brd'):
            board = doc.with_suffix(suffix)
            for entry in (board, board.with_name('~' + board.name + '.lck')):
                with self.subTest(name=entry.name):
                    entry.symlink_to(entry.parent/'missing-board')
                    try:
                        with self.assertRaisesRegex(ValueError, 'PCB or its editor lock'):
                            assistant_job._check_first_board_inputs(doc, inputs)
                    finally:
                        entry.unlink()
        with self.assertRaisesRegex(ValueError, 'conflicting PCB'):
            assistant_job._check_first_board_inputs(doc, {doc.with_suffix('.kicad_pro').name: b'{"boards":["other"]}'})
