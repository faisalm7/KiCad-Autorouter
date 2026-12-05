# Copperpath inside KiCad

Copperpath.app opens a right-hand conversation pane inside its KiCad 10.0.8 PCB and schematic editors on the development Mac. The installed indicator walkthrough carries a reviewed schematic through constrained placement to a separately saved, routed board. The saved-project Freerouting workflow remains available for a different range of boards. [Using the installed editors](native-editor-installation.md) · [Checked indicator](../evidence/native-reviewed-indicator-001.json)

The previous companion qualified an owned single PCB move and exact Undo
with a separate pane window. That provides a checked engineering operation
to reuse. [Saved workflow](direct-conversation-journey.md) ·
[Pinned companion move](../evidence/live-editor-1008-direct-002.json)

## How a request reaches the editor

| Task | What Copperpath reads or computes | Where the user decides |
| --- | --- | --- |
| Inspect a net, resistor or board | The local reader captures KiCad's current selection, pad connectivity or schematic evidence. | The pane identifies the source. A subsequent edit gets a fresh capture. |
| Review schematic footprints or choose Auto-place | The same placement form supplies the board boundary, fixed pad anchors, movement region, orientations, clearance and optional pad-distance limit. Local search uses the reviewed libraries. | The form keeps existing entries when a requested region changes. An existing populated board can undergo an association check. |
| Auto-route | The user chooses all missing connections, a selected net, or the earlier single-gap operation. Board-wide search preserves existing copper, uses front copper and adds no vias. KiCad checks the entire combined candidate and compares physical pad groups and protected objects. | A canvas preview precedes an explicit application. A partial route has a separate working-copy action. Native Undo and Redo operate on one transaction. |
| Describe a goal | Complete supported commands resolve locally. The optional interpreter receives consented facts and can choose an inspection or propose the same local tool. An unrecognized additional requirement needs clarification. | The original message stays beside the result. Reviewing a model request and applying copper are separate decisions. |

Model interpretation starts off. The checkbox selects a policy for the current editor session. The proposed project preference would remember local-only or ask-before-sharing for that project. A preference would store neither credentials nor authority to spend, approve a design change, or transfer a board. The installed provider budget and the operator's consent still govern each external request.

