"""Run the host's project-policy functions with isolated frame and board values."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ASSETS = Path(__file__).resolve().parents[1] / 'experiments/native_editor_v1'


class PcbPageSettings(unittest.TestCase):
    @unittest.skipUnless(shutil.which('clang++'), 'Requires the C++ compiler.')
    def test_frame_worksheet_comment_rules_and_reopen(self):
        # Compile the production functions unchanged. KiCad's Page Settings
        # writes the static screen filename and the board title block separately.
        header = (ASSETS / 'pcb_capture.h').read_text()
        policy = header[header.index('struct PCB_CHECK_POLICY'):header.index('inline FOOTPRINT* ReferenceOwner')]
        harness = r"""
#include <cassert>
#include <map>
#include <set>
#include <string>
using wxString = std::string;
enum SEVERITY { Warning, Error };
struct BASE_SCREEN { static inline wxString m_DrawingSheetFileName; };
struct PCB_SCREEN : BASE_SCREEN {};
struct SETTINGS {
    std::map<int, SEVERITY> m_DRCSeverities;
    std::set<wxString> m_DrcExclusions;
    std::map<wxString, wxString> m_DrcExclusionComments;
};
struct BOARD {
    SETTINGS rules;
    wxString titleComment;
    const SETTINGS& GetDesignSettings() const { return rules; }
};
struct PCB_EDIT_FRAME {
    BOARD* board;
    PCB_SCREEN* screen;
    BOARD* GetBoard() const { return board; }
    PCB_SCREEN* GetScreen() const { return screen; }
};
bool IsPcbReferenceTask() { return true; }
"""
        checks = r"""
int main() {
    PCB_SCREEN screen, replacementScreen;
    BOARD original, replacement;
    PCB_EDIT_FRAME frame{&original, &screen}, otherFrame{&original, &screen};
    original.rules.m_DRCSeverities.emplace(7, Warning);
    BASE_SCREEN::m_DrawingSheetFileName = "Drawing sheets/A.kicad_wks";
    assert(!LivePcbPolicyMatches(frame));
    RememberPcbPolicy(frame);
    original.titleComment = "Unrelated manual note";
    assert(LivePcbPolicyMatches(frame));
    assert(!LivePcbPolicyMatches(otherFrame));
    ForgetPcbPolicy(otherFrame);
    assert(LivePcbPolicyMatches(frame));
    for (const char* sheet : {"", "Drawing sheets/B.kicad_wks", "Drawing sheets/a.kicad_wks"}) {
        BASE_SCREEN::m_DrawingSheetFileName = sheet;
        assert(!LivePcbPolicyMatches(frame));
    }
    BASE_SCREEN::m_DrawingSheetFileName = "Drawing sheets/A.kicad_wks";
    assert(LivePcbPolicyMatches(frame) && original.titleComment == "Unrelated manual note");
    original.rules.m_DRCSeverities[7] = Error;
    assert(!LivePcbPolicyMatches(frame));
    original.rules.m_DRCSeverities[7] = Warning;
    original.rules.m_DrcExclusions.insert("excluded");
    assert(!LivePcbPolicyMatches(frame));
    original.rules.m_DrcExclusions.clear();
    frame.screen = &replacementScreen;
    assert(!LivePcbPolicyMatches(frame));
    frame.screen = &screen;
    frame.board = &replacement;
    assert(!LivePcbPolicyMatches(frame));
    frame.board = &original;
    ForgetPcbPolicy(frame);
    assert(!LivePcbPolicyMatches(frame));
    BASE_SCREEN::m_DrawingSheetFileName.clear();
    RememberPcbPolicy(frame);
    assert(LivePcbPolicyMatches(frame));
    BASE_SCREEN::m_DrawingSheetFileName = "new.kicad_wks";
    assert(!LivePcbPolicyMatches(frame));
    frame.board = nullptr;
    RememberPcbPolicy(frame);
    frame.board = &original;
    assert(!LivePcbPolicyMatches(frame));
}
"""
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder) / 'page-policy'
            compile_result = subprocess.run(
                ['clang++', '-std=c++17', '-Wall', '-Wextra', '-Werror', '-x', 'c++', '-', '-o', str(exe)],
                input=harness + policy + checks, text=True, capture_output=True, timeout=30)
            self.assertEqual(compile_result.returncode, 0, compile_result.stderr)
            subprocess.run([exe], check=True, timeout=5)

    def test_open_capture_apply_and_complete_copy_use_the_current_frame(self):
        host = (ASSETS / 'kicad-10.0.8-host.patch').read_text()
        self.assertEqual(host.count('RememberPcbPolicy( *this )'), 1)
        self.assertEqual(host.count('ForgetPcbPolicy( *this )'), 3)
        capture = (ASSETS / 'pcb_capture.h').read_text()
        reference = capture.split('inline PCB_CAPTURE CapturePcbReference(', 1)[1].split('// KiCad', 1)[0]
        self.assertLess(reference.index('!LivePcbPolicyMatches( aFrame )'), reference.index('SerializePcb( board )'))
        self.assertIn('CapturePcbReference( aFrame, *owner, document, aRequest )', capture)
        apply = capture.split('inline APPLY_RESULT ApplyPcbMove(', 1)[1]
        self.assertLess(apply.index('CapturePcbMove( aFrame'), apply.index('commit.Modified('))
        copy = (ASSETS / 'pcb_project_copy.h').read_text().split('inline bool SavePcbReferenceProjectCopy(', 1)[1]
        before, publication = copy.split('Publish( destination, files,', 1)
        self.assertIn('LivePcbPolicyMatches( aFrame )', before)
        self.assertIn('LivePcbPolicyMatches( aFrame )', publication)
