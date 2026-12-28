"""The schematic pane must be compiled consistently across all CMake consumers."""
import hashlib
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from experiments.native_editor_v1 import rebuild_module as rebuild


class NativeDependencies(unittest.TestCase):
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
            prior = {'frame':(args, ['pane']), 'other':(args[:-1]+['other.cpp'], [])}
            updated, key = rebuild.development_frame(role, prior)
            self.assertEqual(key, 'frame')
            self.assertEqual(updated['frame'], (args[:2]+['-O1']+args[3:], ['pane']))
            self.assertEqual(args[2], '-O3')
            self.assertEqual(updated['other'], prior['other'])
            for invalid in ({}, {**prior,'alias':prior['frame']}, {'frame':(args+['-Os'], [])},
                            {'frame':(args[1:], [])}):
                with self.assertRaises(ValueError):
                    rebuild.development_frame(role, invalid)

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
