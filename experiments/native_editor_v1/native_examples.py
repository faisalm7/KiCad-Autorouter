"""Local Finder entries for the two checked KiCad editor examples."""
import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys
import uuid

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from autorouter import provenance
from experiments.native_editor_v1 import prepare_native_trial as trial
from experiments.native_editor_v1.prepare_pcb_probe import FIXTURE, ROOT
from experiments.native_editor_v1.review_move import native_review_lane
from experiments.native_editor_v1.schematic_check_worker import SAVED


BUILD = ROOT / '.runs/native-editor-foundation-001/kicad-build-001'
PCB_VALIDATOR = ROOT / '.runs/direct-conversation-001/Copperpath-display'
SESSIONS = ROOT / '.runs/native-editor-examples'
ENTRIES = FIXTURE.parent / 'Native Editors'
NAMES = {'pcbnew': 'PCB Editor Example', 'eeschema': 'Schematic Editor Example'}

# These are the two observed normal builds, not the deliberate rollback module.
RESOURCE_HASHES = {
    'bitmap_archive': '37e906c3385f20693f786f50bb896f55227c263a53888d2a43fefb74f370a2cf',
    'api_schema': 'baca014f3f344df0744bd18827a886eb2eba2f936412edf6ccc8ca5df7fdbc7e',
}
BUILD_HASHES = {
    'pcbnew': dict(editor='4479cb72603d89a1fa9fd39415fefcc8ad91bc007edd788858d6704c5e4f96f5',
                   module='a6389e2b2d965479d9470c5fa2561a629ed3bf9f7b12f279cff66a3175d9f1c3',
                   **RESOURCE_HASHES),
    'eeschema': dict(editor='a0bc79cb1a4cd0c5f6977430ae87443971784aa53864cc4016a9b3896848dce7',
                     module='d1fbd56988bec940846c8db111906754878b765c7670543a08c82f19d2a60914',
                     **RESOURCE_HASHES),
}
WORKER_HASHES = {
    'pcbnew': ('8fe76eaeef00c4e91a12d320e837b7cbfc67426fb21f6cac1acdb45045f9f61f',
               '43f73bc6d8e2acf6a0891a35f07abef92747abb4fc47ac2f4ab1bfd1ea9be651'),
    'eeschema': ('5835bd0b396d8fdfaa54f62d24e24ef035c62c67a7f5de7bcd7372a99fa57521',
                 '7d9704ed9a9c75545f53f926f446808e60ee78e2062f047ad63a06226fa43f1a'),
}
PCB_MANIFEST = 'fadfe8a21b2eab6b263191fc29b67de539eea75f04cd386b5a22863a222f9ada'


def check_profile(editor, prepared):
    if prepared['project'] != SAVED:
        raise ValueError('The example design differs from the verified original.')
    if (prepared['checker_sha256'], prepared['core_sha256']) != WORKER_HASHES[editor]:
        raise ValueError('The local engineering checks differ from the verified example.')
    if editor == 'pcbnew' and prepared['runtime']['manifest_sha256'] != PCB_MANIFEST:
        raise ValueError('The PCB validation installation differs from the verified example.')


def require_closed():
    # Read executable names only. A stock editor and its user's unsaved work are independent.
    output = subprocess.run(['/bin/ps', '-ww', '-U', str(os.getuid()), '-o', 'comm='],
                            check=True, capture_output=True, text=True, timeout=4).stdout
    if not output.strip():
        raise ValueError('Could not check whether the example editor is already open.')
    paths = {str(BUILD / name / (name + '.app') / 'Contents/MacOS' / name): label
             for name, label in NAMES.items()}
    for process in output.splitlines():
        if process.strip() in paths:
            raise ValueError(f'{paths[process.strip()]} is already open. Return to that window or close it first.')


def open_example(editor):
    require_closed()
    provenance.canonical(SESSIONS).mkdir(mode=0o700, exist_ok=True)
    trial._private(SESSIONS)
    session = SESSIONS / (editor + '-' + uuid.uuid4().hex)
    session.mkdir(mode=0o700)
    with native_review_lane(session):
        require_closed()
        run = session / 'editor'
        prepared = trial.prepare(run, PCB_VALIDATOR if editor == 'pcbnew' else None, editor, example_view=True)
        check_profile(editor, prepared)
        return trial.start_editor(run, BUILD, expected_files=BUILD_HASHES[editor],
                                  record_trial_state=False, frame_example=True)


def install():
    """Compile two Finder applets around fixed local arguments. Neither can open user files."""
    entries = provenance.canonical(ENTRIES)
    apps = {editor: entries / (label + '.app') for editor, label in NAMES.items()}
    for editor, app in apps.items():
        command = shlex.join((str(ROOT / '.venv/bin/python'), '-I', '-B', str(Path(__file__).resolve()),
                              'open', editor))
        # AppleScript receives one literal shell command made from quoted fixed arguments.
        literal = '"' + command.replace('\\', '\\\\').replace('"', '\\"') + '"'
        script = ('on run\ntry\ndo shell script ' + literal + '\non error reason\n'
                  'display alert "Copperpath could not open the example" message reason as warning\n'
                  'end try\nend run\n')
        if os.path.lexists(app):
            compiled = provenance.canonical(app / 'Contents/Resources/Scripts/main.scpt')
            subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(app)],
                           check=True, timeout=10, capture_output=True)
            source = subprocess.run(['/usr/bin/osadecompile', str(compiled)], check=True, text=True,
                                    capture_output=True, timeout=10).stdout
            if [s.strip() for s in source.strip().splitlines()] != script.strip().splitlines():
                raise ValueError(f'{app.name} already exists with different launch instructions.')
            continue
        subprocess.run(['/usr/bin/osacompile', '-o', str(app), '-'], input=script, text=True,
                       capture_output=True, check=True, timeout=20)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('install')
    actions.add_parser('open').add_argument('editor', choices=NAMES)
    args = parser.parse_args()
    try:
        if args.action == 'install':
            install()
        else:
            open_example(args.editor)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
