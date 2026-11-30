# DC power indicator

`DC_Indicator` is a single-sheet KiCad 10.0.8 design block for a 4.75–5.25 V DC input and a 2.00 mA steady-state current limit. J1 pin 1 is positive. Pin 2 is the return. R1 feeds D1’s anode, and the schematic marks both LED terminals. R1 and D1 carry manufacturer part numbers and footprint assignments. The mating connector, mechanical fit and required brightness still need a designer’s decision. [Worked brief and verification criteria](../../docs/native-engineering-workflow.md#first-design-from-a-brief)

To inspect the drawing, open [DC_Indicator.kicad_sch](Copperpath.kicad_blocks/DC_Indicator.kicad_block/DC_Indicator.kicad_sch) in KiCad. To reuse it from a saved project, open **Manage Design Block Libraries**, choose **Project Specific Libraries**, and add [Copperpath.kicad_blocks](Copperpath.kicad_blocks). Select **DC_Indicator** in the Schematic Editor’s Design Blocks pane. If the pane initially shows only **Recently Used**, confirm the project-specific library under **Manage Design Block Libraries**. Select **Keep annotations** when inserting into an empty sheet. Place the complete circuit inside the sheet border. **View → Zoom to All Objects** helps locate a circuit dropped outside it. A fresh insertion may receive different reference numbers. Verify the three connections against the brief using the references assigned in that project.

## Attribution

The circuit, wiring, layout, annotations and block metadata are original project material under [GPL-3.0-or-later](../../LICENSE). The schematic embeds the KiCad Library Team and contributors’ `Connector_Generic:Conn_01x02`, `Device:R` and `Device:LED` definitions from the official 10.0.8 distribution. Their geometry and pin definitions are unchanged. The footprints are referenced by library name. KiCad licenses its library content under CC BY-SA 4.0 with an electronic-design exception. [Upstream symbols](https://gitlab.com/kicad/libraries/kicad-symbols/-/tree/10.0.8) · [Upstream license notice](KiCad-library-notice.md) · [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/)

## Check the circuit

KiCad 10.0.8 exported exactly three nets and six terminals. Rotating D1 by 180° kept ERC clear but reversed the anode and cathode on two nets. The independent pin comparison reported both differences. The symbol and footprint mappings, current limit and operating assumptions are in the [worked brief](../../docs/native-engineering-workflow.md). [Recorded native results](../../evidence/native-indicator-block-001.json)

Run these commands from the repository root, with KiCad 10.0.8 on the command path. Choose a fresh output directory.

```sh
sheet="$(pwd -P)/examples/indicator-design-block/Copperpath.kicad_blocks/DC_Indicator.kicad_block/DC_Indicator.kicad_sch"
mkdir indicator-review
kicad-cli sch erc --format json --severity-all --units mm -o indicator-review/erc.json "$sheet"
kicad-cli sch export netlist --format kicadsexpr -o indicator-review/circuit.net "$sheet"
python3 -m experiments.native_editor_v1.indicator_block "$sheet" indicator-review/circuit.net
```

The last command reproduces the comparison for the unchanged published block. Read the separate ERC report and its four default ignored checks. After inserting or editing the circuit, export from the current sheet and review the new connections and drawing.
