"""Rebuild the optional arm64 KiCad 10.0.8 CLI for the Copperpath editor modules."""
import argparse
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import time

from autorouter import provenance
from . import installed_host as host, resources
from .install_workspace import ARTWORK_RPATHS, check_artwork_loads
from .rebuild_module import BUILD, CLANG, PEAK, ROOT, SOURCE, UPSTREAM_REVISION, run_build_step, write


# Exact provisioned CMake target used by the successful differential DRC control.
# The command identity substitutes the checkout prefix so moving it does not change the comparison.
COMMANDS_SHA256 = '2508537ccc5174df22c1156df70d20e8d801f849688b1445fab24ad5a8830e42'
ARCHIVES_SHA256 = 'be7b41df54ae13ad9c8f15b29b750ca467cc1a20f15388924bba243ae7273601'
ODBC_SHA256 = 'dd19fed1c3829629e368b507224d4b5dd20c64652e416404b52be56654770330'
TARGET = Path('CMakeFiles/kicad-cli.dir')
TOTAL_SECONDS = 240
STEP_SECONDS = 50


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def compiler_inputs():
    cwd = BUILD/'kicad'
    link = shlex.split(provenance.read_bytes(cwd/TARGET/'link.txt').decode())
    rows = [r for r in json.loads(provenance.read_bytes(BUILD/'compile_commands.json', 32*1024**2))
            if r['output'].startswith('kicad/'+str(TARGET)+'/')]
    objects = [x for x in link if x.endswith('.o')]
    by_output = {r['output']:r for r in rows}
    if (len(rows) != 35 or len(set(Path(p).name for p in objects)) != 35 or len(objects) != 35
            or set(by_output) != {'kicad/'+x for x in objects} or link[0] != CLANG or link.count('-lodbc') != 1
            or link.count('-o') != 1 or link[link.index('-o')+1] != 'KiCad.app/Contents/MacOS/kicad-cli'):
        raise ValueError('The provisioned command list differs from the verified 35-file KiCad CLI target.')
    commands, source_files = {}, []
    for obj in objects:
        row = by_output['kicad/'+obj]
        args, source = shlex.split(row['command']), provenance.canonical(row['file'])
        if (Path(row['directory']) != cwd or args[0] != CLANG or args.count('-o') != 1
                or args[args.index('-o')+1] != obj or args.count('-c') != 1 or args[args.index('-c')+1] != str(source)):
            raise ValueError('The compiler command no longer identifies its source and object.')
        commands[obj] = args
        source_files.append(str(source.relative_to(SOURCE)))
    normalized = [[a.replace(str(ROOT), '<CHECKOUT>') for a in args] for args in [link, *commands.values()]]
    if fingerprint(normalized) != COMMANDS_SHA256:
        raise ValueError('The provisioned compiler, flags or linker inputs changed from the qualified configuration.')
    listing = subprocess.check_output(['/usr/bin/git','-C',SOURCE,'ls-tree','-rz',UPSTREAM_REVISION,'--',*source_files],
                                      timeout=10)
    blobs = {}
    for row in listing.split(b'\0'):
        if row:
            meta, path = row.split(b'\t', 1)
            mode, kind, oid = meta.split()
            if mode != b'100644' or kind != b'blob':
                raise ValueError('The pinned CLI source is not a regular Git file.')
            blobs[path.decode()] = oid.decode()
    source_pins = {}
    for relative in source_files:
        content = provenance.read_bytes(SOURCE/relative)
        if hashlib.sha1(b'blob '+str(len(content)).encode()+b'\0'+content).hexdigest() != blobs.get(relative):
            raise ValueError(f'The CLI source differs from the pinned KiCad revision: {relative}')
        source_pins[relative] = hashlib.sha256(content).hexdigest()
    archives = {}
    for arg in sorted(set(a for a in link if a.endswith('.a'))):
        path = (cwd/arg).resolve(strict=True)
        archives[str(path.relative_to(BUILD))] = provenance.file_digest(path, 128*1024**2)[0]
    if fingerprint(archives) != ARCHIVES_SHA256:
        raise ValueError('The static library inputs differ from the qualified KiCad CLI target.')
    return link, commands, source_pins


def host_inputs(app, expected):
    raw = provenance.read_bytes(app/host.MANIFEST, 2*1024**2)
    manifest = json.loads(raw, object_pairs_hook=provenance._strict_object)
    if (hashlib.sha256(raw).hexdigest() != expected or manifest.get('schema') != 1
            or manifest.get('vendor_cdhash') != host.VENDOR_HASH):
        raise ValueError('The supplied host manifest differs from the pinned KiCad installation.')
    vendor = provenance.canonical(app/host.STOCK)
    host.locked_vendor(vendor)
    odbc = vendor/'Contents/Frameworks/libodbc.2.dylib'
    if provenance.file_digest(odbc)[0] != ODBC_SHA256:
        raise ValueError('The installed KiCad ODBC library differs from the qualified linker input.')
    host.run(['/usr/bin/codesign','--verify','--strict','-R',
              '=anchor apple generic and certificate leaf[subject.OU] = "9FQDHNY6U2" and identifier "libodbc.2"',odbc])
    return manifest, odbc


