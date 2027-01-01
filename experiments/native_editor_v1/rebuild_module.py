"""Rebuild one native editor module in fresh output from the provisioned KiCad 10.0.8 CMake tree."""
import argparse
from contextlib import contextmanager
from functools import lru_cache
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time

from autorouter import provenance, runner
from . import resources
from .native_examples import BUILD, BUILD_HASHES
from .prepare_native_trial import SOURCE, _build_files
from .stage_kicad_source import ASSETS, HEADERS, PATCHES, ROOT, UPSTREAM, UPSTREAM_REVISION


PEAK = 300 * 1024**2
COMPACT_IMAGE_LIMIT = 64 * 1024**2
# Stop the sequential schedule before the next phase if a finished directory
# exceeds its retention limit. Active jobs still have their full PEAK allowance.
FRAME_RETAINED = 176 * 1024**2
TESTS_RETAINED = 96 * 1024**2
# Tighter *finished* limits for a serialized install followed by a separate
# editor review. Never use these as allowances for running jobs.
SERIAL_RETAINED = dict(pcbnew=148 << 20, eeschema=94 << 20, tests=52 << 20, rollback=216 << 20)
CLANG = '/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/clang++'
AR = str(Path(CLANG).with_name('ar'))
PCB_READER = 'pcb_io_kicad_sexpr_parser.cpp.o'
PCB_READER_KEY = 'pcb-reader/' + PCB_READER
PCB_READER_OBJECT = Path('common/CMakeFiles/pcbcommon.dir/__/pcbnew/pcb_io/kicad_sexpr', PCB_READER)
PCB_UNDO = 'board_commit.cpp.o'
PCB_UNDO_KEY = 'pcb-undo/' + PCB_UNDO
PCB_FOOTPRINT = 'footprint.cpp.o'
PCB_FOOTPRINT_KEY = 'pcb-footprint/' + PCB_FOOTPRINT
PCB_ARCHIVE_OBJECTS = {PCB_READER_OBJECT: PCB_READER_KEY,
                       Path('common/CMakeFiles/pcbcommon.dir/__/pcbnew', PCB_UNDO): PCB_UNDO_KEY,
                       Path('common/CMakeFiles/pcbcommon.dir/__/pcbnew', PCB_FOOTPRINT): PCB_FOOTPRINT_KEY}
PCB_ARCHIVE_SHA256 = '8772f4ea17db67c05e7b3711a290e2315709f8a05588e50f3ca9f99a2539b71e'
UNDO_SYMBOL = '__ZN12BOARD_COMMIT9MakeImageEP8EDA_ITEM'
FOOTPRINT_ADD_SYMBOL = '__ZN9FOOTPRINT3AddEP10BOARD_ITEM8ADD_MODEb'


def write(path, value):
    with path.open('x', encoding='utf-8') as output:
        json.dump(value, output, indent=2, sort_keys=True)
        output.write('\n')


def compact_pair_headroom(folder, app, *, completed=None, sequential=False, linked_tests=None,
                          staged_review=False, installed=None):
    """Forecast both frames, one linked test, the retained update and one editor review.

    Call before the first build and again with each completed image, including
    both before installation. For the sequential schedule recheck after linked
    tests too. Each step must fit at its full peak and leave a measured bounded
    result before continuing. No credit for cloning, deletion or future space.
    The ordinary per-step checks, including the installer's own peak, still apply.
    For staged_review, wait for installation to exit, pass the actual retained
    rollback directory as installed, and require the final gate before review.
    """
    from . import install_workspace as workspace
    modules = workspace.host.MODULES
    completed = {} if completed is None else completed
    if set(modules) != {'pcbnew', 'eeschema'} or not completed.keys() <= modules.keys():
        raise ValueError('Expected the two native editors only.')
    if type(sequential) is not bool or (linked_tests is not None and
            (not sequential or completed.keys() != modules.keys())):
        raise ValueError('Count linked tests only after both sequential builds.')
    if (type(staged_review) is not bool or staged_review and not sequential
            or installed is not None and (not staged_review or linked_tests is None)):
        raise ValueError('Staged review requires sequential builds and completed linked checks before installation.')
    sizes = {}
    volume = provenance.canonical(folder).stat().st_dev
    for role, relative in modules.items():
        images = [app/relative]
        if role in completed:
            images.append(completed[role])
        measured = []
        for image in images:
            info = workspace.host.regular(provenance.canonical(image)).stat()
            if info.st_dev != volume or not 0 < info.st_size <= COMPACT_IMAGE_LIMIT:
                raise resources.ReviewHeld('The compact plan needs same-volume editor images of at most 64 MiB each.')
            measured.append(info.st_size)
        sizes[role] = max(measured) if role in completed else COMPACT_IMAGE_LIMIT
    parts = dict(remaining_editor_builds=PEAK*(len(modules)-len(completed)), linked_tests=PEAK,
                 retained_install=workspace.update_peak_bytes(sum(sizes.values()), artwork=True),
                 editor_review=resources.GIB, receipts=64*1024**2)
    if sequential:
        retained = {}
        def finished(name, path, limit):
            path = provenance.canonical(path)
            if (path.parent != provenance.canonical(folder) or path.stat().st_dev != volume
                    or not path.is_dir() or path.name in retained):
                raise resources.ReviewHeld('Expected separate build directories on this volume.')
            used = runner._workdir_bytes(path, limit)
            if not 0 < used <= limit:
                raise resources.ReviewHeld(f'{name} does not fit the sequential retention limit.')
            retained[path.name] = used

        limits = SERIAL_RETAINED if staged_review else dict.fromkeys(modules, FRAME_RETAINED)
        for role, image in completed.items():
            finished(role, image.parent, limits[role])
        if linked_tests is not None:
            finished('Linked tests', linked_tests, limits.get('tests', TESTS_RETAINED))
        if installed is not None:
            finished('Retained installation', installed, limits['rollback'])
            note = workspace._read_note(installed/'updated.json')
            if (note.get('edition') != workspace.host.digest(app/workspace.EDITION)
                    or note.get('host') != workspace.host.digest(app/workspace.host.MANIFEST)):
                raise resources.ReviewHeld('Inspect the installed edition and its recovery records before review.')
        # Already retained files are reflected in available space. Bound every
        # remaining stage on top of all the outputs that must survive until it.
        pending = sorted((limits[k] for k in modules if k not in completed), reverse=True)
        if linked_tests is None:
            pending.append(limits.get('tests', TESTS_RETAINED))
        phases = [sum(pending[:i]) + PEAK for i in range(len(pending))]
        if staged_review:
            # The app is closed during signing. Charge all signing/recovery
            # scratch at once, then the capped retained result during review.
            # After installation, actual retained bytes are already on disk.
            if installed is None:
                phases.append(sum(pending) + parts['retained_install'])
            phases.append(sum(pending) + (0 if installed is not None else limits['rollback'])
                          + parts['editor_review'])
        else:
            phases.append(sum(pending) + parts['retained_install'] + parts['editor_review'])
        peak = max(phases) + parts['receipts']
        return dict(resources.headroom(folder, peak, 'Sequential editor pair and native checks'),
                    phase_peaks_before_receipts=phases, pending_retention_limits=pending,
                    staged_review=staged_review, rollback_limit=limits.get('rollback'),
                    measured_retained=retained, receipts=parts['receipts'],
                    retained_install=parts['retained_install'], editor_review=parts['editor_review'],
                    image_budget_bytes=sizes)
    return dict(resources.headroom(folder, sum(parts.values()), 'Compact editor pair and native checks'),
                forecast_bytes=parts, image_budget_bytes=sizes)


