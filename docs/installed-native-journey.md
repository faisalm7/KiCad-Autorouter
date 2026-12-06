# Repeated changes in the native editor

**Compare a pin on a wired PCB.** When a trace overlaps the pad you want, press and hold on that point of the board. KiCad lists each item under the pointer. Choose the pad by component, number and net, then choose **Compare pin**. Escape closes the chooser. Selection alone leaves the PCB and the message draft intact. On a multi-unit project symbol, the comparison identifies a uniquely owned pin on the linked schematic unit. Shared pins and pins belonging to a different unit show why they require further review.

## Revise an indicator before adding it

On the qualification Mac, open **Copperpath Preview** from your Applications folder in Finder. Choose **New schematic** to start on an empty sheet. In the right pane, choose **Indicator…**, enter the minimum and maximum DC supply and the maximum steady LED current, then choose **Preview circuit**. The proposed connector, resistor and LED appear on the sheet. This path works with **Ask AI** off.

For the 4.75–5.25 V example, a 2 mA ceiling gives a 2.7 kΩ resistor. Open **Indicator…** again and change only the current to 1.8 mA. The revised preview shows 3.3 kΩ and a calculated upper bound of 1.607 mA. **Show findings** exposes the connectivity and configured electrical checks. Choose **Add indicator** to apply this preview. KiCad’s **Edit → Undo** and **Redo** act on that change. **Save project copy…** writes the result separately.

The same revision reached the canvas from the conversation pane with controlled replies. Its first tool decision supplied the voltage range and current. Its follow-up retained the checked rail and replaced only the current. Hosted interpretation on this edition has a separate selection and live-delivery gate. [Installed walkthrough, timing and readback](../evidence/native-provider-002-installed-revision.json)

If the pane says it could not match a value to your request, choose **Indicator…** below the conversation and review all three fields. For example, a 5 V supply with ±5% tolerance runs from 4.75 to 5.25 V. Choose **Preview circuit** to check those bounds. You can inspect the result and choose **Discard** to keep your drawing as it was. [Observed recovery from a misread supply tolerance](../evidence/native-provider-002-rejected-range-recovery.json)

In the development Schematic Editor, **Review my limits…** appears when Copperpath can recover the requested supply range and LED current ceiling from your message. Compare the two voltage ranges in the reply, open the form, and edit any of the three values. **Preview circuit** runs the local engineering check. **Cancel** leaves the sheet as it was. Editing the message withdraws that shortcut. The Finder preview edition still uses **Indicator…** for manual entry. [Checked example with a 1.80 mA ceiling](../evidence/native-indicator-form-recovery-001.json)

When comparing two boards in the Finder preview edition, enter the open sheet’s limits in **Indicator…**. Its conversation worker can use a voltage quoted for the other board. In the signed development editor, the pane asks which supply to use. Replying “5 V ±5%” checks the circuit locally. You can then ask “Keep that supply and pinout. Lower the maximum current to 1.8 mA,” review the revised circuit on the canvas and choose **Add indicator**. This walkthrough used controlled replies and a real KiCad transaction. [Frozen-edition limitation](../evidence/native-indicator-requirement-source-001.json) · [Development editor walkthrough](../evidence/native-indicator-clarify-to-delivery-001.json)

The indicator has its own two-pin power connector. If your design requires power from existing nets or connector pins, wire that branch in KiCad and run **Electrical Rules Checker**. In a separately powered circuit, review the connector pin assignments and polarity before applying it. [Checked pin assignments on a populated sheet](../evidence/native-indicator-existing-net-request-001.json)

## Repair a gap on the open board

1. Open the closed, saved project with **Copperpath Editors**. Select a pad or a straight track on the unfinished net. The pane shows the selected net.
2. Choose **Finish gaps**. The editor draws the proposed copper at its actual width. Read the change in open connections and choose **Show findings** for the full review. **Stop** cancels an active check.
3. Choose **Apply copper** when the preview matches your intent. Use KiCad’s **Edit → Undo** or **Redo** to reverse or reinstate that approved addition.
4. Choose **Save project copy…** to keep the result in a separate folder. A change to the board or project can invalidate a preview. Review the current selection and send it again to get a fresh check.

