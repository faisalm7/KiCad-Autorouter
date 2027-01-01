"""Real macOS directory publication controls. The native editor qualifies PCB reserialization."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HARNESS = r"""
#define COPPERPATH_PROJECT_COPY_FILES_ONLY
#ifdef TEST_SCHEMATIC_COPY
#define COPPERPATH_TEST_SAVED_PCB_REQUEST
#endif
#include "pcb_project_copy.h"
#ifdef TEST_SCHEMATIC_COPY
#define COPPERPATH_SCHEMATIC_COPY_FILES_ONLY
#include "schematic_project_copy.h"
#endif
#ifdef TEST_FABRICATION_VIEWER
#include "fabrication_viewer.h"
#endif
#include <iostream>
using namespace COPPERPATH_NATIVE::PROJECT_COPY;

int main(int argc, char** argv)
{
    if (argc != 5) return 2;
    try
    {
        const std::string mode = argv[1];
        if (mode == "model")
        {
            std::cout << StockModelSuffix(argv[2]).string();
            return 0;
        }
        const fs::path source = argv[2], choice = argv[3], capture = argv[4];
#ifdef TEST_FABRICATION_VIEWER
        if (mode.starts_with("artwork-")) {
            namespace viewer = COPPERPATH_NATIVE::FABRICATION_VIEWER;
            FD checked(open(source.c_str(), O_RDONLY | O_DIRECTORY));
            FILES files;
            nlohmann::json pins;
            for (const auto& name : Names(checked.fd)) {
                files[name] = Read(checked.fd, name);
                pins[name] = COPPERPATH_NATIVE::Sha256Hex(files[name]);
            }
            viewer::PACKAGE package;
            Publish(choice, files, [&](int stage) {
                package = viewer::Pin(choice, stage, source, checked.fd, pins, files);
            });
            if (mode == "artwork-extra") fs::copy_file(choice / "BOM.csv", choice / "extra.csv");
            if (mode == "artwork-replaced")
                fs::rename(capture, choice / "BOM.csv"); // Identical bytes, different file identity.
            if (mode == "artwork-missing") fs::remove(source / "Top.gbr");
            viewer::VerifyFolder(package, true);
            auto plots = viewer::PlotNames(package, viewer::VerifyFolder(package, false));
            std::cout << nlohmann::json(plots);
            return 0;
        }
#endif
#ifdef TEST_SCHEMATIC_COPY
        if (mode == "stock-companion") {
            COPPERPATH_NATIVE::PASSIVE_CHANGE value;
            value.stockModels = nlohmann::json::parse(std::cin).get<decltype(value.stockModels)>();
            COPPERPATH_NATIVE::SCHEMATIC_PROJECT_COPY::CheckLayoutModels(source, value);
            return 0;
        }
        if (mode == "profile") {
            FD directory(open(source.parent_path().c_str(), O_DIRECTORY | O_RDONLY));
            std::string saved(std::istreambuf_iterator<char>(std::cin), {});
            COPPERPATH_NATIVE::SCHEMATIC_PROJECT_COPY::CheckSheetProfile(
                Read(directory.fd, source.filename()), saved, choice, argv[4], "00000000-0000-0000-0000-000000000000");
            return 0;
        }
        if (mode == "pad-sheet" || mode == "pad-edit") {
            nlohmann::json args;
            std::cin >> args;
            bool inspect = mode == "pad-sheet";
            const auto notices = COPPERPATH_NATIVE::SCHEMATIC_PROJECT_COPY::OriginalNotices(
                source, args.at("pins"), inspect ? &inspect : nullptr, false, args.at("locks"));
            std::cout << nlohmann::json(notices);
            return 0;
        }
        if (mode == "sheet" || mode == "inspect-sheet" || mode == "large-companion") {
            namespace sheet = COPPERPATH_NATIVE::SCHEMATIC_PROJECT_COPY;
            nlohmann::json pins;
            std::cin >> pins;
            if (mode == "inspect-sheet" || mode == "large-companion") {
                bool readOnly = mode == "large-companion";
                const auto notices = sheet::OriginalNotices(source, pins, &readOnly, readOnly);
                std::cout << nlohmann::json{{"read_only", readOnly}, {"notices", notices}};
                return 0;
            }
            FD input(open(source.parent_path().c_str(), O_RDONLY | O_DIRECTORY));
            FD editor(open(capture.parent_path().c_str(), O_RDONLY | O_DIRECTORY));
            auto files = sheet::PinnedFiles(input.fd, pins);
            auto notices = sheet::OriginalNotices(source, pins);
            files.insert(notices.begin(), notices.end());
            files.at(source.filename().string()) = Read(editor.fd, capture.filename());
            Publish(choice/source.stem(), files, [&](int) {
                Require(sheet::OriginalNotices(source, pins) == notices, "source or notice changed");
            });
            return 0;
        }
#endif
        const auto dest = Destination(source, mode == "pane" ? BoardChoice(source, choice) : choice);
        FD input(open(source.parent_path().c_str(), O_RDONLY | O_DIRECTORY));
        FD manual(open(capture.parent_path().c_str(), O_RDONLY | O_DIRECTORY));
        auto originals = SourceFiles(input.fd, source.stem());
        auto files = originals;
        files.at(source.filename()) = Read(manual.fd, capture.filename());
        SAVED_PROJECT saved;
        Publish(dest, files, [&](int staged, [[maybe_unused]] const fs::path& stage) {
#ifdef TEST_SCHEMATIC_COPY
            if (mode == "register") {
                const auto session = capture.parent_path() / "state" / "sessions" / std::string(32, 'a');
                FD dir(open(session.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW));
                const auto copy = PinSavedProject(dest / (source.stem().string() + ".kicad_pro"), staged, files);
                RegisterCopyInputs(dir.fd, session, source, copy, files, stage, std::string(32, 'b'));
            }
#endif
            Require(Read(staged, source.filename()) == files.at(source.filename()), "board readback");
            if (mode == "race") fs::create_directory(dest);
            if (mode == "stale") Write(input.fd, "fp-lib-table", "new table");
            if (mode == "extra") Write(staged, "extra", "changed");
            if (mode == "changed") {
                auto project = source.stem().string() + ".kicad_pro";
                if (unlinkat(staged, project.c_str(), 0) != 0) return;
                Write(staged, project, "changed rules");
            }
            if (mode == "bad-readback") throw std::runtime_error("native readback failed");
            Require(SourceFiles(input.fd, source.stem()) == originals, "stale source");
            if (mode.starts_with("reveal-") || mode.starts_with("open-"))
                saved = PinSavedProject(dest / (source.stem().string() + ".kicad_pro"), staged, files);
        });
#ifdef TEST_SCHEMATIC_COPY
        if (mode.starts_with("open-")) {
            const auto session = capture.parent_path() / "state" / "sessions" / std::string(32, 'a');
            FD dir(open(session.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW));
            if (mode == "open-changed") {
                fs::copy_file(capture, dest / "README.md", fs::copy_options::overwrite_existing);
            }
            RequestSavedPcb(dir.fd, session, source, saved, files, std::string(32, 'b'));
            if (mode == "open-repeat")
                RequestSavedPcb(dir.fd, session, source, saved, files, std::string(32, 'c'));
        }
#endif
        if (mode.starts_with("reveal-")) {
            const auto replacement = dest.parent_path() / "replacement";
            if (mode == "reveal-replaced") {
                fs::copy_file(saved.project, replacement);
                fs::rename(replacement, saved.project);
            } else if (mode == "reveal-symlink") {
                fs::rename(saved.project, replacement);
                fs::create_symlink(replacement, saved.project);
            } else if (mode == "reveal-hardlink") {
                fs::create_hard_link(saved.project, replacement);
            } else if (mode == "reveal-moved-folder") {
                fs::rename(dest, replacement);
                fs::copy(replacement, dest, fs::copy_options::recursive);
            } else if (mode == "reveal-changed-rules") {
                fs::copy_file(capture, dest / (source.stem().string() + ".kicad_dru"),
                              fs::copy_options::overwrite_existing);
            } else if (mode == "reveal-editor-lock") {
                fs::copy_file(capture, dest / ("~" + source.filename().string() + ".lck"));
            }
            VerifySavedProject(saved, files);
            std::cout << saved.project.string();
        }
        return 0;
    }
    catch (const std::exception& error)
    {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
"""


@unittest.skipUnless(sys.platform == 'darwin', 'Requires macOS exclusive directory publication.')
class CompleteProjectCopy(unittest.TestCase):
    def test_only_direct_stock_model_aliases_are_eligible_for_resolution(self):
        suffix = 'Device.3dshapes/R_0603.wrl'
        for version in (9, 10):
            name = '${KICAD' + str(version) + '_3DMODEL_DIR}/' + suffix
            p = subprocess.run([self.exe, 'model', name, '', ''], capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stdout), (0, suffix))
        for name in (suffix, '/tmp/' + suffix, '${MY_MODELS}/' + suffix, '${KIPRJMOD}/' + suffix,
                     '${KICAD8_3DMODEL_DIR}/' + suffix, '${KICAD9_3DMODEL_DIR}/../' + suffix,
                     '${KICAD10_3DMODEL_DIR}/Device.3dshapes/../R.step',
                     '${KICAD9_3DMODEL_DIR}/Device.3dshapes/${CUSTOM}',
                     '${KICAD9_3DMODEL_DIR}/Device.3dshapes/README.md',
                     '${KICAD9_3DMODEL_DIR}/Device.3dshapes/folder/R.wrl'):
            with self.subTest(name=name):
                p = subprocess.run([self.exe, 'model', name, '', ''], capture_output=True)
                self.assertEqual(p.returncode, 1)

    @classmethod
    def setUpClass(cls):
        cls.compiler_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.compiler_dir.cleanup)
        build = Path(cls.compiler_dir.name)
        cls.exe = build / 'check-copy'
        source = build / 'check-copy.cpp'
        source.write_text(HARNESS)
        headers = ROOT / 'experiments/native_editor_v1'
        json_headers = ROOT / '.tools/kicad-copperpath-10.0.8/thirdparty/nlohmann_json'
        cls.has_schematic_headers = (json_headers / 'nlohmann/json.hpp').is_file()
        flags = []
        libs = []
        cls.has_viewer_headers = False
        if cls.has_schematic_headers:
            for name in ('review_gate', 'pcb_project_copy'):
                (build / ('copperpath_' + name + '.h')).symlink_to(headers / (name + '.h'))
            flags = ['-DTEST_SCHEMATIC_COPY', '-I', str(build), '-I', str(json_headers)]
            wx_config = ROOT / '.tools/wx-ki-0bb586c9-dev/bin/wx-config'
            if wx_config.is_file():
                flags += ['-DTEST_FABRICATION_VIEWER', *shlex.split(subprocess.check_output(
                    [wx_config, '--cxxflags'], text=True))]
                libs = shlex.split(subprocess.check_output([wx_config, '--libs'], text=True))
                cls.has_viewer_headers = True
        subprocess.run(['/usr/bin/clang++', '-std=c++20', '-Wall', '-Wextra', '-Werror', '-I',
                        str(headers), *flags, str(source), *libs, '-o', str(cls.exe)],
                       check=True, timeout=30)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        original = self.root / 'Original'
        original.mkdir()
        self.board = original / 'Board.kicad_pcb'
        self.board.write_bytes(b'saved board')
        for suffix in ('pro', 'sch', 'dru', 'prl'):
            self.board.with_suffix('.kicad_' + suffix).write_bytes(('saved ' + suffix).encode())
        (original / 'LICENSE').write_bytes(b'publisher notice')
        (original / 'README.md').write_bytes(b'project notes')
        (original / '~Board.kicad_pcb.lck').write_bytes(b'editor lock')
        self.manual = self.root / 'current-board'
        self.manual.write_bytes(b'live board; unrelated current manual edit')
        self.parent = self.root / 'Approved copies'
        self.parent.mkdir()
        self.choice = self.parent / self.board.name

    def call(self, mode='normal', choice=None):
        return subprocess.run([self.exe, mode, self.board, choice or self.choice, self.manual],
                              capture_output=True, text=True, timeout=5)

    def test_finder_target_is_the_just_published_project_and_rejects_replacements(self):
        for case in ('current', 'replaced', 'symlink', 'hardlink', 'moved-folder', 'changed-rules', 'editor-lock'):
            with self.subTest(case=case):
                parent = self.parent / ('Saved & $review – ' + case)
                parent.mkdir()
                result = self.call('reveal-' + case, parent / self.board.name)
                if case == 'current':
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, str(parent / 'Board' / 'Board.kicad_pro'))
                else:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stdout, '')
                self.assertEqual(self.board.read_bytes(), b'saved board')

    def test_unconfirmed_save_does_not_publish_the_reviewed_copy(self):
        if not self.has_schematic_headers:
            self.skipTest('The native request representation needs the pinned KiCad JSON headers.')
        session = self.root / 'state' / 'sessions' / ('a' * 32)
        session.mkdir(mode=0o700,parents=True)
        (session/'copy-inputs-1.held').touch(mode=0o600)
        result = self.call('register')
        self.assertEqual(result.returncode,1)
        self.assertIn('Could not preserve the reviewed limits',result.stderr)
        self.assertFalse((self.parent/'Board').exists())
        ticket = json.loads((session/'copy-inputs-1.json').read_bytes())
        self.assertRegex(ticket['stage'], r'^\.copperpath-project-[A-Za-z0-9]{8}$')
        self.assertEqual((self.parent/ticket['stage']/self.board.name).read_bytes(),self.manual.read_bytes())
        self.assertEqual(self.board.read_bytes(),b'saved board')

    def test_native_publication_waits_for_reviewed_inputs_even_without_open(self):
        if not self.has_schematic_headers:
            self.skipTest('The native request representation needs the pinned KiCad JSON headers.')
        from unittest.mock import Mock, patch
        import time
        from experiments.native_editor_v1 import installed_entry as entry
        state = self.root / 'state'
        session = state / 'sessions' / ('a' * 32)
        session.mkdir(mode=0o700,parents=True)
        session.parent.chmod(0o700)
        source = {f.name:f.read_bytes() for f in self.board.parent.glob('Board.kicad_*')}
        pins = entry.worker.source_pins(source)
        basis = dict(range_question='gain j7.1 to j9.1 return j7.2 choose r4 2k2,3k9 r1% c3% '
                     'for min 0.57 at 12hz max 0.101 at 1.7khz source 80ohm load 50kohm',
                     reference='R4',value='3k9',sheet=pins['Board.kicad_sch'],project=pins['Board.kicad_pro'])
        record = dict(schema=entry.worker.SESSION,editor='pcbnew',session=session.name,
                      document=str(self.board),saved_sha256=pins)
        entry.write_record(session/'session.json',record)
        opening = dict(editor='pcbnew',document=str(self.board),pid=4321,development_roots_denied=[])
        entry.write_record(session/'opening.json',opening)
        parent = Mock(pid=4321)
        parent.poll.return_value = None
        self.enterContext(patch.object(entry,'state_root',return_value=state))
        self.enterContext(patch.object(entry.channel,'process_info',return_value=(os.getpid(),(1,2))))
        self.enterContext(patch.object(entry,'_pcb_locks',return_value=(1,2)))
        idle = entry._pcb_sheet_listener(session,self.board,source,parent,Mock(),opening,reviewed_gain=basis)
        idle()
        target = self.parent/'Board'/self.board.name
        marker = session/'copy-inputs-1.json'
        with subprocess.Popen([self.exe,'register',self.board,self.choice,self.manual],
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) as proc:
            end = time.monotonic()+3
            while not marker.exists() and proc.poll() is None and time.monotonic() < end:
                time.sleep(.01)
            self.assertFalse(target.parent.exists())
            idle()
            _, error = proc.communicate(timeout=4)
            self.assertEqual(proc.returncode,0,error)
        self.assertFalse((session/'open-saved-copy.json').exists())
        self.assertEqual(target.read_bytes(),self.manual.read_bytes())
        self.assertEqual(entry._project_limits(state,target,{**source,target.name:target.read_bytes()}),basis)
        self.assertEqual(self.board.read_bytes(),b'saved board')

    def test_open_request_pins_exact_saved_copy_and_cannot_be_replaced(self):
        if not self.has_schematic_headers:
            self.skipTest('The native request representation needs the pinned KiCad JSON headers.')
        session = self.root / 'state' / 'sessions' / ('a' * 32)
        session.mkdir(parents=True, mode=0o700)
        record = dict(schema='copperpath.editor-session/1', editor='pcbnew', session=session.name,
                      document=str(self.board))
        (session / 'session.json').write_text(json.dumps(record))
        marker = session / 'open-saved-copy.json'
        for case in ('changed', 'wrong-session', 'repeat'):
            with self.subTest(case=case):
                parent = self.parent / case
                parent.mkdir()
                (session / 'session.json').write_text(json.dumps(dict(record, editor='eeschema') if case == 'wrong-session' else record))
                result = self.call('open-' + case, parent / self.board.name)
                self.assertEqual(result.returncode, 1, result.stderr)
                if case != 'repeat':
                    self.assertFalse(marker.exists())
                    self.assertTrue((parent / 'Board' / self.board.name).is_file())
                    continue
                self.assertIn('already requested', result.stderr)
                saved = parent / 'Board'
                members = {}
                for file in saved.iterdir():
                    s = file.stat()
                    members[file.name] = dict(sha256=sha256(file.read_bytes()).hexdigest(),
                                              stat=[s.st_dev, s.st_ino, s.st_mode, s.st_nlink, s.st_size,
                                                    *divmod(s.st_mtime_ns, 10**9), *divmod(s.st_ctime_ns, 10**9)])
                self.assertEqual(json.loads(marker.read_bytes()), dict(schema=1, id='b' * 32, session=session.name,
                    source=str(self.board), target=str(saved / self.board.name), folder=[saved.stat().st_dev, saved.stat().st_ino],
                    members=members))
                self.assertEqual(marker.stat().st_nlink, 1)
                self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
                self.assertEqual(self.board.read_bytes(), b'saved board')

    def test_saved_fabrication_viewer_checks_both_folders_and_orders_the_plot_files(self):
        if not self.has_viewer_headers:
            self.skipTest('Requires the pinned native KiCad headers and wx development kit.')
        gerbers = ['Top.gbr', 'Bottom.gbr', 'Outline.gbr']
        drills = {kind: {'file': f'Board-{kind}.drl'} for kind in ('PTH', 'NPTH')}
        plots = gerbers + [r['file'] for r in drills.values()]
        inventory = {'outputs': {'gerbers': [{'file': n} for n in gerbers], 'drills': drills}}
        for case, reason in [('open', ''), ('extra', 'gained or lost'), ('replaced', 'replaced'), ('missing', 'gained or lost')]:
            with self.subTest(case=case):
                folder = self.root / ('reviewed-' + case)
                folder.mkdir(mode=0o700)
                for name in [*plots, 'BOM.csv']:
                    (folder / name).write_text(name)
                (folder / 'Verification.json').write_text(json.dumps(inventory))
                replacement = self.root / ('replacement-' + case)
                replacement.write_text('BOM.csv')
                result = subprocess.run([self.exe, 'artwork-' + case, folder, self.parent / case, replacement],
                                        capture_output=True, text=True, timeout=5)
                if reason:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(reason, result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), plots)

    def test_full_project_keeps_original_names_bytes_and_notices(self):
        before = {p.name: p.read_bytes() for p in self.board.parent.iterdir()}
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        staged = {p.name: p.read_bytes() for p in (self.parent / 'Board').iterdir()}
        self.assertEqual(staged, {**{k: v for k, v in before.items() if not k.endswith('.lck')},
                                  self.board.name: self.manual.read_bytes()})
        self.assertEqual({p.name: p.read_bytes() for p in self.board.parent.iterdir()}, before)
        self.assertEqual([p.name for p in self.parent.iterdir()], ['Board'])
        self.assertNotEqual(self.call().returncode, 0)

    def test_collision_after_validation_preserves_even_an_empty_existing_folder(self):
        result = self.call('race')
        self.assertEqual(result.returncode, 1)
        self.assertIn('not published', result.stderr)
        self.assertEqual(list((self.parent / 'Board').iterdir()), [])
        self.assertEqual(len(list(self.parent.glob('.copperpath-project-*'))), 1)

    def test_partial_failure_reports_the_actual_private_folder_and_no_new_project(self):
        for mode in ('stale', 'extra', 'changed', 'bad-readback'):
            with self.subTest(mode=mode):
                result = self.call(mode)
                self.assertEqual(result.returncode, 1)
                self.assertFalse((self.parent / 'Board').exists())
                stage = Path(result.stderr.splitlines()[-1])
                self.assertEqual(stage.parent, self.parent)
                self.assertEqual(stage.stat().st_mode & 0o077, 0)
                self.assertEqual((stage / 'Board.kicad_pcb').read_bytes(), self.manual.read_bytes())
                (self.board.parent / 'fp-lib-table').unlink(missing_ok=True)

    def test_changed_name_source_or_symlinked_destination_refuses(self):
        alias = self.root / 'Alias'
        alias.symlink_to(self.parent)
        for path in (self.parent / 'Renamed.kicad_pcb', self.board, alias / self.board.name):
            with self.subTest(path=path):
                self.assertEqual(self.call(choice=path).returncode, 1)
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_pane_uses_the_original_name_and_never_replaces_a_project(self):
        for rejected in (self.board.parent, self.parent / 'absent', self.manual, 'relative',
                         self.parent / '..' / self.parent.name, str(self.parent) + '\n'):
            with self.subTest(rejected=rejected):
                self.assertEqual(self.call('pane', rejected).returncode, 1)
        alias = self.root / 'shortcut'
        alias.symlink_to(self.parent)
        self.assertEqual(self.call('pane', alias).returncode, 1)
        folder = self.parent / self.board.stem
        folder.symlink_to(self.root / 'absent')
        self.assertEqual(self.call('pane', self.parent).returncode, 1)
        self.assertTrue(folder.is_symlink())
        folder.unlink()
        result = self.call('pane', str(self.parent) + '/')
        self.assertEqual(result.returncode, 0, result.stderr)
        saved = folder / self.board.name
        self.assertEqual(saved.read_bytes(), self.manual.read_bytes())
        self.manual.write_bytes(b'later edit')
        self.assertEqual(self.call('pane', self.parent).returncode, 1)
        self.assertNotEqual(saved.read_bytes(), self.manual.read_bytes())

    def test_unknown_sidecars_and_linked_inputs_refuse_before_creating_files(self):
        for entry in ('fp-lib-table', 'sym-lib-table', 'library.pretty', 'child.kicad_sch', 'local.step'):
            with self.subTest(entry=entry):
                path = self.board.parent / entry
                path.touch()
                self.assertEqual(self.call().returncode, 1)
                path.unlink()
        rules = self.board.with_suffix('.kicad_dru')
        rules.unlink()
        rules.symlink_to(self.manual)
        self.assertEqual(self.call().returncode, 1)
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_companion_rechecks_both_installed_models_and_refuses_redirection(self):
        if not self.has_schematic_headers:
            self.skipTest('Requires the KiCad JSON headers')
        folder = self.root / 'Device.3dshapes'
        folder.mkdir()
        files = [folder / name for name in ('J.step', 'R.step')]
        for file in files:
            file.write_bytes(file.name.encode())
        pins = {'3dmodels/Device.3dshapes/'+f.name: sha256(f.read_bytes()).hexdigest() for f in files}
        def check(data):
            return subprocess.run([self.exe, 'stock-companion', self.root, '', ''],
                                  input=json.dumps(data), capture_output=True, text=True, timeout=5).returncode
        self.assertEqual(check(pins), 0)
        self.assertEqual(check({k.replace('Device.', '../Device.'): p for k,p in pins.items()}), 1)
        self.assertEqual(check(dict(list(pins.items())[:1])), 1)
        files[0].write_bytes(b'changed')
        self.assertEqual(check(pins), 1)
        files[0].unlink()
        files[0].symlink_to(files[1])
        self.assertEqual(check(dict.fromkeys(pins, sha256(files[1].read_bytes()).hexdigest())), 1)

    def test_new_sheet_profile_round_trip_and_dependency_limits(self):
        if not self.has_schematic_headers:
            self.skipTest('Requires the JSON headers from the pinned KiCad source.')
        from experiments.native_editor_v1.installed_entry import blank_project
        stock = ROOT / 'examples/owned-placement-routing/source/owned-placement-ordinary.kicad_pro'
        sheet = self.root / 'New design.kicad_sch'
        initial = blank_project(sheet, stock.read_bytes())
        raw = initial['New design.kicad_pro']
        project = json.loads(raw)
        ident = project['sheets'][0][0]
        def check(value, allowed):
            reply = subprocess.run([self.exe, 'profile', stock, sheet, ident], input=json.dumps(value),
                                   capture_output=True, text=True, timeout=5)
            self.assertEqual(reply.returncode, 0 if allowed else 1, reply.stderr)
        check(project, True)
        netclass = project['net_settings']['classes'][0]
        self.assertEqual(netclass.pop('wire_width'), 6)
        check(project, True)
        for width in (None, True, 6.0, 5, 7, '6'):
            netclass['wire_width'] = width
            check(project, False)
        for replacement in ({'track_width': 0.2}, {'name': 'Custom'}, {'rule': 'external'}):
            project = json.loads(raw)
            project['net_settings']['classes'][0].update(replacement)
            check(project, False)
        project = json.loads(raw)
        project['schematic']['top_level_sheets'][0]['uuid'] = 'different'
        check(project, False)
        check(dict(json.loads(raw), dependencies=['other']), False)

    def test_explicit_default_erc_preserved_and_nondefault_or_ambiguous_rules_refused(self):
        if not self.has_schematic_headers:
            self.skipTest('Requires the pinned KiCad 10.0.8 source.')
        from experiments.native_editor_v1.installed_entry import blank_project
        stock = ROOT / 'examples/owned-placement-routing/source/owned-placement-ordinary.kicad_pro'
        qa = ROOT / '.tools/kicad-copperpath-10.0.8/qa/data/pcbnew/npth_mask_bridge_test.kicad_pro'
        original = self.root / 'Explicit ERC'
        original.mkdir()
        sheet = original / 'Amplifier.kicad_sch'
        settings = sheet.with_suffix('.kicad_pro')
        blank = blank_project(sheet, stock.read_bytes())
        sheet.write_bytes(blank[sheet.name])
        project = json.loads(blank[settings.name])
        project['erc'] = json.loads(qa.read_bytes())['erc']
        ident = project['sheets'][0][0]
        raw = json.dumps(project, indent=3).encode() + b'\n'
        settings.write_bytes(raw)

        def check(data, allowed=False):
            reply = subprocess.run([self.exe, 'profile', stock, sheet, ident], input=data,
                                   capture_output=True, timeout=5)
            self.assertEqual(reply.returncode, 0 if allowed else 1, reply.stderr)

        check(raw, True)
        pins = {p.name: sha256(p.read_bytes()).hexdigest() for p in (sheet, settings)}
        result = subprocess.run([self.exe, 'sheet', sheet, self.parent, self.manual],
                                input=json.dumps(pins).encode(), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.parent / sheet.stem / settings.name).read_bytes(), raw)
        self.assertEqual(settings.read_bytes(), raw)
        for path, value in [
            (('pin_map', 0, 0), 2), (('pin_map', 0, 0), 0.0),
            (('rule_severities', 'pin_not_connected'), 'ignore'),
            (('rule_severities', 'extra_rule'), 'error'),
            (('meta', 'version'), 1), (('erc_exclusions',), ['hidden']),
        ]:
            with self.subTest(path=path, value=value):
                changed = json.loads(raw)
                section = changed['erc']
                for key in path[:-1]:
                    section = section[key]
                section[path[-1]] = value
                check(json.dumps(changed).encode())
        check(raw.replace(b'"erc":', b'"erc": {}, "erc":', 1))
        check(raw.replace(b'"pin_not_connected":', b'"pin_not_connected": "ignore", "pin_not_connected":', 1))
        check(raw + b'\0{}')
        check(raw.replace(b'"erc":', b'"erc": ' + b'[' * 66 + b']' * 66 + b', "x":', 1))

    def test_schematic_copy_keeps_exact_companions_and_refuses_changed_dependencies(self):
        if not self.has_schematic_headers:
            self.skipTest('Requires the JSON headers from the pinned KiCad source.')
        origin = self.root / 'Schematic source'
        origin.mkdir()
        sheet = origin / 'Indicator.kicad_sch'
        project = sheet.with_suffix('.kicad_pro')
        board = sheet.with_suffix('.kicad_pcb')
        sheet.write_bytes(b'opening sheet')
        project.write_bytes(b'{"erc":{"rule_severities":{"different_unit_footprint":"error"}}}\n')
        board.write_bytes(b'existing board with retained routes')
        notice = origin / 'LICENSE.txt'
        notice.write_bytes(b'original license')
        pins = {p.name: sha256(p.read_bytes()).hexdigest() for p in (sheet, project, board)}
        def deliver(parent):
            return subprocess.run([self.exe, 'sheet', sheet, parent, self.manual],
                                  input=json.dumps(pins), capture_output=True, text=True, timeout=10)
        result = deliver(self.parent)
        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.parent / sheet.stem
        self.assertEqual({f.name: f.read_bytes() for f in target.iterdir()}, {
            sheet.name: self.manual.read_bytes(), project.name: project.read_bytes(),
            board.name: board.read_bytes(), notice.name: notice.read_bytes()})
        self.assertEqual(sheet.read_bytes(), b'opening sheet')

        refused = self.root / 'Refused'
        refused.mkdir()
        extra = origin / 'sym-lib-table'
        extra.write_bytes(b'new project library')
        self.assertNotEqual(deliver(refused).returncode, 0)
        extra.unlink()
        original = project.read_bytes()
        project.write_bytes(original.replace(b'error', b'ignore'))
        self.assertNotEqual(deliver(refused).returncode, 0)
        project.write_bytes(original)
        notice.unlink()
        notice.symlink_to(self.manual)
        self.assertNotEqual(deliver(refused).returncode, 0)
        self.assertEqual(list(refused.iterdir()), [])

    def test_inspect_only_with_the_same_parent_editor_and_no_other_locks(self):
        if not self.has_schematic_headers:
            self.skipTest('Requires the JSON headers from the pinned KiCad source.')
        from experiments.native_editor_v1 import installed_entry as entry
        original = self.root / 'parent'
        original.mkdir()
        sheet = original / 'Filter.kicad_sch'
        board = sheet.with_suffix('.kicad_pcb')
        project = sheet.with_suffix('.kicad_pro')
        for p in (sheet,board,project):
            p.write_bytes(p.name.encode())
        pins = {p.name:sha256(p.read_bytes()).hexdigest() for p in (sheet,board,project)}
        for p in (board,project):
            lock = original/('~'+p.name+'.lck')
            entry.write_record(lock,dict(username=entry.pwd.getpwuid(os.getuid()).pw_name,
                                         hostname=entry.socket.gethostname()))
        proof = entry._stock_pad_context(original,board,entry._pcb_locks(board),('1'*32,'2'*64))
        def call(mode='pad-sheet',locks=proof['locks']):
            return subprocess.run([self.exe,mode,sheet,self.parent,self.manual], text=True, capture_output=True,
                                  input=json.dumps(dict(locks=locks,pins=pins)), timeout=5)
        self.assertEqual(json.loads(call().stdout),{})
        self.assertNotEqual(call('pad-edit').returncode,0)
        self.assertNotEqual(call(locks=None).returncode,0)
        forged=json.loads(json.dumps(proof['locks']))
        for invalid in ('0'*64, None, 0, [proof['locks'][lock.name]['sha256']]):
            with self.subTest(invalid=invalid):
                forged[lock.name]['sha256']=invalid
                self.assertNotEqual(call(locks=forged).returncode,0)
        extra=original/'~Filter.kicad_sch.lck'
        extra.touch()
        self.assertNotEqual(call().returncode,0)
        extra.unlink()
        self.assertEqual(json.loads(call().stdout),{})
        moved=self.root/'old-lock'
        lock.rename(moved)
        self.assertNotEqual(call().returncode,0)
        lock.symlink_to(moved)
        self.assertNotEqual(call().returncode,0)
        lock.unlink()
        lock.write_bytes(moved.read_bytes())
        self.assertNotEqual(call().returncode,0)

    def test_schematic_read_ignores_document_contents_without_granting_copy_authority(self):
        if not self.has_schematic_headers:
            self.skipTest('Requires the JSON headers from the pinned KiCad source.')
        origin = self.root / 'Read-only schematic'
        origin.mkdir()
        sheet = origin / 'Sensor.kicad_sch'
        project = sheet.with_suffix('.kicad_pro')
        sheet.write_bytes(b'opening sheet')
        project.write_bytes(b'original rules')
        pins = {p.name: sha256(p.read_bytes()).hexdigest() for p in (sheet, project)}

        def check(mode='inspect-sheet'):
            return subprocess.run([self.exe, mode, sheet, self.parent, self.manual], input=json.dumps(pins),
                                  capture_output=True, text=True, timeout=5)

        self.assertEqual(json.loads(check().stdout), {'read_only': False, 'notices': {}})
        board = sheet.with_suffix('.kicad_pcb')
        content = b'x'*(4*1024*1024)
        board.write_bytes(content)
        pins[board.name]=sha256(content).hexdigest()
        self.assertNotEqual(check().returncode,0)
        self.assertNotEqual(check('sheet').returncode,0)
        self.assertTrue(json.loads(check('large-companion').stdout)['read_only'])
        for raw in (content[:-1]+b'y',content+b'y',content[:512*1024]):
            board.write_bytes(raw)
            if len(raw)!=len(content):
                pins[board.name]=sha256(raw).hexdigest()
            self.assertNotEqual(check('large-companion').returncode,0)
        board.unlink()
        del pins[board.name]
        self.assertNotEqual(check('large-companion').returncode,0)
        readme = origin / 'README.md'
        with os.fdopen(os.open(readme, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0), 'wb') as stream:
            stream.write(b'private project documentation')
        self.assertEqual(json.loads(check().stdout), {'read_only': True, 'notices': {}})
        self.assertNotEqual(check('sheet').returncode, 0)
        self.assertEqual(list(self.parent.iterdir()), [])
        for unknown in ('~Sensor.kicad_sch.lck', 'Sensor.kicad_dru', 'sym-lib-table'):
            with self.subTest(unknown=unknown):
                entry = origin / unknown
                entry.touch()
                self.assertNotEqual(check().returncode, 0)
                entry.unlink()
        readme.unlink()
        readme.symlink_to(project)
        self.assertNotEqual(check().returncode, 0)
        readme.unlink()
        os.link(project, readme)
        self.assertNotEqual(check().returncode, 0)
        readme.unlink()
        project.write_bytes(b'changed rules')
        self.assertNotEqual(check().returncode, 0)

    def test_frozen_publisher_population_when_available(self):
        fixture = ROOT / '.data/expansion010/push-button-led'
        if not fixture.is_dir():
            self.skipTest('Licensed ordinary project is not present in this checkout.')
        self.board = self.root / 'Publisher copy/PushButtonLed.kicad_pcb'
        shutil.copytree(fixture, self.board.parent)
        self.assertEqual(sha256(self.board.read_bytes()).hexdigest(),
                         'a85c5b499b7803d184ec34ef396746afcd16c0557166bd63d7675beb7b61f7a3')
        self.choice = self.parent / self.board.name
        self.manual.write_bytes(self.board.read_bytes())
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({p.name: p.read_bytes() for p in (self.parent / self.board.stem).iterdir()},
                         {p.name: p.read_bytes() for p in fixture.iterdir()})