def run_build_step(out, directory, tag, command, env, timeout):
    """Run one compiler or packaging command in the bounded, offline native build lane."""
    # Earlier steps already consume part of this one directory's cap. Recheck
    # remaining space before the next tool, even on a long-running rebuild.
    before = runner._workdir_bytes(out, PEAK)
    if before > PEAK:
        raise resources.ReviewHeld('The editor build directory already exceeds its storage budget.')
    space = resources.headroom(out, PEAK - before, tag)
    policy = '(version 1)(allow default)(deny network*)(deny file-write*)(allow file-write* (subpath (param "OUTPUT")) (literal "/dev/null"))'
    argv = ['/usr/bin/sandbox-exec', '-D', 'OUTPUT='+str(out), '-p', policy, sys.executable, '-I', '-B', '-c',
            'import os,sys;os.chdir(sys.argv[1]);os.execv(sys.argv[2],sys.argv[2:])', str(directory), *map(str, command)]
    receipt = runner.run(argv, cwd=out, log=out/(tag+'.log'), env=env, timeout=timeout,
                         max_group_rss_bytes=2*1024**3, max_workdir_bytes=PEAK)
    receipt['cost_nano_usd'] = 0  # Offline build, no inference or remote worker.
    receipt['storage'] = dict(before_logical_bytes=before, forecast=space)
    try:
        after = runner._workdir_bytes(out, PEAK)
        available = shutil.disk_usage(out).free
        receipt['storage'].update(after_logical_bytes=after, free_after_bytes=available,
                                  within_limits=after <= PEAK and available >= resources.SPACE_RESERVE)
    except (OSError, RuntimeError) as error:
        receipt['storage'].update(within_limits=False, measurement_error=type(error).__name__)
    write(out/(tag+'.json'), receipt)
    if receipt['status'] != 'success' or not receipt['cleanup_complete']:
        raise ValueError(f'{tag} failed. Its full log and runner receipt are retained at {out}.')
    if not receipt['storage']['within_limits']:
        raise resources.ReviewHeld(f'{tag} finished but storage headroom could not be confirmed. Inspect its receipt.')
    return receipt


