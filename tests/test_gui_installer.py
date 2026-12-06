"""Portable preparation/launch seams; no real KiCad/GUI is launched here."""
import hashlib
import json
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import plistlib
import shlex
import tempfile
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import install_gui as g


class GuiInstallerTests(unittest.TestCase):
    def test_actual_cli_refusal_is_a_nonzero_exit(self):
        result = subprocess.run([sys.executable, '-B', str(Path(g.__file__)), '--launch', 'not-install.json'],
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b'Launcher refused:', result.stderr)

    def test_finder_refusal_displays_only_literal_startup_details(self):
        details = 'Prepared launcher identity differs. "Invalid" \\ sample'
        with patch.object(g.subprocess, 'run', return_value=Mock(returncode=0)) as alert, \
                patch.object(g, 'launch', side_effect=ValueError(details)) as launch, \
                patch.object(g.sys, 'argv', ['install_gui', '--open-saved-finder', 'test-install.json']), \
                redirect_stderr(io.StringIO()) as diagnostic:
            self.assertEqual(g.main(), g.FINDER_REFUSAL_SHOWN)
        launch.assert_called_once_with('test-install.json', direct=True)
        args = alert.call_args.args[0]
        self.assertEqual(args[:2], ['/usr/bin/osascript', '-e'])
        self.assertEqual(args[3], '--')
        self.assertNotIn(details, args[2])
        self.assertIn(details, args[4])
        self.assertIn('fresh copy from the verified artifact', args[4])
        self.assertIn(details, diagnostic.getvalue())

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.checkout = self.root / "checkout with spaces ' $(literal)"; self.checkout.mkdir()
        for relative in ('autorouter/gui.py', 'scripts/install_gui.py', 'scripts/prepare_gui_plugin.py', '.venv/bin/python'):
            path = self.checkout / relative; path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('# owned test input\n'); path.chmod(0o700)
        self.apps = self.root / 'Existing KiCad'; self.apps.mkdir()
        self.manager = self.apps / 'kicad'; self.manager.write_bytes(b'owned manager fixture'); self.manager.chmod(0o700)
        for change in (patch.object(g.c, 'ROOT', self.checkout), patch.object(g.c, 'PYTHON', Path('/bin/sh')),
                       patch.object(g.c, 'CLI', self.apps / 'kicad-cli'),
                       patch.object(g.p, 'tool_manifest', return_value={'git_head': 'owned', 'files': {}}),
                       patch.object(g, 'require_closed_kicad')):
            change.start(); self.addCleanup(change.stop)
        self.output = self.root / 'local launcher'

    def prepare(self):
        return g.prepare(self.output)

    def rewrite(self, mutate):
        path = self.output / 'install.json'; record = json.loads(path.read_text()); mutate(record)
        path.write_text(json.dumps(record))

    def test_fresh_owned_layout_quoted_command_and_isolated_initial_config(self):
        record = self.prepare()
        self.assertFalse(record['installed_globally']); self.assertFalse(record['standalone'])
        self.assertEqual(set(record['immutable_files']), g.IMMUTABLE_FILES)
        launcher = self.output / 'Launch Autorouter.command'
        self.assertTrue(os.access(launcher, os.X_OK))
        command = shlex.split(launcher.read_text().splitlines()[-1])
        self.assertEqual(command, ['exec', str(self.checkout / '.venv/bin/python'), '-B',
            str(self.checkout / 'scripts/install_gui.py'), '--launch', str(self.output / 'install.json')])
        common = json.loads((self.output / 'config/10.0/kicad_common.json').read_text())
        self.assertTrue(common['api']['enable_server']); self.assertFalse(common['system']['enable_sentry_reporting'])
        manager = json.loads((self.output / 'config/10.0/kicad.json').read_text())
        self.assertFalse(manager['system']['check_for_kicad_updates']); self.assertFalse(manager['pcm']['check_for_updates'])
        self.assertTrue((self.output / g.PLUGIN / 'plugin.json').is_file())
        pcm = self.output / g.PCM_ROOT
        self.assertTrue((pcm / 'plugins').is_dir())
        self.assertEqual(record['third_party_home'], str(pcm))
        self.assertEqual(record['launch_isolation_policy'], g.PCM_ISOLATION_POLICY)
        self.assertEqual(record['third_party_identity'], dict(device=pcm.stat().st_dev, inode=pcm.stat().st_ino))

    def test_existing_or_symlink_destination_never_overwrites(self):
        self.prepare(); initial = (self.output / 'install.json').read_bytes()
        with self.assertRaises(ValueError): self.prepare()
        self.assertEqual((self.output / 'install.json').read_bytes(), initial)
        alias = self.root / 'alias'; alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(Exception): g.prepare(alias / 'new')
        self.assertFalse((self.root / 'new').exists())

    def test_launch_checks_and_passes_exact_scoped_environment_without_child(self):
        self.prepare()
        # Config is intentionally user-editable after first launch, not restored.
        (self.output / 'config/10.0/kicad.json').write_text('{"owned_user_change":true}')
        with patch.dict(os.environ, dict(KICAD_API_TOKEN='private', KICAD_API_SOCKET='private',
                PYTHONPATH='bad', PYTHONHOME='bad', KICAD10_3RD_PARTY=str(self.root/'personal PCM'))), patch.object(g.os, 'chdir') as cwd, patch.object(g.os, 'execve') as execute:
            g.launch(self.output / 'install.json')
        cwd.assert_called_once_with(self.checkout)
        executable, argv, env = execute.call_args.args
        self.assertEqual(executable, self.manager); self.assertEqual(argv, [str(self.manager)])
        for key, folder in [('KICAD_CONFIG_HOME','config'), ('KICAD_DOCUMENTS_HOME','documents'), ('KICAD_CACHE_HOME','cache')]:
            self.assertEqual(env[key], str(self.output / folder))
        self.assertEqual(env['KICAD10_3RD_PARTY'], str(self.output / g.PCM_ROOT))
        self.assertEqual(env.get('HOME'), os.environ.get('HOME'))
        for key in ('KICAD_API_TOKEN', 'KICAD_API_SOCKET', 'PYTHONPATH', 'PYTHONHOME'): self.assertNotIn(key, env)

    def test_changed_manager_plugin_or_dropped_population_refuses_before_exec(self):
        self.prepare()
        targets = [self.manager, self.output / g.PLUGIN / 'launch-autorouter']
        for target in targets:
            with self.subTest(target=target), patch.object(g.os, 'execve') as execute:
                before = target.read_bytes(); target.write_bytes(b'changed')
                with self.assertRaises(ValueError): g.launch(self.output / 'install.json')
                execute.assert_not_called(); target.write_bytes(before)
        self.rewrite(lambda record: record['immutable_files'].pop(g.PLUGIN + 'launch-autorouter'))
        with patch.object(g.os, 'execve') as execute:
            with self.assertRaises(ValueError): g.launch(self.output / 'install.json')
            execute.assert_not_called()

    def test_direct_launcher_uses_the_same_pins_without_starting_kicad(self):
        self.prepare()
        launcher = self.output / 'Open Saved Project.command'
        self.assertTrue(os.access(launcher, os.X_OK))
        self.assertEqual(shlex.split(launcher.read_text().splitlines()[-1])[-2:],
                         ['--open-saved', str(self.output / 'install.json')])
        with patch.object(g, 'require_closed_kicad') as closed, patch.object(g.os, 'chdir'), patch.object(g.os, 'execve') as execute:
            g.launch(self.output / 'install.json', direct=True)
        closed.assert_not_called()
        executable, argv, _ = execute.call_args.args
        self.assertEqual(executable, g.c.PYTHON)
        self.assertEqual(argv, [str(executable), '-B', '-m', 'autorouter.gui', '--workspace',
                                '--workspace-launcher', str(self.output / 'install.json')])
        launcher.write_text('changed fixture')
        with patch.object(g.os, 'execve') as execute, self.assertRaisesRegex(ValueError, 'file changed'):
            g.launch(self.output / 'install.json', direct=True)
        execute.assert_not_called()

    def test_new_project_handoff_uses_native_manager_and_existing_isolation(self):
        self.prepare()
        manifest = self.output / 'install.json'
        with patch.object(g, 'require_closed_kicad') as closed:
            argv, env = g.prepare_new_project_manager(manifest)
        closed.assert_called_once_with()
        self.assertEqual(argv, [str(self.manager), '--new'])
        self.assertEqual(env['KICAD_CONFIG_HOME'], str(self.output / 'config'))
        self.assertEqual(env['KICAD10_3RD_PARTY'], str(self.output / g.PCM_ROOT))
        with patch.object(g, 'require_closed_kicad', side_effect=ValueError('An editor is open')), \
                patch.object(g, 'read_manifest') as read, self.assertRaisesRegex(ValueError, 'editor is open'):
            g.prepare_new_project_manager(manifest)
        read.assert_not_called()

    def test_finder_launcher_reuses_pinned_entry_and_binds_bundle_files(self):
        record = self.prepare()
        executable = self.output / g.APP_EXECUTABLE
        info = self.output / g.APP_INFO
        self.assertTrue(os.access(executable, os.X_OK))
        self.assertEqual(plistlib.loads(info.read_bytes())['CFBundleExecutable'], executable.name)
        invocation = shlex.split(executable.read_text().splitlines()[2])
        self.assertEqual(invocation, [str(self.checkout / '.venv/bin/python'), '-B',
            str(self.checkout / 'scripts/install_gui.py'), '--open-saved-finder', str(self.output / 'install.json')])
        for name in (g.APP_EXECUTABLE, g.APP_INFO, g.APP_ICON):
            self.assertEqual(record['immutable_files'][name], g.digest(self.output / name))
        info.write_bytes(b'changed')
        with patch.object(g.os, 'execve') as execute, self.assertRaisesRegex(ValueError, 'file changed'):
            g.launch(self.output / 'install.json', direct=True)
        execute.assert_not_called()

    def test_named_app_binds_local_executable_before_opening_the_same_workspace(self):
        from autorouter import gui

        with patch.object(g, 'compile_saved_app', side_effect=lambda executable, _: executable.write_bytes(b'fixture')):
            record = g.prepare(self.output, named_workspace=True)
        manifest = self.output / 'install.json'
        binary = self.output / g.APP_EXECUTABLE
        self.assertEqual(record['saved_app_host'], g.EMBEDDED_APP_HOST)
        self.assertEqual(record['saved_copy_protocol'], 'copperpath.review-saved-copy/1')
        self.assertEqual(record['native_copy_offer'], 'copperpath.routing-copy/1')
        self.assertEqual(record['immutable_files'][g.APP_EXECUTABLE], g.digest(binary))
        bundle = plistlib.loads((self.output / g.APP_INFO).read_bytes())
        self.assertEqual(bundle['CFBundleDisplayName'], 'Copperpath')
        self.assertNotIn('LSUIElement', bundle)
        host = SimpleNamespace(executable=str(binary), flags=SimpleNamespace(isolated=True))
        with patch.object(g, 'sys', host), patch.object(g.os, 'chdir') as cwd, \
                patch.object(g.os, 'execve') as execute, patch.object(gui, 'main', return_value=0) as open_workspace, \
                patch.dict(os.environ, KICAD_API_TOKEN='fixture', PYTHONHOME='fixture'):
            host.executable = str(self.root / 'moved app')
            with self.assertRaisesRegex(ValueError, 'original launcher folder'):
                g.launch(manifest, direct=True, embedded=True)
            cwd.assert_not_called(); open_workspace.assert_not_called()
            host.executable = str(binary)
            self.assertEqual(g.launch(manifest, direct=True, embedded=True), 0)
            self.assertEqual(open_workspace.call_args.args, (['--workspace', '--workspace-launcher', str(manifest)],))
            self.assertTrue(callable(open_workspace.call_args.kwargs['native_copy_offer']))
            self.assertNotIn('KICAD_API_TOKEN', os.environ)
            self.assertNotIn('PYTHONHOME', os.environ)
            self.assertEqual(os.environ['KICAD10_3RD_PARTY'], record['third_party_home'])
            execute.assert_not_called()
            open_workspace.side_effect = SystemExit('Pinned wx is unavailable.')
            with self.assertRaisesRegex(ValueError, 'Pinned wx is unavailable'):
                g.launch(manifest, direct=True, embedded=True)

    def test_source_or_home_escape_refuses_before_exec(self):
        self.prepare()
        for key in ('checkout', 'config_home', 'documents_home', 'cache_home', 'third_party_home'):
            with self.subTest(key=key), patch.object(g.os, 'execve') as execute:
                path = self.output / 'install.json'; before = path.read_bytes()
                self.rewrite(lambda record: record.update({key: str(self.root)}))
                with self.assertRaises(ValueError): g.launch(path)
                execute.assert_not_called(); path.write_bytes(before)
        with patch.object(g.p, 'tool_manifest', return_value={'git_head':'changed'}), patch.object(g.os, 'execve') as execute:
            with self.assertRaises(ValueError): g.launch(self.output / 'install.json')
            execute.assert_not_called()


    def test_preexisting_live_config_file_directory_and_hardlink_aliases_refuse(self):
        self.prepare()
        outside = self.root / 'outside'; outside.mkdir()
        external = outside / 'global.json'; external.write_bytes(b'owned outside fixture')
        folder = self.output / 'config/10.0'
        backup = folder.with_name('10.0-retained'); folder.rename(backup)
        folder.symlink_to(outside, target_is_directory=True)
        with patch.object(g.os, 'execve') as execute:
            with self.assertRaises(Exception): g.launch(self.output / 'install.json')
            execute.assert_not_called()
        folder.unlink(); backup.rename(folder)
        target = folder / 'kicad_common.json'; original = target.read_bytes(); target.unlink()
        for alias in ('symlink','hardlink'):
            with self.subTest(alias=alias), patch.object(g.os, 'execve') as execute:
                if alias == 'symlink': target.symlink_to(external)
                else: os.link(external,target)
                with self.assertRaises(Exception): g.launch(self.output / 'install.json')
                execute.assert_not_called(); target.unlink()
        target.write_bytes(original)
        self.assertEqual(external.read_bytes(),b'owned outside fixture')

    def test_PCM_policy_identity_and_old_launcher_metadata_refuse_without_migration(self):
        self.prepare(); manifest = self.output/'install.json'; before = manifest.read_bytes()
        faults = ({'launch_isolation_policy':'unknown'}, {'third_party_identity':None},
                  {'third_party_identity':{'device':True,'inode':1}},
                  {'third_party_identity':{'device':0,'inode':0}},
                  {'third_party_identity':{'device':0,'inode':1,'extra':2}})
        for fault in faults:
            manifest.write_bytes(before); self.rewrite(lambda record: record.update(fault))
            with self.subTest(fault=fault), patch.object(g.os,'execve') as execute:
                with self.assertRaises(ValueError): g.launch(manifest)
                execute.assert_not_called()
        for field in ('launch_isolation_policy','third_party_home','third_party_identity'):
            manifest.write_bytes(before); self.rewrite(lambda record: record.pop(field))
            changed = manifest.read_bytes()
            with self.subTest(missing=field), patch.object(g.os,'execve') as execute:
                with self.assertRaises(ValueError): g.launch(manifest)
                execute.assert_not_called(); self.assertEqual(manifest.read_bytes(),changed)

    def test_PCM_root_symlink_and_same_path_replacement_refuse(self):
        self.prepare(); pcm = self.output/g.PCM_ROOT; retained = pcm.with_name('retained-pcm')
        pcm.rename(retained); external = self.root/'owned external PCM'; external.mkdir()
        pcm.symlink_to(external, target_is_directory=True)
        with patch.object(g.os,'execve') as execute:
            with self.assertRaises(Exception): g.launch(self.output/'install.json')
            execute.assert_not_called()
        pcm.unlink(); pcm.mkdir(); (pcm/'plugins').mkdir()
        with patch.object(g.os,'execve') as execute:
            with self.assertRaisesRegex(ValueError,'directory replaced'): g.launch(self.output/'install.json')
            execute.assert_not_called()
        self.assertEqual(list(external.iterdir()),[])

    def test_PCM_nested_aliases_are_checked_within_existing_documents_bound(self):
        self.prepare(); plugins = self.output/g.PCM_ROOT/'plugins'
        external = self.root/'owned-external.py'; external.write_bytes(b'untouched')
        target = plugins/'owned-plugin.py'
        for mode in ('symlink','hardlink'):
            if mode == 'symlink': target.symlink_to(external)
            else: os.link(external,target)
            with self.subTest(mode=mode), patch.object(g.os,'execve') as execute:
                with self.assertRaises(Exception): g.launch(self.output/'install.json')
                execute.assert_not_called()
            target.unlink()
        self.assertEqual(external.read_bytes(),b'untouched')
        with patch.object(g.pc,'inventory',wraps=g.pc.inventory) as inventory, patch.object(g.os,'chdir'), patch.object(g.os,'execve'):
            g.launch(self.output/'install.json')
        self.assertEqual([call.args[0] for call in inventory.call_args_list],
                         [self.output/name for name in ('config','documents','cache')])
        for call in inventory.call_args_list:
            self.assertEqual(call.kwargs,dict(max_bytes=512*1024**2,max_files=10000,max_entries=20000))

    def test_PCM_replacement_during_pre_exec_checks_refuses(self):
        self.prepare(); pcm = self.output/g.PCM_ROOT
        def replace():
            pcm.rename(pcm.with_name('retained-pcm'))
            pcm.mkdir(); (pcm/'plugins').mkdir()
        with patch.object(g,'require_closed_kicad',side_effect=replace), patch.object(g.os,'execve') as execute:
            with self.assertRaisesRegex(ValueError,'directory replaced'): g.launch(self.output/'install.json')
            execute.assert_not_called()

    def test_changed_installer_source_pin_refuses_without_rewriting_manifest(self):
        self.prepare(); manifest = self.output/'install.json'; before = manifest.read_bytes()
        (self.checkout/'scripts/install_gui.py').write_text('# intentional new source\n')
        with patch.object(g.os,'execve') as execute:
            with self.assertRaisesRegex(ValueError,'Checkout or pinned tools changed'): g.launch(manifest)
            execute.assert_not_called()
        self.assertEqual(manifest.read_bytes(),before)


