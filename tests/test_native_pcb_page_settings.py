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
        harness = r"""
#include <cassert>
#include <map>
#include <memory>
#include <set>
#include <string>
#include <vector>
using wxString = std::string;
#define wxS(literal) literal
enum SEVERITY { Warning, Error };
struct BASE_SCREEN { static inline wxString m_DrawingSheetFileName; };
struct PCB_SCREEN : BASE_SCREEN {};
namespace google::protobuf {
struct Any { std::string data; std::string value() const { return data; } };
}
struct CLASS {
    struct Profile { bool IsEmpty() const { return true; } };
    std::string width = "original width";
    std::string name = "Default";
    std::string GetName() const { return name; }
    int GetTrackWidth() const { return 400000; }
    int GetClearance() const { return 250000; }
    Profile GetTuningProfile() const { return {}; }
    void Serialize(google::protobuf::Any& out) const { out.data = width; }
};
struct NET_SETTINGS {
    int assigned = 0;
    std::map<std::string,int> colors;
    std::shared_ptr<CLASS> cls = std::make_shared<CLASS>();
    struct Matcher {
        std::string value;
        const std::string& GetPattern() const { return value; }
    };
    std::map<std::string,std::shared_ptr<CLASS>> classes;
    std::vector<std::pair<std::shared_ptr<Matcher>,std::string>> patterns;
    const auto& GetNetclasses() const { return classes; }
    const auto& GetNetclassPatternAssignments() const { return patterns; }
    std::set<int> GetNetclassLabelAssignments() const { return assigned ? std::set<int>{assigned} : std::set<int>{}; }
    auto GetDefaultNetclass() const { return cls; }
    const auto& GetNetColorAssignments() const { return colors; }
    void SetNetColorAssignment(const std::string& net, int color) { colors[net] = color; }
};
struct BOARD_DESIGN_SETTINGS {
    BOARD_DESIGN_SETTINGS(void* = nullptr, const char* = "") {}
    std::shared_ptr<NET_SETTINGS> m_NetSettings = std::make_shared<NET_SETTINGS>();
    std::map<int, SEVERITY> m_DRCSeverities;
    std::set<wxString> m_DrcExclusions;
    std::map<wxString, wxString> m_DrcExclusionComments;
    int minimumWidth = 20;
    bool operator==(const BOARD_DESIGN_SETTINGS& rhs) const { return minimumWidth == rhs.minimumWidth; }
};
struct BOARD {
    BOARD_DESIGN_SETTINGS rules;
    wxString titleComment;
    const BOARD_DESIGN_SETTINGS& GetDesignSettings() const { return rules; }
};
struct PCB_EDIT_FRAME {
    BOARD* board;
    PCB_SCREEN* screen;
    BOARD* GetBoard() const { return board; }
    PCB_SCREEN* GetScreen() const { return screen; }
};
namespace COPPERPATH_NATIVE { inline bool IsPcbReferenceTask() { return true; } }
#include "pcb_policy.h"
using namespace COPPERPATH_NATIVE;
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
    assert(original.rules.m_NetSettings.use_count() == 1);
    assert(LoadedPcbRoutePolicyMatches(frame));
    original.rules.m_NetSettings->cls->width = "edited width";
    assert(!LoadedPcbRoutePolicyMatches(frame));
    original.rules.m_NetSettings->cls->width = "original width";
    original.rules.m_NetSettings->assigned = 1;
    assert(!LoadedPcbRoutePolicyMatches(frame));
    original.rules.m_NetSettings->assigned = 0;
    original.rules.m_NetSettings->SetNetColorAssignment("signal", 4);
    assert(!LoadedPcbRoutePolicyMatches(frame));
    RememberPcbPolicy(frame);
    assert(LoadedPcbRoutePolicyMatches(frame) && original.rules.m_NetSettings.use_count() == 1);
    ++original.rules.minimumWidth;
    assert(!LoadedPcbRoutePolicyMatches(frame));
    --original.rules.minimumWidth;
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
    auto& nets = *original.rules.m_NetSettings;
    auto rail = std::make_shared<CLASS>();
    rail->name = "Rail";
    nets.classes.emplace("Rail",rail);
    auto pattern = std::make_shared<NET_SETTINGS::Matcher>();
    pattern->value = "VBUS";
    nets.patterns.emplace_back(pattern,"Rail");
    RememberPcbPolicy(frame);
    assert(!LoadedPcbRoutePolicyMatches(frame) && SelectedPcbRulesMatch(frame));
    assert(original.rules.m_NetSettings.use_count() == 1);
    pattern->value = "ADC";
    assert(!SelectedPcbRulesMatch(frame));
    pattern->value = "VBUS";
    rail->width = "changed";
    assert(!SelectedPcbRulesMatch(frame));
    rail->width = "original width";
    assert(SelectedPcbRulesMatch(frame));
    ++original.rules.minimumWidth;
    assert(!SelectedPcbRulesMatch(frame));
    --original.rules.minimumWidth;
    nets.assigned = 1;
    assert(!SelectedPcbRulesMatch(frame));
    nets.assigned = 0;
    nets.colors.clear();
    assert(!SelectedPcbRulesMatch(frame));
    frame.board = nullptr;
    RememberPcbPolicy(frame);
    frame.board = &original;
    assert(!LivePcbPolicyMatches(frame));
}
"""
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder) / 'page-policy'
            compile_result = subprocess.run(
                ['clang++', '-std=c++17', '-Wall', '-Wextra', '-Werror', '-I', str(ASSETS),
                 '-x', 'c++', '-', '-o', str(exe)],
                input=harness + checks, text=True, capture_output=True, timeout=30)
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