def stage_overlay(out, role):
    """Recreate the checked-in patches on pristine git blobs without modifying the provisioned source."""
    tree = out/'source'
    tree.mkdir()
    env = dict(PATH='/usr/bin:/bin', GIT_CEILING_DIRECTORIES=str(out), GIT_OPTIONAL_LOCKS='0',
               GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null')

    def git(where, *args):
        return subprocess.run(['/usr/bin/git','-C',where,*args], check=True, capture_output=True,
                              timeout=20, env=env).stdout

    if git(SOURCE,'remote','get-url','origin').decode().strip() not in UPSTREAM:
        raise ValueError('The provisioned KiCad checkout has an unknown upstream.')
    covered, host_sources, patch_pins = set(), set(), {}
    for patch in PATCHES:
        raw = provenance.read_bytes(patch)
        patch_pins[patch.name] = hashlib.sha256(raw).hexdigest()
        paths = {Path(p.decode()) for p in re.findall(rb'^\+\+\+ b/([\w./-]+)$', raw, re.M)}
        if not paths or any(p.is_absolute() or '..' in p.parts or p.suffix not in ('.h','.cpp') for p in paths):
            raise ValueError('The source patch is outside this native build scope.')
        for path in paths - covered:
            target = tree/path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(git(SOURCE,'show',f'{UPSTREAM_REVISION}:{path}'))
        covered.update(paths)
        if patch == PATCHES[0]:
            host_sources.update(p for p in paths if p.parts[0] == role and p.suffix == '.cpp')
        git(tree,'apply','--check',str(patch))
        git(tree,'apply',str(patch))
    headers = set()
    for name, mapped in HEADERS.items():
        rel = Path('include/widgets', 'copperpath_'+mapped+'.h')
        headers.add(rel)
        (tree/rel).parent.mkdir(parents=True,exist_ok=True)
        (tree/rel).write_bytes(provenance.read_bytes(ASSETS/(name+'.h')))
    status = git(SOURCE,'status','--porcelain','-z','--untracked-files=all')
    if any(Path(row[3:].decode()) not in covered | headers for row in status.split(b'\0') if row):
        raise ValueError('A provisioned KiCad source change is outside the pinned patches and pane headers.')
    watched = {}
    mounts, pins = [], {}
    for rel in sorted(covered | headers):
        live, staged = SOURCE/rel, tree/rel
        raw = provenance.read_bytes(staged)
        pins[str(rel)] = hashlib.sha256(raw).hexdigest()
        same = live.exists() and provenance.read_bytes(live) == raw
        if not same:
            mounts.append({'type':'file','name':str(live),'external-contents':str(staged)})
        # Include every pane consumer and every patched host translation unit. For matching snapshot
        # inputs also catch any object older than the provisioned source it claims to implement.
        watched[live] = None if not same or rel in headers or rel in host_sources else live.stat().st_mtime_ns
    write(out/'overlay.json', {'version':0,'use-external-names':False,'roots':mounts})
    required = {SOURCE/p for p in host_sources}
    required.update(p for p, stamp in watched.items() if stamp is None and p.suffix == '.cpp' and p.is_relative_to(SOURCE/role))
    return watched, required, {'patches':patch_pins, 'effective_sources':pins}


def make_token(path):
    return str(path).replace('$','$$').replace(' ','\\ ').replace('#','\\#').encode()


@lru_cache(maxsize=2)
def _watched_tokens(paths):
    tokens = tuple(map(make_token, paths))
    # In a Make path a space may itself be escaped. Keep the exact
    # per-path search there rather than tokenizing such paths.
    if not tokens or any(b' ' in token for token in tokens):
        return tokens, None
    return tokens, re.compile(b' (?:' + b'|'.join(map(re.escape, tokens)) + b')(?= )')


def dependencies(build, obj, source, watched, proof):
    dep = Path(str(obj)+'.d')
    raw = provenance.read_bytes(dep, 4*1024**2)
    output, sep, body = raw.partition(b':')
    if not sep or output.strip() != make_token(obj.relative_to(build)):
        raise ValueError(f'The dependency file does not identify its CMake object: {dep}')
    body = b' ' + body.replace(b'\\\n',b' ').replace(b'\t',b' ').strip() + b' '
    if b' '+make_token(source)+b' ' not in body:
        raise ValueError(f'The source is absent from its dependency file: {source}')
    proof.update(output+b'\0'+hashlib.sha256(raw).digest())
    modified = obj.stat().st_mtime_ns
    tokens, pattern = _watched_tokens(tuple(watched))
    # One pass over each dependency body. Keep original watch order,
    # exact boundaries (including adjacent hits), timestamps and raw proof.
    hits = {m[0][1:] for m in pattern.finditer(body)} if pattern else None
    return [key for (key, stamp), token in zip(watched.items(), tokens)
            if (stamp is None or modified < stamp)
            and (token in hits if hits is not None else b' '+token+b' ' in body)]


def link_objects(build, role, args):
    """Map the link's direct objects and each local static archive to its CMake members."""
    cwd = build/role
    if any(a.startswith('@') or 'filelist' in a or 'force_load' in a or a == '-Xlinker' for a in args):
        raise ValueError('Unsupported indirect inputs in the native link command.')
    direct = {cwd/a:a for a in args if a.endswith('.o')}
    if not direct or any(args.count(a) != 1 for a in direct.values()):
        raise ValueError('The native link object mapping is missing or ambiguous.')
    objects = dict(direct)
    for archive in sorted({(cwd/a).resolve(strict=True) for a in args if a.endswith('.a')}):
        if not archive.is_relative_to(build):
            raise ValueError(f'Unsupported external static archive: {archive}')
        scripts = []
        for path in archive.parent.glob('CMakeFiles/*.dir/link.txt'):
            cmd = shlex.split(path.read_text().splitlines()[0])
            if len(cmd) >= 3 and Path(cmd[0]).name == 'ar' and (archive.parent/cmd[2]).resolve() == archive:
                scripts.append(cmd)
        if len(scripts) != 1 or scripts[0][1] != 'qc' or not scripts[0][3:] or not all(a.endswith('.o') for a in scripts[0][3:]):
            raise ValueError(f'No complete static archive member mapping: {archive}')
        for arg in scripts[0][3:]:
            obj = (archive.parent/arg).resolve(strict=True)
            if obj in objects:
                raise ValueError(f'Duplicate native link object: {obj}')
            objects[obj] = None
    return objects


def plan_objects(build, role, rows, link, watched, required):
    objects = link_objects(build, role, link)
    commands = {}
    for row in rows:
        key = build/row['output']
        if key in objects:
            if key in commands:
                raise ValueError(f'Ambiguous compile command for {key}')
            commands[key] = row
    if commands.keys() != objects.keys():
        raise ValueError('A linked object has no matching CMake compilation command.')
    result, found, pchs = {}, set(), set()
    proof = hashlib.sha256()
    for obj in sorted(objects):
        row = commands[obj]
        args, cwd, source = shlex.split(row['command']), Path(row['directory']), Path(row['file'])
        if args.count('-c') != 1 or args.count('-o') != 1 or Path(args[args.index('-c')+1]) != source or (cwd/args[args.index('-o')+1]).resolve() != obj:
            raise ValueError(f'The compiler command does not identify its source and output: {obj}')
        pchs.update(Path(p) for p in args if p.endswith('.pch'))
        reasons = dependencies(build, obj, source, watched, proof)
        if reasons:
            key = objects[obj]
            if (role == 'pcbnew' and key is None and obj.relative_to(build) in PCB_ARCHIVE_OBJECTS
                    and cwd == build/'common' and '../common/libpcbcommon.a' in link):
                key = PCB_ARCHIVE_OBJECTS[obj.relative_to(build)]
            elif key is None or cwd != build/role:
                raise ValueError(f'Affected source requires a new archive or unsupported compiler: {source}')
            if args[0] != CLANG:
                raise ValueError(f'Unsupported native compiler: {args[0]}')
            found.add(source)
            result[key] = (args, [str(p) for p in reasons])
    for pch in sorted(pchs):
        pch_source = pch.with_suffix('').with_suffix('.hxx.cxx')
        if dependencies(build, pch, pch_source, watched, proof):
            raise ValueError(f'A native header changed inside a precompiled header: {pch}')
    if not result or not required <= found:
        raise ValueError(f'Incomplete affected host source mapping: {sorted(map(str,required-found))}')
    return result, {'direct_objects':sum(v is not None for v in objects.values()),
                    'archive_objects':sum(v is None for v in objects.values()), 'precompiled_headers':len(pchs),
                    'dependency_files_sha256':proof.hexdigest()}


def verify_board_reader_archive(original, replacement, reader, *, undo=None, footprint=None):
    """Each replaced member must be its new object. Every other member must remain exact."""
    def members(path):
        names = subprocess.check_output([AR, '-t', path], text=True, timeout=10).splitlines()
        return [name for name in names if name not in ('__.SYMDEF', '__.SYMDEF SORTED')]

    expected = members(original)
    changed = {name:path for name,path in ((PCB_READER,reader),(PCB_UNDO,undo),(PCB_FOOTPRINT,footprint)) if path is not None}
    if (not changed or not changed.keys() <= set(expected) or members(replacement) != expected or len(set(expected)) != len(expected)
            or any(Path(name).name != name or not name.endswith('.o') for name in expected)):
        raise ValueError('Unexpected members or order in the replacement PCB archive.')
    for name in expected:
        def payload(path):
            return subprocess.check_output([AR, '-p', path, name], timeout=10)
        before = provenance.read_bytes(changed[name], 32*1024**2) if name in changed else payload(original)
        if before != payload(replacement):
            raise ValueError(f'Unexpected archived object content: {name}')
    return len(expected)


def _map_pin(result):
    pins = {result[key]['link_map_sha256']
            for key in ('footprint_add_link', 'footprint_undo_link') if key in result}
    if len(pins) != 1:
        raise ValueError('Expected one shared PCB linker map digest.')
    return pins.pop()


@contextmanager
def _map_lines(path):
    if os.path.lexists(path) or path.name != 'pcb-link.map':
        with provenance._regular(path, 128 << 20) as (raw, _):
            yield raw
        return
    # Reopen the exact verified bytes without creating another expanded file.
    expected = _map_pin(json.loads(provenance.read_bytes(path.parent/'result.json')))
    with io.BytesIO() as raw:
        if _compressed_hash(path.parent, link_map=True, sink=raw) != expected:
            raise ValueError('Stored linker map differs from the recorded link.')
        raw.seek(0)
        yield raw


def verify_linked_member(link_map, image, archive, object_name, symbol_name):
    """Require the live symbol to come from this module's replacement archive member."""
    outputs, section, objects, symbols = [], b'', [], []
    member = re.compile(re.escape(os.fsencode(archive)) + rb'(?:\[\d+\])?\(' + re.escape(object_name.encode()) + rb'\)')
    symbol = symbol_name.encode('ascii')
    with _map_lines(link_map) as raw:
        for line in raw:
            # Darwin maps can contain arbitrary literal bytes in unrelated symbols.
            line = line.strip()
            if line.startswith(b'# Path: '):
                outputs.append(line.removeprefix(b'# Path: '))
            elif line.startswith(b'#') and line.endswith(b':'):
                section = line
            elif section == b'# Object files:':
                row = re.fullmatch(rb'\[\s*(\d+)\]\s+(.+)', line)
                if row and member.fullmatch(row[2]):
                    objects.append(int(row[1]))
            elif section == b'# Symbols:' and line.endswith(symbol):
                row = re.fullmatch(rb'0x[0-9a-fA-F]+\s+0x[0-9a-fA-F]+\s+\[\s*(\d+)\]\s+' + re.escape(symbol), line)
                if row:
                    symbols.append(int(row[1]))
    if outputs != [os.fsencode(image)] or len(objects) != 1 or objects != symbols:
        raise ValueError(f'The linked PCB module did not resolve {symbol_name} to the rebuilt {object_name}.')


def verify_undo_link(link_map, image, archive):
    verify_linked_member(link_map, image, archive, PCB_UNDO, UNDO_SYMBOL)


def sdk_arguments(args, sdk):
    """Retarget only the generated SDK paths. Reparse the same CMake header with current clang."""
    if args[0] != CLANG or args.count('-isysroot') != 1:
        raise ValueError('Unrecognized CMake SDK arguments.')
    old = Path(args[args.index('-isysroot')+1])
    if (not old.is_absolute() or old.parent != sdk.parent
            or any(not re.fullmatch(r'MacOSX27\.\d+\.sdk', p.name) for p in (old, sdk))):
        raise ValueError('This provisioned build requires the same Xcode and SDK major version.')
    result = [str(sdk / Path(a).relative_to(old)) if Path(a).is_relative_to(old) else a for a in args]
    if '-include-pch' in result:
        i = result.index('-include-pch') - 1
        chunk = result[i:i+8]
        if (len(chunk) != 8 or chunk[:3] != ['-Xclang','-include-pch','-Xclang']
                or chunk[4:7] != ['-Xclang','-include','-Xclang']
                or not chunk[7].endswith('/cmake_pch.hxx') or chunk[3] != chunk[7] + '.pch'):
            raise ValueError('The PCH must have its matching CMake text header.')
        del result[i:i+4]
    if any(a.endswith('.pch') or (old != sdk and str(old) in a) for a in result):
        raise ValueError('An old SDK path or compiled header remains.')
    return result


def development_frame(role, selected):
    """Retain the generated command except for the editor frame optimization level."""
    frame = SOURCE/role/{'pcbnew':'pcb_edit_frame.cpp', 'eeschema':'sch_edit_frame.cpp'}[role]
    matches = [key for key,(args,_) in selected.items() if args[args.index('-c')+1] == str(frame)]
    if len(matches) != 1:
        raise ValueError('Expected one affected editor frame in the native build.')
    key, = matches
    args, reasons = selected[key]
    if args[0] != CLANG or [flag for flag in args if flag.startswith('-O')] != ['-O3']:
        raise ValueError('Unexpected editor frame optimization flags.')
    command = args.copy()
    command[command.index('-O3')] = '-O1'
    # Try the memory-limiting translation unit first. Keep link order from CMake.
    others = {obj: inputs for obj, inputs in selected.items() if obj != key}
    return {key:(command, reasons), **others}, key


def frame_header(args, directory, out):
    """Split CMake's text preamble into a fresh PCH for this compiler, overlay and SDK only."""
    include = ['-Xclang', '-include', '-Xclang']
    if (args[-8:-5] != include or args[-4] != '-o' or args[-2] != '-c'
            or args.count('-include') != 1 or '-include-pch' in args
            or any(arg.endswith('.pch') for arg in args)):
        raise ValueError('Expected one refreshed text header in the editor frame command.')
    header = Path(args[-5])
    if header != directory/'CMakeFiles'/(directory.name+'_kiface_objects.dir')/'cmake_pch.hxx':
        raise ValueError('The editor preamble belongs to another target.')
    stub = Path(str(header)+'.cxx')
    if provenance.read_bytes(stub, 1024).strip() != b'/* generated by CMake */':
        raise ValueError('Unexpected CMake preamble source.')
    target = out/'frame.pch'
    if target.exists() or target.is_symlink():
        raise ValueError('A fresh precompiled header is required.')
    emit = args[:-8] + ['-Xclang', '-emit-pch', *include, str(header),
                       '-x', 'c++-header', '-o', str(target), '-c', str(stub)]
    use = args[:-8] + ['-Xclang', '-include-pch', '-Xclang', str(target)] + args[-8:]
    return emit, use


def pcb_prefix(raw):
    """Precompile through the shared pane, leaving PCB transactions in the editor unit."""
    marker = b'#include <widgets/copperpath_native_pane.h>\n'
    prefix, found, rest = raw.partition(marker)
    if (not found or marker in rest or not rest.startswith(b'#include <widgets/copperpath_pcb_route.h>\n')
            or not prefix.startswith(b'/*') or len(prefix)+len(marker) > 32768):
        raise ValueError('Unrecognized PCB frame include boundary.')
    comment, end, directives = prefix.partition(b'*/')
    lines = [line for line in directives.split(b'\n') if line.strip()]
    if (not end or b'\\' in comment or not prefix.endswith(b'\n') or not lines
            or any(not re.fullmatch(rb'#include <[a-zA-Z0-9_./-]+>', line) for line in lines)):
        raise ValueError('Only the pinned leading angle includes can be precompiled.')
    return prefix + marker


def pcb_frame_header(emit, use, out, expected):
    # -preamble-bytes applies to this translation unit alone. Keep the entire
    # original source in the VFS. Recheck the exact prefix on both sides of
    # compilation so a stale PCH cannot cause source bytes to be skipped.
    name = 'pcbnew/pcb_edit_frame.cpp'
    source = SOURCE/name
    if use[-1] != str(source) or use[-8:-5] != ['-Xclang','-include','-Xclang']:
        raise ValueError('PCB frame input changed.')
    overlay = out/'overlay.json'
    vfs = provenance.read_bytes(overlay)
    entries = [Path(row['external-contents']) for row in json.loads(vfs)['roots'] if row['name']==str(source)]
    if entries and entries != [out/'source'/name]:
        raise ValueError('Unexpected PCB frame overlay.')
    effective = entries[0] if entries else source
    raw = provenance.read_bytes(effective)
    prefix = pcb_prefix(raw)
    header = out/'pcb-prefix.h'
    with header.open('xb') as f:
        f.write(prefix)

    def verify():
        if (hashlib.sha256(raw).hexdigest() != expected or provenance.read_bytes(effective) != raw
                or provenance.read_bytes(header) != prefix or provenance.read_bytes(overlay) != vfs):
            raise ValueError('PCB frame source or preamble changed.')

    verify()
    # The generated CMake header is already in the PCH ahead of the prefix.
    # Keep the compiler's own PCH validation enabled and start at the next line.
    use = use[:-8] + ['-Xclang', f'-preamble-bytes={len(prefix)},1'] + use[-4:]
    stamp = dict(bytes=len(prefix), sha256=hashlib.sha256(prefix).hexdigest(), frame=expected)
    return emit[:-1]+[str(header)], use, stamp, verify


def verified_frame_hash(out):
    """Check either generation of the build proof. Never use a compact PCH to compile."""
    header = out/'frame.pch'
    if os.path.lexists(header):
        return provenance.file_digest(header, PEAK)[0]
    return _compressed_hash(out)


def _proof_names(out, link_map, linked_test):
    if linked_test:
        if link_map or out.name != 'linked-tests':
            raise ValueError('Unexpected location for the linked test image.')
        return 'test', 'test-storage.json'
    return ('pcb-link.map', 'pcb-link-storage.json') if link_map else ('frame.pch', 'frame-storage.json')


def _verified_xz_chunks(path, limit, proof):
    """Check the whole file before decoding, then feed the same bytes in bounded chunks."""
    with provenance._regular(path, limit) as (source, size):
        if size != proof['xz_bytes']:
            raise ValueError('Stored compiler output changed.')
        remaining, pins, packed = size, [], hashlib.sha256()
        while remaining:
            count = min(remaining, 256 * 1024)
            data = source.read(count)
            if len(data) != count:
                raise ValueError('Incomplete compiler storage read.')
            packed.update(data)
            pins.append((count, hashlib.sha256(data).digest()))
            remaining -= count
        if source.read(1) or packed.hexdigest() != proof['xz_sha256']:
            raise ValueError('Stored compiler output changed.')
        source.seek(0)
        for count, pin in pins:
            data = source.read(count)
            if len(data) != count or hashlib.sha256(data).digest() != pin:
                raise ValueError('Stored compiler output changed during readback.')
            yield data
        if source.read(1):
            raise ValueError('Unexpected trailing compiler data.')


def _compressed_hash(out, *, link_map=False, linked_test=False, sink=None):
    name, record = _proof_names(out, link_map, linked_test)
    limit = 128 << 20 if link_map else PEAK
    proof = json.loads(provenance.read_bytes(out/record, 16384))
    codec = proof.get('encoding', 'gzip')
    if codec not in ('gzip', 'xz'):
        raise ValueError('Unknown compiler storage format.')
    value = hashlib.sha256()
    size = 0
    def consume(chunk):
        nonlocal size
        size += len(chunk)
        if size > limit:
            raise ValueError('Stored compiler output exceeds build limit.')
        value.update(chunk)
        if sink is not None:
            sink.write(chunk)
    if codec == 'xz':
        import lzma
        decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=32 << 20)
        try:
            for block in _verified_xz_chunks(out/(name+'.xz'), limit, proof):
                if decoder.eof:
                    raise ValueError('Expected one complete compressed build file.')
                consume(decoder.decompress(block, max_length=1024**2))
                while not decoder.eof and not decoder.needs_input:
                    consume(decoder.decompress(b'', max_length=1024**2))
        except lzma.LZMAError as exc:
            raise ValueError('Invalid compiler output compression.') from exc
        if not decoder.eof or decoder.unused_data:
            raise ValueError('Expected one complete compressed build file.')
    else:
        packed = provenance.read_bytes(out/(name+'.gz'), limit)
        if len(packed) != proof['gzip_bytes'] or hashlib.sha256(packed).hexdigest() != proof['gzip_sha256']:
            raise ValueError('Stored compiler output changed.')
        with gzip.GzipFile(fileobj=io.BytesIO(packed), mode='rb') as stream:
            for chunk in iter(lambda: stream.read(1024**2), b''):
                consume(chunk)
    if size != proof['bytes'] or value.hexdigest() != proof['sha256']:
        raise ValueError('Stored bytes differ from the verified compiler output.')
    return value.hexdigest()


