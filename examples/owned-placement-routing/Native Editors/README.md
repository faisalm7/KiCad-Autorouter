# Try Copperpath inside KiCad

On the prepared Mac, double-click **PCB Editor Example** or **Schematic Editor Example** in this folder. Each opens a fresh copy of the owned design with Copperpath beside the KiCad canvas. Close that example before opening another. The normal KiCad installation and your projects are separate.

- **PCB Editor** — Select connector **J1** on the canvas. Enter `Move J1 right by 0.5 mm` in the pane and choose **Check move**.
- **Schematic Editor** — Select the upper-left **J1** connector or its Reference text. The request starts at 0.5 mm right. Try changing the distance to `0.25`, then choose **Check move**. The preview shows where the Reference text will go. The pins and symbol stay in place. You can revise the distance and check again before applying. The supported range starts at 0.0001 mm and ends at 0.5 mm from the original position.

Inspect the amber target and expand **Findings from this check**. **Apply checked move** edits the open example. Use **Edit → Undo** or **Edit → Redo**, then **Verify after Undo or Redo** in the pane. You can discard the proposal before applying it.

These local examples use the pinned macOS development build. [Build and supported operations](../../../docs/native-editor-foundation.md)
