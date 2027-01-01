"""A published PCB copy is identified by its saved bytes and file identities."""
import copy
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from experiments.native_editor_v1 import installed_entry as entry


class SavedPcbHandoff(unittest.TestCase):
    def test_only_matched_saved_revision_can_offer_a_recheck(self):
        ticket = self.session/'saved-board-handoff.json'
        pins = entry.worker.source_pins(self.source)
        basis = dict(track_question='Compare track effects J1.1/J1.2 to J2.1/J2.2 at 18 and 2500 Hz '
                     'source 80ohm load 50kohm R1% C3% 525uohm/sq',
                     trial_question='Try R1 at 4 kohm on these tracks for min 0.65 at 18 Hz and max 0.14 at 2500 Hz',
                     reference='R1', value='3k9', sheet=pins['Panel.kicad_sch'],
                     project=pins['Panel.kicad_pro'], board=pins[self.board.name])
        from experiments import passive_layout
        from experiments.native_editor_v1 import fabrication
        job = self.session/'native-jobs'/('a'*32)
        handoff = self.session/'reviewed-gain.json'
        handoff.write_bytes(json.dumps(passive_layout.gain_context(basis,pins)).encode())
        review = (entry.worker.digest(handoff.read_bytes()),None)
        scenario,label,guard = fabrication._revision_plan(job, dict(saved_sha256=pins), review, lambda: 19)
        self.assertEqual(guard(),19)
        self.assertIn('R1 · 3k9',label)
        self.assertEqual(scenario['sheet_microohms'],525)
        handoff.write_bytes(handoff.read_bytes()+b' ')
        with self.assertRaises(ValueError):
            guard()
        with self.assertRaises(ValueError):
            fabrication._revision_plan(job, dict(saved_sha256=pins), review, lambda:19)
        with self.assertRaises(ValueError):
            fabrication._revision_plan(job, dict(saved_sha256=pins), (None,None), lambda:19)
        context = dict(draft='Find pad R1.1', history=[], requirements={})
        packet = dict(context, project=str(self.board.with_suffix('.kicad_pro')),files=pins,reviewed_gain=basis)
        def write():
            raw = json.dumps(packet).encode()
            ticket.write_bytes(raw)
            (self.session/'saved-board-handoff.ready').write_text(entry.worker.digest(raw))
        write()
        with patch.object(entry.worker,'schematic_files',return_value=self.source), patch.object(entry,'start') as start:
            entry.continue_saved_copy(ticket)
            start.assert_called_once_with(self.board, expected_source=self.source, continued=context, _reviewed_gain=basis)
            ticket.write_bytes(ticket.read_bytes()+b' ')
            with self.assertRaisesRegex(ValueError, 'handoff changed'):
                entry.continue_saved_copy(ticket)
            basis['board'] = 'a'*64
            write()
            with self.assertRaisesRegex(ValueError, 'saved design changed'):
                entry.continue_saved_copy(ticket)
            self.assertEqual(start.call_count, 1)

    def test_supervisor_binds_non_text_track_questions_to_this_exact_review(self):
        from experiments.native_editor_v1 import installed_entry as entry
        import json
        supervisor = entry._PcbChannel(self.session, python=Path(sys.executable).resolve(),
                                       worker=Path(entry.worker.__file__).resolve())
        supervisor.allow_credentials = True
        issued = {'range_question':'gain J7.1', 'value':'2k7', 'sheet':'a'*64}
        def submit(basis):
            payload = dict(context=dict(track_effects=dict(question='return J9.2 415uohm/sq',basis=basis)))
            return supervisor.snapshot_limit(json.dumps(payload).encode())
        with self.assertRaises(ValueError):
            submit(issued)
        supervisor.reviewed_gain = issued
        supervisor.env['COPPERPATH_OUTPUT_READING'] = 'old'
        submit(issued)
        self.assertNotIn('COPPERPATH_OUTPUT_READING', supervisor.env)
        supervisor.env['COPPERPATH_OUTPUT_READING'] = 'old'
        supervisor.snapshot_limit(b'{"context":{"track_effects":"new operating point"}}')
        self.assertNotIn('COPPERPATH_OUTPUT_READING', supervisor.env)
        self.assertEqual(submit(issued),supervisor.snapshot_limit(b'{"context":{"track_effects":"explicit"}}'))
        for wrong in (dict(value='3k3'),dict(range_question='gain J4.2'),dict(approve=True)):
            with self.assertRaises(ValueError):
                submit({**issued,**wrong})

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.board = root/'original'/'Panel.kicad_pcb'
        self.target = root/'output'/'Panel'/'Panel.kicad_pcb'
        self.session = root/'state'/'sessions'/('c'*32)
        self.session.mkdir(mode=0o700, parents=True)
        self.board.parent.mkdir()
        self.target.parent.mkdir(parents=True, mode=0o700)
        self.source = {self.board.name: b'original pcb','Panel.kicad_pro':b'{}','Panel.kicad_sch':b'(kicad_sch (version 20250114))'}
        for name, raw in {**self.source,'README.md':b'notice'}.items():
            (self.board.parent/name).write_bytes(raw)
            (self.target.parent/name).write_bytes(b'live edited pcb' if name == self.board.name else raw)
        self.state = self.enterContext(patch.object(entry,'state_root',return_value=root/'state'))
        self.enterContext(patch.object(entry,'APP',root/'Application'))
        d = self.target.parent.stat()
        self.ticket = dict(schema=1,id='a'*32,session=self.session.name,source=str(self.board),target=str(self.target),
                           folder=[d.st_dev,d.st_ino],members={})
        for p in self.target.parent.iterdir():
            s = p.stat()
            self.ticket['members'][p.name] = dict(sha256=entry.worker.digest(p.read_bytes()),
                stat=[s.st_dev,s.st_ino,s.st_mode,s.st_nlink,s.st_size,*divmod(s.st_mtime_ns,10**9),*divmod(s.st_ctime_ns,10**9)])

    def read(self, ticket=None, opened=False):
        return entry._saved_copy_target(ticket or self.ticket,self.session,self.board,self.source,opened=opened)

    def test_locks_allowed_only_in_launched_child_and_exact_files_match(self):
        target, files = self.read()
        self.assertEqual(target,self.target)
        self.assertEqual(files,{**self.source,self.board.name:b'live edited pcb'})
        for suffix in ('.kicad_pcb','.kicad_pro'):
            (self.target.parent/('~'+self.target.with_suffix(suffix).name+'.lck')).write_text('child')
        with self.assertRaises(ValueError):
            self.read()
        self.assertEqual((target,files),self.read(opened=True))
        (self.target.parent/'additional').touch()
        with self.assertRaises(ValueError):
            self.read(opened=True)

    def test_refuses_replaced_or_linked_or_changed_member(self):
        member = self.target.parent/'README.md'
        original = member.read_bytes()
        backup = self.target.parent.parent/'original-notice'
        member.rename(backup)
        member.write_bytes(original)
        with self.assertRaises(ValueError):
            self.read()
        member.unlink()
        member.symlink_to(backup)
        with self.assertRaises((ValueError,OSError)):
            self.read()
        member.unlink()
        os.link(backup,member)
        with self.assertRaises(ValueError):
            self.read()

    def test_refuses_unbound_or_noncanonical_target_and_stale_parent_source(self):
        for field,value in [('folder',[1,2]),('source',str(self.target)),('session','0'*32),('schema',True),
                            ('target',str(self.target.parent/'..'/'Panel'/self.target.name)),('target',str(self.board))]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.read(dict(self.ticket,**{field:value}))
        for pin,value in [('sha256','0'*64),('stat',self.ticket['members'][self.board.name]['stat'][:-1])]:
            ticket=copy.deepcopy(self.ticket)
            ticket['members'][self.board.name][pin]=value
            with self.assertRaises(ValueError):
                self.read(ticket)
        self.board.write_bytes(b'changed source')
        with self.assertRaises(ValueError):
            self.read()

    def origin(self):
        sheet = self.board.parent.parent/'schematic'/'Panel.kicad_sch'
        sheet.parent.mkdir()
        for name in ('Panel.kicad_sch','Panel.kicad_pro','README.md'):
            (sheet.parent/name).write_bytes((self.board.parent/name).read_bytes())
        entry.write_record(self.session/'footprint-origin.json', dict(
            sheet=str(sheet), files=entry.worker.source_pins(entry.worker.schematic_files(sheet)),
            notices={'README.md':entry.worker.digest((sheet.parent/'README.md').read_bytes())}))
        return sheet, entry.worker.digest((self.session/'footprint-origin.json').read_bytes())

    def reviewed_inputs(self, files):
        pins = entry.worker.source_pins(files)
        return dict(track_question='Compare track effects J1.1/J1.2 to J2.1/J2.2 at 18 and 2500 Hz '
                    'source 80ohm load 50kohm R1% C3% 525uohm/sq',
                    trial_question='Try R1 at 4 kohm on these tracks for min 0.65 at 18 Hz and max 0.14 at 2500 Hz',
                    reference='R1', value='3k9', sheet=pins['Panel.kicad_sch'],
                    project=pins['Panel.kicad_pro'], board=pins[self.board.name])

    def test_held_handoff_preserves_only_recheck_inputs_for_this_publication(self):
        def held(target, **kwargs):
            raise entry.resources.ReviewHeld('Busy.')
        reply = self.listener(held, reviewed_gain=self.reviewed_inputs(self.source))
        self.assertEqual(reply['status'], 'refused')
        state = entry.state_root()
        files = self.read()[1]
        basis = self.reviewed_inputs(files)
        self.assertEqual(entry._project_limits(state, self.target, files), basis)
        self.assertIsNone(entry._project_limits(state, self.board, self.source))
        record, = (state/'revision-inputs').iterdir()
        envelope = json.loads(record.read_bytes())
        self.assertEqual(set(envelope['record']), {'version','location','folder','files','inputs'})
        self.assertEqual(envelope['record']['inputs'], basis)
        self.assertFalse(record.stat().st_mode & 0o077)
        self.assertNotIn(str(self.target.parent), record.read_text())
        with self.assertRaisesRegex(ValueError,'limits'):
            entry._project_limits(state, self.target, files, remember=dict(basis,approved=True))
        with self.assertRaisesRegex(ValueError,'limits'):
            entry._project_limits(state, self.target, files, remember=dict(basis,value='4k'))
        self.assertEqual(entry._project_limits(state, self.target, files, remember=basis), basis)
        for name in [*files, 'Panel.kicad_dru']:
            with self.subTest(name=name), self.assertRaisesRegex(ValueError,'limits'):
                entry._project_limits(state, self.target, dict(files, **{name:b'edited'}))
        self.target.parent.rename(self.target.parent.with_name('held'))
        self.target.parent.mkdir()
        with self.assertRaisesRegex(ValueError,'limits'):
            entry._project_limits(state, self.target, files)

    def test_changed_or_redirected_limit_record_cannot_be_used_as_a_fresh_project(self):
        state = entry.state_root()
        files = self.read()[1]
        basis = self.reviewed_inputs(files)
        entry._project_limits(state, self.target, files, remember=basis)
        record, = (state/'revision-inputs').iterdir()
        old = record.read_bytes()
        for data in (old.replace(b'0.14', b'0.15'), b'{', b'{}'):
            self.assertNotEqual(data,old)
            record.write_bytes(data)
            with self.assertRaisesRegex(ValueError,'limits'):
                entry._project_limits(state, self.target, files)
        other = state/'another'
        other.write_bytes(old)
        record.unlink()
        record.symlink_to(other)
        with self.assertRaisesRegex(ValueError,'limits'):
            entry._project_limits(state, self.target, files)

    def parent_records(self, first_board):
        self.session.parent.chmod(0o700)
        parent = Mock(pid=4321)
        parent.poll.return_value = None
        opening = dict(editor='pcbnew',document=str(self.board),pid=parent.pid,development_roots_denied=[])
        entry.write_record(self.session/'opening.json',opening)
        record = dict(schema=entry.worker.SESSION,editor='pcbnew',document=str(self.board),
                      session=self.session.name,saved_sha256=entry.worker.source_pins(self.source))
        if first_board is not None:
            record['origin_sha256'] = first_board[1]
        entry.write_record(self.session/'session.json',record)
        return parent, opening

    def staged_listener(self, basis, origin=None):
        parent, opening = self.parent_records(origin)
        self.enterContext(patch.object(entry.channel,'process_info',return_value=(os.getpid(),(1,2))))
        self.locks = self.enterContext(patch.object(entry,'_pcb_locks',return_value=(1,2)))
        self.launch = self.enterContext(patch.object(entry,'start'))
        self.stage = self.target.parent.with_name('.copperpath-project-A1b2C3d4')
        self.target.parent.rename(self.stage)
        self.idle = entry._pcb_sheet_listener(self.session,self.board,self.source,parent,Mock(),opening,
                                               saved_copy=False,first_board=origin,reviewed_gain=basis)
        self.idle()

    def register(self, number=1, *, held=False, **updates):
        path = self.session/f'copy-inputs-{number}.json'
        ticket = dict(self.ticket,stage=self.stage.name)
        ticket.update(updates)
        entry.write_record(path,ticket)
        self.idle()
        self.idle()
        success = path.with_suffix('.'+entry.worker.digest(path.read_bytes()))
        refusal = path.with_suffix('.held')
        self.assertEqual((success.exists(),refusal.exists()),(not held,held))
        self.assertEqual((refusal if held else success).read_bytes(),b'')
        self.launch.assert_not_called()
        self.assertFalse((self.session/'open-saved-copy.json').exists())

    def test_done_or_finder_recovers_inputs_without_open_or_child_launch(self):
        self.staged_listener(self.reviewed_inputs(self.source))
        self.register()
        self.assertFalse(self.target.parent.exists())
        self.stage.rename(self.target.parent)
        files = self.read()[1]
        self.assertEqual(entry._project_limits(entry.state_root(),self.target,files),self.reviewed_inputs(files))
        self.assertEqual(set(self.ticket['members']), {p.name for p in self.target.parent.iterdir()})

    def test_first_board_registers_before_done_and_requires_current_origin(self):
        origin = self.origin()
        basis = self.first_inputs()
        self.staged_listener(basis, origin)
        self.register()
        self.stage.rename(self.target.parent)
        self.assertEqual(entry._project_limits(entry.state_root(),self.target,self.read()[1]),basis)

    def test_origin_changed_before_save_refuses_registration(self):
        origin = self.origin()
        self.staged_listener(self.first_inputs(),origin)
        origin[0].write_text('changed')
        self.register(held=True)
        self.assertFalse((entry.state_root()/'revision-inputs').exists())

    def test_bad_stage_destination_locks_and_changed_bytes_cannot_authorize_publish(self):
        self.staged_listener(self.reviewed_inputs(self.source))
        with self.assertRaisesRegex(ValueError, 'unfinished save'):
            entry._project_limits(entry.state_root(),self.stage/self.target.name,self.source)
        self.register(held=True,stage='../other')
        self.register(2,held=True,folder=[1,2])
        self.target.parent.mkdir()
        self.register(3,held=True)
        self.target.parent.rmdir()
        self.locks.return_value = (3,4)
        self.register(4,held=True)
        self.locks.return_value = (1,2)
        (self.stage/'Panel.kicad_pro').write_bytes(b'different rules')
        self.register(5,held=True)
        self.assertFalse((entry.state_root()/'revision-inputs').exists())

    def test_interrupted_registration_preserves_source_and_keeps_supervising(self):
        self.staged_listener(self.reviewed_inputs(self.source))
        with patch.object(entry.os,'fsync',side_effect=OSError('interrupted')):
            self.register(held=True)
        self.assertFalse(self.target.parent.exists())
        self.assertEqual(self.board.read_bytes(),self.source[self.board.name])
        # A second, explicit request for exactly the same staged bytes is idempotent.
        self.register(2)

    def listener(self, callback, *, first_board=None, expect_launch=True, reviewed_gain=None):
        parent, opening = self.parent_records(first_board)
        entry.write_record(self.session/'open-saved-copy.json',self.ticket)
        with (patch.object(entry.channel,'process_info',return_value=(os.getpid(),(1,2))),
              patch.object(entry,'_pcb_locks',return_value=(1,2)), patch.object(entry,'start',side_effect=callback) as launch,
              patch.object(entry.threading,'Thread') as thread):
            idle = entry._pcb_sheet_listener(self.session,self.board,self.source,parent,Mock(),opening,
                                             saved_copy=True,first_board=first_board,reviewed_gain=reviewed_gain)
            idle()
            idle()
            thread.assert_called_once()
            thread.call_args.kwargs['target']()
            idle()
            self.assertEqual(launch.call_count, int(expect_launch))
        reply = json.loads((self.session/'open-saved-copy-status.json').read_text())
        self.assertEqual(reply['id'],self.ticket['id'])
        return reply

    def interrupted(self, *, exit_early=False, changed=False, replace_opening=False, live_child=False, swap_session=False):
        # Real receiver and launcher with controlled editor, channel and resource checks.
        launch = entry.start
        state = self.session.parent.parent
        (state/'engineering.lock').touch(mode=0o600)
        events = []
        if live_child:
            # A tiny pipe reader stands in for an editor with an unsaved change.
            # It must be alive when refusal reaches the parent, then exit on its own.
            reader = subprocess.Popen(['/bin/sh', '-c', 'read draft && exit 7'],stdin=subprocess.PIPE)
            self.addCleanup(reader.wait, timeout=5)
            self.addCleanup(reader.stdin.close)

        def child(target, **options):
            with (patch.object(entry, 'verify_startup'), patch.object(entry,'profile',return_value=state/'support'),
                  patch.object(entry.resources,'measure',return_value={'passed':True}),
                  patch.object(entry, '_PcbChannel') as server,
                  patch.object(entry.subprocess,'Popen') as popen):
                def wait(*args, **kwargs):
                    self.assertTrue(server.return_value.__exit__.called)
                    self.assertFalse((recipient/'closed.json').exists())
                    status = json.loads((self.session/'open-saved-copy-status.json').read_bytes())
                    self.assertEqual(status['status'],'refused')
                    if changed:
                        target.write_bytes(b'another edit')
                    if replace_opening:
                        path = recipient/'opening.json'
                        new = recipient/'other'
                        new.write_bytes(path.read_bytes() if replace_opening == 'identical' else b'{}')
                        new.replace(path)
                    if swap_session == 'after':
                        replace_manifest()
                    events.append('exited')
                    if live_child:
                        self.assertIsNone(reader.poll())
                        reader.stdin.write(b'saved\n')
                        reader.stdin.close()
                        return reader.wait(timeout=5)
                    proc.poll.return_value = 7
                    return 7
                proc = popen.return_value
                proc.pid = reader.pid if live_child else 7654
                def replace_manifest():
                    path = recipient/'session.json'
                    new = recipient/'different'
                    new.write_bytes(path.read_bytes())
                    new.replace(path)

                def starting(*args, **kwargs):
                    nonlocal recipient
                    recipient = Path(kwargs['env']['COPPERPATH_NATIVE_SESSION'])
                    if swap_session == 'before':
                        replace_manifest()
                        for ext in ('.kicad_pcb','.kicad_pro'):
                            (target.parent/('~'+target.with_suffix(ext).name+'.lck')).write_text('child')
                    else:
                        (self.session/'closed.json').write_text('{}')
                    return proc
                recipient = None
                popen.side_effect = starting
                if live_child:
                    proc.poll.side_effect = reader.poll
                else:
                    proc.poll.return_value = 7 if exit_early else None
                proc.wait.side_effect = wait
                try:
                    launch(target,**options)
                finally:
                    popen.assert_called_once()
                    proc.terminate.assert_not_called()
                    proc.kill.assert_not_called()
                    server.return_value.__enter__.return_value.serve.assert_not_called()
                    if replace_opening or swap_session:
                        self.assertFalse((recipient/'closed.json').exists())
                    else:
                        close = json.loads((recipient/'closed.json').read_bytes())
                        self.assertEqual(close,dict(editor_exit=7,source_files_preserved=not changed,
                                                   layout_saved=False,handoff_failed=True))
        reply = self.listener(child)
        self.assertEqual(events,['exited'])
        self.assertEqual(reply['status'],'refused')
        self.assertIn('not verified',reply['message'])
        self.assertNotIn(str(self.target),reply['message'])
        self.assertEqual(self.board.read_bytes(),self.source[self.board.name])

    def test_lost_parent_closes_channel_and_preserves_live_editor_until_its_own_exit(self):
        self.interrupted(live_child=True)

    def test_editor_exited_before_lock_acquisition_records_real_status_and_changed_output(self):
        self.interrupted(exit_early=True,changed=True)

    def test_changed_opening_cannot_gain_a_closure_receipt(self):
        self.interrupted(replace_opening=True)

    def test_same_bytes_new_opening_cannot_gain_a_closure_receipt(self):
        self.interrupted(replace_opening='identical')

    def test_replaced_child_manifest_refuses_opening_before_service(self):
        self.interrupted(swap_session='before')

    def test_replaced_child_manifest_cannot_gain_a_closure_receipt(self):
        self.interrupted(swap_session='after')

    def test_confirmed_editor_serves_after_receipt_and_saves_layout_on_clean_exit(self):
        launch = entry.start
        state = self.session.parent.parent
        (state/'engineering.lock').touch(mode=0o600)
        def child(target, **options):
            with (patch.object(entry, 'verify_startup'), patch.object(entry,'profile',return_value=state/'support'),
                  patch.object(entry.resources,'measure',return_value={'passed':True}),
                  patch.object(entry, 'remember_layout', return_value=True) as layout,
                  patch.object(entry, '_PcbChannel') as server,
                  patch.object(entry.subprocess,'Popen') as popen):
                proc = popen.return_value
                proc.pid = 7654
                proc.poll.return_value = None
                def starting(*args, **kwargs):
                    self.assertEqual(kwargs['env']['COPPERPATH_NATIVE_VIEWING_SAVED_COPY'],
                                     self.session.name+self.ticket['id'])
                    for ext in ('.kicad_pcb','.kicad_pro'):
                        (target.parent/('~'+target.with_suffix(ext).name+'.lck')).write_text('child')
                    return proc
                def serve(editor, **kwargs):
                    self.assertIs(editor,proc)
                    status = json.loads((self.session/'open-saved-copy-status.json').read_bytes())
                    self.assertEqual(status['status'],'opened')
                    self.assertFalse((self.session.parent/status['session']/'closed.json').exists())
                    return 0
                popen.side_effect = starting
                link = server.return_value.__enter__.return_value
                link.serve.side_effect = serve
                launch(target,**options)
                link.serve.assert_called_once()
                proc.wait.assert_not_called()
                layout.assert_called_once()
        reply = self.listener(child)
        self.assertEqual(reply['status'],'opened')
        close = json.loads((self.session.parent/reply['session']/'closed.json').read_bytes())
        self.assertEqual(close,dict(editor_exit=0,source_files_preserved=True,layout_saved=True))

    def test_receiver_consumes_one_request_and_confirms_child_after_second_read(self):
        def child(target, *, expected_source, _saved_pcb):
            self.assertEqual(target,self.target)
            self.assertEqual(expected_source[target.name], b'live edited pcb')
            self.assertEqual((_saved_pcb.parent_session,_saved_pcb.parent_folder),(self.session,self.board.parent))
            self.assertIsNone(_saved_pcb.original_sheet_folder)
            _saved_pcb.recheck(False)
            for suffix in ('.kicad_pcb','.kicad_pro'):
                (target.parent/('~'+target.with_suffix(suffix).name+'.lck')).touch()
            _saved_pcb.recheck(True)
            _saved_pcb.opened('b'*32)
        self.assertEqual(self.listener(child),dict(id=self.ticket['id'],status='opened',session='b'*32))

    def test_receiver_reports_failure_if_parent_closes_before_child_appears(self):
        def child(target, *, expected_source, _saved_pcb):
            (self.session/'closed.json').write_text('{}')
            _saved_pcb.recheck(False)
        reply = self.listener(child)
        self.assertEqual(reply['status'],'refused')
        self.assertIn('no longer open',reply['message'])

    def test_busy_child_offers_the_saved_board_without_resending_the_request(self):
        def child(*args, **kwargs):
            raise entry.resources.ReviewHeld(entry.resources.BUSY_CPU)
        reply = self.listener(child)
        self.assertEqual(reply['status'], 'refused')
        self.assertIn('busy', reply['message'])
        self.assertIn('select the saved .kicad_pcb', reply['message'])
        self.assertEqual(self.target.read_bytes(), b'live edited pcb')

    def test_first_board_checks_original_project_at_both_stages(self):
        origin = self.origin()
        def child(target, *, expected_source, _saved_pcb):
            self.assertEqual(_saved_pcb.original_sheet_folder, origin[0].parent)
            _saved_pcb.recheck(False)
            for suffix in ('.kicad_pcb','.kicad_pro'):
                (target.parent/('~'+target.with_suffix(suffix).name+'.lck')).touch()
            _saved_pcb.recheck(True)
            _saved_pcb.opened('b'*32)
        self.assertEqual(self.listener(child,first_board=origin)['status'],'opened')

    def first_inputs(self):
        pins = entry.worker.source_pins(self.source)
        return dict(range_question='gain j7.1 to j9.1 return j7.2 choose r4 2k2,3k9 r1% c3% '
                     'for min 0.57 at 12hz max 0.101 at 1.7khz source 80ohm load 50kohm',
                     reference='R4',value='3k9',sheet=pins['Panel.kicad_sch'],project=pins['Panel.kicad_pro'])

    def test_first_board_reopens_with_the_same_choices_after_launch_is_held(self):
        from experiments import passive_layout as layout
        from experiments.native_editor_v1 import fabrication
        origin = self.origin()
        basis = self.first_inputs()
        def held(target, *, expected_source, _saved_pcb):
            self.assertEqual(_saved_pcb.reviewed_gain, basis)
            raise entry.resources.ReviewHeld('Busy.')
        answer = self.listener(held, first_board=origin, reviewed_gain=basis)
        self.assertEqual(answer['status'],'refused')
        self.assertIn('saved .kicad_pcb',answer['message'])
        files = self.read()[1]
        state = entry.state_root()
        recovered = entry._project_limits(state,self.target,files)
        self.assertEqual(recovered,basis)
        published = entry.worker.source_pins(files)
        self.assertNotEqual(published[self.target.name],entry.worker.source_pins(self.source)[self.board.name])
        display = layout.gain_context(recovered,published)
        self.assertIn('Reviewed choices for R4 · 2k2, 3k9',display['label'])
        packet = json.dumps(display).encode()
        (self.session/'reviewed-gain.json').write_bytes(packet)
        with self.assertRaisesRegex(ValueError,'return pad'):
            fabrication._revision_plan(self.session/'native-jobs'/('a'*32),dict(saved_sha256=published),
                                       (entry.worker.digest(packet),None),lambda:True)
        q = layout.revision_scenario(recovered,published,dict(basis=recovered,question='Return J9.2 525uohm/sq'))
        self.assertEqual(q['allowed_values'],(2200,3900))
        self.assertEqual(q['frequencies'],(12,1700))
        for wrong in (dict(approved=True),dict(value='2k2'),dict(value='5k1'),
                      dict(range_question=basis['range_question'].replace('0.101','0.102')),
                      dict(board=published[self.target.name])):
            with self.assertRaisesRegex(ValueError,'limits'):
                entry._project_limits(state,self.target,files,remember={**basis,**wrong})
        for name in files:
            with self.assertRaisesRegex(ValueError,'limits'):
                entry._project_limits(state,self.target,{**files,name:b'changed'})
        self.assertEqual(entry._project_limits(state,self.target,files),basis)

    def test_first_board_changed_schematic_before_launch_is_refused(self):
        origin = self.origin()
        origin[0].write_bytes(origin[0].read_bytes() + b'\n')
        self.assertEqual(self.listener(None,first_board=origin,expect_launch=False)['status'],'refused')

    def test_first_board_replaced_origin_record_with_same_contents_at_other_source_is_refused(self):
        origin = self.origin()
        other = origin[0].parent.with_name('other')
        other.mkdir()
        for p in origin[0].parent.iterdir():
            (other/p.name).write_bytes(p.read_bytes())
        path = self.session/'footprint-origin.json'
        record = json.loads(path.read_bytes())
        record['sheet'] = str(other/origin[0].name)
        path.write_text(json.dumps(record))
        self.assertEqual(self.listener(None,first_board=origin,expect_launch=False)['status'],'refused')

    def test_first_board_change_to_notice_during_startup_refuses_confirmation(self):
        origin = self.origin()
        def child(target, *, expected_source, _saved_pcb):
            _saved_pcb.recheck(False)
            for suffix in ('.kicad_pcb','.kicad_pro'):
                (target.parent/('~'+target.with_suffix(suffix).name+'.lck')).touch()
            (origin[0].parent/'README.md').write_text('changed notice')
            _saved_pcb.recheck(True)
            self.fail('Changed source notice reached opening confirmation')
        self.assertEqual(self.listener(child,first_board=origin)['status'],'refused')

    @unittest.skipUnless(sys.platform == 'darwin', 'Requires the native macOS sandbox')
    def test_child_policy_denies_writes_to_parent_and_both_projects(self):
        receipt = self.session/'open-saved-copy-status.json'
        reply = dict(id=self.ticket['id'],status='opened',session='b'*32)
        entry.write_record(receipt, reply)
        original_sheet, _ = self.origin()
        blocked = [self.board,self.target,self.target.with_suffix('.kicad_pro'),receipt,self.board.parent/'unexpected',
                   original_sheet,original_sheet.with_suffix('.kicad_pro'),original_sheet.parent/'new-file']
        locks = [self.target.parent/('~'+self.target.with_suffix(suffix).name+'.lck') for suffix in ('.kicad_pcb','.kicad_pro')]
        cmd = entry.sandbox_command(self.target,'pcbnew',self.session.parent/'socket',source_folder=self.board.parent,
                                    parent_session=self.session,protected_folders=(original_sheet.parent,))[:-2]
        script = """
import errno,json,sys
from pathlib import Path
denied, permitted = json.loads(sys.argv[1])
path = Path(denied[3])
assert path.name == 'open-saved-copy-status.json'
assert json.loads(path.read_bytes()) == dict(id='a'*32,status='opened',session='b'*32)
for p in map(Path, denied):
    try:
        p.write_bytes(b'changed')
    except OSError as e:
        assert e.errno in (errno.EACCES, errno.EPERM), (p,e)
    else:
        raise AssertionError(p)
for p in map(Path, permitted):
    p.write_bytes(b'lock')
    p.unlink()
"""
        subprocess.run([*cmd,sys.executable,'-I','-B','-c',script,json.dumps([[str(p) for p in group] for group in (blocked,locks)])],
                       timeout=5,check=True)
        self.assertEqual(self.board.read_bytes(), self.source[self.board.name])
        self.assertEqual(self.target.read_bytes(), b'live edited pcb')
