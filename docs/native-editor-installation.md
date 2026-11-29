# Copperpath Editors on macOS

## Open a design

On the prepared Apple silicon Mac, open Finder, choose **Go → Go to Folder…**, enter `~/Applications`, and double-click **Copperpath Editors**. The app contains its own KiCad 10.0.8 editors, stock validator, Python and libraries. First launch creates a private profile under `~/Library/Application Support/Copperpath Editors/sessions`.

- **Choose a PCB project…** opens a saved `.kicad_pro` or `.kicad_pcb`. Close that project in any other editor first. Keep the matching PCB, project and root schematic together, with their original files and rules. The checked label move supports flat projects, shipped libraries and design files up to 512 KiB each.
- Select a visible front-silkscreen reference on an unlocked, unrotated front footprint. Choose the direction and distance, then **Check move**. Inspect the canvas preview and findings before **Apply checked move**. **Undo** and **Redo** operate on the live document. **Save project copy…** keeps the source protected. Choose a different existing parent folder and keep the offered board name. Reopen the `.kicad_pro` in the new project folder to continue. [PCB walkthrough and measured result](installed-native-journey.md)
- **Try the schematic** opens a private copy of the bundled project for the checked J1 Reference move. Each launch has its own session. If the app reports changed editor tools or a missing library, close it and reopen a complete verified copy. A project-specific library refusal means this validator cannot check that design with its shipped tables. [Supported schematic task](native-editor-foundation.md)

## Recreate an application from the prepared Mac

The installed candidate uses the `modules-005` pair on macOS 27.2.1 arm64. Its host verification covered 119 private native images, 805 files, worker Python 3.11.9 and the stock 10.0.8 validator with development paths denied. These three on-disk hashes match its installation receipt. The earlier two-label walkthrough has its own build identities. [First delivery receipt](../evidence/installed-native-workspace-001.json)

| Installed file relative to `Contents` | Candidate 005 SHA-256 |
| --- | --- |
| `Resources/host-manifest.json` | `9ff006b0dc9b9d070a15ea816178d13ab5937ce99884bf818b7b238de606afd9` |
| `Resources/Copperpath/edition.json` | `369ec44ad54ee09fab7027bc4cab22eb8ee4267c4209fd78138a2356a9687ed9` |
| `MacOS/CopperpathEditors` | `0405d822c83023b58a480348abb8f5c60b4403a1e5193737b98f85fac3ab3a80` |

Use the prepared checkout with its CPython 3.11.9, private wxWidgets build, configured KiCad build, compiler outputs, development libraries and official 10.0.8 application or pinned disk image. The destination must be a fresh `.app` in an existing user-owned folder outside the checkout. The first plan measured 5.11 GB of vendor data and required 8.72 GB free including reserve. Run `plan` for the actual inputs and use the shared engineering lane for staging. [Preparation and verification](../experiments/native_editor_v1/installed_host.py)

Run from the prepared checkout. A fresh stage puts the supplemental license texts in the host manifest. The installed update records them in the edition manifest. Keep the new receipt directory for the resulting hashes.

```zsh
cd ~/Projects/KiCad-Autorouter-local
.venv/bin/python -B - <<'PY'
import json, subprocess, sys, tempfile
from pathlib import Path
from experiments.native_editor_v1 import resources

app = Path.home() / 'Applications/Copperpath Editors Candidate 005.app'
receipts = Path(tempfile.mkdtemp(prefix='Copperpath-stage-', dir=Path.home()/'Library/Logs'))
modules = Path('.runs/native-workspace-release-001/modules-005')
inputs = [
    '--pcb-module', modules/'pcbnew/_pcbnew.kiface',
    '--pcb-sha256', 'a4332606d313808aa05e55c96a527b5c4c33ba4efe565309625df7544e8f951a',
    '--schematic-module', modules/'eeschema/_eeschema.kiface',
    '--schematic-sha256', 'bc4314c4616c5787768f96bfab98557d95897d73f2d09638f8d02aec049a0290',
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

To roll the original installed application back from candidate 005 to the first delivery, close its editor and use the retained transaction on this Mac. The restore command verifies the saved modules, runtime, launcher and signature before reporting completion. [Maintenance implementation](../experiments/native_editor_v1/install_workspace.py)

```sh
.venv/bin/python -B -m experiments.native_editor_v1.install_workspace \
  "$HOME/Applications/Copperpath Editors.app" --restore \
  --host-manifest-sha256 b664516024a4c187d4c22af478b3806e6fbd568116ea1d162d2aec8db815c58e \
  --edition-sha256 bb9c85b4cf182709425e5ac8aff2b2a6bb5797d04ce39f6cde72830c37353c88 \
  --retain "$PWD/.runs/native-workspace-release-001/installation-001/update-005/transition"
```

## Rebuilding from source and distributing a binary

Both patches apply to the clean KiCad index at `e432beac2668303194ba2040274f9e5efe773fc0`. For a fresh **dedicated** upstream checkout at that revision, apply them and the tracked native headers with `.venv/bin/python -B -m experiments.native_editor_v1.stage_kicad_source "$PWD/.tools/kicad-copperpath-10.0.8"`. The wxWidgets revision is `0bb586c9a69cc12cd87caef874880293e55d93db`. [Source patcher](../experiments/native_editor_v1/stage_kicad_source.py) · [Toolchain record](native-editor-foundation.md)

A checkout-only rebuild remains unqualified. `native_examples.BUILD` names the retained `.runs/native-editor-foundation-001/kicad-build-001` tree. `_build_files` opens both original module locations and checks the configured source, wx prefix and generated resources even when replacement modules are supplied. `installed_host.catalog` checks the historical editor executable, bitmap and schema hashes separately. A portable source-build recipe needs a recorded configuration and independently verified output identities for a fresh build. The existing module override already accepts a verified replacement pair. [Build inputs](../experiments/native_editor_v1/prepare_native_trial.py) · [Reference hashes](../experiments/native_editor_v1/native_examples.py)

In Finder, **Show Package Contents** opens the bundle. `Contents/Resources/Licenses` contains KiCad, wxWidgets and Homebrew notices. The worker's Python license is in `Contents/Resources/WorkerPython/lib/python3.11/LICENSE.txt`. Copperpath's GPL text and any edition-specific supplemental notices are under `Contents/Resources/Copperpath`. Copperpath Editors uses the FreeType library and is based in part on the work of the FreeType Team. The supplement preserves the two license texts from the official FreeType 2.13.3 source archive, SHA-256 `0550350666d427c74daeb85d5ac7bb353acba5f76956395995311a9c6f063289`, the pinned wx source's GPL and LGPL texts, and the LGPL text from the linked Homebrew GLib 2.84.4 package. [Verbatim notices and credit](../experiments/native_editor_v1/notices) · [FreeType 2.13.3 source](https://download.savannah.gnu.org/releases/freetype/freetype-2.13.3.tar.xz)

The outer Copperpath app is locally ad hoc signed. The nested original validator retains KiCad Services Corporation's Developer ID signature. Public binary distribution still needs a complete component and corresponding-source review, the reproducible source/build materials, Copperpath's own Developer ID signing and notarization, and installation trials in a fresh account and on an independent Mac. The current evidence covers a fresh installation root and private profiles on the prepared Mac.
