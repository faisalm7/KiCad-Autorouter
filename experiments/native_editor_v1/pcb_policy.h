// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <vector>

namespace COPPERPATH_NATIVE
{
inline bool IsPcbReferenceTask();

// A selected repair may use a second class. No other operation inherits this scope.
// Retain values, never handles into the mutable class table or compiled matchers.
struct PCB_SELECTED_RULES
{
    std::map<wxString, std::string> classes;
    std::vector<std::pair<wxString, wxString>> patterns;
    bool operator!=( const PCB_SELECTED_RULES& other ) const
    {
        return classes != other.classes || patterns != other.patterns;
    }
};

inline PCB_SELECTED_RULES SelectedPcbRules( const BOARD_DESIGN_SETTINGS& settings )
{
    const auto& nets = settings.m_NetSettings;
    if( !nets || nets->GetNetclasses().size() != 1 || !nets->GetNetclassLabelAssignments().empty()
        || nets->GetNetclassPatternAssignments().empty() || nets->GetNetclassPatternAssignments().size() > 512 )
        return {};
    const auto& [name, named] = *nets->GetNetclasses().begin();
    if( name.empty() || name == wxS( "Default" ) || name.size() > 64 ) return {};
    PCB_SELECTED_RULES result;
    auto remember = [&]( const wxString& key, const auto& cls ){
        if( !cls || cls->GetName() != key || !cls->GetTuningProfile().IsEmpty()
            || cls->GetTrackWidth() <= 0 || cls->GetClearance() <= 0 ) return false;
        google::protobuf::Any encoded;
        cls->Serialize( encoded );
        if( encoded.value().empty() ) return false;
        result.classes.emplace( key, encoded.value() );
        return true;
    };
    if( !remember( wxS( "Default" ), nets->GetDefaultNetclass() ) || !remember( name, named ) ) return {};
    for( const auto& [matcher, target] : nets->GetNetclassPatternAssignments() )
    {
        if( !matcher || target != name || matcher->GetPattern().empty() || matcher->GetPattern().size() > 128 )
            return {};
        result.patterns.emplace_back( matcher->GetPattern(), target );
    }
    return result;
}

inline std::shared_ptr<BOARD_DESIGN_SETTINGS> DetachedRoutingSettings( const BOARD_DESIGN_SETTINGS& settings )
{
    // The copy constructor registers against the source project. Assignment
    // shares NET_SETTINGS, whose destructor writes to its parent. Detach it.
    auto result = std::make_shared<BOARD_DESIGN_SETTINGS>( nullptr, "" );
    auto detached = result->m_NetSettings;
    *result = settings;
    result->m_NetSettings = std::move( detached );
    for( const auto& [net, color] : settings.m_NetSettings->GetNetColorAssignments() )
        result->m_NetSettings->SetNetColorAssignment( net, color );
    return result;
}

// Page Settings and DRC can change project settings outside the serialized PCB.
// Remember their values after this frame has loaded its project and drawing sheet.
struct PCB_CHECK_POLICY
{
    const PCB_EDIT_FRAME* frame = nullptr;
    const BOARD* board = nullptr;
    const PCB_SCREEN* screen = nullptr;
    wxString drawingSheetFile;
    std::map<int, SEVERITY> severities;
    std::set<wxString> exclusions;
    std::map<wxString, wxString> comments;
    std::shared_ptr<BOARD_DESIGN_SETTINGS> routeSettings;
    std::string defaultRouteClass;
    std::shared_ptr<BOARD_DESIGN_SETTINGS> selectedSettings;
    PCB_SELECTED_RULES selectedRules;
};

// Routing is initially qualified for an unassigned Default netclass. Its
// serialized board rules are independent of KiCad's mutable shared pointers.
inline std::string PcbDefaultRouteClass( const BOARD_DESIGN_SETTINGS& aSettings )
{
    const auto& nets = aSettings.m_NetSettings;
    if( !nets || !nets->GetNetclasses().empty() || !nets->GetNetclassLabelAssignments().empty()
        || !nets->GetNetclassPatternAssignments().empty() )
        return {};
    const auto cls = nets->GetDefaultNetclass();
    if( !cls || cls->GetName() != wxS( "Default" ) || !cls->GetTuningProfile().IsEmpty() )
        return {};
    google::protobuf::Any encoded;
    cls->Serialize( encoded );
    return encoded.value();
}

inline PCB_CHECK_POLICY& LoadedPcbPolicy()
{
    static PCB_CHECK_POLICY policy;
    return policy;
}

inline void ForgetPcbPolicy( const PCB_EDIT_FRAME& aFrame )
{
    if( LoadedPcbPolicy().frame == &aFrame )
        LoadedPcbPolicy() = {};
}

inline void RememberPcbPolicy( const PCB_EDIT_FRAME& aFrame )
{
    if( !IsPcbReferenceTask() )
        return;
    const BOARD* board = aFrame.GetBoard();
    const PCB_SCREEN* screen = aFrame.GetScreen();
    if( !board || !screen )
    {
        ForgetPcbPolicy( aFrame );
        return;
    }
    const auto& settings = board->GetDesignSettings();
    LoadedPcbPolicy() = { &aFrame, board, screen, BASE_SCREEN::m_DrawingSheetFileName,
                          settings.m_DRCSeverities, settings.m_DrcExclusions,
                          settings.m_DrcExclusionComments, {}, {}, {}, {} };
    auto& loaded = LoadedPcbPolicy();
    try
    {
        loaded.defaultRouteClass = PcbDefaultRouteClass( settings );
        if( !loaded.defaultRouteClass.empty() )
            loaded.routeSettings = DetachedRoutingSettings( settings );
        else
        {
            loaded.selectedRules = SelectedPcbRules( settings );
            if( !loaded.selectedRules.classes.empty() )
                loaded.selectedSettings = DetachedRoutingSettings( settings );
        }
    }
    catch( ... )
    {
        loaded.routeSettings.reset();
        loaded.defaultRouteClass.clear();
        loaded.selectedSettings.reset();
        loaded.selectedRules = {};
    }
}

inline bool LivePcbPolicyMatches( const PCB_EDIT_FRAME& aFrame )
{
    const auto& loaded = LoadedPcbPolicy();
    if( loaded.frame != &aFrame || !loaded.board || loaded.board != aFrame.GetBoard()
        || !loaded.screen || loaded.screen != aFrame.GetScreen()
        || loaded.drawingSheetFile != BASE_SCREEN::m_DrawingSheetFileName )
        return false;
    const auto& settings = aFrame.GetBoard()->GetDesignSettings();
    return loaded.severities == settings.m_DRCSeverities
           && loaded.exclusions == settings.m_DrcExclusions && loaded.comments == settings.m_DrcExclusionComments;
}

inline bool SelectedPcbRulesMatch( const PCB_EDIT_FRAME& frame )
{
    const auto& loaded = LoadedPcbPolicy();
    if( !LivePcbPolicyMatches( frame ) || !loaded.selectedSettings || loaded.selectedRules.classes.empty() )
        return false;
    const auto& current = frame.GetBoard()->GetDesignSettings();
    if( SelectedPcbRules( current ) != loaded.selectedRules
        || current.m_NetSettings->GetNetColorAssignments()
                    != loaded.selectedSettings->m_NetSettings->GetNetColorAssignments() )
        return false;
    // NET_SETTINGS compares containers with three-iterator std::equal. Compare
    // only detached copies with both tables empty and proven equal color maps.
    return *DetachedRoutingSettings( current ) == *loaded.selectedSettings;
}

inline bool LoadedPcbRoutePolicyMatches( const PCB_EDIT_FRAME& aFrame )
{
    const auto& loaded = LoadedPcbPolicy();
    if( !LivePcbPolicyMatches( aFrame ) || !loaded.routeSettings || loaded.defaultRouteClass.empty() )
        return false;
    const auto& settings = aFrame.GetBoard()->GetDesignSettings();
    // KiCad's NET_SETTINGS equality expects matching container sizes. The
    // scope check establishes empty assignment tables and checks Default by value.
    return PcbDefaultRouteClass( settings ) == loaded.defaultRouteClass
           && settings.m_NetSettings->GetNetColorAssignments()
                      == loaded.routeSettings->m_NetSettings->GetNetColorAssignments()
           && settings == *loaded.routeSettings;
}
}
