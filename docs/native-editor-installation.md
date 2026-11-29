# Copperpath Editors on macOS

## Open a design

On the prepared Apple silicon Mac, open Finder, choose **Go → Go to Folder…**, enter `~/Applications`, and double-click **Copperpath Editors**. The app contains its own KiCad 10.0.8 editors, stock validator, Python and libraries. First launch creates a private profile under `~/Library/Application Support/Copperpath Editors/sessions`.

- **Choose a PCB project…** opens a saved `.kicad_pro` or `.kicad_pcb`. Close that project in any other editor first. Keep the matching PCB, project and root schematic together, with their original files and rules. The checked label move supports flat projects, shipped libraries and design files up to 512 KiB each.
- Select a visible front-silkscreen reference on an unlocked, unrotated front footprint. Choose the direction and distance, then **Check move**. Inspect the canvas preview and findings before **Apply checked move**. **Undo** and **Redo** operate on the live document. **Save project copy…** keeps the source protected. Choose a different existing parent folder and keep the offered board name. Reopen the `.kicad_pro` in the new project folder to continue. [PCB walkthrough and measured result](installed-native-journey.md)
- **Try the schematic** opens a private copy of the bundled project for the checked J1 Reference move. Each launch has its own session. If the app reports changed editor tools or a missing library, close it and reopen a complete verified copy. A project-specific library refusal means this validator cannot check that design with its shipped tables. [Supported schematic task](native-editor-foundation.md)

Copperpath keeps one editor per Finder session. If you open a second project, the app tells you to return to the first editor, save the work you want and close its window. A checked proposal remains bound to its original document. [Installed handoff](../evidence/installed-native-finder-handoff-001.json)

## Recreate an application from the prepared Mac

The installed candidate pairs the verified PCB module from build 005, the corrected schematic module from build 007 and the updated Finder entry on macOS 27.2.1 arm64. Its host verification covered 119 private native images, 805 files, worker Python 3.11.9 and the stock 10.0.8 validator with development paths denied. These three on-disk hashes match its installation receipt. The earlier two-label walkthrough has its own build identities. [First delivery receipt](../evidence/installed-native-workspace-001.json)

| Installed file relative to `Contents` | Installed SHA-256 |
| --- | --- |
| `Resources/host-manifest.json` | `12e2e9dceebe3ab5dd986489513e8ae01d6e4c28087b7d9e3995b0c2cba3ab82` |
| `Resources/Copperpath/edition.json` | `7d147d763c06b381d442817dede21255b20833635216426b3ab28b63d811789b` |
| `MacOS/CopperpathEditors` | `65f76e660714c7654df68fa199d92f238691849ef1869eea8eb5eeda5622c7da` |

Use the prepared checkout with its CPython 3.11.9, private wxWidgets build, configured KiCad build, compiler outputs, development libraries and official 10.0.8 application or pinned disk image. The destination must be a fresh `.app` in an existing user-owned folder outside the checkout. The first plan measured 5.11 GB of vendor data and required 8.72 GB free including reserve. Run `plan` for the actual inputs and use the shared engineering lane for staging. [Preparation and verification](../experiments/native_editor_v1/installed_host.py)

Run from the prepared checkout. A fresh stage puts the supplemental license texts in the host manifest. The installed update records them in the edition manifest. Keep the new receipt directory for the resulting hashes.

```zsh
cd ~/Projects/KiCad-Autorouter-local
.venv/bin/python -B - <<'PY'
import json, subprocess, sys, tempfile
from pathlib import Path
from experiments.native_editor_v1 import resources

app = Path.home() / 'Applications/Copperpath Editors Candidate 007.app'
receipts = Path(tempfile.mkdtemp(prefix='Copperpath-stage-', dir=Path.home()/'Library/Logs'))
builds = Path('.runs/native-workspace-release-001')
inputs = [
    '--pcb-module', builds/'modules-005/pcbnew/_pcbnew.kiface',
    '--pcb-sha256', 'a4332606d313808aa05e55c96a527b5c4c33ba4efe565309625df7544e8f951a',
    '--schematic-module', builds/'modules-007/_eeschema.kiface',
    '--schematic-sha256', 'f6cdc1bfc0e0aeca8b15c5fb2144a1406f7f60b3db1ac068fe377d1565dd731d',
]
def record(name, module, *args):
    result = receipts/(name + '.json')
    with result.open('xb') as stream:
        subprocess.run([sys.executable, '-B', '-m', 'experiments.native_editor_v1.' + module, *args],
                       check=True, stdout=stream)
    return json.loads(result.read_bytes())

print(receipts, flush=True)
with resources.review_lane(receipts, Path('.runs/quality-experiment.lock'), lambda: resources.measure(receipts)):
    record('plan', 'installed_host', 'plan', app, *inputs)
    host = record('stage', 'installed_host', 'stage', app, *inputs)
    pin = host['verification']['manifest_sha256']
    record('entry', 'install_workspace', app, '--host-manifest-sha256', pin)
    record('verified', 'installed_host', 'verify', app, '--manifest-sha256', pin)
    subprocess.run(['/usr/bin/codesign', '--verify', '--strict', app], check=True)
PY
```