def _fresh_frame(header, started):
    with provenance._regular(header, PEAK) as (stream, size):
        identity = os.fstat(stream.fileno())
        if identity.st_birthtime <= started or identity.st_birthtime > time.time():
            raise ValueError('The compiler output predates its creating step.')
        digest = hashlib.sha256()
        for data in iter(lambda: stream.read(1024**2), b''):
            digest.update(data)
        if stream.tell() != size:
            raise ValueError('Incomplete compiler output.')
    return digest.hexdigest(), identity


def _compact_fresh_frame(out, owner, result):
    return _compact_build_proof(out, owner, result, link_map=False)


def _compile_qa_frame(out, directory, cmd, env, timeout):
    """Compile only CMake's common header separately, never the editor prefix."""
    stage = out/'preamble'
    stage.mkdir(mode=0o700)
    folder = stage.stat()
    emit, use = frame_header(cmd, directory, stage)
    emit[emit.index('-MF')+1] = str(stage/'frame.d')
    header, unit = Path(cmd[-5]), out/'qa_main.cpp'
    def inputs():
        return [provenance.file_digest(p, PEAK)[0] for p in (header, Path(str(header)+'.cxx'), unit)]

    source = inputs()
    start = time.monotonic()
    created = time.time()
    run_build_step(out, directory, 'qa-frame', emit, env, timeout)
    pin, info = _fresh_frame(stage/'frame.pch', created)
    owner = os.getpid(), (folder.st_dev, folder.st_ino), info
    left = timeout - (time.monotonic()-start)
    if left <= 0 or inputs() != source:
        raise ValueError('The QA preamble expired or its inputs changed.')
    run_build_step(out, directory, 'qa-compile', use, env, left)
    obj, obj_info = _fresh_frame(out/'test.o', created)
    after, identity = _fresh_frame(stage/'frame.pch', created)
    elapsed = time.monotonic()-start
    # Opening the PCH legitimately updates atime. Bind content, mode, ctime,
    # mtime, size, links and file identity, as in the bitcode path below.
    if (not obj_info.st_size or pin != after or provenance._identity(info) != provenance._identity(identity)
            or elapsed > timeout or inputs() != source):
        raise ValueError('The QA compile expired or its inputs changed.')
    result = dict(frame_header_sha256=pin, source=source[-1], header=source[0], stub=source[1],
                  obj=obj, elapsed=elapsed, deadline=timeout)
    write(stage/'result.json', result)
    status = _compact_fresh_frame(stage, owner, result)
    if verified_frame_hash(stage) != pin:
        raise ValueError('The retained QA preamble did not reproduce.')
    write(out/'compile-pair.json', dict(result, storage=status))


