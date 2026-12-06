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
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.board = root/'original'/'Panel.kicad_pcb'
        self.target = root/'output'/'Panel'/'Panel.kicad_pcb'
        self.session = root/'state'/'sessions'/('c'*32)
        self.session.mkdir(parents=True)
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

    def listener(self, callback, *, first_board=None, expect_launch=True):
        self.session.chmod(0o700)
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
        entry.write_record(self.session/'open-saved-copy.json',self.ticket)
        with (patch.object(entry.channel,'process_info',return_value=(os.getpid(),(1,2))),
              patch.object(entry,'_pcb_locks',return_value=(1,2)), patch.object(entry,'start',side_effect=callback) as launch,
              patch.object(entry.threading,'Thread') as thread):
            idle = entry._pcb_sheet_listener(self.session,self.board,self.source,parent,Mock(),opening,
                                             saved_copy=True,first_board=first_board)
            idle()
            idle()
            thread.assert_called_once()
            thread.call_args.kwargs['target']()
            idle()
            self.assertEqual(launch.call_count, int(expect_launch))
        reply = json.loads((self.session/'open-saved-copy-status.json').read_text())
        self.assertEqual(reply['id'],self.ticket['id'])
        return reply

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
        receipt = self.session/'parent-receipt.json'
        receipt.write_text('preserved')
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
