# Start or continue a KiCad design

On the prepared Apple silicon Mac, open **Copperpath.app** from your Applications folder. Its KiCad 10.0.8 editors put the conversation beside the drawing. The ordinary controls work offline. [Installation and first use](docs/native-editor-installation.md)

**Continue after saving.** The tested Mac edition offers **Open saved PCB in Copperpath**. Keep the first window open and wait for **Continue in your saved copy** in the second. It has its own Undo history. On older editions or after a warning, use [the recovery instructions](docs/native-editor-installation.md#open-a-design).

## Start a design

1. Choose **New schematic**. On the blank sheet, choose **Indicator…** and enter the DC supply range and the current ceiling for the practice circuit. **Preview circuit** shows the calculation and proposed drawing. Approve it with **Add indicator**.
2. Choose **Save project copy…**, then **Continue to PCB**. The board opens with the reviewed requirements. In **Auto-place…**, enter the outline, fixed connector anchor, movement region and allowed rotations for this exercise. Use **Preview placement** and **Next layout** to inspect alternatives on the canvas, then choose **Apply footprints**.
3. Choose **Auto-route… → Remaining connections on the board**. Review the proposed copper, protected tracks and reported opens. **Apply copper** adds the approved tracks as one native Undo step. **Save project copy…** saves a separate design.
4. Choose **Outputs…** to generate local fabrication files. Read the findings and disabled checks. **Show finding on board** locates a reported item on the canvas. **Save reviewed files…** writes the checked Gerbers, drills, BOM and reports to a new folder. **View Gerbers and drills** opens the drawings together in KiCad’s Gerber Viewer.

The installed exercise uses a small indicator with known components and explicitly supplied mechanical inputs. Provide your own dimensions, anchors and electrical limits for another design. The normal native editor has demonstrated this circuit, its protected routes and separate delivery. [Practice instructions](docs/native-editor-installation.md#make-a-first-pcb-from-the-reviewed-indicator) · [Manufacturing results](evidence/native-fabrication-pad-registration-003.json)

## Continue an existing design

Choose **Choose a design…** and select a saved KiCad project or its board. To begin on the schematic, choose its saved root sheet. Keep the matching PCB, schematic, project settings and rules together. Select an object in the editor to inspect it. **Show findings** gives the underlying checks. An unsaved edit can invalidate an earlier proposal. Review the current design again before applying changes. [Supported projects and actions](docs/product-capabilities.md)

AI interpretation is optional. The provisional Haiku profile was tested on a two-request schematic task. Copperpath shows the project facts and maximum cost before sending a request. Reviewing or applying the resulting engineering change is a separate choice. [Provider and privacy controls](docs/native-credential-session.md)

## Separate-project routing workspace

The standalone workspace also supports protected Freerouting and its own placement and review controls. Its launcher shows **Start a new design** and **Continue an existing design…**. The following steps apply to that workspace. [Standalone setup](docs/install-existing.md#first-setup-with-existing-mac-tools)

1. **Choose the saved project.** Select its `.kicad_pro` beside the matching PCB, schematic and rules. Copperpath inspects it and displays the board automatically. For a project open in KiCad, save and close the editors, use **File → Close Project** in KiCad Manager, and choose **Refresh inspection** in Copperpath.
2. **Choose what to change.** Select movable parts and draw an allowed area, or open **Request** to preview an explicit local instruction. Conversation stays beside the board. Review the moves and protected copper before you approve placement. Choose **Route saved board** to keep the saved placement, or **Continue to routing** after validating a placement. [Workspace controls](docs/saved-project-workspace.md)
3. **Preview, route and review.** **Finish gaps** uses KiCad to find the missing connections and preserves existing tracks. Preview checks your requested scope. After routing, **Review result** shows changed copper and findings. Choose **Accept result** or **Reject** after reviewing them. **Detailed report** offers full plots.
4. **Export a checked copy.** Fresh export reruns KiCad checks and saves a separate project. **Open checked export** verifies the current result before opening. To edit the copy and continue, save and close it in KiCad, then start a fresh inspection with that copy as the source.

**Cancel** stops the owned job and withdraws the candidate. Source, settings or selection changes require fresh checks. An older KiCad editor can update project settings on close, so keep an untouched project copy when exact original settings matter. [Observed EEPROM workflow](docs/eeprom-finish-gaps-gui127.md)

Independent installation on another Mac, native Windows delivery and human and physical validation remain open. [Requirements](REQUIREMENTS.md)
