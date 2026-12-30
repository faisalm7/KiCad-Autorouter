"""The pinned host's native layout belongs to each user's editor, independently of the project."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from experiments.native_editor_v1 import installed_entry as entry


class EditorLayout(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.sessions = self.home/'private'/'sessions'
        self.sessions.mkdir(mode=0o700, parents=True)
        self.session = self.make_session(1)
        support = self.home/'Resources/Validation/KiCad.app/Contents/SharedSupport/template'
        support.mkdir(parents=True)
        for table in ('fp-lib-table', 'sym-lib-table'):
            (support/table).write_text('('+table+')')
        contents = patch.object(entry, 'CONTENTS', self.home)
        contents.start()
        self.addCleanup(contents.stop)

    def make_session(self, number):
        path = self.sessions/format(number,'032x')
        path.mkdir(mode=0o700)
        return path

    def test_switch_requires_the_exact_context_even_for_a_valid_alternate_pin(self):
        context = dict(draft='Compare pad U8.9', history=[], requirements={})
        raw = json.dumps(context).encode()
        packet = self.session/'board-context.json'
        packet.write_bytes(raw)
        ticket = self.session/'open-saved-pcb'
        ticket.write_bytes(entry.worker.digest(raw).encode())
        self.assertEqual(entry._board_conversation(self.session), context)
        packet.write_bytes(raw.replace(b'U8.9', b'U8.7'))
        with self.assertRaisesRegex(ValueError, 'conversation changed'):
            entry._board_conversation(self.session)
        packet.write_bytes(raw)
        ticket.write_bytes(b'open saved PCB')
        with self.assertRaisesRegex(ValueError, 'conversation changed'):
            entry._board_conversation(self.session)

    def closed_profile(self, number, role='pcbnew', exit_code=0, preserved=True):
        session = self.make_session(number)
        config = session/'config/10.0'
        config.mkdir(parents=True)
        entry.write_record(session/'session.json', dict(schema=entry.worker.SESSION,session=session.name,editor=role))
        entry.write_record(session/'closed.json', dict(editor_exit=exit_code,source_files_preserved=preserved))
        old = ('layout2|name=DrawFrame;dir=5|name=LayersManager;dir=2;layer=4|'
               'name=CopperpathNative;dir=4;layer=1|dock_size(4,1,0)=272|')
        native = dict(window=dict(size_x=1040, size_y=704, perspective=old, mru_path='/private/board'),
                      aui=dict(show_properties=True, right_panel_width=244, hidden_file='/private/note'),
                      design_rules=dict(board_clearance=999))
        entry.write_record(config/(role+'.json'), native)
        return config/(role+'.json'), native

    def test_normal_restart_keeps_hidden_or_resized_layout_and_other_panels_in_its_role(self):
        old, original = self.closed_profile(2)
        self.closed_profile(3, 'eeschema')
        self.closed_profile(4, exit_code=1)
        self.closed_profile(5, preserved=False)
        entry.profile(self.session, 'pcbnew')
        profile = self.session/'config/10.0/pcbnew.json'
        settings = json.loads(profile.read_bytes())
        self.assertEqual(settings['window']['perspective'], original['window']['perspective'])
        self.assertEqual(settings['aui']['right_panel_width'], 244)
        self.assertTrue(settings['aui']['show_properties'])
        self.assertEqual(json.loads(old.read_bytes()), original)
        chosen = ('layout2|name=DrawFrame;dir=5|name=LayersManager;dir=2;layer=4|'
                  'name=CopperpathConversation;state=2;dir=2;layer=1;bestw=314|')
        settings['window'].update(perspective=chosen, size_x=1200, mru_path='/private/another')
        settings['moved_component'] = 'U2'
        settings['aui']['show_properties'] = False
        profile.write_text(json.dumps(settings))
        entry.remember_layout(self.session, 'pcbnew')
        pref = entry.layout_path(self.session, 'pcbnew')
        self.assertEqual(pref.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('/private', pref.read_text())
        self.assertNotIn('moved_component', pref.read_text())
        self.assertFalse(entry.layout_path(self.session, 'eeschema').exists())
        reopened = self.make_session(6)
        entry.profile(reopened, 'pcbnew')
        next_config = json.loads((reopened/'config/10.0/pcbnew.json').read_bytes())
        self.assertEqual(next_config['window']['perspective'], chosen)
        self.assertEqual(next_config['window']['size_x'], 1200)
        self.assertFalse(next_config['aui']['show_properties'])

    def test_controlled_walkthrough_cannot_replace_or_seed_the_ordinary_layout(self):
        saved, _ = self.closed_profile(2)
        trial, _ = self.closed_profile(3)
        ordinary_session, controlled_session = saved.parents[2], trial.parents[2]
        (controlled_session/'controlled-replies.json').write_text('[]')
        config = json.loads(trial.read_bytes())
        config['window']['size_x'] = 800
        trial.write_text(json.dumps(config))
        self.assertEqual(entry.previous_layout(self.session, 'pcbnew')['window']['size_x'], 1040)
        self.assertTrue(entry.remember_layout(ordinary_session, 'pcbnew'))
        pref = entry.layout_path(ordinary_session, 'pcbnew')
        before = pref.read_bytes()
        self.assertFalse(entry.remember_layout(controlled_session, 'pcbnew', controlled=True))
        self.assertEqual(pref.read_bytes(), before)

    def test_redirected_or_unreadable_preference_remains_intact(self):
        old, _ = self.closed_profile(2)
        original = old.read_bytes()
        pref = entry.layout_path(self.session, 'pcbnew')
        pref.symlink_to(old)
        self.assertEqual(entry.previous_layout(self.session, 'pcbnew'), {})
        with self.assertRaises(ValueError):
            entry.remember_layout(self.session, 'pcbnew')
        self.assertEqual(old.read_bytes(), original)
        pref.unlink()
        pref.write_text('{"window":{"perspective":"layout2|name=DrawFrame;dir=5|dock_size(x)=5|"}}')
        self.assertEqual(entry.previous_layout(self.session, 'pcbnew'), {})
        with self.assertRaisesRegex(ValueError, 'dock size'):
            entry.remember_layout(self.session, 'pcbnew')
        self.assertIn('dock_size(x)', pref.read_text())


if __name__ == '__main__':
    unittest.main()