We used Flux's explanation of routing scope and Cursor's Plan/Ask distinction to keep the current task and its next decision visible beside the canvas. Their published documentation describes user interaction. [Flux routing](https://docs.flux.ai/reference/route-with-flux) · [Cursor Plan and Ask](https://cursor.com/changelog/cli-jan-16-2026)

## What works in the native editors

On the development Mac, both private KiCad 10.0.8 editors open with Copperpath docked beside the real canvas. Select J1, check the proposed 0.5 mm move, inspect the amber overlay and findings, and explicitly apply. The PCB operation translates the footprint. The schematic operation moves only the Reference label on the owned root sheet. Use KiCad’s Edit menu for Undo or Redo and **Verify after Undo or Redo** in the pane to identify the resulting document.

| Measured on the owned project | PCB Editor | Schematic Editor |
| --- | --- | --- |
| Check to visible proposal | 2.35 s | 1.62 s |
| Approval to visible result | 0.43 s | 0.28 s |
| Native findings | Two existing opens and one inherited warning | Four nets, eight terminals, zero errors and 12 inherited warnings |
| Unrelated unsaved edit preserved through Undo and Redo | J2 position | J2 Description |

Both final editor runs independently matched the entire pre-move and approved document after Undo and Redo, respectively. The original source files kept their hashes on exit. The schematic preserved all four project-ignored checks and the pane displayed the authenticated finding text literally. Separate native controls exercised stale selection, a same-selection board edit, an identical project switch, active Stop and an intentional pre-commit rollback. The rollback preserved the PCB and both native history stacks. These are software-operated trials on one arm64 Mac. [Exact builds, resource measurements and earlier failures](../evidence/native-editor-two-editor-foundation-001.json)

The original field-move trials used the isolated 10.0.7 PCB checker and the signed 10.0.8 schematic tools. The later native footprint and copper workflows use KiCad 10.0.8 checks. The native routing action covers a selected gap, while the separate saved-project workflow uses Freerouting. Broader schematic editing and independent installation remain open. [Footprint, copper and delivery evidence](../evidence/native-reviewed-indicator-001.json)

The Finder entries on the prepared Mac use PCB build 013 and schematic build 009. In the latter, the 0.25 mm Reference preview appeared in 1.52 seconds. Approval changed only J1’s text position. Native Undo and Redo kept the separate unsaved J2 font edit and reproduced both full-sheet hashes. Four nets, eight terminals, twelve inherited warnings and four project-ignored checks stayed unchanged. [Current build identities and readback](../evidence/native-pcb-protected-inspection-001.json)

## Inspect an existing board

Open **Inspect a PCB** from Finder, select a closed saved project and click a footprint, pad or track on its canvas. The dock reads assignments from the selected object in this editor. The footprint summary shows up to twelve physical pads. Select an individual pad to see its assignment. A displayed net name identifies an assignment. Routed continuity requires a connectivity check.

This macOS entry opens the selected PCB at its original path in a dedicated private editor. The two KiCad locks protect its session. A process-level sandbox prevents writes in the selected project directory except to those locks. The project and local-settings objects also use KiCad’s read-only flags. Each Finder-launched PCB window stays bound to its declared input. If you make a manual edit during inspection, **File → Save a Copy** can preserve it in a fresh file in another folder. The separately saved copy requires its own engineering validation before delivery.

The protected receiver test retained all four original files and left no lock or preference files on close. A normal unprotected open in the earlier private build updated four groups of project settings even during passive inspection. Both results remain recorded. This entry reads the design opened here. A different running KiCad editor may hold unsaved work, so close it normally before choosing the project. [Measured native inspection and recovery](../evidence/native-pcb-protected-inspection-001.json)

## Open the examples on the prepared Mac

Double-click **PCB Editor Example** or **Schematic Editor Example** in the owned example's **Native Editors** folder. Each example opens a small disposable copy, checks the editor, worker and project identities and uses a private KiCad window layout. Opening a second private editor asks you to close the first one. **Inspect a PCB** in the same folder opens a selected original project under the protection described above. [Example walkthrough](../examples/owned-placement-routing/Native%20Editors/README.md) · [Entry measurements](../evidence/native-editor-finder-examples-001.json)

The schematic example opens framed around the six connectors. The starting view on build 007 exactly matched the earlier rendered result of **View → Zoom to All Objects**. Manual zoom and a checked label move were exercised in that window. Undo and Redo preserved a separate unsaved J2 field edit. [Opening view and native result](../evidence/native-schematic-opening-view-001.json)

On build 008, edit the distance in the prefilled schematic request to move the selected J1 Reference between 0.0001 and 0.5 mm right from its original anchor. Editing removes the old preview and Apply action. A new check shows the actual target and current findings. The observed 0.25 mm revision took 1.41 seconds to check. Approval changed only J1’s Reference X coordinate, and native Undo and Redo preserved the complete sheet with J2’s separate unsaved font edit. [Revision and refusal evidence](../evidence/native-schematic-revised-offset-001.json)

A maintainer with the existing local build and its validation runtime can prepare the three small entries using the checkout's Python environment. The installer reuses an existing entry after verifying its signature and exact compiled launch instructions.

```sh
.venv/bin/python -I -B experiments/native_editor_v1/native_examples.py install
```

## Observed starting point

The local arm64 Mac has verified standalone payloads `27086bcf7` and
`ffcfebac1`, both using KiCad 10.0.7 validation. The prior checkpoint is
`b587dbd68100e53137590765c78bd7c6c3598944`. The isolated official 10.0.8
bundle has actual PCB and schematic editors and ships wxPython 4.2.2a1
with wxWidgets 3.2.8. Its public opcode and native frame behavior are
distinct interfaces. The 10.0.8 source tag resolves to
`e432beac2668303194ba2040274f9e5efe773fc0`.

## Choose the host

| Option | Exact scope and tradeoff |
| --- | --- |
| Public IPC | On 10.0.7/10.0.8 an add-on can obtain PCB identity, selection and unsaved board content, and stage or drop a commit. The calls are separate requests. Public API plug-ins launch as separate processes. KiCad 11 development adds sheet-aware schematic snapshots, selection, netlist and item interfaces. It still launches external plugin actions. [Official add-on API](https://dev-docs.kicad.org/en/apis-and-binding/ipc-api/for-addon-developers/) · [Schematic development API](https://docs.kicad.org/kicad-python/schematic.html) |
| Stock PCB hosting probe | The bundled Python can locate the existing native wxAUI manager and attach a child pane in an isolated PCB Editor. Treat that as the question to test. The regular SWIG action dispatch snapshots board items for its own Undo and can mark a nonempty board modified. Probe attachment at load on the GUI thread, with exact editor and project guards, independent of that dispatch. Eeschema has no equivalent legacy entry. [Pinned action lifecycle](https://gitlab.com/kicad/code/kicad/-/blob/10.0.8/pcbnew/python/scripting/pcbnew_action_plugins.cpp#L279) |
| Small pinned native extension | Both editors own an AUI manager and a native GAL view. Add a shared panel and thin editor-specific selection, overlay, serialization and transaction adapters. Use a private opt-in build. The binary and configuration upgrades have to be qualified per platform. A small upstream-compatible hook is a possible later distribution path. [PCB frame](https://gitlab.com/kicad/code/kicad/-/blob/10.0.8/pcbnew/pcb_edit_frame.cpp#L283) · [Schematic frame](https://gitlab.com/kicad/code/kicad/-/blob/10.0.8/eeschema/sch_edit_frame.cpp#L229) · [GAL overlay](https://gitlab.com/kicad/code/kicad/-/blob/10.0.8/common/view/view.cpp#L1779) |

**Decision.** Use pinned native frame adapters for the product. The
existing board/rules checks stay in the bounded foreground-owned worker.
The stock PCB probe demonstrated read-only native pane hosting and selection.
Keep the patch small, with original code and attribution. A distributed
modified KiCad build would need dependency notices and corresponding source,
Mac app signing and separate Windows and Linux builds/tests. Preserve the
normal signed installation and user configuration. The binary bundle
alone supplies no matching development headers. Xcode 27 and pkg-config
are present. CMake, Ninja and the required custom wx development build
were absent from the local tool inventory. Stage dependencies under this
project and inspect upstream bootstrap commands before use.
[Official macOS build guide](https://dev-docs.kicad.org/en/build/macos/) ·
[Upstream license information](https://www.kicad.org/about/licenses/)

The two frame files retain their original KiCad contributor notices and
GPL terms when patched. The added native headers use GPL-3.0-or-later,
compatible with the PCB frame's GPL-3.0-or-later and the schematic frame's
GPL-2.0-or-later notice. [Pinned upstream source](https://github.com/KiCad/kicad-source-mirror/tree/e432beac2668303194ba2040274f9e5efe773fc0) ·
[Repository license](../LICENSE)

The development source build has its own footprint. The official mac-builder
10.0 branch was checked at `0977c0f44b2f37243c1ecd38ba0c2ae08c8300c6`. Its
ordinary build estimate is about 30 GB and several hours. A narrower local
build can skip packaging and wxPython and build ARM64 dependencies and the
two editor modules sequentially. Its peak usage remains unmeasured. Keep
the current 10 GiB cache/data limit until there is a measured plan or an
explicit exception. The signed app and normal KiCad settings do not serve
as the build prefix. Use the locally pinned toolchain and test from a
dedicated build directory. The configure probe must establish dependency
versions and missing packages before a full build is dispatched.
[Mac builder](https://gitlab.com/kicad/packaging/kicad-mac-builder/-/tree/0977c0f44b2f37243c1ecd38ba0c2ae08c8300c6) ·
[CMake release assets](https://github.com/Kitware/CMake/releases/expanded_assets/v3.31.8)

CMake 3.31.8 now runs from a verified project-local package. Its official
78,373,419-byte archive matched the publisher's SHA-256. The archive and
expanded tool together used 327,796 KiB. The pinned KiCad source was checked
against Git and staged with the pane patch in a separate developer directory.
The local configure passed GLM, libgit2, ngspice, OpenCascade, Protobuf,
SWIG and Python discovery. Small ARM64 programs separately checked libgit2,
ngspice and OpenCascade loading and a generated Protobuf message round trip.
The matching wxWidgets development build subsequently completed. The isolated build outcomes are recorded above.

Use the mac-builder's custom wx branch at
`0bb586c9a69cc12cd87caef874880293e55d93db`. The official recipe generates
the Cocoa configuration and `wx-config` from that source. The pinned wx
source and its eight submodules are present. Configuration passed and
generated wxWidgets 3.2.8 headers for arm64 and a Makefile.
`make -j1 BUILD=debug` completed in 477.19 seconds and installed into
the private prefix in 3.64 seconds. The build and its installed files
occupied 546,582,520 logical bytes. The editor build uses those files,
the verified development headers and the isolated signed runtime libraries.
[Pinned wx recipe](https://gitlab.com/kicad/packaging/kicad-mac-builder/-/blob/0977c0f44b2f37243c1ecd38ba0c2ae08c8300c6/kicad-mac-builder/wx.cmake) ·
[Protobuf C++ compatibility](https://protobuf.dev/support/cross-version-runtime-guarantee/#cpp)

The separate compiler-only configuration used the generated wx headers
and read-only paths to signed libraries for discovery. It added matching
NNG and unixODBC headers, pinned Abseil source and the existing Python
framework. KiCad resolved the exact `10.0.8` source tag and generated
`config.h` and its compiler commands. The shared pane passed a syntax
check with those inputs. Both complete editor source checks and the
isolated PCB capture check stopped at the 384 MiB polling guard. The
actual editor build uses the separately built wxWidgets prefix.
[NNG v1.11 source](https://github.com/nanomsg/nng/tree/84aa701f42968bf536141a24e826da66963b571a) ·
[unixODBC 2.3.14 source](https://github.com/lurcher/unixODBC/tree/9a814155d60c44632b23d7b1bb47b17206e21db0) ·
[CMake project include](https://cmake.org/cmake/help/v3.31/variable/CMAKE_PROJECT_PROJECT-NAME_INCLUDE.html)

## Interaction and authority

Flux documents real canvas selection as request context, a persistent
conversation, placement with explicit physical constraints, approval for
changes to protected copper or rules, and job interruption. Bring those
principles to the native KiCad layout with one visible selection summary,
one composer and a short checked plan. Show original and target positions,
effective movement limit and findings. Keep Stop and Discard available
while a job can be interrupted. Keep the native canvas prominent, show
actual state and progress, and use native keyboard focus and Undo. These
are documented interaction references. No Flux run or model call is part
of the scope. [Canvas](https://docs.flux.ai/reference/reference-pcb-editor) ·
[Conversation](https://docs.flux.ai/reference/copilot) ·
[Placement](https://docs.flux.ai/reference/pcb-placement) ·
[Routing and review](https://docs.flux.ai/reference/route-with-flux) ·
[Interruption](https://docs.flux.ai/reference/flux-agent)

The editor thread binds document, sheet where applicable, exact object
identity, units, live state and request generation. A worker can propose
from a detached captured snapshot and validate under the original rules.
A result is evidence for review. The editor owns approval and rechecks
exact live state in the same event as the native transaction. Keep
view-only overlays outside the board or schematic model and retire them
on changes, cancellation, failure and close. Neither stale responses nor
an exact JSON plan carry approval. Run expensive validation and future
model calls asynchronously. Known commands and selection facts use
deterministic handling. Model-based intent may eventually supply the same
typed plan with separate consent. Do not emulate interaction with desktop
automation in shipped code.

The detached checker publishes one result in the private job directory.
It binds exact request and captured PCB bytes to the validated before and
after bytes. The editor verifies those hashes before showing a proposal
and requires the same current revision at approval. Stop revokes the
proposal first. A normal close defers while the checker retires. This
boundary assumes custody of the private project and job files by the
local account. The native PCB rollback is now verified. Forced termination during an editor transaction remains outside the qualification.

The checker also takes the shared engineering lock and checks ordinary
memory, load and disk headroom before its two KiCad reads. It holds the
lock through both reads. Cooperating project workers share this lane.
A paused check can show its refusal in the pane and requires a fresh
check. The real checker refused a valid owned request while a separate
process held the lane. It returned without starting either KiCad read.

The pane describes the checked part, direction, distance, and both positions
in millimetres. A test linked against the isolated wxWidgets library verified
that a one-nanometre move remains distinguishable from zero. The native
overlay marks the proposed bounds and target anchor at board scale.
Recent local requests and their replies stay in memory for the open PCB.
Changing the document clears them. Only the current checked proposal offers
Apply.

An incomplete move can be revised in the same field. In a real checker
process, “Move it a little” returned the selected J1 example, and a request
for J2 explained that J1 was selected. A valid move on a footprint with the
name J1 and a replacement UUID was refused. All three checks left the
source unchanged and produced no candidate. These checks exercised the
detached entry point. The subsequent native pane trials are recorded above. [Measured controls](../evidence/native-move-review-controls-001.json)

The pane has a collapsed **Findings from this check** section below Apply.
It receives the findings from the existing two KiCad reads. It lists affected
pads or board items and names the checks the original project settings omit.
A successful apply labels the read-only copy **Findings at approval**.
Changing documents clears the report and request history even when the canvas
selection is empty. Subsequent pane trials verified rendered findings and document switching. A full keyboard-only walkthrough remains unmeasured.

The retained 10.0.7 move report distinguished the two open nets, ROUTE_A
and ROUTE_B, by the corresponding pads on J1 and J2. It also identified the
0.7000 mm silkscreen text under the project's 0.8000 mm minimum and named
both ignored checks. The matching installed parser reproduced the retained
report before the new display text was checked. This was a readback of the
earlier move. [Review presentation](../experiments/live_editor_v1/probe.py)

## Acceptance and continuation

The shared approval gate passed with Apple Clang. The detached checker
refused a changed selected position and an unsupported impedance request
using the retained installed runtime. Neither request started a Native
worker. Subsequent native runs recorded refusal during state changes, Undo, Redo, rendering and observed wait times. In the signed
stock PCB Editor, the read-only probe attached to the same native frame as
the board canvas. One canvas click changed its visible selection from empty
to J1 at (12.000 mm, 10.000 mm). Setup took 19.4 seconds from scheduling
the probe to opening the PCB, including interaction with the first-run
wizard. Attachment took another 0.042 seconds. Undo stayed disabled.
After a normal quit, the PCB, project and schematic matched their original
bytes. The first admitted launch exited before attachment could be observed.
Its exit status was unavailable.
[Measured hosting and selection](../evidence/native-pcb-dock-selection-001.json)

The patched-editor launcher prepares a separate owned project and binds
its design files, private configuration and validation runtime. The
launch checks both the built editor and its PCB module and records their
hashes. KiCad's build-directory mode also needs the `bitmap_archive_build`
and `api_schema_build_copy` targets alongside `pcbnew`. Preflight checks
both generated files, and the private process uses the signed toolchain's
stock symbol and footprint library paths. The executable needs runtime
search paths for the matched libraries and private wx prefix. Inspect its
`LC_RPATH` and linked dependencies before launch. Preparation controls
refused the syntax-only configuration, an altered board, missing resources
and a changed API schema. The real PCB executable and module subsequently linked in the isolated build.
[Trial preparation](../experiments/native_editor_v1/prepare_native_trial.py)

**Observed PCB walkthrough.** At 1280 × 800, hiding KiCad Properties and choosing Zoom to Fit left the board visible next to Copperpath. Selecting J1 and entering `Move J1 right by 0.5 mm` produced an amber outline on the canvas in 1.80 seconds from Check move. Expanding the findings listed both open pad pairs, the inherited silkscreen warning and two project-ignored checks. Apply took 0.39 seconds to observed confirmation. KiCad’s named Undo and Redo restored the two independently recorded full board states exactly. J2’s unrelated unsaved 0.5 mm move survived both. The 474.13-second full automated trial includes setup, deliberate faults, desktop-control delays and quit. Human task time and manual cleanup remain unmeasured. [Measurements and build identity](../evidence/native-pcb-pane-move-undo-001.json)

The preceding build restored the position on Undo but changed the UUIDs of four mandatory fields. The correction checks a native undo image, restores the selected footprint’s live child index after cloning, and compares the image with the intact footprint before staging it. Both final design states and all original files were independently checked. The explicit readback button identifies the pre-move or approved state after native Undo or Redo.

1. **PCB.** Use the exact owned placement fixture from the checked move.
   Select J1 in the PCB canvas. Bind and review one checked translation of
   at most 1 mm in the existing region. Show the real original item and
   proposed bounds through native view-only geometry. Approve the move
   in the pane and read the changed board without saving it. Preserve its
   unit and field metadata, nets, original rules, and protected copper.
   Plant an unrelated unsaved J2 edit before capture. Native Undo must
   recover the exact pre-move state and keep that edit. Check native Redo
   against the same applied operation. In the private trial only, use
   **Record trial state** with a supported part selected immediately before
   checking J1, after applying, after Undo and after Redo. This records
   distinct numbered snapshots of the live board without a Save or Save As.
   Compare the before/Undo and applied/Redo bytes, check the applied
   translation against the checked plan, and rehash the saved project.
2. **Negative controls.** Exercise changed selection, a manual edit after
   capture, Stop, cancelled delivery of a result, worker failure, project
   switch and native transaction failure. Verify no new editing history
   from attaching or previewing the pane, and no overwrite of unrelated
   work or source files. Record what actually occurred.
3. **Schematic.** On the same pinned source build, select a connected
   symbol on a disposable real sheet. Preview a small reference-field
   position change and apply it through the same open schematic editor.
   Preserve text, symbol and pin positions, identity and connectivity.
   Compare detached before/after native ERC and netlists, then verify
   native Undo/Redo with an unrelated unsaved edit. Sheet identity is part
   of the approval boundary. The detached 10.0.8 trial moved only J1’s
   visible reference text from (40.64, 40.64) to (41.14, 40.64) mm.
   All four nets, eight terminals, 12 library warnings and four configured
   ignored checks matched. The normal Eeschema save formatter changes
   embedded-font state and touches cached fields and pins during export.
   A live capture must preserve those objects as well as the sheet.
   [Native files and measurements](../evidence/native-schematic-field-readback-001.json)
4. **Evidence.** Save real editor screens for selection, view-only proposal,
   verified change and Undo. Record build identity, current host versions,
   actual step waits and measured memory, failed trials and limits. Only
   one engineering worker, within existing memory, disk and time limits.
   A pane-only or PCB-only result leaves the subsequent native gates open.