def portable_options(image, app, manifest):
    """Use the private host mapping for absolute build and Homebrew image names."""
    original = host.load_commands(image)
    build_fw = BUILD/'kicad/KiCad.app/Contents/Frameworks'
    wx = host.WX_CONFIG.parent.parent/'lib'
    vendor_fw = host.BUNDLE/'Contents/Frameworks'
    if (original.identity is not None or original.rpaths != list(map(str,(vendor_fw/'Python.framework',wx,vendor_fw)))
            or '@rpath/libodbc.2.dylib' not in original.loads):
        raise ValueError('The raw CLI has unexpected load paths or lacks the signed KiCad ODBC library.')
    options = []
    for name in original.loads:
        if host.system_load(name) or name.startswith('@rpath/'):
            continue
        if not Path(name).is_absolute():
            raise ValueError(f'Unexpected CLI dependency: {name}')
        path = Path(name).resolve(strict=True)
        if path.is_relative_to(host.BREW/'Cellar'):
            member = host.LOCAL/path.name
        elif path.parent in (build_fw, wx):
            member = host.FW/path.name
        else:
            raise ValueError(f'Unsupported source of a CLI dependency: {name}')
        if (str(member) not in manifest['private_images'] or str(member) not in manifest['files']
                or provenance.file_digest(app/member, 128*1024**2)[0] != manifest['files'][str(member)]):
            raise ValueError(f'The verified host does not supply this library: {member}')
        options.extend(('-change', name, '@rpath/'+str(member.relative_to(host.FW))))
    for old in original.rpaths:
        options.extend(('-delete_rpath', old))
    for new in ARTWORK_RPATHS:
        options.extend(('-add_rpath', new))
    return options


def rebuild(out, app, expected, *, plan_only=False):
    provenance.canonical(app)
    provenance.canonical(out)
    if not out.is_relative_to(ROOT/'.runs') or out.is_relative_to(BUILD) or not out.parent.is_dir():
        raise ValueError('Choose a fresh output folder under .runs and outside the CMake build.')
    link, commands, pins = compiler_inputs()
    manifest, odbc = host_inputs(app, expected)
    out.mkdir(mode=0o700)
    plan = dict(upstream=UPSTREAM_REVISION, source_sha256=pins, commands_sha256=COMMANDS_SHA256,
                archives_sha256=ARCHIVES_SHA256, host_manifest_sha256=expected, vendor_odbc_sha256=ODBC_SHA256,
                total_seconds=TOTAL_SECONDS, per_step_seconds=STEP_SECONDS, peak_bytes=PEAK,
                process_memory_bytes=2*1024**3)
    write(out/'plan.json',plan)
    if plan_only:
        return plan
    env = dict(PATH='/usr/bin:/bin:/usr/sbin:/sbin', TMPDIR=str(out), CCACHE_DISABLE='1', LANG='C')
    cwd = BUILD/'kicad'
    with resources.review_lane(out, ROOT/'.runs/quality-experiment.lock', lambda: resources.measure(out)):
        write(out/'forecast.json', resources.headroom(out, PEAK, 'Build one matched KiCad artwork checker'))
        deadline = time.monotonic() + TOTAL_SECONDS
        def run(tag, cmd):
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise ValueError('The matched CLI reached its build deadline. The partial output was retained.')
            run_build_step(out,cwd,tag,cmd,env,min(STEP_SECONDS,remaining))
        (out/'objects').mkdir()
        replacements = {'-lodbc':str(odbc)}
        for i, (obj,args) in enumerate(commands.items()):
            dest = out/'objects'/Path(obj).name
            args[args.index('-o')+1] = str(dest)
            run(f'compile-{i:02d}',args)
            replacements[obj] = str(dest)
        raw, portable = out/'kicad-cli', out/'portable-kicad-cli'
        link[link.index('-o')+1] = str(raw)
        run('link',[replacements.get(arg,arg) for arg in link])
        shutil.copy2(raw,portable)
        run('relocate',['/usr/bin/install_name_tool',*portable_options(raw,app,manifest),portable])
        run('sign',['/usr/bin/codesign','--force','--sign','-','--timestamp=none',portable])
        run('verify-signature',['/usr/bin/codesign','--verify','--strict',portable])
        check_artwork_loads(app,portable,manifest)
        if (compiler_inputs()[2] != pins or host_inputs(app,expected)[0] != manifest
                or time.monotonic() > deadline):
            raise ValueError('The build inputs changed or the deadline expired before final verification.')
    digest, size = provenance.file_digest(portable,16*1024**2)
    result = dict(path=str(portable),sha256=digest,bytes=size,host_manifest_sha256=expected,
                  plan_sha256=provenance.file_digest(out/'plan.json')[0])
    write(out/'result.json',result)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('out',type=Path)
    parser.add_argument('--host',type=Path,required=True)
    parser.add_argument('--host-manifest-sha256',required=True)
    parser.add_argument('--plan-only',action='store_true')
    args = parser.parse_args()
    print(json.dumps(rebuild(args.out.absolute(),args.host.absolute(),args.host_manifest_sha256,plan_only=args.plan_only),indent=2))