def run_linked_compile(out, directory, command, env, timeout=75):
    """Compile the standalone arm64 QA translation unit under one deadline.

    Split the verified CMake preamble when present. For standalone sources
    without it, release parser memory before running LLVM optimization.
    Never split an editor module here or retry an already failed compile.
    Caller holds the same review lane as run_linked_checks.
    """
    out = provenance.canonical(out)
    info = out.stat()
    cmd = list(map(str, command))
    ir, obj = out/'test.bc', out/'test.o'
    required = {'-c':out/'qa_main.cpp', '-o':obj, '-MF':out/'test.d', '-arch':'arm64'}
    if (out.name != 'linked-tests' or not out.is_relative_to(ROOT/'.runs') or out.is_relative_to(BUILD)
            or info.st_uid != os.getuid() or info.st_mode & 0o077 or getattr(info, 'st_flags', 0)
            or not 0 < timeout <= 75 or not cmd or cmd[0] != CLANG
            or any(cmd.count(k) != 1 or cmd[cmd.index(k)+1:][:1] != [str(v)] for k,v in required.items())
            or [arg for arg in cmd if arg.startswith('-O')] != ['-O1']
            or '-fPIC' not in cmd or cmd.count('-isysroot') != 1 or cmd[-1] == '-isysroot'
            or any(a.startswith(('-target','--target','-m','-emit-llvm','@','-include-pch')) for a in cmd)
            or any(os.path.lexists(out/n) for n in ('test.bc','test.d','test.o','test','test.xz','compile.json',
                'compile-ir.json','compile-native.json','compile-ir.log','compile-native.log','compile-pair.json',
                'preamble','qa-frame.json','qa-compile.json','qa-frame.log','qa-compile.log'))):
        raise ValueError('Expected a new linked-tests directory and the reviewed arm64 QA command.')
    if '-include' in cmd:
        if directory != BUILD/'pcbnew':
            raise ValueError('Expected the pinned PCB CMake build.')
        return _compile_qa_frame(out, directory, cmd, env, timeout)
    sdk = cmd[cmd.index('-isysroot')+1]
    cmd[cmd.index('-o')+1] = str(ir)
    cmd[1:1] = ['-emit-llvm','-Xclang','-disable-llvm-passes']
    backend = [CLANG, '-O1', '-arch', 'arm64', '-isysroot', sdk, '-fPIC', '-c', str(ir), '-o', str(obj)]
    start = time.monotonic()
    source = provenance.file_digest(out/'qa_main.cpp')
    created = time.time()
    for tag, args in (('compile-ir',cmd), ('compile-native',backend)):
        remaining = timeout - (time.monotonic()-start)
        if remaining <= 0:
            raise resources.ReviewHeld('The linked QA compile exhausted its shared deadline.')
        run_build_step(out, directory, tag, args, env, remaining)
        if tag == 'compile-ir':
            pin, identity = _fresh_frame(ir, created)
            with provenance._regular(ir, PEAK) as (stream, _):
                if stream.read(4) not in (b'BC\xc0\xde', b'\xde\xc0\x17\x0b'):
                    raise ValueError('Clang did not produce LLVM bitcode.')
    object_pin, obj_info = _fresh_frame(obj, created)
    if (not obj_info.st_size or provenance._identity(identity) != provenance._identity(ir.lstat())
            or _fresh_frame(ir, created)[0] != pin or provenance.file_digest(out/'qa_main.cpp') != source
            or time.monotonic()-start > timeout):
        raise ValueError('The split QA compile expired or its inputs changed.')
    write(out/'compile-pair.json', dict(elapsed=time.monotonic()-start, deadline=timeout,
                                       ir=pin, obj=object_pin, source=source[0]))


