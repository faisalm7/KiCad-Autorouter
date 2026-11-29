# Try Copperpath inside KiCad

On the prepared Mac, double-click **PCB Editor Example** or **Schematic Editor Example** in this folder. Each opens a fresh copy of the owned design with Copperpath beside the KiCad canvas. Close that example before opening another. The normal KiCad installation and your projects are separate.

- **PCB Editor** — Select connector **J1** on the canvas. Enter `Move J1 right by 0.5 mm` in the pane and choose **Check move**.
- **Schematic Editor** — The circuit opens in view. Select the upper-left connector **J1** or its Reference text. **Check move** previews its Reference text moving 0.5 mm right. The pins and the symbol stay in place.

Inspect the amber target and expand **Findings from this check**. **Apply checked move** edits the open example. Use **Edit → Undo** or **Edit → Redo**, then **Verify after Undo or Redo** in the pane. You can discard the proposal before applying it.

These local examples use the pinned macOS development build. [Build and supported operations](../../../docs/native-editor-foundation.md)
