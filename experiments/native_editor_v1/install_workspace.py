"""Add Copperpath's first-use entry and bounded editor tools to a verified native host."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import plistlib
import shutil

from . import installed_host as host

ROOT = Path(__file__).resolve().parents[2]
CORE = ('__init__','native_action','provenance','drc_report','runner','sexpr','schematic_classes','schematic_fields',
        'schematic_hierarchy','netclass','preferences')
NATIVE = ('resources','pcb_label_action','pcb_label_validation','installed_worker','installed_entry','native_job_channel',
          'schematic_check_worker','schematic_field_review','prepare_pcb_probe','validation_sandbox')


def files():
    modules = [Path('autorouter',name+'.py') for name in CORE]
    modules.extend(Path('experiments/native_editor_v1',name+'.py') for name in NATIVE)
    for suffix in ('.kicad_pcb','.kicad_sch','.kicad_pro'):
        modules.append(Path('examples/owned-placement-routing/source','owned-placement-ordinary'+suffix))
    return [*modules,Path('LICENSE')]


def finish(app, expected_manifest, *, verified=None):
    app = app.absolute()
    if verified is None:
        verified=host.verify(app,expected_manifest=expected_manifest)
    if (verified['manifest_sha256'] != expected_manifest or host.digest(app/host.MANIFEST)!=expected_manifest
            or not verified['development_reads_denied']):
        raise ValueError('Verify the staged native host before installing its application entry.')
    code=app/'Contents/Resources/Copperpath'
    exe=app/'Contents/MacOS/CopperpathEditors'
    info=app/'Contents/Info.plist'
    if any(os.path.lexists(p) for p in (code,exe,info)):
        raise ValueError('This host already has an application entry. Verify the existing installation.')
    code.mkdir(mode=0o755)
    pins={}
    for member in files():
        source=host.regular(ROOT/member)
        target=code/member
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source,target)
        pin=host.digest(source)
        if host.digest(target)!=pin:
            raise ValueError('A workspace source changed during copying.')
        pins[str(member)]=pin
    (code/'edition.json').write_text(json.dumps(dict(schema=1,host_manifest_sha256=expected_manifest,files=pins),
                                               indent=2,sort_keys=True)+'\n')
    exe.parent.mkdir(parents=True,exist_ok=True)
    host.run(['/usr/bin/clang','-fobjc-arc','-framework','Cocoa','-framework','UniformTypeIdentifiers',
              '-mmacosx-version-min=11.6',ROOT/'experiments/native_editor_v1/EditorLauncher.m','-o',exe],timeout=45)
    application=dict(CFBundleExecutable=exe.name,CFBundleIdentifier='org.copperpath.editors',
          CFBundleName='Copperpath Editors',CFBundleDisplayName='Copperpath Editors',CFBundlePackageType='APPL',
          CFBundleVersion='1',CFBundleShortVersionString='0.1',LSMinimumSystemVersion='11.6',
          NSHighResolutionCapable=True,NSPrincipalClass='NSApplication',
          CFBundleDocumentTypes=[dict(CFBundleTypeName='KiCad PCB project',CFBundleTypeRole='Viewer',
                                  LSHandlerRank='Alternate',CFBundleTypeExtensions=['kicad_pcb','kicad_pro'])])
    info.write_bytes(plistlib.dumps(application))
    # The signed upstream validator and the separately verified child editors
    # retain their own signatures. Only the newly assembled outer app is signed here.
    host.run(['/usr/bin/codesign','--force','--sign','-','--timestamp=none',app],timeout=180)
    host.run(['/usr/bin/codesign','--verify','--strict',app],timeout=180)
    return dict(stage=verified,entry_sha256=host.digest(exe),edition_sha256=host.digest(code/'edition.json'),
                signature='local ad hoc',app=str(app))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('app',type=Path)
    p.add_argument('--host-manifest-sha256',required=True)
    a=p.parse_args()
    print(json.dumps(finish(a.app,a.host_manifest_sha256),indent=2))


if __name__=='__main__':
    main()
