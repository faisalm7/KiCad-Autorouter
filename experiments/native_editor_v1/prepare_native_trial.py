"""Prepare an owned PCB or schematic trial for the isolated KiCad editors."""

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

from autorouter import gui, placement_clearance, provenance, sexpr
from .prepare_pcb_probe import (BUNDLE, ROOT, checked_run, editor_environment, material,
                                prepare_profile)
from .stage_kicad_source import UPSTREAM_REVISION


SOURCE = ROOT / '.tools/kicad-copperpath-10.0.8'
WX_CONFIG = ROOT / '.tools/wx-ki-0bb586c9-dev/bin/wx-config'
CHECKER = Path(__file__).with_name('review_move.py')
CORE = ROOT / 'experiments/live_editor_v1/probe.py'
EDITORS = {
    'pcbnew': ('native-pcb-trial', '.kicad_pcb', CHECKER, CORE),
    'eeschema': ('native-schematic-trial', '.kicad_sch', Path(__file__).with_name('schematic_check_worker.py'),
                 Path(__file__).with_name('schematic_field_review.py')),
}
PROFILE_DIRS = ('cache', 'config', 'documents', 'third-party', 'inspection', 'tmp')

# The directory must pass KiCad's W_OK probe so it takes its exclusive locks.
# Files, new directory entries and renames in it stay protected by the denial.
INSPECTION_SANDBOX = ('(version 1)(allow default)(deny network*)'
                      '(deny file-write* (subpath (param "SOURCE")))'
                      '(allow file-write-data (literal (param "SOURCE")))'
                      '(allow file-write* (literal (param "PCB_LOCK")) (literal (param "PRO_LOCK")))')


def inspection_source(path):
    board = gui.saved_project_board(path)
    design = [board, board.with_suffix('.kicad_pro'), board.with_suffix('.kicad_sch')]
    for source in design:
        if os.path.lexists(board.parent / ('~' + source.name + '.lck')):
            raise ValueError('The project has an editor lock. Close its existing editor before inspecting.')
    total = 0
    optional = [board.with_suffix(ext) for ext in ('.kicad_dru', '.kicad_prl')]
    for source in [*design, *(p for p in optional if os.path.lexists(p))]:
        info = provenance.canonical(source).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Choose a project with ordinary, unlinked design files.')
        total += info.st_size
    if total > sexpr.MAX_BYTES:
        raise ValueError('The selected PCB, project, root sheet and local rules exceed the 32 MiB inspection limit.')
    return board


def inspection_command(board, run, executable):
    board = inspection_source(board)
    if board.parent == run or board.parent in run.parents or run in board.parents:
        raise ValueError('Keep the saved project separate from the private editor workspace.')
    return ['/usr/bin/sandbox-exec', '-D', 'SOURCE=' + str(board.parent),
            '-D', 'PCB_LOCK=' + str(board.with_name('~' + board.name + '.lck')),
            '-D', 'PRO_LOCK=' + str(board.with_name('~' + board.stem + '.kicad_pro.lck')),
            '-p', INSPECTION_SANDBOX, str(executable), str(board)]


def _private(path):
    info = provenance.canonical(path).lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('The native trial requires private, owned directories.')


def _profile_record(run, runtime, editor='pcbnew'):
    _private(run)
    for directory in PROFILE_DIRS:
        _private(run / directory)
    board, _ = material(run)
    kind, _, checker, core = EDITORS[editor]
    return dict(schema=1, kind=kind, runtime=runtime,
                project=gui.source_inventory(board),
                config=placement_clearance.inventory(run / 'config', max_bytes=512*1024,
                                                     max_files=16, max_entries=24),
                checker_sha256=provenance.file_digest(checker)[0],
                core_sha256=provenance.file_digest(core)[0])


def _validation_runtime(runtime):
    runtime = provenance.canonical(checked_run(runtime))
    manifest = json.loads(provenance.read_bytes(runtime / provenance.MANIFEST, provenance.MAX_MANIFEST_BYTES),
                          object_pairs_hook=provenance._strict_object)
    pins = manifest['immutable_files_sha256']
    identity = provenance.source_identity(runtime,
        {name: pins[name] for name in provenance.module_paths(runtime)})
    if identity.get('native_version') != '10.0.7':
        raise ValueError('Select the verified KiCad 10.0.7 validation runtime.')
    return dict(path=str(runtime), git_head=identity['git_head'],
                manifest_sha256=identity['manifest_sha256'])