class InstancePreconditionTests(unittest.TestCase):
    def test_closed_existing_error_and_malformed_results(self):
        from types import SimpleNamespace
        for code, data, allowed in [(1,b'',True),(0,b'123\n456\n',False),(2,b'',False),(0,b'not-a-pid',False),(1,b'123',False)]:
            with self.subTest(code=code,data=data), patch.object(g.subprocess,'run',return_value=SimpleNamespace(returncode=code,stdout=data,stderr=b'')) as run:
                if allowed: g.require_closed_kicad()
                else:
                    with self.assertRaises(ValueError): g.require_closed_kicad()
                self.assertEqual(run.call_args.kwargs['timeout'],3)
                self.assertFalse(run.call_args.kwargs['check'])
        with patch.object(g.subprocess,'run',side_effect=g.subprocess.TimeoutExpired('owned',3)):
            with self.assertRaises(ValueError): g.require_closed_kicad()


class SavedCopyReceiverTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.folder = self.root / 'separate copy'
        self.folder.mkdir()
        self.project = self.folder / 'Réseau board.kicad_pro'
        self.board = self.project.with_suffix('.kicad_pcb')
        self.files = {
            self.project.name: b'{"meta":{"version":3}}',
            self.board.name: b'(kicad_pcb (version 20260206) (generator "pcbnew"))',
            self.project.with_suffix('.kicad_sch').name: b'(kicad_sch (version 20260306) (generator "eeschema"))',
            self.project.with_suffix('.kicad_prl').name: b'{"meta":{"version":3}}',
            self.project.with_suffix('.kicad_dru').name: b'(version 1)',
            'LICENSE.txt': b'Owned input', 'README': b'Original project notice',
        }
        for name, data in self.files.items():
            (self.folder / name).write_bytes(data)
        # Reproduce the native std::map / JSON encoding independently, including a UTF-8 basename.
        pairs = [b'"' + name.encode() + b'":"' + hashlib.sha256(value).hexdigest().encode() + b'"'
                 for name, value in sorted(self.files.items())]
        self.digest = hashlib.sha256(b'{' + b','.join(pairs) + b'}').hexdigest()

    def guard(self):
        return g.saved_copy_guard(str(self.project), self.digest)

    def test_existing_owned_kicad_project_opens_as_a_separate_copy(self):
        from autorouter import live_move
        saved = self.root / live_move.EXAMPLE_NAME
        saved.mkdir()
        hashes = {}
        for name in live_move.EXAMPLE_FILES:
            raw = (live_move.example_source() / name).read_bytes()
            (saved / name).write_bytes(raw)
            hashes[name] = hashlib.sha256(raw).hexdigest()
        pin = hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        project = saved / (live_move.EXAMPLE_NAME + '.kicad_pro')
        guard = g.saved_copy_guard(str(project), pin)
        self.assertIsNone(guard.check(project.with_suffix('.kicad_pcb')))

    def test_genuine_flat_copy_binds_the_exact_address_and_all_published_bytes(self):
        guard = self.guard()
        self.assertEqual(guard.board, self.board)
        self.assertIsNone(guard.check(self.board))
        self.assertIsNone(guard.verify_task)
        peer = self.root / 'another copy'
        peer.mkdir()
        for name, data in self.files.items():
            (peer / name).write_bytes(data)
        with self.assertRaisesRegex(ValueError, 'bound source'):
            guard.check(peer / self.board.name)
        for name in self.files:
            with self.subTest(member=name):
                (self.folder / name).write_bytes(self.files[name] + b' ')
                with self.assertRaisesRegex(ValueError, 'changed'):
                    self.guard()
                with self.assertRaisesRegex(ValueError, 'changed'):
                    guard.check(self.board)
                (self.folder / name).write_bytes(self.files[name])
        self.assertIsNone(self.guard().check(self.board))

    def test_unpublished_members_and_lock_refuse_even_with_a_new_digest(self):
        for name in ('fp-lib-table', '.DS_Store', '~' + self.board.name + '.lck', 'Another.kicad_sch'):
            with self.subTest(extra=name):
                p = self.folder / name
                p.write_bytes(b'added')
                files = {n:hashlib.sha256(v).hexdigest() for n,v in {**self.files, name:b'added'}.items()}
                changed = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
                with self.assertRaisesRegex(ValueError, 'entry or editor lock'):
                    g.saved_copy_guard(str(self.project), changed)
                p.unlink()
        (self.folder / 'project.pretty').mkdir()
        with self.assertRaisesRegex(ValueError, 'entry or editor lock'):
            self.guard()

    def test_missing_linked_and_oversize_members_refuse(self):
        sibling = self.root / 'board bytes'
        self.board.rename(sibling)
        with self.assertRaisesRegex(ValueError, 'complete PCB'):
            self.guard()
        self.board.symlink_to(sibling)
        with self.assertRaisesRegex(ValueError, 'ordinary files'):
            self.guard()
        self.board.unlink()
        os.link(sibling, self.board)
        with self.assertRaises(ValueError):
            self.guard()
        self.board.unlink()
        self.board.write_bytes(b'B' * (g.COPY_MEMBER_LIMIT + 1))
        with self.assertRaises(ValueError):
            self.guard()

    def test_path_and_digest_syntax_and_linked_parent(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.folder, target_is_directory=True)
        for path in (self.project.name, str(self.board), str(alias / self.project.name),
                     str(self.folder) + '/./' + self.project.name):
            with self.subTest(path=path), self.assertRaises(ValueError):
                g.saved_copy_guard(path, self.digest)
        for value in (self.digest.upper(), self.digest[:-1], '0' * 64, 'g' * 64, self.digest + '\n'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                g.saved_copy_guard(str(self.project), value)

    def test_only_verified_named_workspace_opens_the_guarded_routing_window(self):
        from autorouter import gui
        root = self.root / 'receiver'
        manifest = root / 'install.json'
        record = {'manager':'/fixture/manager', 'saved_app_host':g.EMBEDDED_APP_HOST,
                  'saved_copy_protocol':g.SAVED_COPY_PROTOCOL}
        host = SimpleNamespace(executable=str(root / g.APP_EXECUTABLE), flags=SimpleNamespace(isolated=True))
        args = (str(self.project), self.digest)
        with patch.object(g, 'launch_material', return_value=(record, root, os.environ.copy())) as checked, \
                patch.object(g, 'check_third_party_home'), patch.object(g, 'sys', host), patch.object(g.os, 'chdir'), \
                patch.object(gui, 'main', return_value=0) as opened:
            with self.assertRaises(ValueError):
                g.launch(manifest, direct=True, saved_copy=args)
            opened.assert_not_called()
            self.assertEqual(g.launch(manifest, direct=True, embedded=True, saved_copy=args), 0)
            checked.assert_called_with(manifest)
            argv, = opened.call_args.args
            self.assertEqual(argv, ['--board', str(self.board)])
            self.assertTrue(opened.call_args.kwargs['review_saved_copy'])
            guard = opened.call_args.kwargs['source_guard']
            self.assertIsNone(guard.check(self.board))
            opened.reset_mock()
            del record['saved_copy_protocol']
            with self.assertRaisesRegex(ValueError, 'prepared routing workspace'):
                g.launch(manifest, direct=True, embedded=True, saved_copy=args)
            opened.assert_not_called()

    def test_reserved_sender_arguments_reach_only_the_embedded_entry(self):
        args = ['--review-saved-copy', str(self.project), self.digest]
        with patch.object(sys, 'argv', ['workspace', '--open-saved-embedded', '/verified/install.json', *args]), \
                patch.object(g, 'launch', return_value=0) as launch:
            self.assertEqual(g.main(), 0)
            launch.assert_called_once_with('/verified/install.json', direct=True, embedded=True, saved_copy=args[1:])
        with patch.object(sys, 'argv', ['workspace', '--open-saved', '/verified/install.json', *args]), \
                patch.object(g, 'launch') as launch, redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                g.main()
            launch.assert_not_called()

    def offer_files(self):
        state, cache = self.root / 'native state', self.root / 'routing cache'
        for folder in (state, cache):
            folder.mkdir(mode=0o700)
        return state / 'routing-copy.json', cache

    def publish_offer(self, target, identifier='1' * 32):
        row = dict(schema='copperpath.routing-copy/1', project=str(self.project), files_sha256=self.digest, id=identifier)
        new = target.with_suffix('.new')
        with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as out:
            out.write(json.dumps(row).encode())
        os.replace(new, target)

    def test_finder_choice_names_the_project_and_checks_it_only_after_consent(self):
        target, cache = self.offer_files()
        self.assertEqual(g.native_routing_offer(None, target, cache), (None, ''))
        self.assertEqual(list(cache.iterdir()), [])
        self.publish_offer(target)
        dialog = Mock()
        wx = SimpleNamespace(YES_NO=1, NO_DEFAULT=2, ICON_QUESTION=4, ID_YES=5, MessageDialog=Mock(return_value=dialog))
        dialog.ShowModal.return_value = wx.ID_YES
        guard, note = g.native_routing_offer(wx, target, cache)
        self.assertEqual(note, '')
        self.assertIsNone(guard.check(self.board))
        dialog.SetYesNoLabels.assert_called_once_with('Review ' + self.project.stem, 'Continue to workspace')
        self.assertEqual(wx.MessageDialog.call_args.args[2], 'Saved routing copy')
        self.assertIn(str(self.project), wx.MessageDialog.call_args.args[1])
        dialog.Destroy.assert_called_once()
        self.assertEqual(g.native_routing_offer(wx, target, cache), (None, ''))
        self.assertEqual(dialog.ShowModal.call_count, 1)
        self.publish_offer(target, '2' * 32)
        dialog.ShowModal.return_value = 0
        with patch.object(g, 'saved_copy_guard') as checked:
            self.assertEqual(g.native_routing_offer(wx, target, cache), (None, ''))
            self.assertEqual(g.native_routing_offer(wx, target, cache), (None, ''))
            checked.assert_not_called()
        self.assertEqual(dialog.ShowModal.call_count, 2)
        self.assertTrue(all(p.stat().st_mode & 0o077 == 0 and p.stat().st_size == 65 for p in cache.iterdir()))

    def test_receipt_replaced_while_choosing_and_stale_saved_file_keep_ordinary_workspace(self):
        target, cache = self.offer_files()
        self.publish_offer(target)
        def replace_while_open(_wx, _project):
            self.publish_offer(target, '2' * 32)
            return True
        with patch.object(g, '_ask_about_copy', side_effect=replace_while_open), patch.object(g, 'saved_copy_guard') as checked:
            guard, note = g.native_routing_offer(None, target, cache)
            self.assertIsNone(guard)
            self.assertIn('changed its offer', note)
            checked.assert_not_called()
        self.board.write_bytes(b'changed after saving')
        with patch.object(g, '_ask_about_copy', return_value=True) as ask:
            guard, note = g.native_routing_offer(None, target, cache)
            self.assertIsNone(guard)
            self.assertIn('files changed', note)
            self.assertEqual(g.native_routing_offer(None, target, cache), (None, ''))
            ask.assert_called_once()

    def test_invalid_and_linked_or_nonprivate_offer_is_never_adopted(self):
        target, cache = self.offer_files()
        self.publish_offer(target)
        target.write_bytes(b'{"id":"bad","id":"duplicate"}')
        with patch.object(g, '_ask_about_copy') as ask, patch.object(g, 'saved_copy_guard') as checked:
            guard, note = g.native_routing_offer(None, target, cache)
            self.assertIsNone(guard)
            self.assertIn('incomplete', note)
            self.assertEqual(g.native_routing_offer(None, target, cache), (None, ''))
            self.publish_offer(target)
            target.chmod(0o644)
            self.assertIn('private', g.native_routing_offer(None, target, cache)[1])
            target.chmod(0o600)
            other = target.with_name('elsewhere')
            target.rename(other)
            target.symlink_to(other)
            self.assertIn('private', g.native_routing_offer(None, target, cache)[1])
            target.unlink()
            os.link(other, target)
            self.assertIn('private', g.native_routing_offer(None, target, cache)[1])
            ask.assert_not_called()
            checked.assert_not_called()

    def test_concurrent_receiver_and_reused_id_do_not_reoffer(self):
        target, cache = self.offer_files()
        self.publish_offer(target)
        def second_launch(_wx, _project):
            self.assertEqual(g.native_routing_offer(None, target, cache), (None, ''))
            return False
        with patch.object(g, '_ask_about_copy', side_effect=second_launch) as ask:
            self.assertEqual(g.native_routing_offer(None, target, cache), (None, ''))
            ask.assert_called_once()
        target.write_bytes(target.read_bytes().replace(self.digest.encode(), b'0' * 64))
        with patch.object(g, '_ask_about_copy') as ask:
            guard, note = g.native_routing_offer(None, target, cache)
            self.assertIsNone(guard)
            self.assertIn('different offer', note)
            ask.assert_not_called()

    def test_changed_private_marker_prevents_adoption(self):
        target, cache = self.offer_files()
        self.publish_offer(target)
        marker = cache / ('copperpath-routing-copy-' + '1' * 32 + '.seen')
        def replace_marker(_wx, _project):
            marker.write_bytes(b'changed concurrently')
            return True
        with patch.object(g, '_ask_about_copy', side_effect=replace_marker):
            guard, note = g.native_routing_offer(None, target, cache)
        self.assertIsNone(guard)
        self.assertIn('record changed', note)
        self.assertEqual(marker.read_bytes(), b'changed concurrently')

    def test_both_receiver_paths_show_the_saved_copy_and_prefill_finish_gaps_without_starting(self):
        from autorouter import gui, placement_gui
        guard = self.guard()
        wx = Mock()
        wx.GetApp.return_value = None
        frame = Mock(job=None, routing=None, cancel_event=None)
        base = dict(gui.pref.DEFAULTS)
        with patch.dict(sys.modules, wx=wx), patch.object(gui.signal, 'signal'), patch.object(gui.chrome, 'name_application'), \
                patch.object(gui, 'create_window', return_value=frame) as create, \
                patch.object(placement_gui, 'create_window', return_value=frame) as workspace:
            for options, args in [({'source_guard':guard, 'review_saved_copy':True}, ['--board', str(self.board)]),
                                  ({'native_copy_offer':lambda _: (guard, '')}, ['--workspace'])]:
                self.assertEqual(gui.main(args, **options), 0)
                create.assert_called_once_with(str(self.board), source_guard=guard,
                        source_note='Routing review of the saved copy at ' + str(self.project))
                frame.prefill_placement_completion.assert_called_once_with({**base, 'scope':'partial_completion'})
                create.reset_mock()
            workspace.assert_not_called()
            frame.act.assert_not_called()
            self.assertEqual(gui.main(['--workspace'], native_copy_offer=lambda _: (None, 'Saved copy changed.')), 0)
            workspace.assert_called_once_with('', source_note='Saved copy changed.', toolbar_selection=())
            frame.prefill_placement_completion.assert_not_called()
            workspace.reset_mock()
            create.side_effect = ValueError('Project changed while opening.')
            self.assertEqual(gui.main(['--workspace'], native_copy_offer=lambda _: (guard, '')), 0)
            self.assertIn('Project changed while opening.', workspace.call_args.kwargs['source_note'])
            self.assertEqual(dict(gui.pref.DEFAULTS), base)


if __name__ == '__main__': unittest.main()