To return to the prior Finder launcher, close Copperpath and use the retained handoff transaction on this Mac. This keeps the corrected schematic and the qualified PCB module. The older Finder entry gives no visible explanation when a second project is requested. The restore command verifies the saved modules, runtime, launcher and signature before reporting completion. [Maintenance implementation](../experiments/native_editor_v1/install_workspace.py)

```sh
.venv/bin/python -B -m experiments.native_editor_v1.install_workspace \
  "$HOME/Applications/Copperpath Editors.app" --restore \
  --host-manifest-sha256 12e2e9dceebe3ab5dd986489513e8ae01d6e4c28087b7d9e3995b0c2cba3ab82 \
  --edition-sha256 7d147d763c06b381d442817dede21255b20833635216426b3ab28b63d811789b \
  --retain "$PWD/.runs/native-workspace-release-001/installation-001/finder-008"
```

## Rebuilding from source and distributing a binary

Both patches apply to the clean KiCad index at `e432beac2668303194ba2040274f9e5efe773fc0`. For a fresh **dedicated** upstream checkout at that revision, apply them and the tracked native headers with `.venv/bin/python -B -m experiments.native_editor_v1.stage_kicad_source "$PWD/.tools/kicad-copperpath-10.0.8"`. The wxWidgets revision is `0bb586c9a69cc12cd87caef874880293e55d93db`. [Source patcher](../experiments/native_editor_v1/stage_kicad_source.py) · [Toolchain record](native-editor-foundation.md)

To rebuild an editor module against the provisioned CMake tree, choose a fresh directory under `.runs`. The command below verifies the original build, stages the patches from upstream Git objects, checks the recorded dependencies of every linked translation unit, compiles the affected files and writes a detached module and receipt. The installed correction required both `eeschema_config.cpp` and `sch_edit_frame.cpp`. [Module rebuild](../experiments/native_editor_v1/rebuild_module.py)

```sh
.venv/bin/python -B -m experiments.native_editor_v1.rebuild_module eeschema "$PWD/.runs/schematic-rebuild"
```

A checkout-only rebuild remains unqualified. `native_examples.BUILD` names the retained `.runs/native-editor-foundation-001/kicad-build-001` tree. `_build_files` opens both original module locations and checks the configured source, wx prefix and generated resources even when replacement modules are supplied. `installed_host.catalog` checks the historical editor executable, bitmap and schema hashes separately. A portable source-build recipe needs a recorded configuration and independently verified output identities for a fresh build. The existing module override already accepts a verified replacement pair. [Build inputs](../experiments/native_editor_v1/prepare_native_trial.py) · [Reference hashes](../experiments/native_editor_v1/native_examples.py)

In Finder, **Show Package Contents** opens the bundle. `Contents/Resources/Licenses` contains KiCad, wxWidgets and Homebrew notices. The worker's Python license is in `Contents/Resources/WorkerPython/lib/python3.11/LICENSE.txt`. Copperpath's GPL text and any edition-specific supplemental notices are under `Contents/Resources/Copperpath`. Copperpath Editors uses the FreeType library and is based in part on the work of the FreeType Team. The supplement preserves the two license texts from the official FreeType 2.13.3 source archive, SHA-256 `0550350666d427c74daeb85d5ac7bb353acba5f76956395995311a9c6f063289`, the pinned wx source's GPL and LGPL texts, and the LGPL text from the linked Homebrew GLib 2.84.4 package. [Verbatim notices and credit](../experiments/native_editor_v1/notices) · [FreeType 2.13.3 source](https://download.savannah.gnu.org/releases/freetype/freetype-2.13.3.tar.xz)

The outer Copperpath app is locally ad hoc signed. The nested original validator retains KiCad Services Corporation's Developer ID signature. Public binary distribution still needs a complete component and corresponding-source review, the reproducible source/build materials, Copperpath's own Developer ID signing and notarization, and installation trials in a fresh account and on an independent Mac. The current evidence covers a fresh installation root and private profiles on the prepared Mac.
