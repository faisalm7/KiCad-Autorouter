# Copperpath Editors on macOS

To connect the remaining pads of one net, select a pad on that net and choose **Auto-route… → Remaining connections on the selected net**. Review the proposed copper beside the board. When all gaps on that net can be closed, choose **Apply copper**. The pane also reports gaps elsewhere on the board. Native Undo reverses the application. **Save working copy…** keeps the changes in a separate project. [Sensor walkthrough](../evidence/native-selected-scope-delivery-001.json)

## Open a design

**Continue in a saved PCB.** After saving a separate project in the tested Mac edition, choose **Open saved PCB in Copperpath** when offered. Keep the first window open. Wait for **Continue in your saved copy** in the new editor before editing. Check the board and selection again. The original window keeps its conversation and Undo history.

**If you see “This copy couldn’t be verified,”** Copperpath checks are off in that window. Save any edits to a separate folder and keep a copy of unsent text before closing it. Check that the right project files are together, then reopen with the chooser below. [Installed success and interruption](../evidence/native-installed-four-layer-001.json) · [Checked supervisor and limits](../evidence/native-design-recovery-001.json)

**For an older or unknown build**, go directly to Finder and the chooser. An [earlier launcher](../evidence/native-unconfirmed-open-001.json) could request termination of a window that already had edits.

1. In the PCB Editor, choose **File → Save a Copy…** and a new folder. Choose **Show saved project in Finder**. Confirm that you can see the copy’s `.kicad_pcb`.
2. Save any further work and keep any unsent message separately before closing the original editor normally. A new window starts with its own conversation and Undo history.
3. Open **Copperpath.app → Choose a design…** and select the copy’s `.kicad_pcb`. Check the design and review changes again before applying them.

On the prepared Apple silicon Mac, open **Copperpath.app** in your home **Applications** folder. Choose **New schematic** or **Choose a design…**. You can also drop a closed, saved project onto the app. The reserved **Copperpath Editors** app and **Copperpath Preview** alias open earlier study editions. The current app includes its own KiCad 10.0.8 editors, stock validator, Python and libraries. Each launch uses a private session under `~/Library/Application Support/Copperpath Editors/sessions`. [Normal installed walkthrough](../evidence/native-normal-mac-conversation-001.json)

- **New schematic** starts an empty A5 sheet and a new KiCad project. In the Copperpath pane, choose **Indicator…**, enter your supply range and current ceiling, then choose **Preview circuit**. The drawing shows the proposal. **Add indicator** is the separate step that changes the working sheet.
- **Choose a design…** opens a saved `.kicad_pro`. When the project contains a matching PCB and schematic, choose **Open PCB** or **Open schematic**. Return opens the PCB. The schematic opens in a separate working copy. Opening the project file directly from Finder still selects its PCB when present. A schematic-only project opens its recorded root sheet. You can also choose a `.kicad_pcb` or root `.kicad_sch` directly. Close the project in other KiCad editors first. Keep its matching project, schematic, optional PCB and rules together. The native checks support flat projects with shipped libraries and design files up to 512 KiB each.
- **Try the example** opens a private copy of the bundled schematic. Select J1 or its reference text to preview a label move. A missing library is identified in the findings. [Supported schematic tasks](native-editor-foundation.md)

On a PCB, select the visible front-silkscreen reference on an unlocked, unrotated front footprint. Open **Move controls…**, choose a direction and distance, then choose **Preview move**. The checked position appears in amber on the canvas. To revise it, choose **Edit request**. **Apply move** commits the change. **Discard** removes the preview. **Preview move** and **Finish gaps** keep the text in **Message** available while they run. You can also type a move in **Message** and choose **Send**. **Show findings** opens the details, and **Save project copy…** keeps approved work in a separate folder. Editions showing **Use move** fill the message and need a separate **Send**. [Licensed PCB task](installed-native-journey.md)

Copperpath keeps one editor per Finder session. If you open a second project, the app tells you to return to the first editor, save the work you want and close its window. A checked proposal remains bound to its original document. [Installed handoff](../evidence/installed-native-finder-handoff-001.json)

A routed PCB can also recover a missing symbol link. For a stock-library footprint with matching reference, value, pads and nets, choose **Auto-place…** to see the proposed link and any other differences. An existing link to a different symbol, a footprint substitution or a changed pad net requires explicit correction in KiCad. The verified sensor retained all 27 tracks, four component positions, five stored lettering outlines and the separate title edit. [Installed link repair and wrong-pad refusal](../evidence/native-footprint-relink-001.json)

## Make a first PCB from the reviewed indicator

