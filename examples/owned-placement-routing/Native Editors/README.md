# Try Copperpath inside KiCad

**For an existing project**, open **Inspect a PCB** and choose its saved PCB or project file. You can also drop the PCB onto **Inspect a PCB** in Finder. Close the project in other editors first. Select a footprint to read its pad assignments, or select a pad, trace or via to read its assigned net. The circuit stays visible beside the dock. This entry protects the original project folder. To keep a manual change, choose **File → Save a Copy** and give the PCB a new name in another folder.

**For a checked move**, use one of the two editable examples below.

On the prepared Mac, double-click **PCB Editor Example** or **Schematic Editor Example** in this folder. Each opens a fresh copy of the owned design with Copperpath beside the KiCad canvas. Close that example before opening another. The normal KiCad installation and your projects are separate.

- **PCB Editor** — Select connector **J1** on the canvas. Enter `Move J1 right by 0.5 mm` in the pane and choose **Check move**.
- **Schematic Editor** — Select the upper-left **J1** connector or its Reference text. The request starts at 0.5 mm right. Try changing the distance to `0.25`, then choose **Check move**. The preview shows where the Reference text will go. The pins and symbol stay in place. You can revise the distance and check again before applying. The supported range starts at 0.0001 mm and ends at 0.5 mm from the original position.

Inspect the amber target and expand **Findings from this check**. **Apply checked move** edits the open example. Use **Edit → Undo** or **Edit → Redo**, then **Verify after Undo or Redo** in the pane. You can discard the proposal before applying it.

These local examples use the pinned macOS development build. [Build and supported operations](../../../docs/native-editor-foundation.md)
