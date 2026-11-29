"""Start one native workspace using only resources inside the selected application."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from autorouter import provenance
from experiments.native_editor_v1 import installed_worker as worker, native_job_channel as channel, resources

APP = ROOT.parents[2]
CONTENTS = APP / 'Contents'
PYTHON = CONTENTS / 'Resources/WorkerPython/bin/python3.11'
SOURCE_PROFILE = ('(deny file-write* (subpath (param "SOURCE")))'
                  '(allow file-write-data (literal (param "SOURCE")))'
                  '(allow file-write* (literal (param "PCB_LOCK")) (literal (param "PRO_LOCK")))')
PROFILES = ('config','cache','documents','third-party','tmp','native-jobs')


def fresh(path, raw):
    with path.open('xb') as out:
        out.write(raw)


def write_record(path, data):
    fresh(path, (json.dumps(data,indent=2)+'\n').encode())


def state_root():
    home = Path.home()
    state = provenance.canonical(home/'Library/Application Support/Copperpath Editors')
    state.mkdir(exist_ok=True,mode=0o700)
    worker.private_dir(state)
    sessions=state/'sessions'
    sessions.mkdir(mode=0o700,exist_ok=True)
    worker.private_dir(sessions)
    lock=state/'engineering.lock'
    try:
        with os.fdopen(os.open(lock,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'wb'):
            pass
    except FileExistsError:
        pass
    return state


def editor_program(role):
    return CONTENTS/'Applications'/(role+'.app')/'Contents/MacOS'/role


def verify_startup(role):
    raw=provenance.read_bytes(ROOT/'edition.json',256*1024)
    edition=json.loads(raw,object_pairs_hook=provenance._strict_object)
    manifest_raw=provenance.read_bytes(CONTENTS/'Resources/host-manifest.json',2*1024**2)
    if edition['schema']!=1 or worker.digest(manifest_raw)!=edition['host_manifest_sha256']:
        raise ValueError('The installed host manifest has changed. Open a verified copy of Copperpath.')
    manifest=json.loads(manifest_raw,object_pairs_hook=provenance._strict_object)
    targets=(editor_program(role),CONTENTS/('PlugIns/_'+role+'.kiface'),PYTHON)
    for path in targets:
        pin=manifest['files'].get(str(path.relative_to(APP)))
        if not pin or provenance.file_digest(path,128*1024**2)[0]!=pin:
            raise ValueError('An editor or required library changed. Open a verified copy of Copperpath.')
    for name,pin in edition['files'].items():
        if Path(name).is_absolute() or '..' in Path(name).parts or provenance.file_digest(ROOT/name)[0]!=pin:
            raise ValueError('The installed editor tools have changed. Open a verified copy of Copperpath.')
    return edition


def profile(session,role):
    for folder in PROFILES:
        (session/folder).mkdir(mode=0o700)
    cfg=session/'config/10.0'
    cfg.mkdir(mode=0o700)
    common=dict(meta=dict(filename='kicad_common',version=5),api=dict(enable_server=False),
                do_not_show_again=dict(data_collection_prompt=True,update_check_prompt=True),
                system=dict(enable_sentry_reporting=False))
    write_record(cfg/'kicad_common.json',common)
    panels={'show_properties':False,
            ('show_layer_manager' if role=='pcbnew' else 'show_schematic_hierarchy'):False}
    write_record(cfg/(role+'.json'),dict(meta=dict(version=5 if role=='pcbnew' else 3),aui=panels,
                 window=dict(size_x=1160,size_y=720,maximized=False)))
    support=CONTENTS/'Resources/Validation/KiCad.app/Contents/SharedSupport'
    for name in ('fp-lib-table','sym-lib-table','design-block-lib-table'):
        path=support/'template'/name
        raw=(b'(design_block_lib_table (version 7))\n'
             if name=='design-block-lib-table' and not path.exists() else provenance.read_bytes(path,128*1024))
        fresh(cfg/name,raw)
    return support


def sandbox_command(document, role, socket, denied=()):
    argv=['/usr/bin/sandbox-exec','-D','CHANNEL='+str(socket),'-D','APP='+str(APP)]
    policy='(version 1)(allow default)(deny network*)(deny file-write* (subpath (param "APP")))'+channel.SOCKET_RULE
    if role=='pcbnew':
        argv.extend(['-D','SOURCE='+str(document.parent),'-D','PCB_LOCK='+str(document.with_name('~'+document.name+'.lck')),
                     '-D','PRO_LOCK='+str(document.with_name('~'+document.stem+'.kicad_pro.lck'))])
        policy+=SOURCE_PROFILE
    for i,root in enumerate(denied):
        argv.extend(['-D','DEV'+str(i)+'='+str(root)])
        policy+='(deny file-read* (subpath (param "DEV'+str(i)+'")))'
    return [*argv,'-p',policy,str(editor_program(role)),str(document)]


def qualification_roots():
    raw=os.environ.get('COPPERPATH_TEST_DENIED_ROOTS')
    if raw is None:
        return ()
    values=json.loads(raw)
    if type(values) is not list or len(values)>6 or any(type(v) is not str for v in values):
        raise ValueError('Invalid qualification read restrictions.')
    return tuple(provenance.canonical(Path(v)) for v in values)


def start(selection=None):
    role='eeschema' if selection is None else 'pcbnew'
    verify_startup(role)
    state=state_root()
    session=state/'sessions'/uuid.uuid4().hex
    if selection is not None:
        p=provenance.canonical(Path(selection))
        if p.suffix not in ('.kicad_pcb','.kicad_pro'):
            raise ValueError('Choose a saved .kicad_pro or .kicad_pcb with its matching root schematic.')
        document=p.with_suffix('.kicad_pcb')
        source=worker.source_files(document)
        if document.is_relative_to(APP) or document.parent in state.parents or document.is_relative_to(state/'sessions'):
            raise ValueError('Choose a project outside the application and its private sessions.')
        if any(os.path.lexists(document.with_name('~'+f+'.lck')) for f in source):
            raise ValueError('This project is open in another KiCad editor. Close it there before opening this copy.')
    else:
        from experiments.native_editor_v1.schematic_check_worker import SAVED, SHEET
        fixture=ROOT/'examples/owned-placement-routing/source'
        source={name:provenance.read_bytes(fixture/name,worker.MAX_INPUT) for name in SAVED}
        if {name:worker.digest(data) for name,data in source.items()}!=SAVED:
            raise ValueError('The bundled schematic example has changed.')
        document=session/'inspection'/SHEET
    session.mkdir(mode=0o700)
    denied=qualification_roots()
    with resources.review_lane(session,state/'engineering.lock',lambda:resources.measure(state)):
        if role=='eeschema':
            document.parent.mkdir(mode=0o700)
            for name,data in source.items():
                fresh(document.parent/name,data)
        support=profile(session,role)
        record=dict(schema=worker.SESSION,editor=role,document=str(document),session=session.name,
                    saved_sha256={k:worker.digest(v) for k,v in source.items()})
        write_record(session/'session.json',record)
    env={key:os.environ[key] for key in ('USER','LANG','LC_ALL','HOME') if key in os.environ}
    env.update(PATH='/usr/bin:/bin:/usr/sbin:/sbin',TMPDIR=str(session/'tmp'),KICAD_CONFIG_HOME=str(session/'config'),
               KICAD_CACHE_HOME=str(session/'cache'),KICAD_DOCUMENTS_HOME=str(session/'documents'),
               KICAD10_3RD_PARTY=str(session/'third-party'),KICAD10_SYMBOL_DIR=str(support/'symbols'),
               KICAD10_FOOTPRINT_DIR=str(support/'footprints'),PYTHONNOUSERSITE='1',PYTHONDONTWRITEBYTECODE='1',
               PYTHONHOME=str(CONTENTS/'Frameworks/Python.framework/Versions/3.9'),
               XDG_CACHE_HOME=str(session/'cache'),FONTCONFIG_FILE=str(CONTENTS/'Resources/fonts.conf'),
               COPPERPATH_NATIVE_DOCUMENT=str(document),COPPERPATH_NATIVE_PROOF_WRITES='1',
               COPPERPATH_NATIVE_PYTHON=str(PYTHON),COPPERPATH_NATIVE_RUNTIME=str(ROOT),
               COPPERPATH_NATIVE_CHECKER=str(Path(channel.__file__)),COPPERPATH_NATIVE_SESSION=str(session))
    if role=='pcbnew':
        env.update(COPPERPATH_NATIVE_OPEN_BOARD=str(document),COPPERPATH_NATIVE_INSPECT_SOURCE=str(document),
                   COPPERPATH_NATIVE_OPERATION='pcb.reference.translate')
    else:
        env['COPPERPATH_NATIVE_EXAMPLE_VIEW']=str(document)
        env['COPPERPATH_NATIVE_OPERATION']='schematic.reference.translate'
    clean_env={k:v for k,v in env.items() if k in ('USER','LANG','LC_ALL','HOME','PATH','TMPDIR')}
    if denied:
        clean_env['COPPERPATH_TEST_DENIED_ROOTS']=json.dumps([str(path) for path in denied])
    with channel.NativeJobChannel(session,python=PYTHON,worker=Path(worker.__file__),
                     runtime=ROOT if role=='pcbnew' else None,env=clean_env,timeout=48 if role=='pcbnew' else 95) as link:
        command=sandbox_command(document,role,link.socket_path,denied)
        with (session/'editor.log').open('xb') as log:
            proc=subprocess.Popen(command,cwd=document.parent,env=env,stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL,stderr=log)
            write_record(session/'opening.json',dict(editor=role,document=str(document),pid=proc.pid,
                         development_roots_denied=[str(p) for p in denied]))
            status=link.serve(proc)
            write_record(session/'closed.json',dict(editor_exit=status,source_files_preserved=(
                         worker.source_files(document)==source if role=='pcbnew' else None)))
            if status:
                raise ValueError('The editor stopped unexpectedly. Its session and checked work have been kept.')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schematic-example',action='store_true')
    parser.add_argument('project',nargs='?',type=Path)
    args=parser.parse_args()
    if args.schematic_example == (args.project is not None):
        parser.error('Choose a project or the bundled schematic example.')
    try:
        start(args.project)
    except (ValueError, OSError, LookupError, TypeError, subprocess.SubprocessError) as error:
        # This stream goes to the local Finder entry; it is never sent to a model.
        print(str(error)[:320],file=sys.stderr,flush=True)
        return 1
    return 0


if __name__=='__main__':
    raise SystemExit(main())