def _editor_runtime(editor, runtime):
    if editor == 'eeschema':
        from .schematic_check_worker import tool_identity
        return dict(path=str(BUNDLE), native_version='10.0.8', tool_sha256=tool_identity())
    if editor != 'pcbnew' or runtime is None:
        raise ValueError('Choose the isolated schematic editor or supply the PCB validation runtime.')
    return _validation_runtime(runtime)


def prepare(run, runtime=None, editor='pcbnew', *, example_view=False):
    run = provenance.canonical(checked_run(run))
    validated = _editor_runtime(editor, runtime)
    _, common = prepare_profile(run)
    (run / 'tmp').mkdir(mode=0o700)
    templates = BUNDLE / 'Contents/SharedSupport/template'
    for name in ('fp-lib-table', 'sym-lib-table'):
        raw = provenance.read_bytes(templates / name, 128 * 1024)
        with (common.parent / name).open('xb') as target:
            target.write(raw)
    # KiCad 10's first-run wizard also requires a design-block table.
    # The isolated bundle has no stock design-block libraries. This private
    # empty table keeps its wizard from creating a link to a missing table.
    blocks = templates / 'design-block-lib-table'
    raw = (provenance.read_bytes(blocks, 128 * 1024) if os.path.lexists(blocks)
           else b'(design_block_lib_table (version 7))\n')
    with (common.parent / blocks.name).open('xb') as target:
        target.write(raw)
    if example_view:
        # Both optional sidebars can be reopened from KiCad's View menu.
        # These keys affect only the new private editor window, never project or rule settings.
        panels = dict(show_properties=False)
        if editor == 'pcbnew':
            panels['show_layer_manager'] = False
            settings_version = 5
        else:
            panels['show_schematic_hierarchy'] = False
            settings_version = 3
        layout = dict(meta=dict(version=settings_version), aui=panels,
                      window=dict(size_x=1160, size_y=720, maximized=False))
        with (common.parent / (editor + '.json')).open('x', encoding='utf-8') as stream:
            json.dump(layout, stream)
            stream.write('\n')
    record = _profile_record(run, validated, editor)
    with (run / 'prepared.json').open('x', encoding='utf-8') as stream:
        json.dump(record, stream, indent=2)
        stream.write('\n')
    return record


def _build_files(build, editor_name='pcbnew'):
    if editor_name not in EDITORS:
        raise ValueError('Choose a supported native editor target.')
    build = provenance.canonical(checked_run(build))
    cache = provenance.read_bytes(build / 'CMakeCache.txt').decode('utf-8').splitlines()
    if (f'CMAKE_HOME_DIRECTORY:INTERNAL={SOURCE}' not in cache
            or f'wxWidgets_CONFIG_EXECUTABLE:FILEPATH={WX_CONFIG}' not in cache):
        raise ValueError('Use the pinned KiCad build configured with the built private wxWidgets prefix.')
    revision = subprocess.run(['/usr/bin/git', '-C', str(SOURCE), 'rev-parse', 'HEAD'],
                              check=True, timeout=8, capture_output=True, text=True).stdout.strip()
    if revision != UPSTREAM_REVISION:
        raise ValueError('Use the isolated KiCad 10.0.8 source revision.')
    editor = build / editor_name / (editor_name + '.app') / 'Contents/MacOS' / editor_name
    module = build / 'kicad/KiCad.app/Contents/PlugIns' / ('_' + editor_name + '.kiface')
    files = {}
    for role, path in (('editor', editor), ('module', module)):
        sha, size = provenance.file_digest(path, 512 * 1024**2)
        subprocess.run(['/usr/bin/lipo', '-verify_arch', 'arm64', str(path)],
                       check=True, timeout=8, capture_output=True)
        files[role] = dict(path=str(path), sha256=sha, bytes=size)
    resources = (('bitmap_archive', 'resources/images.tar.gz', 16 * 1024**2),
                 ('api_schema', 'schemas/api.v1.schema.json', 128 * 1024))
    for role, relative, limit in resources:
        path = build / relative
        if not path.is_file():
            raise ValueError('Build bitmap_archive_build and api_schema_build_copy before launch.')
        sha, size = provenance.file_digest(path, limit)
        if not size:
            raise ValueError(f'Empty KiCad build resource {relative}.')
        files[role] = dict(path=str(path), sha256=sha, bytes=size)
    schema_source = SOURCE / 'api/schemas/api.v1.schema.json'
    if files['api_schema']['sha256'] != provenance.file_digest(schema_source)[0]:
        raise ValueError('The generated plugin API schema differs from the pinned KiCad source.')
    return files