You can pause before placement. [Save the PCB separately and reopen it through the design chooser](#open-a-design). In the new window, **Auto-place…** lists the footprints from the saved sheet. Supply the board dimensions and anchors before previewing placement.

In **Auto-place…**, enter the board origin, width and height in millimetres. If the whole outline is a suitable starting region, choose **Use board outline for movement region**. You can narrow any of its four edges before previewing. A partially entered or restored region stays yours. Board clearance, the fixed pad and allowed orientations still need your input.


1. In Schematic Editor, choose **Save project copy…** for the approved indicator, pick a folder, then choose **Continue to PCB**. The PCB Editor opens with the schematic conversation, electrical limits and draft beside the board.
2. Choose **Auto-place…**. Enter the board outline, fixed connector anchor, allowed region, rotations and clearance for this exercise. Choose **Preview placement** to see where the footprints would go. **Next layout** shows another eligible arrangement. **Show layout** returns to the proposed footprints after panning.
3. Choose **Apply footprints** when the placement is right. Choose **Auto-route…** and select which open connections to finish. The canvas previews the proposed copper. **Show findings** lists remaining connections, warnings and disabled checks.
4. Read the net, layer and width in the preview. Choose **Apply copper** to add the reviewed tracks to the open board. **Edit → Undo** and **Redo** operate on that change. Use **File → Save a Copy…** to keep an editable project in a new folder.
5. In the same PCB editor, choose **Outputs…** for a fresh check of the board and its schematic. If the review is ready, **Save reviewed files…** creates a separate manufacturing folder. **View Gerbers and drills** opens the drawings. If export is held, open **Show findings** to inspect the cause. An edit or Undo requires a fresh output review. [Installed delivery](../evidence/native-route-to-fabrication-001.json)

The demonstrated indicator used a supplied rectangular board and a fixed connector. The original walkthrough delivered five tracks. In the later exercise the operator revised the movement region, then approved seven tracks and verified all three connections. Three silkscreen warnings remained in that delivered board. Supply dimensions, connector positions and electrical requirements for your own design. [Original walkthrough](../evidence/native-reviewed-indicator-001.json) · [Revised placement and saved PCB](../evidence/native-board-conversation-delivery-001.json)

After **File → Save a Copy…**, choose **Show saved project in Finder** to select the new editable project. **Done** or Escape returns to the current PCB. **Use in routing workspace** offers the copy to the separate Freerouting app when installed. Manufacturing drawings are available separately from **Outputs…**. [Installed save workflow](../evidence/native-saved-project-reveal-001.json)

If **Outputs…** says a copper fill differs from your working PCB, read the named layer. In the protected working copy choose **Edit → Fill All Zones** and inspect the result on the canvas. Native Undo lets you compare it with the previous state. Choose **Check current PCB** in the conversation to review the updated drawings in the same editor. **Save reviewed files…** delivers those drawings. **File → Save a Copy…** keeps the editable project. [Installed return-zone recovery](../evidence/native-live-fill-recheck-001.json)

## From a reviewed sheet to its PCB

Open the saved root schematic. If it already has a matching board, the pane offers **Open PCB**. You can also type “Show me the board” to check the available action. Choose **Open PCB** when ready. Your conversation and unsent draft travel with you. Copperpath checks footprint assignments, symbol identities and pad nets against a fresh KiCad netlist. For a mismatched connection it names the pin and both nets. A changed source or an unfinished review keeps the sheet open. A saved project with only a schematic offers **Start PCB** to begin a separate working board. For a newly reviewed indicator use **Continue to PCB** and **Auto-place…**. For other transfers, use the KiCad project manager’s **Update PCB from Schematic** and review the proposed changes. The checked handoff covers flat sheets with default net classes and ordinary connected pads. [Installed navigation examples](../evidence/native-schematic-board-navigation-001.json)

If the part names match but their schematic instances differ, review the update on a separate project copy. In the indicator exercise, KiCad's **Re-link footprints to schematic symbols based on their reference designators** preview named exactly J1, R1 and D1. Replacing footprints or updating their fields was unnecessary. Stock KiCad preserved the physical layout and also wrote 37 default settings to the project file. The checked example retained the original project settings when taking forward the reviewed PCB. [What changed during relinking](../evidence/native-practice-delivery-001.json)

For a KiCad 9 flat sheet with one unnamed project entry on every symbol, Copperpath can verify the root UUID and the pin connections directly. The tested DS18B20 project contains stock GND and VDD symbols. Open its root sheet, choose **Open PCB**, select J1 pad 2 on front copper, then choose **Net details** to inspect the existing signal. [Verified Mac edition and example](../evidence/native-legacy-schematic-handoff-001.json)

To check a component on an existing PCB, select one of its numbered pads. For a front surface-mount pad, activate **F.Cu** on the canvas. If clicking selects a track over the pad, press and hold on that spot. In KiCad’s item chooser, select the pad by number, component and net. Check the selection shown in the pane before continuing. Choose **Compare pin** beside the coordinates. The request box keeps its draft. The pane shows the live PCB value and net alongside the saved schematic values. **Show findings** includes the schematic’s electrical findings and disabled checks. **Show on saved schematic** opens the matching symbol in a separate native sheet and keeps your PCB edits available. [Installed pad comparison](../evidence/native-pad-schematic-navigation-001.json)

On a supported project-library part with several schematic units, **Compare pin** checks which unit owns the selected physical pin. The Sonde example identifies U1 pad 6 as the output on unit B. Its findings show both footprint assignments and explain that this inspection did not run the schematic electrical rules. Choose **Open saved schematic** to locate that gate on a protected copy in Schematic Editor. The PCB stays open with your draft. If the project library changes, compare the pin again on the PCB. For a pin on a different gate, the inspection must also verify the entire package’s pad and pin identities. Sonde U1 pad 9 opens U1C although the footprint links to U1B. Shared or conflicting pins remain held. [Installed package check](../evidence/native-package-gate-inspection-001.json) [Project-library example](../evidence/native-multiunit-pin-reading-001.json) · [Selecting an overlapping pad](../evidence/native-overlap-picker-001.json)

For a supported front-mounted two-pad stock resistor, choose **Show value on board** if its fabrication layer is hidden. **Review PCB value…** checks the proposed marking against the saved schematic and displays the affected pads and remaining findings. Choose **Cancel value change** or **Apply PCB value…** and confirm. A later edit requires a fresh review. KiCad’s native Undo and Redo cover the field change, and **File → Save a Copy…** keeps an editable project. [Installed walkthrough](../evidence/native-checked-resistor-value-delivery-001.json)

If the Value is the only discrepancy, **Footprint Properties…** opens the selected component in KiCad. Check the intended value before editing. **Cancel** returns to the reading. Approve a change with **OK** and use KiCad’s **Edit → Undo** or **Redo** to reverse it. Choose **Save project copy…** after applying a route to keep an editable project in a separate folder. [Installed value correction and routed delivery](../evidence/native-value-correction-to-route-001.json)

For board-wide work, **Auto-route… → Remaining connections on the board** checks all missing pad connections together. The preview names the affected nets, counts the new segments and reports the gaps that would remain. Previous tracks stay protected. [Installed five-gap result](../evidence/native-auto-route-sensor-001.json)

Select an existing through via to see its net, layer span, copper land and drill beside the canvas. [Installed board inspection](../evidence/native-route-scope-001.json)

For one connection, select its pad and choose the one-gap option in **Auto-route…**. This uses the active supported outer copper layer. **Show findings** explains what KiCad checked and any warnings it kept. **Apply copper** adds the reviewed tracks as one native Undo step. Save a separate project copy to keep the original. A short detour around existing tracks is available for a single outer-layer pad-to-pad gap on a rectangular board, subject to the actual board rules and clearance checks. This action keeps the footprints fixed. On a net with several opens, select a pad at exactly one missing connection. A check may decline a path if another reported connection changes. To keep earlier approved tracks after that happens, use **File → Save a Copy…** and choose a new destination. The saved project can still have open connections. [Four-part sensor walkthrough](../evidence/native-sensor-contact-routing-001.json)

To join two existing through vias across a clear, straight back-layer gap, select one via and make **B.Cu** active in KiCad’s Layers panel. Choose **Auto-route… → Connect the two existing vias on B.Cu**. The preview shows the net, layer, track width, remaining gaps and warnings. Choose **Apply copper** to add the segment. Native Undo and Redo operate on that repair. **File → Save a Copy…** keeps an editable result in a new project folder. The qualified exercise uses a rectangular board and two existing full-stack vias. [Installed walkthrough](../evidence/native-back-via-routing-001.json)

### When KiCad draws a different copper pour

**Outputs…** checks the copper drawings against the reviewed PCB. If it names a layer with a different filled zone, open the PCB in KiCad, inspect the affected pour, and use KiCad’s **Fill All Zones** action. Check the result around pads, clearances and isolated islands. Once you approve the geometry, save a separate project copy and run **Outputs…** on that copy. A persistent difference holds manufacturing output for that revision. [Observed check on a two-pour board](../evidence/native-copper-artwork-check-001.json)

## Finish gaps in a separate copy

For a separately reviewed Freerouting result on the prepared Mac, choose **File → Save a Copy…** in the native PCB Editor. After the copy is saved, **Use in routing workspace** selects the optional Copperpath app in Finder. Open it, choose **Review** beside the project name and confirm that the separate copy is closed in KiCad. **Finish gaps** keeps the existing tracks. Preview the open connections, run the route and review its copper and individual findings. Accepting the result and choosing **Fresh export** creates a separate checked project. The original editor can stay open. A changed saved copy requires a new handoff. [Installed walkthrough and support limits](../evidence/native-saved-router-handoff-001.json)

## Review files for fabrication

In the PCB Editor, choose **Outputs…**, or enter **Review fabrication files** in the conversation. Copperpath uses the board open on the canvas and the matching saved schematic and project. Review the layer, drill and part counts. When a saveable review has located PCB findings, **Show finding on board** frames one finding in cyan. Choose it again to see the next. **Show findings** gives the individual design-rule and electrical-rule results and the checks disabled in the project.

If the displayed finding identifies one selectable front-silkscreen reference, choose **Select reference text**. Choose **Preview marking position** to see a checked alternative in amber. For a label selected directly on the PCB, send `Preview marking position` in Message. Review the arrow and distance, then choose **Apply move** or **Discard**. Native Undo and Redo cover the move. For manual placement, press **E** over the selected text. Choose **Outputs…** again to check the updated board. The suggested edge repair needs a rectangular board and a visible, unlocked front reference on an unrotated front footprint with supported straight line artwork. An unresolved electrical error still holds export. [Installed selection and recovery](../evidence/native-finding-reference-selection-001.json)

When the review is ready, **Save reviewed files…** lets you choose a parent folder outside the project. Copperpath creates a new folder named after the board with a `-fabrication` suffix. It includes the Gerbers and job file, plated and non-plated drill files, BOM, KiCad reports and verification record. If a review expires after an edit, choose **Outputs…** again. If a connection remains open, finish it on the board and review again. For one or two verified undriven power inputs, the reply identifies the schematic file, symbols and pins to inspect in KiCad’s Electrical Rules Checker. Choose **Show power symbol…** beside a supported finding. When two are listed, choose the symbol by name. It opens highlighted in a separate copy of the saved schematic. The PCB and its draft stay open. A changed sheet needs a fresh review. The full findings remain under **Show findings**. [Installed example](../evidence/native-erc-schematic-navigation-001.json)

After saving, choose **View Gerbers and drills** in the PCB pane. The bundled KiCad Gerber Viewer opens the reviewed layers and holes together. Close the viewer to return to the board. If a saved member changes, Copperpath identifies it and asks for a fresh Outputs review.

For a flat saved project, **Outputs…** can also read footprints provided in native KiCad libraries inside its project folder. Keep the project's `fp-lib-table` and the referenced `.pretty` directory together. If KiCad reports a footprint mismatch, inspect the board footprint and its library definition before exporting. Reopen the PCB in Copperpath after changing a library. Projects with local library tables open in fabrication-review mode. [Installed local-library checks](../evidence/native-fabrication-project-footprints-001.json)

For a project symbol library, keep its original `sym-lib-table` and its project-root `.kicad_sym` file beside the saved PCB and schematic. Copperpath matches the placed single-unit symbols, including the pins, to the definitions in that file. If it names a missing or changed symbol, inspect the original library assignment and reopen the PCB after correcting it. Local power symbols, hidden pins and multi-unit assembly require additional checks. [Installed symbol-library review](../evidence/native-fabrication-project-symbols-001.json)

If the pane offers **Show U1 on board** or another reference, choose it to frame that component. The pane shows its PCB and schematic footprint assignments when they differ. For several affected components, the button names the next one. Check the named assignments before changing the design. If a source library changes, reopen the PCB for a fresh review. [Installed example](../evidence/native-fabrication-component-locations-001.json)

If **Outputs…** finds unfinished connections, choose **Show VDD gap** or the corresponding net button to frame a verified pair of pads. Their references and pad numbers appear in the pane. **Show findings** lists every open connection, including those reported against a track. The saved board and current selection stay in place. After an edit, choose **Outputs…** again. [Installed sensor example](../evidence/native-incomplete-board-gap-navigation-001.json)

When the pane says **Fabrication review only**, choose **Outputs…** or ask to see the files the board shop needs. **Show findings** gives the component reference, library assignment and missing file when available. If a symbol appears on the sheet but Copperpath cannot verify its source library, the pane identifies that distinction. Use the original symbol library to review the assignment in KiCad. [Installed walkthrough and PAW3395 example](../evidence/native-project-library-workspace-001.json)

For standard copper pads and through vias, **Show findings** includes the locations checked across the board stack. Outside-layer component lands also carry pin identity. KiCad exports inner-layer lands with their component and net. Inspect complete pad shapes, filled copper, solder mask, paste and markings in a CAM viewer before manufacturing. [Two- and four-layer checks](../evidence/native-fabrication-pad-registration-003.json)

This operation reads a flat project with the supported libraries, through-hole drill types and original design rules. The BOM lists populated component references, values and footprint assignments. Supplier part selection, manufacturer process limits and physical performance need separate review.

## Use the conversation

A saved schematic opens with its drawing fitted beside the conversation. Use **View → Zoom to Fit** to see the full page, or **View → Zoom to All Objects** to return to the circuit.

Direct instructions such as “connect the remaining gaps and keep existing tracks” run locally. For an open-ended request, enable **Interpret open-ended requests with AI** for this editor session, choose a provider profile, type the request and choose **Send**. Open **Review request…** in the right pane to see the data, model and maximum cost. You can read this disclosure with the key field empty. Once you begin entering your key, choose **Send one request** within 90 seconds. Each follow-up has its own review. If you cancel or time out, your draft returns to the editor. Choose **Send** to prepare a fresh review when ready. Earlier study editions start the timer as soon as the dialog opens. [Private entry and optional follow-up memory](native-credential-session.md)

In the Schematic Editor, select the body of a standard two-pin resistor and choose **Resistor details**. The reply gives the marking on the open sheet, including an unsaved change, and identifies the component pins connected to each end. On a partly wired sheet, Copperpath can identify an unwired pin when the stock netlist and KiCad’s electrical rules agree on that exact pin. **Show findings** gives the supporting details. Changing the selection or editing the sheet marks the previous reading as earlier. [Installed unfinished-sheet example](../evidence/native-partial-resistor-057.json)

To find the other end of a connection, choose **Show on schematic** for a single verified pin. If the resistor connects to several pins, choose **Choose a connected pin…** and pick a row such as **R1 pin 1 → J1 pin 1**. KiCad points to that terminal and keeps R1 selected. Open the menu again to see a different pin, or press **Escape** to leave the view as it is. The menu supports up to eight verified terminals. The full reading remains under **Show findings**. [Installed walkthrough](../evidence/native-schematic-pin-choice-062.json)

You can also ask which resistor pin connects to a named component. In the controlled installed test, asking about J1 offered **Show on schematic** for J1 pin 1. Changing the selection retires the action. Choose **Resistor details** again after editing the design. [Checked conversation](../evidence/native-schematic-named-pin-061.json)

Use KiCad **Symbol Properties** to edit an existing resistor. **Indicator…** previews a separate circuit on eligible designs. Resistor inspection currently supports a flat root sheet with two distinct resistor nets. An adjacent README can stay beside the project and is excluded from the read. A sheet containing an intentional no-connect marker falls outside that scope. [Supported examples and limits](../evidence/native-assistant-circuit-001.json)

While an indicator preview is open, you can ask to tighten its current ceiling and keep the checked supply range. After **Add indicator**, the circuit is on your sheet. Select its resistor to inspect or edit it. To add another indicator, give the new circuit its own supply range and current ceiling. If your parts list fixes the resistor, review that part in KiCad. The automatic preview chooses between two reviewed resistor values.

If your specified resistor cannot guarantee the requested ceiling, the pane can show its calculated upper bound before asking to share anything. Choose **Edit request** to adjust the draft. Remove the fixed part only when your design allows automatic selection. [Installed example](../evidence/native-local-indicator-guidance-064.json)

For example, ask “Add a second red DC indicator with a 4.8 to 5.1 V supply and a steady current ceiling of 1.8 mA. Keep the existing circuit unchanged.” Check the new references on the canvas and choose **Add indicator** to apply. **View → Zoom to Fit** shows both circuits together. The installed walkthrough used a controlled reply for this request. [Result and saved-project checks](../evidence/native-independent-indicator-063.json)

To try the unwired-pin example, use a disposable copy of the worked indicator. Remove the wire from J1 pin 1 to R1 pin 1, leave the VIN+ label in place, and save the copy. Select R1 and choose **Resistor details → Show findings**. The pane lists both unwired pins and the dangling label. Scroll within the conversation to see the lower rows at laptop size. On larger reports the pane shows up to four findings, the remaining count and where to inspect the full report. [Installed readback](../evidence/native-schematic-findings-058.json)

Select a pad or straight track and choose **Net details**, or type “Could you show details for this net?” in **Message**. The local reply shows the drawn width. **Show findings** lists its measured pad labels, up to eight distinct labels. No provider is needed. You can then ask to finish its gap using the width just shown. Copperpath checks the new copper against that width and the project rules before offering **Apply copper**. If the net has several widths, specify the one to use. If you change selection or another result supersedes the reading, choose **Net details** again.

The project, editor and selected item appear above the thread. The pane understands local move commands. On the bundled schematic, select J1 or its Reference text and enter `Move J1 Reference right by 0.25 mm`. The check compares the current and proposed sheet, including the netlist and electrical rule check. **Save** in KiCad keeps changes to this session’s example.

To repair one gap, choose front copper, select a pad on the canvas and enter **Finish gaps on the selected net**. If that net has several gaps, select a pad at just one of them. The preview names both ends when Copperpath can verify their identities, and gives the remaining connection count. **Apply copper** adds the proposed tracks to the working board. KiCad’s **Edit → Undo** restores the prior copper. **File → Save a Copy…** keeps the edited project separately. [Installed sensor example](../evidence/native-sensor-selected-ground-gap-001.json)

Choose **Indicator…** and enter the supply range in volts and the current limit in milliamps. If the circuit would appear outside the visible canvas, Copperpath brings it into view. **Edit request** reopens the same settings. **Cancel** returns to the existing preview. A changed setting requires a fresh preview before **Add indicator**. The proposed circuit uses a two-pin input, a red LED and one of two reviewed resistors. The check covers connector polarity, all six terminal assignments, initial resistor tolerance, existing circuit content and page space. Brightness, connector fit, thermal conditions and service life need engineering review. Compare the proposal on the sheet before using **Add indicator**.

If the conversation asks which supply to use, enter the minimum and maximum positive DC voltages intended for this indicator. If a suggested quantity does not match what you wrote, open **Indicator…**, review the two voltages and the current ceiling, and choose **Preview circuit**. You can finish with ordinary controls. **Add indicator** applies the reviewed circuit to the open working sheet. [Tested recovery and separate delivery](../evidence/native-checked-current-revision-040.json)

In the updated qualification editor, you can start in **Indicator…**, check a circuit, then enable **Ask AI** and ask to change just the current ceiling. Review the supply limits shown before sharing the request. A changed ceiling gets a fresh circuit preview. You can also ask for the calculated margin. Choose **Preview circuit again** below that answer to check the same settings locally. **Add indicator** applies the checked proposal, and **Save project copy…** delivers it separately. After **Discard** or a design change, open **Indicator…** and confirm the limits again. The installed walkthroughs used controlled replies. [Form-to-conversation example](../evidence/native-ordinary-indicator-conversation-051.json) · [Saved project walkthrough](../evidence/native-circuit-preview-return-052.json)

In the updated qualification editor, write `mA` for milliamps. For example, enter 4.75 and 5.25 V with a 2 mA ceiling. The ordinary fields accept exact millivolts and microamps. If a value needs finer precision, the form keeps it visible so you can choose an exact limit. The preview shows the calculated current bound and its margin before you choose **Add indicator** or **Discard**. [Installed example and support limits](../evidence/native-indicator-precision-050.json)

Schematic insertion supports eligible single sheets without a PCB and the bundled, verified six-connector project. Other projects with an existing PCB need separate dependency qualification before Copperpath can add a circuit to their schematic.

Under **Show findings**, the footprint list identifies the assigned net on each copper pad. For an existing PCB, Copperpath flags original parts with missing sheet information or library names. To preview the transfer in stock KiCad, open the exported project in KiCad’s project manager and choose **Tools → Update PCB from Schematic** in its PCB Editor.

Open **Show findings** to inspect all six pad assignments while keeping **Add indicator** available. You can also ask the conversation what the circuit needs for a first PCB or what holds up transfer to an existing board. The answer uses the checked footprint pads. For a first PCB, you still need to choose the board outline and connector position.

Asking a question closes the earlier approval. In the PCB answer, choose **Preview circuit again** to recheck the same voltage range and current ceiling locally. Review the new preview and choose **Add indicator** to put it on the sheet. To change those settings or start from a changed sheet, choose **Indicator…**.

Check which *existing* parts appear in that preview. On the occupied example, KiCad proposed adding the three indicator footprints and changing the sheet name and file on six existing connectors. In 10.0.8, clearing **Update footprint fields from symbols** still allows those sheet changes. If your intent is to add only the indicator, choose **Close** and keep the approved schematic. In Copperpath, **Show findings** lists the affected references, their footprint assignments and any original symbol libraries the PCB check cannot resolve. Keep the checked schematic and verify those parts against their original KiCad libraries before transferring them.

After **Add indicator**, use **Save project copy…** in the same reply and choose a parent folder. Copperpath names the saved project in the reply. Choose **Show in Finder** to open its folder. The full path is under **Show findings**. If the saved files change or move, Copperpath withdraws the shortcut. This preserves the original project settings, the approved sheet and supported companions. KiCad’s ordinary **File → Save** can expand settings in the private working project. Native **Undo** withdraws the copy action. **Redo** makes it available again after Copperpath verifies the whole sheet. Review any disabled electrical checks under **Show findings**.

Choose **Continue to PCB** in the saved reply to start the indicator’s board. The [first-board walkthrough](#make-a-first-pcb-from-the-reviewed-indicator) covers the connector anchor, placement preview and routing approval. If you choose the manual KiCad transfer, open the saved copy in KiCad Manager and use **Tools → Update PCB from Schematic…** in its PCB Editor. On the three-part example that preview listed J1, R1 and D1 as additions. On an existing board, inspect the proposed changes to every existing footprint before applying. [Manual transfer evidence](../evidence/native-assistant-circuit-001.json)

To inspect the saved circuit again, open its `.kicad_pro` with **Copperpath**, select the resistor on the drawing and choose **Resistor details**. The pane shows its current and saved markings and the pins on each net. **Choose a connected pin…** lets you locate a neighbor on the schematic. These controls work with **Ask AI** off. [Reopened project and checked connections](../evidence/native-haiku-editor-delivery-001.json)

For a conversational request, enable **Ask AI** and describe the circuit. **Review request…** shows the information proposed for sharing and the cost limit. A follow-up such as “Keep the same supply and reduce the limit to 1.8 mA” requests a fresh calculation and preview. If a current could mean a target or a maximum, Copperpath asks which limit it should check.

When Copperpath asks for the **maximum steady-state LED current** and offers to check your answer locally, type the number and unit, for example **1.8 mA**, and choose **Send**. KiCad checks a fresh preview using the supply shown in the question. Review the resistor, current bound and findings before choosing **Add indicator** or **Discard**. If the design changed or you moved on from that question, use **Indicator…** to confirm both values locally. In conversation you can also restate them together, for example “Use 4.75 to 5.25 V and cap the current at 1.8 mA.”

Each conversation allows two consented model requests. Enter the dedicated key in the masked field. The optional five-minute memory setting covers one follow-up. The **Use controlled replies** label identifies an offline qualification.

In the PCB Editor, select a pad or track on the net you want to connect. Check its name at the top of the Copperpath pane. If a track covers the middle of a pad, click the pad near its edge to select the pad itself. Choose **Finish gaps**, review the highlighted copper and remaining warnings, then choose **Apply copper** to add it. Use **Edit → Undo Copperpath Finish gaps** to undo it. Finish or cancel an active editing operation before starting a repair. If the pane reports a missing or malformed outline, inspect **Edge.Cuts** and run KiCad’s **Design Rules Checker**. A conversational suggestion goes through the same selection and copper checks.

If the qualification build reports a missing library symbol, open the source schematic and check the symbol assignment on the named component. Save any intended correction and reopen the project in Copperpath. When the project or sheet reference is ambiguous, the pane gives the symbol guidance without naming a component. [Installed missing-symbol example](../evidence/native-stock-symbol-048.json)

If a route is refused, the current PCB still holds the copper you already approved. Read the explanation in the pane. A clearance conflict or an unverified change to other missing connections can offer **Save working copy…**. Choose a fresh folder to keep the board with its remaining connections. If you change the selection, use **File → Save a Copy…**. For Freerouting, open the closed copy in the saved-project workspace. **Finish gaps** shows the missing nets and protected tracks before starting. Review and accept a completed candidate before saving its checked export. [Working-copy recovery](../evidence/native-sensor-copy-recovery-001.json) · [Worked indicator example](../evidence/native-indicator-practice-board-001.json)

When **Outputs…** reports a missing connection, choose its **Show** button to frame the reported items. **Next** steps through the other available locations. For a supported straight front-layer track, the view includes the whole track and the pad on the same net. Inspect the copper before choosing a repair. **Show findings** keeps the complete report, including items that cannot be located. [Installed pad-and-track walkthrough](../evidence/native-pad-track-gap-navigation-001.json)

For a front-only task in the saved workspace, choose **Finish gaps**, then **Advanced routing and experiments → Allowed new copper → Front only**. Preview the target nets and number of protected tracks before starting. On the sensor example, the engine closed four of five gaps in its candidate. The remaining VDD connection at J1 kept that candidate out of the export. [Installed front-only attempt](../evidence/saved-front-sensor-finish-001.json)

To inspect existing copper, select a named pad or straight track and choose **Net details**. The reply counts pads, straight segments, arcs and vias. **Show findings** lists the drawn widths by layer. Your draft stays in the composer. Use KiCad’s Design Rules Checker to check connections and configured rules.

If a proposed track crosses existing copper or violates clearance, open **Show findings** in its reply. Copperpath shows the original open-connection count and the measured and required spacing when KiCad reports an unambiguous pair. With the same pad or track selected, the conversation can use these findings to explain the rejected path. The original tracks stay in place. [Installed example](../evidence/native-indicator-practice-board-001.json)

If you select a different net during a conversation, **Inspect selected net** reads its pads, tracks and widths locally. To continue the earlier request, select a pad or track on its original net. Copperpath keeps that conversation in the pane.

**Enter** adds a line. **Command+Enter** sends. **Stop** cancels a running check. Editing a request or changing the design retires its preview. Review the draft and send it again. Completed and stopped turns remain in the thread while the editor is open.

For a conversational repair, name the net you selected or say “the selected net.” You can also name copper to keep, as in “Finish the gap on /SIG. Leave GND untouched.” If the pane identifies a different target, select a pad or track on the intended net or edit the message. The ordinary **Finish gaps** button uses the highlighted selection.

To require a particular width or outer layer, say “Finish the gap on /SIG using a 0.30 mm trace on F.Cu.” The checker compares each proposed segment with those requirements and the original KiCad settings. If the widths differ, the pane shows which setting supplied the width. Check that setting in KiCad, or explicitly revise just the requested width. For example, “Use a 0.3 mm trace instead” keeps the selected net and previously requested layer. Review the fresh preview before applying. If another layer is needed, make it active and select the pad or track there. An additional clearance requirement needs an appropriate KiCad rule and separate review.

Press **F6** on the canvas to focus **Message**. Press **F6** in the composer to reach the latest reply’s actions. When a native action menu appears, choose with the arrow keys and **Return**. **Escape** dismisses it. **Command+Z** in the composer edits the draft. Use KiCad’s **Edit** menu for design history.

**View → Panels → Copperpath** hides or reopens the conversation. Drag the divider beside the canvas to resize it. The PCB and Schematic Editors remember their layouts separately. Native **Edit → Undo** and **Redo** show the action they will perform. **Verify after Undo or Redo** checks the design against the recorded states for the selected item.

## Recreate an application from the prepared Mac

### Before changing an existing installation

Save open designs in their intended locations. Copy any unsent question somewhere private if you want to keep it. Close the Copperpath editor windows normally. If Copperpath still reports an open editor, leave the installation alone. Never remove lock files to start an update.

For maintainers, a workspace update checks its input files again before signing. To bind an earlier review, supply `COPPERPATH_REVIEWED_SOURCES_SHA256` for that update invocation only. Use the digest from the approved revision. The installer computes SHA-256 of the sorted JSON map from package-relative name to file SHA-256, with no whitespace. The map covers `files()` plus the Finder launcher source when compiling the launcher for a module update. A Finder-only change uses its own source option. Without the review digest, the workspace check starts when the updater locks the app.

If the source changes during the update, keep both the edited source and the original transaction directory. Check the recovery message. Only after the previous edition is verified should you review the revised inputs and start a new transaction in a fresh retention folder. When recovery needs inspection, use the affected installation’s own original host and edition hashes. The historical example below belongs to a different installation. [What was tested](../evidence/native-update-snapshot-001.json)

For worker-only updates the normal `--update` command [verifies a matching edition in place](../evidence/native-installer-reuse-001.json). It still needs the exact host and edition pins and a new, unused retention path. If the result says `already_current`, the app was left intact. There is no new rollback directory. Keep the last actual update receipt. A changed worker, requested helper, replacement module or explicit launcher build still needs a real transaction. Python callers that require a new rollback by contract retain that behavior unless they request `reuse_current=True`.

### Historical conversation build

The normal Mac edition used for physical delivery and its editor hashes appear in the [practice-board receipt](../evidence/native-practice-delivery-001.json). The table below identifies the earlier conversation reference used to reproduce the prepared Apple silicon installation. That reference used three rebuilt translation units per editor, 119 private native images, 805 verified files, worker Python 3.11.9 and the stock 10.0.8 validator. [Earlier conversation receipt](../evidence/installed-native-conversation-001.json)

| Installed component | Installed SHA-256 |
| --- | --- |
| `Resources/host-manifest.json` | `2c53b7216649de7c8e2e2a7ce425f3605cbd50d7be269063c9870f2edccf15f0` |
| `Resources/Copperpath/edition.json` | `5838fc5a0ccccb23def91100121f68a4f8c24e6215156308d808cf434781a0af` |
| `MacOS/CopperpathEditors` | `a4154d26585bcc466a79801796a9c6e74514adaefa24cb6db95b6d36f686e172` |
| PCB module | `a93222d7bc78237cab939185b59c00c0a68a5f6d6b4b29731a534e9b7ce26751` |
| Schematic module | `9b5c1903955fbe167f05617461b7dc7b04f54f326d8e56267ba95331969b70ae` |

Use the prepared checkout with its CPython 3.11.9, private wxWidgets build, configured KiCad build, compiler outputs, development libraries and official 10.0.8 application or pinned disk image. The destination must be a fresh `.app` in an existing user-owned folder outside the checkout. The first plan measured 5.11 GB of vendor data and required 8.72 GB free including reserve. Run `plan` for the actual inputs and use the shared engineering lane for staging. [Preparation and verification](../experiments/native_editor_v1/installed_host.py)

Run from the prepared checkout. A fresh stage puts the supplemental license texts in the host manifest. The installed update records them in the edition manifest. Keep the new receipt directory for the resulting hashes.

```zsh
cd ~/Projects/KiCad-Autorouter-local
.venv/bin/python -B - <<'PY'
import json, subprocess, sys, tempfile
from pathlib import Path
from experiments.native_editor_v1 import resources

app = Path.home() / 'Applications/Copperpath Conversation Candidate.app'
receipts = Path(tempfile.mkdtemp(prefix='Copperpath-stage-', dir=Path.home()/'Library/Logs'))
builds = Path('.runs/native-conversation-sidebar-001')
inputs = [
    '--pcb-module', builds/'pcb-005/_pcbnew.kiface',
    '--pcb-sha256', '93f40b983034a31d6dfc0492b62653ca99692c2aefd1449bc843fcd061710dae',
    '--schematic-module', builds/'sch-005/_eeschema.kiface',
    '--schematic-sha256', '6f33683aba9d67e74607fb7b5586fd714b31116adfafd4fd72f217d5a8d6ee0b',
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

To roll back only this conversation update on the prepared Mac, close Copperpath. The retained transaction contains the preceding signed editor pair and Finder edition. Recovery checks the application identity and the **original** manifest and edition listed in that transaction. [Maintenance implementation](../experiments/native_editor_v1/install_workspace.py)

```sh
.venv/bin/python -B -m experiments.native_editor_v1.install_workspace \
  "$HOME/Applications/Copperpath Editors.app" --restore \
  --host-manifest-sha256 999736069087c423d4ce4ed916e7859aa756fe3c5de11ae0ac73e01e2f23a71f \
  --edition-sha256 66774298278b3d0f67c2f1b5b192d146680d70c667dd679203e842a8e9261d08 \
  --retain "$PWD/.runs/native-conversation-sidebar-001/install-005/transition"
```

## Source and binary distribution

Both patches apply to the clean KiCad index at `e432beac2668303194ba2040274f9e5efe773fc0`. For a fresh **dedicated** upstream checkout at that revision, apply them and the tracked native headers with `.venv/bin/python -B -m experiments.native_editor_v1.stage_kicad_source "$PWD/.tools/kicad-copperpath-10.0.8"`. The wxWidgets revision is `0bb586c9a69cc12cd87caef874880293e55d93db`. [Source patcher](../experiments/native_editor_v1/stage_kicad_source.py) · [Toolchain record](native-editor-foundation.md)

To rebuild an editor module against the provisioned CMake tree, choose a fresh directory under `.runs`. The command below verifies the original build, stages the patches from upstream Git objects, checks the recorded dependencies of every linked translation unit, compiles the affected files and writes a detached module and receipt. The conversation update compiled three affected translation units in each editor. Build both modules for a shared-pane change. [Module rebuild](../experiments/native_editor_v1/rebuild_module.py)

```sh
.venv/bin/python -B -m experiments.native_editor_v1.rebuild_module pcbnew "$PWD/.runs/pcb-rebuild"
.venv/bin/python -B -m experiments.native_editor_v1.rebuild_module eeschema "$PWD/.runs/schematic-rebuild"
```

A checkout-only rebuild remains unqualified. `native_examples.BUILD` names the retained `.runs/native-editor-foundation-001/kicad-build-001` tree. `_build_files` opens both original module locations and checks the configured source, wx prefix and generated resources even when replacement modules are supplied. `installed_host.catalog` checks the historical editor executable, bitmap and schema hashes separately. A portable source-build recipe needs a recorded configuration and independently verified output identities for a fresh build. The existing module override already accepts a verified replacement pair. [Build inputs](../experiments/native_editor_v1/prepare_native_trial.py) · [Reference hashes](../experiments/native_editor_v1/native_examples.py)

In Finder, **Show Package Contents** opens the bundle. `Contents/Resources/Licenses` contains KiCad, wxWidgets and Homebrew notices. The worker's Python license is in `Contents/Resources/WorkerPython/lib/python3.11/LICENSE.txt`. Copperpath's GPL text and any edition-specific supplemental notices are under `Contents/Resources/Copperpath`. Copperpath Editors uses the FreeType library and is based in part on the work of the FreeType Team. The supplement preserves the two license texts from the official FreeType 2.13.3 source archive, SHA-256 `0550350666d427c74daeb85d5ac7bb353acba5f76956395995311a9c6f063289`, the pinned wx source's GPL and LGPL texts, and the LGPL text from the linked Homebrew GLib 2.84.4 package. [Verbatim notices and credit](../experiments/native_editor_v1/notices) · [FreeType 2.13.3 source](https://download.savannah.gnu.org/releases/freetype/freetype-2.13.3.tar.xz)

The outer Copperpath app is locally ad hoc signed. The nested original validator retains KiCad Services Corporation's Developer ID signature. Public binary distribution still needs a complete component and corresponding-source review, the reproducible source/build materials, Copperpath's own Developer ID signing and notarization, and installation trials in a fresh account and on an independent Mac. The current evidence covers a fresh installation root and private profiles on the prepared Mac.