def run_linked_checks(out, directory, link, env, verify_cases, *, inputs, timeout=75):
    """Link a fresh native QA binary, run it once and preserve a replayable image.

    The caller owns the existing review lane and supplies the suite-specific
    checks. No retrospective compaction and no reuse of a previous verdict.
    """
    out = provenance.canonical(out)
    image = out/'test'
    entry = out.stat()
    link = list(map(str, link))
    if (out.name != 'linked-tests' or not out.is_relative_to(ROOT/'.runs') or out.is_relative_to(BUILD)
            or entry.st_uid != os.getuid() or entry.st_mode & 0o077 or entry.st_flags
            or not link or link[0] != CLANG or link.count('-o') != 1
            or link[link.index('-o')+1:][:1] != [str(image)]
            or set(inputs) != {'module', 'test_sha256', 'undo_test_sha256'}
            or any(os.path.lexists(out/name) for name in ('test', 'test.xz', 'test.gz', 'test-storage.json',
                     'result.json', 'regression.log', 'regression.json', 'link.log', 'link.json'))):
        raise ValueError('Use a new private linked-tests directory and a fresh test image.')
    def pins():
        return {name: provenance.file_digest(path, PEAK)[0] for name, path in inputs.items()}

    sources = pins()
    started = time.time()
    pid = os.getpid()
    build = run_build_step(out, directory, 'link', link, env, timeout)
    digest, identity = _fresh_frame(image, started)
    if identity.st_nlink != 1 or identity.st_mode & 0o077 or identity.st_uid != os.getuid():
        raise ValueError('Unexpected linked test image ownership.')
    report = run_build_step(out, out, 'regression',
                            [str(image), '--log_level=all', '--report_level=detailed', '--color_output=no'],
                            env, timeout)
    log = provenance.read_bytes(out/'regression.log', PEAK)
    if (any(r['status'] != 'success' or r['exit_code'] != 0 or r['cleanup_complete'] is not True
            for r in (build, report)) or report['log_truncated'] or len(log) != report['log_bytes'] or not log
            or verify_cases(log.decode('utf-8')) is not True or pins() != sources):
        raise ValueError('Keep the test image for investigation. The complete suite was not verified.')
    result = dict(sources, native_passed=True, linked_image_sha256=digest, log_sha256=hashlib.sha256(log).hexdigest())
    write(out/'result.json', result)
    return _compact_build_proof(out, (pid, (entry.st_dev, entry.st_ino), identity), result,
                                link_map=False, linked_test=True)