def start_editor(run, build, *, stderr=subprocess.DEVNULL, expected_files=None, record_trial_state=True,
                 frame_example=False, inspect_board=None):
    """Start the prepared project and return the process for foreground observation."""
    run = provenance.canonical(checked_run(run))
    _private(run)
    prepared = json.loads(provenance.read_bytes(run / 'prepared.json'),
                          object_pairs_hook=provenance._strict_object)
    matches = [name for name, (kind, *_) in EDITORS.items() if prepared.get('kind') == kind]
    if len(matches) != 1:
        raise ValueError('The prepared trial has an unknown editor kind.')
    editor = matches[0]
    runtime = _editor_runtime(editor, Path(prepared['runtime']['path']))
    if prepared != _profile_record(run, runtime, editor):
        raise ValueError('The prepared project, profile or validator changed.')
    launch = run / 'launch.json'
    if os.path.lexists(launch) or os.path.lexists(run / 'native-jobs'):
        raise ValueError('This profile already has a trial. Verify it or prepare a fresh profile.')
    files = _build_files(build, editor)
    if expected_files is not None and {role: item['sha256'] for role, item in files.items()} != expected_files:
        raise ValueError('The installed editor or a required resource has changed since its walkthrough.')
    board, _ = material(run)
    _, suffix, checker, _ = EDITORS[editor]
    document = board.with_suffix(suffix)
    env = editor_environment(run)
    stock = BUNDLE / 'Contents/SharedSupport'
    # The unbundled editor can initialize embedded Python before KiCad installs
    # its build-directory paths. Use the standard library from the linked framework.
    python_home = BUNDLE / 'Contents/Frameworks/Python.framework/Versions/3.9'
    if not (python_home / 'lib/python3.9/encodings/__init__.py').is_file():
        raise ValueError('The isolated KiCad Python standard library is missing.')
    env['PYTHONHOME'] = str(python_home)
    env.update(KICAD10_FOOTPRINT_DIR=str(stock / 'footprints'), KICAD10_SYMBOL_DIR=str(stock / 'symbols'))
    env.update(TMPDIR=str(run / 'tmp'), KICAD_RUN_FROM_BUILD_DIR='1',
               COPPERPATH_NATIVE_DOCUMENT=str(document), COPPERPATH_NATIVE_PROOF_WRITES='1',
               COPPERPATH_NATIVE_PROOF_READBACK='1' if record_trial_state else '0',
               COPPERPATH_NATIVE_SESSION=str(run), COPPERPATH_NATIVE_PYTHON=sys.executable,
               COPPERPATH_NATIVE_RUNTIME=runtime['path'], COPPERPATH_NATIVE_CHECKER=str(checker))
    if frame_example and editor == 'eeschema':
        env['COPPERPATH_NATIVE_EXAMPLE_VIEW'] = str(document)
    command = [files['editor']['path'], str(document)]
    if inspect_board is not None:
        if editor != 'pcbnew' or not frame_example or not expected_files or record_trial_state:
            raise ValueError('Protected inspection requires the verified Finder PCB profile.')
        command = inspection_command(inspect_board, run, files['editor']['path'])
        document = Path(command[-1])
        env['COPPERPATH_NATIVE_INSPECT_SOURCE'] = str(document)
        env['COPPERPATH_NATIVE_PROOF_WRITES'] = '0'
    if frame_example and editor == 'pcbnew':
        env['COPPERPATH_NATIVE_OPEN_BOARD'] = str(document)
    with launch.open('x', encoding='utf-8') as stream:
        receipt = dict(schema=1, status='starting', files=files, project=str(document), runtime=runtime)
        if inspect_board is not None:
            receipt['mode'] = 'protected PCB inspection'
        try:
            process = subprocess.Popen(command, cwd=document.parent, env=env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=stderr)
            receipt.update(status='launched', pid=process.pid)
        except OSError:
            receipt['status'] = 'launch_failed'
            raise
        finally:
            json.dump(receipt, stream, indent=2)
            stream.write('\n')
    return process


def open_editor(run, build):
    return start_editor(run, build).pid


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path)
    parser.add_argument('--editor', choices=tuple(EDITORS), default='pcbnew')
    parser.add_argument('--runtime', type=Path)
    args = parser.parse_args()
    runtime = args.runtime.absolute() if args.runtime else None
    print(json.dumps(prepare(args.run.absolute(), runtime, args.editor)))
