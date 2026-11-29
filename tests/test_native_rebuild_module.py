"""The schematic pane must be compiled consistently across all CMake consumers."""
from pathlib import Path
import shlex
import tempfile
import unittest

from experiments.native_editor_v1 import rebuild_module as rebuild


class NativeDependencies(unittest.TestCase):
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
            with self.assertRaisesRegex(ValueError,'no matching CMake compilation command'):
                rebuild.plan_objects(*args[:2],rows[:1],*args[3:])
            (cwd/'eeschema_config.cpp.o.d').unlink()
            with self.assertRaises(FileNotFoundError):
                rebuild.plan_objects(*args)