def _compact_build_proof(out, owner, result, *, link_map, linked_test=False):
    """Only the creating build may compact known artifacts after success."""
    from scripts import retirement_metadata as meta, verification_scratch as scratch
    raw, receipt = _proof_names(out, link_map, linked_test)
    header, record = out/raw, out/receipt
    expected = (_map_pin(result) if link_map else
                result['linked_image_sha256'] if linked_test else result['frame_header_sha256'])
    pid, parent, identity = owner
    if (pid != os.getpid() or not out.is_relative_to(ROOT/'.runs') or out.is_relative_to(BUILD)
            or out.stat().st_mode & 0o077 or out.stat().st_uid != os.getuid()
            or (out.stat().st_dev, out.stat().st_ino) != parent
            or identity.st_nlink != 1 or identity.st_uid != os.getuid()
            or identity.st_flags or identity.st_mode & 0o077):
        raise ValueError('Compiler scratch ownership changed.')
    with meta._directory(out) as fd:
        def unchanged():
            if (os.fstat(fd).st_dev, os.fstat(fd).st_ino) != parent or not os.path.samestat(out.stat(), os.fstat(fd)):
                raise ValueError('Build directory changed.')
            with meta._member(fd, header.name, 'file', header) as file:
                info = meta._metadata(file, header)
            if linked_test and (result.get('native_passed') is not True or
                                provenance.file_digest(out/'regression.log', PEAK)[0] != result['log_sha256']):
                raise ValueError('Retain the executable. Its regression evidence changed.')
            if (info['identity'] != meta._identity(identity) or info['acl'] is not None
                    or set(info['xattrs_base64']) - {meta.PROVENANCE}
                    or not os.access(out, os.W_OK | os.X_OK)
                    or json.loads(provenance.read_bytes(out/'result.json')) != result
                    or provenance.file_digest(header, 128 << 20 if link_map else PEAK) != (expected, identity.st_size)):
                raise ValueError('Retain changed or protected compiler input.')
            return info

        info = unchanged()
        # Both representations must coexist until independent readback. For
        # large preambles prefer the smaller verified XZ representation too.
        room = PEAK - runner._workdir_bytes(out, PEAK) - 16384
        if room <= 0:
            return 'retained for space'
        tight = linked_test or 2 * room < identity.st_size or identity.st_size >= 64 * 1024**2
        codec = 'xz' if tight else 'gzip'
        name = header.name + ('.xz' if tight else '.gz')
        if tight:
            try:
                import lzma
            except ImportError:
                return 'retained for space'
        with provenance._regular(header, PEAK) as (source, _):
            buffer = io.BytesIO()
            with (lzma.LZMAFile(buffer, 'wb', preset=2) if tight else
                  gzip.GzipFile(fileobj=buffer, mode='wb', compresslevel=4, mtime=0)) as dest:
                shutil.copyfileobj(source, dest, 1024**2)
            packed = buffer.getvalue()
        budget = len(packed)+16384
        if budget >= identity.st_size or budget + runner._workdir_bytes(out, PEAK) > PEAK:
            return 'retained for space'
        resources.headroom(out, budget, 'Preserve compiler output')
        proof = dict(sha256=expected, bytes=identity.st_size,
                     encoding=codec, metadata=info, creator=pid)
        proof[codec+'_sha256'] = hashlib.sha256(packed).hexdigest()
        proof[codec+'_bytes'] = len(packed)
        with (out/name).open('xb') as dest:
            dest.write(packed)
            dest.flush()
            os.fsync(dest.fileno())
        del packed, buffer
        with record.open('x') as stream:
            json.dump(proof, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(fd)
        if (scratch.active_users(header) or unchanged() != info
                or json.loads(provenance.read_bytes(record, 16384)) != proof
                or _compressed_hash(out, link_map=link_map, linked_test=linked_test) != expected
                or scratch.active_users(header)
                or out.stat().st_flags or not os.access(out, os.W_OK | os.X_OK)
                or not os.path.samestat(out.stat(), os.fstat(fd))
                or meta._identity(os.stat(header.name, dir_fd=fd, follow_symlinks=False)) != info['identity']):
            raise ValueError('Compiler input still in use or preservation not verified.')
        os.unlink(header.name, dir_fd=fd)
    if os.path.lexists(header) or _compressed_hash(out, link_map=link_map, linked_test=linked_test) != expected:
        raise ValueError('Stored compiler output failed final readback.')
    return 'verified compressed copy'


def rebuild(role, out, *, plan_only=False, refresh_sdk=False, development=False, compact_frame=False):
    provenance.canonical(out)
    if not out.is_relative_to(ROOT/'.runs') or out.is_relative_to(BUILD) or not out.parent.is_dir():
        raise ValueError('Choose a fresh output under .runs and outside the provisioned CMake build.')
    if not plan_only and not resources.measure(out.parent)['passed']:
        raise resources.ReviewHeld('Build held before staging. Check pressure, available RAM and CPU load.')
    originals = _build_files(BUILD,role)
    if {k:v['sha256'] for k,v in originals.items()} != BUILD_HASHES[role]:
        raise ValueError('The provisioned editor binaries or resources differ from the pinned baseline.')
    if compact_frame and (sys.platform != 'darwin' or not (development and refresh_sdk)):
        raise ValueError('Compact only fresh macOS development headers.')
    out.mkdir(mode=0o700)
    created = out.stat()
    watched, required, inputs = stage_overlay(out,role)
    cwd = BUILD/role
    raw = provenance.read_bytes(cwd/f'CMakeFiles/{role}_kiface.dir/link.txt')
    link = shlex.split(raw.decode())
    if link[0] != CLANG or link.count('-o') != 1 or (cwd/link[link.index('-o')+1]).resolve() != Path(originals['module']['path']):
        raise ValueError('The link command does not produce the pinned native module.')
    db = provenance.read_bytes(BUILD/'compile_commands.json', 32*1024**2)
    selected, evidence = plan_objects(BUILD,role,json.loads(db),link,watched,required)
    plan = dict(schema=1, role=role, upstream=UPSTREAM_REVISION, original=originals, **inputs, **evidence,
                compile_commands_sha256=hashlib.sha256(db).hexdigest(), link_sha256=hashlib.sha256(raw).hexdigest(),
                affected={obj:reasons for obj,(_,reasons) in selected.items()})
    del db
    if refresh_sdk:
        sdk = Path(subprocess.check_output(['/usr/bin/xcrun','--sdk','macosx','--show-sdk-path'],
                                           text=True, timeout=10).strip())
        if sdk.parent != Path('/Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs') or not sdk.is_dir():
            raise ValueError('Use the SDK supplied by the verified build Xcode.')
        link = sdk_arguments(link, sdk)
        selected = {key:(sdk_arguments(args, sdk), reasons) for key,(args,reasons) in selected.items()}
        plan['sdk_refresh'] = dict(sdk=sdk.name, precompiled_headers=False,
                                  compiler=subprocess.check_output([CLANG,'--version'], text=True, timeout=10).splitlines()[0],
                                  headers={arg:provenance.file_digest(Path(arg))[0]
                                           for args,_ in selected.values() for arg in args if arg.endswith('/cmake_pch.hxx')})
    preamble = verify_prefix = None
    if development:
        selected, frame = development_frame(role, selected)
        plan['development_frame'] = dict(object=frame, original='-O3', effective='-O1')
        if refresh_sdk:
            args, reasons = selected[frame]
            preamble, use = frame_header(args, cwd, out)
            if role == 'pcbnew':
                preamble, use, prefix, verify_prefix = pcb_frame_header(
                    preamble, use, out, inputs['effective_sources']['pcbnew/pcb_edit_frame.cpp'])
                plan['development_frame']['prefix'] = prefix
            selected[frame] = use, reasons
            plan['sdk_refresh']['precompiled_headers'] = 'fresh frame only'
    write(out/'plan.json',plan)
    if plan_only:
        return plan
    env = {k:os.environ[k] for k in ('HOME','USER','LANG','LC_ALL') if k in os.environ}
    env.update(PATH='/usr/bin:/bin:/usr/sbin:/sbin', TMPDIR=str(out), CCACHE_DISABLE='1')
    def run(tag, cmd, directory=cwd):
        return run_build_step(out, directory, tag, cmd, env, 900)

    with resources.review_lane(out,ROOT/'.runs/quality-experiment.lock',lambda:resources.measure(out)):
        write(out/'forecast.json',resources.headroom(out,PEAK,'Build a detached native editor module'))
        files = {}
        if preamble:
            if verify_prefix:
                verify_prefix()
            preamble[1:1] = ['-ivfsoverlay',str(out/'overlay.json'),'-MD','-MF',str(out/'frame.d')]
            if os.path.lexists(out/'frame.pch'):
                raise ValueError('Fresh compiler output path required.')
            started = time.time()
            run('frame-header', preamble)
            if verify_prefix:
                verify_prefix()
            if compact_frame:
                header_hash, identity = _fresh_frame(out/'frame.pch', started)
                owner = (os.getpid(), (created.st_dev, created.st_ino), identity)
            else:
                header_hash = provenance.file_digest(out/'frame.pch', PEAK)[0]
        for obj,(args,_) in selected.items():
            target = out/'objects'/obj
            target.parent.mkdir(parents=True,exist_ok=True)
            args[args.index('-o')+1] = str(target)
            args[1:1] = ['-ivfsoverlay',str(out/'overlay.json'),'-MD','-MF',str(target)+'.d']
            run('compile-'+str(len(files)+1),args,BUILD/'common' if obj in PCB_ARCHIVE_OBJECTS.values() else cwd)
            if preamble and obj == frame and provenance.file_digest(out/'frame.pch', PEAK)[0] != header_hash:
                raise ValueError('Frame preamble changed during compilation.')
            if verify_prefix and obj == frame:
                verify_prefix()
            files[obj] = str(target)
        replaced = {Path(key).name:Path(files[key]) for key in PCB_ARCHIVE_OBJECTS.values() if key in files}
        if replaced:
            original = BUILD/'common/libpcbcommon.a'
            old_pin = provenance.file_digest(original, 32*1024**2)[0]
            if old_pin != PCB_ARCHIVE_SHA256:
                raise ValueError('The provisioned PCB archive differs from its pinned baseline.')
            archive = out/original.name
            shutil.copyfile(original, archive)
            if provenance.file_digest(archive, 32*1024**2)[0] != old_pin:
                raise ValueError('The PCB archive changed before replacement.')
            run('archive-reader', [AR, 'rs', str(archive), *map(str, replaced.values())])
            members = verify_board_reader_archive(original, archive, replaced.get(PCB_READER),
                            undo=replaced.get(PCB_UNDO), footprint=replaced.get(PCB_FOOTPRINT))
            if provenance.file_digest(original, 32*1024**2)[0] != old_pin:
                raise ValueError('The provisioned PCB archive changed during readback.')
            write(out/'archive-readback.json', dict(archive=original.name, original=old_pin,
                  replacement=provenance.file_digest(archive, 32*1024**2)[0], members=members,
                  changed=next(iter(replaced)) if len(replaced)==1 else sorted(replaced)))
            link = [str(archive) if arg == '../common/libpcbcommon.a' else arg for arg in link]
        image = out/('_'+role+'.kiface')
        link = [files.get(arg,arg) for arg in link]
        link[link.index('-o')+1] = str(image)
        link_proofs = [(key, member, symbol) for key, member, symbol in
                       [('footprint_undo_link', PCB_UNDO, UNDO_SYMBOL), ('footprint_add_link', PCB_FOOTPRINT, FOOTPRINT_ADD_SYMBOL)]
                       if member in replaced]
        if link_proofs:
            link.extend(['-Xlinker','-map','-Xlinker',str(out/'pcb-link.map')])
            if os.path.lexists(out/'pcb-link.map'):
                raise ValueError('Fresh linker map path required.')
            link_started = time.time()
        run('link',link)
        if link_proofs and compact_frame:
            initial_map, identity = _fresh_frame(out/'pcb-link.map', link_started)
            map_owner = (os.getpid(), (created.st_dev, created.st_ino), identity)
        for _, member, symbol in link_proofs:
            verify_linked_member(out/'pcb-link.map', image, archive, member, symbol)
        if _build_files(BUILD,role) != originals:
            raise ValueError('The provisioned editor changed while generating its detached replacement.')
        digest,size = provenance.file_digest(image,128*1024**2)
        result = dict(module=str(image),sha256=digest,bytes=size,plan_sha256=provenance.file_digest(out/'plan.json')[0],
                      objects={k:provenance.file_digest(Path(v),128*1024**2)[0] for k,v in files.items()})
        if preamble:
            result['frame_header_sha256'] = header_hash
        if link_proofs:
            map_hash = provenance.file_digest(out/'pcb-link.map',128*1024**2)[0]
            if compact_frame and map_hash != initial_map:
                raise ValueError('The PCB linker map changed during verification.')
            for key, member, symbol in link_proofs:
                result[key] = dict(symbol=symbol, member=member, link_map_sha256=map_hash)
        write(out/'result.json',result)
        if compact_frame:
            state = _compact_fresh_frame(out, owner, result)
            retained = dict(frame=state)
            if link_proofs:
                retained['link_map'] = _compact_build_proof(out, map_owner, result, link_map=True)
                for _, member, symbol in link_proofs:
                    verify_linked_member(out/'pcb-link.map', image, archive, member, symbol)
            write(out/'retention.json', dict(retained, free_bytes=shutil.disk_usage(out).free))
        return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('role',choices=BUILD_HASHES)
    parser.add_argument('out',type=Path)
    parser.add_argument('--plan-only',action='store_true')
    parser.add_argument('--refresh-sdk',action='store_true')
    parser.add_argument('--development-frame', action='store_true', help='Compile the main editor frame first at -O1 with a fresh PCH on SDK refresh')
    parser.add_argument('--compact-frame', action='store_true', help='Verify and losslessly store the preamble and PCB map after a successful development link')
    args = parser.parse_args()
    print(json.dumps(rebuild(args.role,args.out.absolute(),plan_only=args.plan_only,
                             refresh_sdk=args.refresh_sdk,development=args.development_frame,
                             compact_frame=args.compact_frame),indent=2))