On the licensed DS18B20 example, the open count went from one to zero and ten inherited warnings remained. A second KiCad check examined the five stored silkscreen outlines and found two warnings the stock check missed. Both sets remained visible. More extensive routing is available in the separate saved-project workflow. [Installed results and support limits](../evidence/installed-native-selected-net-001.json)

## Use the native workspace

Open the qualification edition from Finder. Choose **Choose a design…** for a saved KiCad project or **Try the example** for a disposable copy of the bundled schematic. A project with a PCB opens its board. A schematic-only project opens its root sheet. Copperpath stays beside the KiCad canvas.

Select a visible front reference label or its footprint on a supported PCB. For example, enter “Move R2 Reference left by 0.25 mm” or open **Move controls…**, choose the direction and distance, then select **Preview move** to start the local check. If your edition shows **Use move**, choose that button and then **Send**. When typing a move, **Send** starts the check. Read the new position and the findings, then inspect the amber outline on the canvas. Editing the request withdraws the previous approval. **Discard** leaves the editor untouched.

**Apply move** changes the label in the open document. The component stays in place. Native **Undo** and **Redo** work in the same window. **File → Save a Copy** saves a full project in a fresh folder. Select a destination outside the original project and keep the original filename so the board, schematic and project settings remain associated.

The right sidebar keeps requests, findings and outcomes in one thread. **Edit request** brings the message back into the composer. The local parser understands bounded label moves and makes zero model requests. The schematic example moves the presentation of J1’s Reference field on its original sheet. The separately installed saved-project workspace handles placement and Freerouting delivery. [Installed PCB result](../evidence/installed-native-workspace-001.json) · [Saved-project instructions](install-existing.md)

## Installed conversation walkthrough

At 1160 × 720 and 1400 × 850, the conversation sits to the right of the drawing. Its selection header and message field stay in place while requests and their findings scroll. **View → Panels → Copperpath** restores a hidden pane. Each editor remembered its own width and visibility across a Finder restart. KiCad’s **View → Zoom to All Objects** is useful after resizing a schematic window.

| Action in the actual editor | Observed result |
| --- | --- |
| PCB · Revise R2’s left move to 0.25 mm, then edit the page title before applying | The preview expired and the revised request returned to Message. A fresh check took 6.85 s. Native Undo and Redo preserved the title. |
| PCB · Use **Move controls…** for C1, apply and choose **Save project copy…** | The R2 and C1 label anchors ended at X 28.25 mm. Independent readback found the title edit, both intended label shifts and the complete original copper. An alternative C1 position introduced a silkscreen warning and had no Apply action. |
| Schematic · Revise J1’s Reference from 0.50 to 0.25 mm right and apply | The pane displayed X 40.64 → 40.89 mm. The detached check took 6.74 s from Send to ready. Native Save kept the separate J2 text-size edit in the private example. Netlist and ERC matched, including twelve inherited warnings and four ignored checks. |
| Stop a check, request another move, or select a different item | Stopped turns lost approval. Fresh proposals could be reviewed in the same thread. Selecting J2 while J1 was being checked cancelled the worker and kept the draft. |

Opening and closing ordinary move controls during a native PCB check took 0.060 s combined. A seven-turn PCB history held the reader’s position through a background result. The schematic speaker wraps at laptop width, and opening findings brings the first lines above the composer. These times came from software operating the installed windows. Independent engineer usability and ordinary-project schematic editing remain unqualified. [Measured outcomes, installed identities and screenshot hashes](../evidence/installed-native-conversation-001.json)

## Earlier declared user journey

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

The earlier **Try the schematic** walkthrough moved J1’s Reference right by 0.25 mm after reviewing its anchor at X 40.89 mm. **Edit → Undo** restores X 40.64 mm. **Verify after Undo or Redo** reads the entire live sheet. The installed check took 3.71 seconds, retained a separately edited J2 text size, and displayed twelve inherited warnings plus four ignored ERC checks. A second request was reviewed and discarded in the same editor. [Schematic findings and supported scope](../evidence/installed-native-schematic-001.json)
