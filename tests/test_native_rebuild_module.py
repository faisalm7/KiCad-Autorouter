"""The schematic pane must be compiled consistently across all CMake consumers."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from experiments.native_editor_v1 import rebuild_module as rebuild


class NativeDependencies(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'darwin', 'native compiler file identity')
    def test_split_qa_compile_shares_deadline_and_rejects_changed_inputs(self):
        for fault in ('none', 'busy', 'source', 'bitcode', 'prior', 'flags'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                out = root/'.runs/linked-tests'
                out.mkdir(mode=0o700, parents=True)
                source = out/'qa_main.cpp'
                source.write_text('int x;')
                cmd = [rebuild.CLANG, '-arch','arm64','-isysroot','/SDK','-fPIC',
                       '-O2' if fault=='flags' else '-O1','-c',source,'-MF',out/'test.d','-o',out/'test.o']
                calls = []
                clock = [0.]
                now = rebuild.time.time()
                wall = iter([now-60]+[now+60]*6)
                if fault == 'prior':
                    (out/'compile.json').write_text('failed')

                def step(where, cwd, tag, argv, env, left):
                    calls.append((tag,left))
                    target = Path(argv[argv.index('-o')+1])
                    if tag == 'compile-ir':
                        self.assertIn('-disable-llvm-passes', argv)
                        target.write_bytes(b'BC\xc0\xdeinput')
                        clock[0] += 76 if fault == 'busy' else 18
                    else:
                        self.assertEqual(argv[-4:], ['-c', str(out/'test.bc'), '-o', str(out/'test.o')])
                        target.write_bytes(b'obj')
                        if fault == 'source':
                            source.write_text('int y;')
                        if fault == 'bitcode':
                            (out/'test.bc').write_bytes(b'changed')

                with patch.object(rebuild,'ROOT',root), patch.object(rebuild,'run_build_step',step), \
                     patch.object(rebuild.time,'monotonic',lambda:clock[0]), patch.object(rebuild.time,'time',lambda:next(wall)):
                    if fault == 'none':
                        rebuild.run_linked_compile(out, root, cmd, {})
                        self.assertEqual(calls,[('compile-ir',75),('compile-native',57)])
                        self.assertEqual(json.loads((out/'compile-pair.json').read_bytes())['obj'],
                                         hashlib.sha256(b'obj').hexdigest())
                    else:
                        with self.assertRaises(ValueError):
                            rebuild.run_linked_compile(out, root, cmd, {})
                        self.assertFalse((out/'compile-pair.json').exists())
                        if fault in ('prior','flags','busy'):
                            self.assertEqual(len(calls),int(fault=='busy'))

    def test_preamble_stream_validates_packed_and_decoded_bytes_across_chunks(self):
        import io
        import lzma
        import random
        raw = random.Random(612).randbytes(700_000) + b'Q' * (3 << 20)
        packed = lzma.compress(raw, preset=2)
        pin = hashlib.sha256(raw).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            data, record = root/'frame.pch.xz', root/'frame-storage.json'

            def store(blob, **changes):
                proof = dict(encoding='xz', xz_bytes=len(blob), xz_sha256=hashlib.sha256(blob).hexdigest(),
                             bytes=len(raw), sha256=pin)
                proof.update(changes)
                record.write_text(json.dumps(proof))
                data.write_bytes(blob)
                return proof

            store(packed)
            sink = io.BytesIO()
            self.assertEqual(rebuild._compressed_hash(root, sink=sink), pin)
            self.assertEqual(sink.getvalue(), raw)
            for bad in (packed[:-1], packed + b'!', packed + lzma.compress(b'later'), b''):
                store(bad)
                with self.assertRaises(ValueError):
                    rebuild.verified_frame_hash(root)
            for change in (dict(xz_sha256='0'*64), dict(xz_bytes=len(packed)+1)):
                store(packed, **change)
                sink = io.BytesIO()
                with self.assertRaises(ValueError):
                    rebuild._compressed_hash(root, sink=sink)
                self.assertEqual(sink.tell(), 0)
            for change in (dict(sha256='0'*64), dict(bytes=len(raw)-1)):
                store(packed, **change)
                with self.assertRaises(ValueError):
                    rebuild.verified_frame_hash(root)
            blocks = rebuild._verified_xz_chunks(data, rebuild.PEAK, store(packed))
            self.assertEqual(next(blocks), packed[:256*1024])
            with data.open('r+b') as other:
                other.seek(-2, os.SEEK_END)
                other.write(bytes([packed[-2] ^ 1]))
            with self.assertRaisesRegex(ValueError, 'changed during readback'):
                list(blocks)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS scratch metadata')
    def test_linked_checks_retain_previous_changed_failed_or_unverified_programs(self):
        from scripts import verification_scratch
        binary = b'QA only\0' * 10000
        for fault in ('', 'existing', 'symlink', 'busy', 'changed', 'partial', 'cancelled',
                      'suite', 'input', 'report', 'path'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                out = root/'.runs'/('installed' if fault == 'path' else 'linked-tests')
                out.mkdir(mode=0o700, parents=True)
                source = root/'sample'
                source.write_bytes(b'original')
                pins = dict.fromkeys(('module', 'test_sha256', 'undo_test_sha256'), source)
                image = out/'test'
                if fault == 'existing':
                    image.write_bytes(b'unrelated')
                elif fault == 'symlink':
                    image.symlink_to(source)
                log = out/'regression.log'

                def run(_out, _cwd, tag, *args):
                    if tag == 'link':
                        with os.fdopen(os.open(image, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o700), 'wb') as f:
                            f.write(binary)
                    else:
                        log.write_bytes(b'succeeded')
                    return dict(status='cancelled' if fault == 'cancelled' else 'success',
                                exit_code=0, cleanup_complete=True, log_truncated=fault == 'partial', log_bytes=9)

                def verify(text):
                    if fault == 'changed':
                        image.write_bytes(b'later work')
                    elif fault == 'input':
                        source.write_bytes(b'new source')
                    elif fault == 'report':
                        log.write_bytes(b'changed')
                    return fault != 'suite' and text == 'succeeded'

                with (patch.object(rebuild, 'ROOT', root),
                      patch.object(rebuild, 'run_build_step', side_effect=run) as step,
                      patch.object(verification_scratch, 'active_users', return_value=[42] if fault == 'busy' else [])):
                    args = (out, out, [rebuild.CLANG, '-o', image], {}, verify)
                    if fault:
                        with self.assertRaises(ValueError):
                            rebuild.run_linked_checks(*args, inputs=pins)
                        if fault in ('existing', 'symlink', 'path'):
                            step.assert_not_called()
                        if fault == 'symlink':
                            self.assertTrue(image.is_symlink())
                            self.assertEqual(source.read_bytes(), b'original')
                        elif fault != 'path':
                            self.assertEqual(image.read_bytes(), {'existing': b'unrelated',
                                             'changed': b'later work'}.get(fault, binary))
                    else:
                        self.assertEqual(rebuild.run_linked_checks(*args, inputs=pins), 'verified compressed copy')
                        self.assertFalse(image.exists())
                        self.assertEqual(rebuild._compressed_hash(out, linked_test=True),
                                         hashlib.sha256(binary).hexdigest())

    def test_serial_install_separates_signing_and_review_and_measures_rollback(self):
        from experiments.native_editor_v1 import install_workspace as workspace
        mib = 1024**2
        with tempfile.TemporaryDirectory() as temporary, patch.object(rebuild.resources.shutil,'disk_usage') as usage:
            root = Path(temporary).resolve()
            app, linked, held = (root/n for n in ('App','tests','held'))
            linked.mkdir()
            held.mkdir()
            done = {}
            def gate(tests=None, rollback=None):
                return rebuild.compact_pair_headroom(root, app, sequential=True, staged_review=True,
                              completed=done, linked_tests=tests, installed=rollback)
            for path in (*workspace.host.MODULES.values(), workspace.EDITION, workspace.host.MANIFEST):
                (app/path).parent.mkdir(parents=True,exist_ok=True)
                (app/path).write_bytes(b'host')
            with self.assertRaises(ValueError):
                gate(rollback=held)
            usage.return_value.free = (3072+64+148+94+52+216+1024)*mib
            self.assertEqual(gate()['phase_peaks_before_receipts'],
                             [v*mib for v in (300,448,542,934,1534)])
            usage.return_value.free -= 1
            with self.assertRaisesRegex(ValueError,'Insufficient headroom'):
                gate()
            for role in workspace.host.MODULES:
                work = root/role
                work.mkdir()
                done[role] = work/'image'
                done[role].write_bytes(b'new')
                with (work/'other').open('wb') as f:
                    f.truncate(rebuild.SERIAL_RETAINED[role])
                    with self.assertRaises(rebuild.resources.ReviewHeld):
                        gate()
                    f.truncate(0)
                gate()
            (linked/'test').write_bytes(b'linked')
            self.assertEqual(gate(linked)['phase_peaks_before_receipts'][-1], (216+1024)*mib)
            data = dict(host=workspace.host.digest(app/workspace.host.MANIFEST),edition='wrong')
            note = held/'updated.json'
            note.write_text(json.dumps(data))
            with self.assertRaises(rebuild.resources.ReviewHeld):
                gate(linked, held)
            data['edition'] = workspace.host.digest(app/workspace.EDITION)
            note.write_text(json.dumps(data))
            self.assertEqual(gate(linked,held)['required_free_bytes'], (3072+64+1024)*mib)
            with (held/'over').open('wb') as f:
                f.truncate(216*mib)
                with self.assertRaises(rebuild.resources.ReviewHeld):
                    gate(linked,held)

    def test_sequential_forecast_holds_at_every_retention_boundary(self):
        from experiments.native_editor_v1 import installed_host
        with tempfile.TemporaryDirectory() as temporary, patch.object(rebuild.resources.shutil,'disk_usage') as usage:
            root = Path(temporary).resolve()
            app = root/'App'
            linked = root/'linked-tests'
            linked.mkdir()
            done = {}
            def check(tests=None):
                return rebuild.compact_pair_headroom(root,app,sequential=True,completed=done,linked_tests=tests)
            for member in installed_host.MODULES.values():
                (app/member).parent.mkdir(parents=True,exist_ok=True)
                (app/member).write_bytes(b'old')
            usage.return_value.free = 6*1024**3
            with self.assertRaises(ValueError):
                check(linked)
            budget = check()
            total = (2*176+96+640+1024+64+3072)*1024**2
            self.assertEqual(budget['required_free_bytes'],total)
            self.assertEqual(budget['phase_peaks_before_receipts'][:3],
                             [rebuild.PEAK + n*1024**2 for n in (0,176,352)])
            usage.return_value.free = total-1
            with self.assertRaisesRegex(ValueError,'Insufficient headroom'):
                check()
            usage.return_value.free = total
            for role in installed_host.MODULES:
                work = root/role
                work.mkdir()
                done[role] = work/'image'
                done[role].write_bytes(b'new')
                with (work/'other').open('wb') as f:
                    f.truncate(rebuild.FRAME_RETAINED)
                    with self.assertRaises(rebuild.resources.ReviewHeld):
                        check()
                    f.truncate(1)
                self.assertEqual(check()['measured_retained'][role],4)
            for wrong in [linked,root,done['eeschema'].parent]:
                with self.assertRaises(rebuild.resources.ReviewHeld):
                    check(wrong)
            with (linked/'test').open('wb') as f:
                f.truncate(rebuild.TESTS_RETAINED+1)
                with self.assertRaises(rebuild.resources.ReviewHeld):
                    check(linked)
                f.truncate(1)
            final = check(linked)
            self.assertEqual(final['pending_retention_limits'],[])
            self.assertEqual(final['required_free_bytes'],final['retained_install']+(1024+64+3072)*1024**2)

    def test_compact_pair_charges_full_builds_recovery_tests_and_editor_reserve(self):
        from experiments.native_editor_v1 import installed_host
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            app = root/'Example.app'
            for member in installed_host.MODULES.values():
                (app/member).parent.mkdir(parents=True,exist_ok=True)
                (app/member).write_bytes(b'original')
            staged = root/'new'
            staged.write_bytes(b'new')
            peak = 3*rebuild.PEAK + (640+1024+64)*1024**2
            with patch.object(rebuild.resources.shutil,'disk_usage') as usage:
                usage.return_value.free = peak + rebuild.resources.SPACE_RESERVE
                self.assertEqual(rebuild.compact_pair_headroom(root,app)['peak_temporary_bytes'],peak)
                usage.return_value.free -= 1
                with self.assertRaisesRegex(ValueError,'Insufficient headroom'):
                    rebuild.compact_pair_headroom(root,app)
                update = {'pcbnew':staged}
                plan = rebuild.compact_pair_headroom(root,app,completed=update)
                self.assertEqual(plan['image_budget_bytes']['pcbnew'],len(b'original'))
                self.assertEqual(plan['forecast_bytes']['remaining_editor_builds'],rebuild.PEAK)
                with staged.open('r+b') as out:
                    out.truncate(rebuild.COMPACT_IMAGE_LIMIT+1)
                with self.assertRaises(rebuild.resources.ReviewHeld):
                    rebuild.compact_pair_headroom(root,app,completed=update)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS scratch metadata')
    def test_compact_only_new_closed_verified_development_preamble(self):
        from scripts import verification_scratch
        raw = b'compiler input' * 8000
        for fault in ('', 'changed', 'other owner', 'busy', 'late reader', 'torn', 'alias', 'data', 'capacity',
                      'tight', 'tight torn', 'tight full'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                tight = fault.startswith('tight')
                packed = 'frame.pch.xz' if tight else 'frame.pch.gz'
                used = rebuild.PEAK if fault == 'capacity' else len(raw)
                if tight:
                    used = rebuild.PEAK - 16384 - (10 if fault == 'tight full' else 4096)
                out = root/'.runs'/'test'
                out.mkdir(mode=0o700, parents=True)
                header = out/'frame.pch'
                with os.fdopen(os.open(header, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as handle:
                    handle.write(raw)
                with self.assertRaises(ValueError):
                    rebuild._fresh_frame(header, header.stat().st_birthtime)
                digest, _ = rebuild._fresh_frame(header, header.stat().st_birthtime - 1)
                self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
                if fault == 'alias':
                    os.link(header, out/'alias')
                if fault == 'data':
                    subprocess.run(['/usr/bin/xattr', '-w', 'org.copperpath.test', 'preserve me', header], check=True)
                owner = (os.getpid() + int(fault == 'other owner'),
                         (out.stat().st_dev, out.stat().st_ino), header.lstat())
                result = dict(frame_header_sha256=hashlib.sha256(raw).hexdigest())
                rebuild.write(out/'result.json', result)
                if fault == 'changed':
                    header.write_bytes(b'later work')

                queries = []

                def inspect(path):
                    self.assertEqual(path, header)
                    queries.append(path)
                    if fault.endswith('torn'):
                        (out/packed).write_bytes(b'corrupt')
                    return [123] if fault == 'busy' or (fault == 'late reader' and len(queries) > 1) else []

                with (patch.object(rebuild, 'ROOT', root),
                      patch.object(verification_scratch, 'active_users', side_effect=inspect),
                      patch.object(rebuild.runner, '_workdir_bytes', return_value=used)):
                    if fault in ('', 'capacity', 'tight', 'tight full'):
                        state = rebuild._compact_fresh_frame(out, owner, result)
                        if fault in ('capacity', 'tight full'):
                            self.assertEqual(state, 'retained for space')
                            self.assertFalse((out/packed).exists())
                    else:
                        with self.assertRaises(ValueError):
                            rebuild._compact_fresh_frame(out, owner, result)
                if fault not in ('', 'tight'):
                    self.assertEqual(header.read_bytes(), b'later work' if fault == 'changed' else raw)
                else:
                    self.assertFalse(header.exists())
                    self.assertEqual(rebuild.verified_frame_hash(out), result['frame_header_sha256'])
                    proof = json.loads((out/'frame-storage.json').read_bytes())
                    self.assertEqual(proof['bytes'], len(raw))
                    self.assertEqual(proof['encoding'], 'xz' if tight else 'gzip')
                    if not tight:
                        del proof['encoding']  # Earlier gzip records have no encoding field.
                        (out/'frame-storage.json').write_text(json.dumps(proof))
                        self.assertEqual(rebuild.verified_frame_hash(out), digest)
                    (out/packed).write_bytes(b'torn')
                    with self.assertRaises(ValueError):
                        rebuild.verified_frame_hash(out)

    def test_tight_preamble_requires_one_bounded_complete_xz_stream(self):
        import lzma
        raw = b'frame' * 420000
        packed = lzma.compress(raw, preset=2)
        with tempfile.TemporaryDirectory() as td:
            out = Path(td).resolve()
            for data in (packed, packed[:-1], packed + packed, b'rubbish'):
                proof = dict(encoding='xz', bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                             xz_bytes=len(data), xz_sha256=hashlib.sha256(data).hexdigest())
                (out/'frame-storage.json').write_text(json.dumps(proof))
                (out/'frame.pch.xz').write_bytes(data)
                if data == packed:
                    self.assertEqual(rebuild.verified_frame_hash(out), proof['sha256'])
                    with patch.object(rebuild, 'PEAK', len(raw)-1), self.assertRaisesRegex(ValueError, 'limit'):
                        rebuild.verified_frame_hash(out)
                else:
                    with self.assertRaises(ValueError):
                        rebuild.verified_frame_hash(out)

    def test_compiler_rechecks_remaining_directory_cap_and_volume_reserve(self):
        with tempfile.TemporaryDirectory() as t:
            out = Path(t).resolve()
            (out/'existing').write_bytes(b'abc')
            limit = rebuild.resources.SPACE_RESERVE
            usage = rebuild.shutil.disk_usage(out)
            def invoke():
                return rebuild.run_build_step(out, out, 'compile', ['cc'], {}, 5)
            with patch.object(rebuild.runner, 'run', return_value=dict(status='success', cleanup_complete=True)) as run:
                first = limit + rebuild.PEAK - 3
                with patch.object(rebuild.shutil, 'disk_usage', return_value=usage._replace(free=first - 1)):
                    with self.assertRaisesRegex(ValueError, 'Insufficient headroom'):
                        invoke()
                    run.assert_not_called()
                with patch.object(rebuild.shutil, 'disk_usage', side_effect=[
                        usage._replace(free=first), usage._replace(free=limit - 1)]):
                    with self.assertRaisesRegex(rebuild.resources.ReviewHeld, 'storage headroom'):
                        invoke()
                run.assert_called_once()
            result = json.loads((out/'compile.json').read_text())
            self.assertFalse(result['storage']['within_limits'])
            self.assertEqual(result['storage']['forecast']['peak_temporary_bytes'], rebuild.PEAK - 3)
            self.assertEqual(result['status'], 'success')

    def test_frame_prefix_is_byte_exact_and_specific_to_the_pinned_unit(self):
        prefix=b'/* example */\n\n#include <vector>\n#include <wx/log.h>\n'
        pane=b'#include <widgets/copperpath_native_pane.h>\n'
        tail=pane+b'#include <widgets/copperpath_pcb_route.h>\nint main();\n'
        raw=prefix+tail
        self.assertEqual(rebuild.pcb_prefix(raw),prefix+pane)
        for bad in (prefix+pane, raw+pane, raw.replace(pane,pane+b'#define X 1\n')):
            with self.assertRaises(ValueError):
                rebuild.pcb_prefix(bad)
        for bad in (b'int f();\n',b'#define A 3\n',b'#include "local.h"\n',b'#if A\n',b'// trick\\\n'):
            with self.assertRaises(ValueError):
                rebuild.pcb_prefix(prefix+bad+tail)
        prefix+=pane
        with tempfile.TemporaryDirectory() as t:
            d=Path(t).resolve()
            source=d/'pcbnew/pcb_edit_frame.cpp'
            source.parent.mkdir()
            source.write_bytes(raw)
            rebuild.write(d/'overlay.json',dict(roots=[]))
            use=['clang','-Xclang','-include-pch','-Xclang','fresh.pch','-Xclang','-include',
                 '-Xclang','cmake_pch.hxx','-o','frame.o','-c',str(source)]
            with patch.object(rebuild,'SOURCE',d):
                emit,cmd,stamp,verify=rebuild.pcb_frame_header(['clang','stub'],use,d,hashlib.sha256(raw).hexdigest())
                self.assertEqual(cmd,use[:-8]+['-Xclang',f'-preamble-bytes={len(prefix)},1']+use[-4:])
                self.assertEqual(Path(emit[-1]).read_bytes(),prefix)
                self.assertEqual(stamp['sha256'],hashlib.sha256(prefix).hexdigest())
                verify()
                for path in (source,Path(emit[-1]),d/'overlay.json'):
                    before=path.read_bytes()
                    path.write_bytes(before+b' ')
                    with self.assertRaises(ValueError):
                        verify()
                    path.write_bytes(before)

    def test_dependency_batch_keeps_order_boundaries_stamps_and_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp).resolve()
            obj = build/'host.o'
            obj.touch()
            frame = build/'frame.cpp'
            first, second, old = (build/name for name in ('a+[1].h', 'b$#.h', 'current.h'))
            wrong = build/'a.h'
            watched = {second:None, wrong:None, first:None, old:obj.stat().st_mtime_ns}
            for space in (False, True):
                if space:
                    watched[build/'extra header.h'] = None
                inputs = [frame, first, second, first, old, build/'a.h.bak', build/'extra header.h']
                raw = b'host.o: ' + b' '.join(map(rebuild.make_token, inputs))
                obj.with_suffix('.o.d').write_bytes(raw)
                proof = hashlib.sha256()
                self.assertEqual(rebuild.dependencies(build, obj, frame, watched, proof),
                                 [second, first] + ([inputs[-1]] if space else []))
                self.assertEqual(proof.digest(), hashlib.sha256(b'host.o\0'+hashlib.sha256(raw).digest()).digest())

    def test_development_optimization_is_exactly_one_frame_and_no_other_flags(self):
        for role, file in [('pcbnew', 'pcb_edit_frame.cpp'), ('eeschema', 'sch_edit_frame.cpp')]:
            args = [rebuild.CLANG,'-DNDEBUG','-O3','-ftrivial-auto-var-init=zero','-c',str(rebuild.SOURCE/role/file)]
            prior = {'other':(args[:-1]+['other.cpp'], []), 'frame':(args, ['pane'])}
            updated, key = rebuild.development_frame(role, prior)
            self.assertEqual(key, 'frame')
            self.assertEqual(list(updated), ['frame', 'other'])
            self.assertEqual(updated['frame'], (args[:2]+['-O1']+args[3:], ['pane']))
            self.assertEqual(args[2], '-O3')
            self.assertEqual(updated['other'], prior['other'])
            for invalid in ({}, {**prior,'alias':prior['frame']}, {'frame':(args+['-Os'], [])},
                            {'frame':(args[1:], [])}):
                with self.assertRaises(ValueError):
                    rebuild.development_frame(role, invalid)

    def test_refreshed_frame_requires_fresh_matching_preamble(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp).resolve()
            directory = out/'pcbnew'
            header = directory/'CMakeFiles/pcbnew_kiface_objects.dir/cmake_pch.hxx'
            header.parent.mkdir(parents=True)
            stub = Path(str(header)+'.cxx')
            stub.write_text('/* generated by CMake */\n')
            flags = [rebuild.CLANG, '-O1', '-DNDEBUG', '-isysroot', '/sdk', '-ftrivial-auto-var-init=zero']
            cmd = flags+['-Xclang','-include','-Xclang',str(header),'-o','a.o','-c','a.cpp']
            emit, use = rebuild.frame_header(cmd, directory, out)
            self.assertEqual(emit, flags+['-Xclang','-emit-pch',*cmd[-8:-4],'-x','c++-header',
                                          '-o',str(out/'frame.pch'),'-c',str(stub)])
            self.assertEqual(use, flags+['-Xclang','-include-pch','-Xclang',str(out/'frame.pch'),*cmd[-8:]])
            for wrong, folder in [(use,directory), (cmd,out/'eeschema'), (cmd[:-1],directory)]:
                with self.assertRaises(ValueError):
                    rebuild.frame_header(wrong, folder, out)
            (out/'frame.pch').touch()
            with self.assertRaises(ValueError):
                rebuild.frame_header(cmd, directory, out)

    def test_resource_hold_leaves_the_fresh_build_path_available(self):
        with tempfile.TemporaryDirectory(dir=rebuild.ROOT/'.runs') as tmp:
            out = Path(tmp)/'pending'
            with (patch.object(rebuild.resources, 'measure', return_value={'passed':False}),
                  patch.object(rebuild,'_build_files') as inputs,
                  self.assertRaises(rebuild.resources.ReviewHeld)):
                rebuild.rebuild('pcbnew', out)
            inputs.assert_not_called()
            self.assertFalse(out.exists())

    def test_sdk_update_reuses_the_text_header_and_retains_flags(self):
        old, new = '/sdk/MacOSX27.0.sdk', Path('/sdk/MacOSX27.3.sdk')
        header = '/build/cmake_pch.hxx'
        args = [rebuild.CLANG, '-isysroot', old, '-Xclang', '-include-pch', '-Xclang', header+'.pch',
                '-Xclang', '-include', '-Xclang', header, '-fPIC', old+'/usr/lib/libcurl.tbd']
        self.assertEqual(rebuild.sdk_arguments(args, new),
                         [rebuild.CLANG, '-isysroot', str(new), *args[7:-1], str(new/'usr/lib/libcurl.tbd')])
        for altered, sdk in ((args[:-4], new), (args, Path('/sdk/MacOSX28.0.sdk')),
                             (args+['-I'+old], new), (args, Path('/tmp/MacOSX27.3.sdk'))):
            with self.assertRaises(ValueError):
                rebuild.sdk_arguments(altered, sdk)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS scratch metadata')
    def test_only_new_verified_link_map_can_be_compacted_and_replayed(self):
        from scripts import verification_scratch
        for fault in ('', 'mismatched links', 'wrong inode', 'altered map', 'active'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                out = root/'.runs'/'fresh'
                out.mkdir(mode=0o700, parents=True)
                image, archive, link = out/'board', out/'board.a', out/'pcb-link.map'
                raw = (b'# Path: ' + os.fsencode(image) + b'\n# Object files:\n[52] ' + os.fsencode(archive)
                       + b'[7](board_commit.cpp.o)\n# Symbols:\n' + b'0xC 0x8 [11] literal\x80\n'*2500
                       + b'0xA0 0x20 [52] ' + rebuild.UNDO_SYMBOL.encode() + b'\n')
                with link.open('xb') as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(raw)
                pin, identity = rebuild._fresh_frame(link, link.stat().st_birthtime - 1)
                proof = {'link_map_sha256':pin}
                result = dict(footprint_undo_link=proof, frame_header_sha256='f'*64)
                if fault == 'mismatched links':
                    result['footprint_add_link'] = {'link_map_sha256':'a'*64}
                rebuild.write(out/'result.json', result)
                if fault == 'wrong inode':
                    identity = (out/'result.json').lstat()
                owner = (os.getpid(), (out.stat().st_dev, out.stat().st_ino), identity)
                if fault == 'altered map':
                    link.write_bytes(raw.replace(b'[52]', b'[32]'))
                before = link.read_bytes()
                with (patch.object(rebuild, 'ROOT', root),
                      patch.object(verification_scratch, 'active_users', return_value=[123] if fault == 'active' else [])):
                    if fault:
                        with self.assertRaises(ValueError):
                            rebuild._compact_build_proof(out, owner, result, link_map=True)
                        self.assertEqual(link.read_bytes(), before)
                        continue
                    self.assertEqual(rebuild._compact_build_proof(out, owner, result, link_map=True),
                                     'verified compressed copy')
                self.assertFalse(link.exists())
                rebuild.verify_undo_link(link, image, archive)
                with self.assertRaisesRegex(ValueError, 'did not resolve'):
                    rebuild.verify_undo_link(link, image, out/'wrong.a')
                (out/'result.json').write_text(json.dumps({'footprint_undo_link':{'link_map_sha256':'b'*64}}))
                with self.assertRaisesRegex(ValueError, 'recorded link'):
                    rebuild.verify_undo_link(link, image, archive)
                (out/'result.json').write_text(json.dumps(result))
                (out/'pcb-link.map.gz').write_bytes(b'torn')
                with self.assertRaisesRegex(ValueError, 'changed'):
                    rebuild.verify_undo_link(link, image, archive)

    def test_link_map_accepts_literal_bytes_and_requires_one_live_symbol_in_our_object(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary).resolve()
            image, archive, link_map = folder/'board', folder/'board.a', folder/'link.map'
            head = b'# Path: ' + os.fsencode(image) + b'\n# Object files:\n[52] ' + os.fsencode(archive)
            head += b'[7](board_commit.cpp.o)\n# Symbols:\n0xC 0x8 [11] literal\x80\n'
            live = b'0xA0 0x20 [52] ' + rebuild.UNDO_SYMBOL.encode() + b'\n'
            link_map.write_bytes(head + live)
            rebuild.verify_undo_link(link_map, image, archive)
            for rows in (live.replace(b'[52]', b'[51]'), b'# Dead Stripped Symbols:\n' + live, live + live):
                link_map.write_bytes(head + rows)
                with self.assertRaisesRegex(ValueError, 'resolve .* to the rebuilt board_commit'):
                    rebuild.verify_undo_link(link_map, image, archive)

    @unittest.skipUnless(Path(rebuild.AR).is_file(), 'Requires the pinned native archiver.')
    def test_only_the_board_reader_can_change_in_the_relinked_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary).resolve()
            reader, neighbor = folder/rebuild.PCB_READER, folder/'unrelated.o'
            original, updated = folder/'original.a', folder/'replacement.a'
            def compile_member(target, symbol, value):
                subprocess.run([rebuild.CLANG, '-x', 'c++', '-c', '-', '-o', target],
                               input=f'int {symbol}() {{ return {value}; }}', text=True, check=True)
            def archive(target):
                subprocess.run([rebuild.AR, 'qc', target, reader, neighbor], capture_output=True, check=True)
            compile_member(reader, 'reader', 1)
            compile_member(neighbor, 'neighbor', 1)
            archive(original)
            compile_member(reader, 'reader', 2)
            archive(updated)
            self.assertEqual(rebuild.verify_board_reader_archive(original, updated, reader), 2)
            compile_member(neighbor, 'neighbor', 2)
            subprocess.run([rebuild.AR, 'r', updated, neighbor], capture_output=True, check=True)
            with self.assertRaisesRegex(ValueError, 'unrelated.o'):
                rebuild.verify_board_reader_archive(original, updated, reader)

    def test_indirect_second_consumer_and_missing_evidence(self):
        with tempfile.TemporaryDirectory(prefix='pane dependency ') as temporary:
            build = Path(temporary).resolve()
            cwd = build/'eeschema'
            cwd.mkdir()
            pane = build/'include/widgets/copperpath_native_pane.h'
            rows, objects = [], []
            for name in ('sch_edit_frame.cpp','eeschema_config.cpp','unrelated.cpp'):
                source = build/'source'/name
                obj = cwd/(name+'.o')
                obj.touch()
                includes = [source,pane] if name != 'unrelated.cpp' else [source]
                deps = b' \\\n  '.join(rebuild.make_token(p) for p in includes)
                Path(str(obj)+'.d').write_bytes(rebuild.make_token(obj.relative_to(build))+b': '+deps+b'\n')
                rows.append(dict(output=str(obj.relative_to(build)),directory=str(cwd),file=str(source),
                                 command=shlex.join([rebuild.CLANG,'-o',obj.name,'-c',str(source)])))
                objects.append(obj.name)
            frame = Path(rows[0]['file'])
            args = (build,'eeschema',rows,[rebuild.CLANG,*objects],{pane:None,frame:None},{frame})
            selected, evidence = rebuild.plan_objects(*args)
            self.assertEqual(set(selected),{'sch_edit_frame.cpp.o','eeschema_config.cpp.o'})
            self.assertEqual(selected['eeschema_config.cpp.o'][1],[str(pane)])
            self.assertEqual(evidence['direct_objects'],3)
            pch = cwd/'cmake_pch.hxx.pch'
            pch.touch()
            Path(str(pch)+'.d').write_bytes(rebuild.make_token(pch.relative_to(build))+b': '+
                    rebuild.make_token(cwd/'cmake_pch.hxx.cxx')+b' '+rebuild.make_token(pane))
            altered = [dict(row, command=row['command']+' -include-pch '+shlex.quote(str(pch))) for row in rows]
            with self.assertRaisesRegex(ValueError, 'inside a precompiled header'):
                rebuild.plan_objects(*args[:2],altered,*args[3:])
            with self.assertRaisesRegex(ValueError,'no matching CMake compilation command'):
                rebuild.plan_objects(*args[:2],rows[:1],*args[3:])
            (cwd/'eeschema_config.cpp.o.d').unlink()
            with self.assertRaises(FileNotFoundError):
                rebuild.plan_objects(*args)
