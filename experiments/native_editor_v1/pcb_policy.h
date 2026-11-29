// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

namespace COPPERPATH_NATIVE
{
inline bool IsPcbReferenceTask();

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
                          settings.m_DrcExclusionComments, {}, {} };
    auto& loaded = LoadedPcbPolicy();
    try
    {
        loaded.defaultRouteClass = PcbDefaultRouteClass( settings );
        if( !loaded.defaultRouteClass.empty() )
        {
            // The native copy constructor registers against the source project's
            // settings. Assignment still shares its project-owned NET_SETTINGS,
            // whose destructor writes to the parent. Keep only detached values.
            loaded.routeSettings = std::make_shared<BOARD_DESIGN_SETTINGS>( nullptr, "" );
            auto detachedNets = loaded.routeSettings->m_NetSettings;
            *loaded.routeSettings = settings;
            loaded.routeSettings->m_NetSettings = std::move( detachedNets );
            for( const auto& [net, color] : settings.m_NetSettings->GetNetColorAssignments() )
                loaded.routeSettings->m_NetSettings->SetNetColorAssignment( net, color );
        }
    }
    catch( ... )
    {
        loaded.routeSettings.reset();
        loaded.defaultRouteClass.clear();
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
