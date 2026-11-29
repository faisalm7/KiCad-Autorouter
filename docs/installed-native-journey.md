# Repeated changes in the native editor

## Use the native workspace

Open **Copperpath Editors** from Finder. Choose a saved PCB project with its matching board and schematic, or choose **Try the schematic** to open a disposable copy of the bundled example. The selected design opens in KiCad’s editor. Copperpath stays beside its canvas.

Select a visible front reference label or its footprint on a supported PCB. For example, enter “Move R2 Reference left by 0.25 mm” or open **Move controls** to choose a direction and distance. **Check move** compares the current board and proposed board with KiCad. Read the new position and the findings, then inspect the amber outline on the canvas. Editing the request withdraws the previous approval. **Discard** leaves the editor untouched.

**Apply checked move** changes the label in the open document. The component stays in place. Native **Undo** and **Redo** work in the same window. **File → Save a Copy** saves a full project in a fresh folder. Select a destination outside the original project and keep the original filename so the board, schematic and project settings remain associated.

The local request field understands bounded label moves. It makes zero model requests. The schematic example moves the presentation of J1’s Reference field on its original sheet. The separately installed saved-project workspace handles placement and Freerouting delivery. [Installed PCB result](../evidence/installed-native-workspace-001.json) · [Saved-project instructions](install-existing.md)

## Declared user journey

Open the complete, unchanged MIT PushButtonLed project in the installed Copperpath PCB Editor. Align the reference text for R2 and C1 in a column at X 28.25 mm so their assembly labels share a horizontal anchor coordinate. In the publisher layout their horizontal text anchors are X 28.50 and 28.00 mm. Both footprints are unrotated on the front. Freeze the original board at `a85c5b499b7803d184ec34ef396746afcd16c0557166bd63d7675beb7b61f7a3`. This previously studied family provides a new native editing task. Preserve the untouched publisher input and use a complete working copy for the walkthrough. [Publisher revision and original licence](https://github.com/gurusaeth12/push-button-led-kicad/tree/29c46b7c03d2afd9fe3a58fe2070309b12f94b42)

1. Inspect the current R2 selection in the PCB Editor. Request 0.50 mm left, then revise to 0.25 mm. The first preview loses approval. The checked overlay on KiCad’s canvas must identify the proposed label position. Make an unrelated unsaved edit before capture. Apply the revised position and verify the full board after native Undo and Redo, including the unrelated edit.
2. Select C1 without restarting. Move its label 0.25 mm right, approve the checked proposal, save the result and independently verify both final label anchors. Preserve footprints, field identity, text, angle, layers, pads, copper, zones, rules, connectivity and other manual work. Report all initial and final findings. A missing or changed requirement refuses the operation. Keep any failed admission or execution in the result.
3. Verify the same conversation, revision, Stop, refusal and recovery controls in Schematic Editor. Qualify schematic Reference presentation separately. Preserve the complete native netlist and ERC comparison, sheet context and exact history recovery. Wiring and electrical editing need different operations and evidence.

## Product and installation checks

Use a versioned operation carrying editor and document identity, live and saved revisions, stable target IDs, explicit units and preservation scope. Proposals from controls, local commands and a controlled model response enter the same review path. The editor alone consumes approval, once, against current state. A verified transaction leaves the composer ready. An uncertain transaction requires readback before continuing. History is informational. No hosted inference is authorized.

Check a fresh relocatable application root using a private profile with development paths inaccessible in the test process. Verify native library discovery, first launch, project choice, a missing dependency diagnostic, update or rollback behavior, and the saved result. Keep the signed stock application and existing development host intact. Use the guarded single engineering lane. Record actual host resources, native waits, normal user actions, automation interruptions, corrections and cost.

At laptop size, inspect rendered selection, loading, proposal, revision, refusal, cancellation, recovery and applied states. Check keyboard focus, pane resizing and access to detailed findings. Exercise an intervening edit, a different document, stopped/failed work and duplicate or late responses. Try the support predicate against a second licensed geometry without changing it for admission. Deliver the installed entry and a short native walkthrough. Independent-machine installation, platform signing, Windows and physical review retain their separate status.


The secondary admission uses the unchanged CERN-OHL-P-2.0 TankSync receiver previously opened for inspection. Request one 0.25 mm leftward move of the C2 front reference. Keep every footprint and all copper fixed. Allow one source/candidate comparison under the primary rules. Record either its measured result or the specific admission refusal.


## What the installed walkthrough showed

On PushButtonLed, R2 and C1 finished at X 28.25 mm. The two revised previews took 4.18 and 4.50 seconds. The saved project preserved the assembly note, all 30 copper segments, its zone and the four original sidecars. A later attempt to move C1 up introduced a silkscreen clearance warning at X 28.25, Y 41.90 mm. The pane displayed the location and withheld Apply. TankSync’s requested C2 move stopped at its unavailable project library. [Two-label delivery](../evidence/installed-native-workspace-001.json) · [Recovery and refusals](../evidence/installed-native-recovery-001.json)

In **Try the schematic**, select J1’s Reference on the native canvas. Enter **Move J1 Reference right by 0.25 mm**, check the move and expand **Findings from this check**. Review the anchor at X 40.89 mm, then apply. **Edit → Undo** restores X 40.64 mm. **Verify after Undo or Redo** reads the entire live sheet. The installed check took 3.71 seconds, retained a separately edited J2 text size, and displayed twelve inherited warnings plus four ignored ERC checks. A second request was reviewed and discarded in the same editor. [Schematic findings and supported scope](../evidence/installed-native-schematic-001.json)
