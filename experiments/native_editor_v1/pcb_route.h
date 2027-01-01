// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_pcb_capture.h"
#include "copperpath_pcb_project_copy.h"

#include <connectivity/connectivity_data.h>
#include <drc/drc_engine.h>
#include <gal/painter.h>
#include <geometry/shape_segment.h>
#include <ratsnest/ratsnest_data.h>
#include <teardrop/teardrop_parameters.h>
#include <tool/actions.h>
#include <tools/pcb_point_editor.h>
#include <zone.h>
#include <widgets/appearance_controls.h>
#include <wx/weakref.h>
#include <cstdint>
#include <cstdlib>
#include <iterator>
#include <set>
#include <tuple>

namespace COPPERPATH_NATIVE
{
namespace PCB_ROUTE_DETAIL
{
inline void Require( bool condition, const char* reason )
{
    if( !condition )
        throw CAPTURE_REFUSAL( reason );
}

// First placement additionally requires explicit pad and footprint
// exclusions. Single-gap routing stays separate.
inline bool TrackRuleAreas( const BOARD& board, bool previewPlanes = false )
{
    if( board.Zones().size() > 16 ) return false;
    std::set<PCB_LAYER_ID> filled;
    for( const auto* zone : board.Zones() )
    {
        if( !zone || zone->GetBoard() != &board
            || zone->m_Uuid == niluuid || board.GetCachedItemById( zone->m_Uuid ) != zone )
            return false;
        auto layers = zone->GetLayerSet();
        if( layers.none() || ( layers & board.GetEnabledLayers() ) != layers ) return false;
        if( !zone->GetIsRuleArea() )
        {
            const auto count = board.GetCopperLayerCount();
            if( !previewPlanes || ( count != 2 && count != 4 ) || layers.count() != 1
                || ( board.GetEnabledLayers() & LSET::AllCuMask() ) != LSET::AllCuMask( count )
                || zone->GetNetCode() <= 0 || !zone->GetNet() || zone->GetNetname().empty()
                || board.FindNet( zone->GetNetCode() ) != zone->GetNet()
                || !zone->IsFilled() || zone->NeedRefill() ) return false;
            const auto layer = zone->GetFirstLayer();
            const bool allowed = count == 2 ? layer == B_Cu : ( layer == In1_Cu || layer == In2_Cu );
            if( !allowed || !filled.insert( layer ).second
                || !zone->HasFilledPolysForLayer( layer ) ) return false;
            const auto polys = zone->GetFilledPolysList( layer );
            if( !polys || !polys->OutlineCount() ) return false;
            continue;
        }
        if( zone->GetPlacementAreaEnabled() ) return false;
        if( !zone->GetDoNotAllowTracks() )
        {
            // A through via intersects every copper layer. ThroughViaSite
            // tests its entire land against every rule area independently.
            const auto count = board.GetCopperLayerCount();
            if( !zone->GetDoNotAllowVias() || zone->GetDoNotAllowPads()
                || zone->GetDoNotAllowFootprints() || zone->GetDoNotAllowZoneFills()
                || ( count != 2 && count != 4 )
                || ( board.GetEnabledLayers() & LSET::AllCuMask() ) != LSET::AllCuMask( count )
                || ( layers & LSET::AllCuMask( count ) ) != layers ) return false;
            continue;
        }
        layers.reset( F_Cu );
        layers.reset( B_Cu );
        if( layers.any() ) return false;
    }
    return true;
}

inline bool HasCopperPour( const BOARD& board )
{
    for( const auto* zone : board.Zones() )
        if( zone && !zone->GetIsRuleArea() ) return true;
    return false;
}

// Collect actual native resolution. The worker independently checks literal
// membership, completeness, each class and the saved board and project.
inline nlohmann::json SelectedRouteClasses( BOARD& board, NETINFO_ITEM* selected )
{
    const auto& settings = board.GetDesignSettings().m_NetSettings;
    Require( settings && settings->GetNetclasses().size() == 1 && settings->GetDefaultNetclass()
             && settings->GetNetclasses().begin()->second, "Check the two routing classes in Board Setup." );
    const auto& named = settings->GetNetclasses().begin()->second;
    const auto ordinary = settings->GetDefaultNetclass();
    nlohmann::json classes = nlohmann::json::object(), nets = nlohmann::json::object();
    for( const auto& cls : { ordinary, named } )
        classes[cls->GetName().ToStdString( wxConvUTF8 )] =
                { cls->GetTrackWidth(), cls->GetClearance(), cls->GetPriority() };
    nlohmann::json patterns = nlohmann::json::array();
    std::set<wxString> assigned;
    for( const auto& [matcher, target] : settings->GetNetclassPatternAssignments() )
    {
        Require( matcher && assigned.insert( matcher->GetPattern() ).second, "Review the duplicate net class assignments in Board Setup." );
        patterns.push_back( nlohmann::json::array( { matcher->GetPattern().ToStdString( wxConvUTF8 ),
                                                      target.ToStdString( wxConvUTF8 ) } ) );
    }
    bool found = false;
    for( auto* net : board.GetNetInfo() )
    {
        Require( net, "The net table is incomplete." );
        const auto& key = net->GetNetname();
        if( key.empty() ) continue;
        const auto literal = key.ToStdString( wxConvUTF8 );
        const auto* effective = net->GetNetClass();
        const auto* source = assigned.count( key ) ? named.get() : ordinary.get();
        Require( !literal.empty() && literal.size() <= 256 && nets.size() < 512 && !nets.contains( literal )
                 && effective && settings->HasEffectiveNetClass( key )
                 && settings->GetCachedEffectiveNetClass( key ).get() == effective
                 && effective->GetTrackWidthParent() == source && effective->GetClearanceParent() == source
                 && effective->GetTrackWidth() == source->GetTrackWidth()
                 && effective->GetClearance() == source->GetClearance(),
                 "KiCad's routing classes do not match simple net names and explicit dimensions. Check Board Setup." );
        const auto parent = source->GetName().ToStdString( wxConvUTF8 );
        nets[literal] = { effective->GetName().ToStdString( wxConvUTF8 ), parent, parent };
        if( net == selected ) found = true;
    }
    Require( found, "Choose a pad or trace with a verified routing class." );
    return { { "classes", classes }, { "patterns", patterns }, { "nets", nets } };
}

inline void CheckRules( PCB_EDIT_FRAME& frame, bool combined = false, bool previewPlanes = false,
                        bool selectedClasses = false )
{
    auto& board = *frame.GetBoard();
    auto& settings = board.GetDesignSettings();
    if( selectedClasses && !combined )
        Require( SelectedPcbRulesMatch( frame ),
                 "Check Board Setup and reopen the saved project. One gap supports Default and one other untuned "
                 "class with explicit dimensions and exact net names." );
    else
    {
        const auto& nets = settings.m_NetSettings;
        Require( nets && nets->GetNetclasses().empty() && nets->GetNetclassLabelAssignments().empty()
                 && nets->GetNetclassPatternAssignments().empty(),
                 "Board-wide routing needs unassigned Default. Select a pad or straight track to check one gap." );
        Require( LoadedPcbRoutePolicyMatches( frame ),
                 "Finish gaps needs the saved Default netclass and the rules loaded with this PCB. Check Board Setup and reopen the saved project." );
    }
    Require( settings.UseNetClassTrack() && !settings.m_TempOverrideTrackWidth,
             "Finish gaps supports the netclass width and automatic connected-track width. Clear a custom track size before checking this net." );
    Require( combined ? TrackRuleAreas( board, previewPlanes ) : board.Zones().empty(),
             "Check the pours and rule areas. Refill and save. Preview supports one back pour on two layers "
             "or inner pours on four layers. Use the whole-board preview without new holes." );
    Require( !settings.GetTeadropParamsList()->GetParameters( TARGET_TRACK )->m_Enabled,
             "Track-to-track teardrops require a routing workflow that can preview their changes." );
    for( const FOOTPRINT* fp : board.Footprints() )
    {
        Require( fp->Zones().empty(), "This footprint contains a zone or rule area. Use the saved-project workflow." );
        for( const PAD* pad : fp->Pads() )
            Require( !pad->GetTeardropsEnabled(), "This board uses pad teardrops. Use a workflow that can preview their changes." );
    }
    for( const PCB_TRACK* trace : board.Tracks() )
        Require( !trace->GetTeardropsEnabled(), "This board uses copper teardrops. Use a workflow that can preview their changes." );
}

inline const char* Layer( PCB_LAYER_ID layer )
{
    return layer == F_Cu ? "F.Cu" : layer == B_Cu ? "B.Cu" : "";
}

inline bool ActiveOuterContact( const BOARD& board, const BOARD_CONNECTED_ITEM& item, PCB_LAYER_ID layer )
{
    return ( item.Type() == PCB_PAD_T || item.Type() == PCB_TRACE_T ) && ( layer == F_Cu || layer == B_Cu )
           && board.GetEnabledLayers().test( layer ) && item.IsOnLayer( layer );
}

inline bool BackViaContact( const BOARD& board, const PCB_VIA& via )
{
    return via.GetBoard() == &board && board.GetCachedItemById( via.m_Uuid ) == &via
           && board.GetEnabledLayers().test( B_Cu ) && OrdinaryThroughVia( via ) && !via.GetIsFree()
           && via.IsOnLayer( B_Cu ) && via.FlashLayer( B_Cu );
}

inline std::unique_ptr<BOARD> ReadBoard( const std::string& bytes )
{
    Require( !bytes.empty() && bytes.size() <= 2 * 1024 * 1024, "The checked PCB is missing or too large." );
    PCB_IO_KICAD_SEXPR reader;
    std::unique_ptr<BOARD_ITEM> item( reader.Parse( wxString::FromUTF8( bytes ) ) );
    auto* board = dynamic_cast<BOARD*>( item.get() );
    Require( board, "KiCad could not read the checked PCB." );
    item.release();
    return std::unique_ptr<BOARD>( board );
}

inline bool Indexed( const BOARD& board )
{
    for( PCB_TRACK* track : board.Tracks() )
        if( !track || board.GetCachedItemById( track->m_Uuid ) != track )
            return false;
    for( FOOTPRINT* fp : board.Footprints() )
        if( !fp || !FootprintIndexMatches( board, *fp ) )
            return false;
    return true;
}

inline std::unique_ptr<PCB_TRACK> NewTrack( BOARD& board, NETINFO_ITEM& net,
                                            const ROUTE_SEGMENT& segment, PCB_LAYER_ID layer )
{
    const KIID id( segment.uuid );
    Require( id != niluuid && id.AsStdString() == segment.uuid && id != board.m_Uuid
             && !board.GetCachedItemById( id ), "A proposed track identity is invalid or already in use." );
    auto track = std::make_unique<PCB_TRACK>( &board );
    track->SetUuid( id );
    track->SetStart( VECTOR2I( segment.start[0], segment.start[1] ) );
    track->SetEnd( VECTOR2I( segment.end[0], segment.end[1] ) );
    track->SetLayer( layer );
    track->SetWidth( segment.width );
    track->SetNet( &net );
    return track;
}

inline bool ThroughViaStack( const BOARD& board )
{
    const int n = board.GetCopperLayerCount();
    return ( n == 2 || n == 4 )
           && ( board.GetEnabledLayers() & LSET::AllCuMask() ) == LSET::AllCuMask( n );
}

inline bool ThroughViaVisible( PCB_EDIT_FRAME& frame, const BOARD& board )
{
    if( !ThroughViaStack( board ) ) return false;
    auto* tools = frame.GetToolManager();
    auto* view = frame.GetCanvas() ? frame.GetCanvas()->GetView() : nullptr;
    const auto& options = frame.GetDisplayOptions();
    if( !view || !tools || frame.GetBoard() != &board || tools->GetModel() != &board
        || tools->GetView() != view || options.m_ContrastModeDisplay == HIGH_CONTRAST_MODE::HIDDEN
        || !( options.m_TrackOpacity > 0 && options.m_ViaOpacity > 0 ) ) return false;
    for( auto layer : { LAYER_TRACKS, LAYER_VIAS } )
        if( !board.IsElementVisible( layer ) || !view->IsLayerVisible( layer ) ) return false;
    for( auto layer : { F_Cu, In1_Cu, In2_Cu, B_Cu } )
    {
        if( board.GetCopperLayerCount() == 2 && ( layer == In1_Cu || layer == In2_Cu ) ) continue;
        if( !board.IsLayerVisible( layer ) || !view->IsLayerVisible( layer ) ) return false;
    }
    return true;
}

inline bool ThroughViaSite( const BOARD& board, const ROUTE_VIA& addition )
{
    if( !ThroughViaStack( board ) || !TrackRuleAreas( board )
        || addition.diameter <= 0 || addition.diameter > 10000000 ) return false;
    const VECTOR2I center( addition.at[0], addition.at[1] );
    // Independent land overlap guard. The worker also checks net clearance,
    // drilling rules and native DRC on the exact proposed file.
    for( const auto* trace : board.Tracks() )
    {
        if( trace->Type() == PCB_VIA_T || trace->GetLayer() == F_Cu || trace->GetLayer() == B_Cu ) continue;
        if( trace->Type() != PCB_TRACE_T ) return false;
        const SHAPE_SEGMENT stroke( trace->GetStart(), trace->GetEnd(), trace->GetWidth() );
        if( stroke.Collide( center, ( addition.diameter + 1 ) / 2 + 1 ) ) return false;
    }
    // Both track ends meet this through via. Keep the whole land outside
    // face restrictions and via-only areas on any layer, including tangency.
    for( const auto* area : board.Zones() )
    {
        const auto* ring = area->Outline();
        if( !ring || ring->OutlineCount() != 1 || ring->HoleCount( 0 ) != 0
            || ring->Collide( center, ( addition.diameter + 1 ) / 2 + 1 ) ) return false;
    }
    return true;
}

inline std::unique_ptr<PCB_TRACK> NewThroughVia( BOARD& board, const ROUTE_VIA& addition )
{
    auto* net = board.FindNet( wxString::FromUTF8( addition.net ) );
    const KIID id( addition.uuid );
    Require( net && net->GetNetCode() > 0 && id != niluuid && id.AsStdString() == addition.uuid
             && id != board.m_Uuid && !board.GetCachedItemById( id ),
             "The proposed via needs a known net and a new identity." );
    Require( addition.drill > 0 && addition.diameter > addition.drill && ThroughViaSite( board, addition ),
             "Review the via dimensions, layers and keepout boundaries in KiCad." );
    auto via = std::make_unique<PCB_VIA>( &board );
    via->SetUuid( id );
    via->SetViaType( VIATYPE::THROUGH );
    via->SetLayerPair( F_Cu, B_Cu );
    via->SetPosition( VECTOR2I( addition.at[0], addition.at[1] ) );
    via->SetWidth( addition.diameter );
    via->SetDrill( addition.drill );
    via->SetNet( net );
    Require( OrdinaryThroughVia( *via ) && !via->GetIsFree(), "KiCad could not create the checked through via." );
    return via;
}

inline std::array<const ROUTE_VIA*, 2> NewVias( const ROUTE& route )
{
    return { route.via ? &*route.via : nullptr, route.returnVia ? &*route.returnVia : nullptr };
}

inline size_t AddedCopperCount( const ROUTE& route )
{
    return route.segments.size() + route.via.has_value() + route.returnVia.has_value();
}

inline constexpr size_t MAX_ROUTE_ACTIVE = 64;
inline constexpr size_t MAX_FRONT_INVENTORY = 128;

inline size_t CombinedSourceLimit( const ROUTE& route )
{
    return !route.outerFaces && !route.planePreview && !route.via && !route.segments.empty()
            && route.segments.front().layer == "F.Cu" ? MAX_FRONT_INVENTORY : MAX_ROUTE_ACTIVE;
}

inline size_t CombinedLimit( const ROUTE& route )
{
    return CombinedSourceLimit( route ) + AddedCopperCount( route );
}

inline bool ContainsTrack( const BOARD& board, const PCB_TRACK* track )
{
    return std::find( board.Tracks().begin(), board.Tracks().end(), track ) != board.Tracks().end();
}

// KiCad takes ownership on insertion. If its index or listeners fail after
// insertion, only the board may free the resulting object.
inline void InsertTrack( BOARD& board, std::unique_ptr<PCB_TRACK>& owner,
                         ADD_MODE mode = ADD_MODE::INSERT, bool skipConnectivity = false )
{
    auto* track = owner.release();
    try
    {
        board.Add( track, mode, skipConnectivity );
        Require( board.GetCachedItemById( track->m_Uuid ) == track && ContainsTrack( board, track ),
                 "KiCad could not index the new track." );
    }
    catch( ... )
    {
        if( !ContainsTrack( board, track ) )
            owner.reset( track );
        throw;
    }
}

using GAP_END = std::tuple<KIID, int, int>;
using GAP = std::pair<GAP_END, GAP_END>;
using GAPS = std::multiset<GAP>;

struct COPPER_PARTITION
{
    PAD_GROUPS pads;
    // Also bind protected tracks and through vias to the pads they actually reach.
    std::map<std::string, std::vector<std::string>> terminals;
    int opens = 0;
    // Owner, position, bore dimensions, slot and orientation. The full PCB
    // comparison additionally binds the mask, clearances and other fields.
    std::map<std::string, std::tuple<std::string, int, int, int, int, bool, double>> locators;
    bool operator==( const COPPER_PARTITION& ) const = default;
};

inline COPPER_PARTITION PhysicalPartition( BOARD& board, size_t maximum, bool combined = false,
                                            bool previewPlanes = false )
{
    const auto pads = board.GetPads();
    const auto graph = board.GetConnectivity();
    Require( graph && ( combined ? TrackRuleAreas( board, previewPlanes ) : board.Zones().empty() ) && board.Footprints().size() <= 64
             && !pads.empty() && pads.size() + board.Tracks().size() <= maximum && Indexed( board ),
             "The PCB exceeds the verified Auto-route scope or contains unindexed objects or zones." );
    for( const FOOTPRINT* footprint : board.Footprints() )
        Require( footprint && footprint->Zones().empty() && !footprint->IsNetTie(),
                 "A footprint zone or net tie needs a routing workflow that supports its copper." );
    std::map<std::string, BOARD_CONNECTED_ITEM*> objects;
    auto registerItem = [&]( BOARD_CONNECTED_ITEM* item ){
        Require( item && item->GetBoard() == &board && item->m_Uuid != niluuid
                 && board.GetCachedItemById( item->m_Uuid ) == item && item->GetNetCode() > 0
                 && item->GetNet() && !item->GetNetname().empty()
                 && board.FindNet( item->GetNetCode() ) == item->GetNet()
                 && objects.emplace( item->m_Uuid.AsStdString(), item ).second,
                 "Each pad, track and via needs a unique identity and a named net." );
    };
    COPPER_PARTITION result;
    for( PAD* pad : pads )
    {
        if( !combined || !pad || pad->GetAttribute() != PAD_ATTRIB::NPTH )
        {
            registerItem( pad );
            continue;
        }
        // These still count against the object limit. The routing worker
        // expands each drill on both faces and for new through-via sites.
        const auto* owner = pad->GetParentFootprint();
        const auto drill = pad->GetDrillSize();
        const auto pos = pad->GetPosition();
        const bool slot = pad->GetDrillShape() == PAD_DRILL_SHAPE::OBLONG;
        Require( owner && owner->m_Uuid != niluuid && pad->GetBoard() == &board && pad->m_Uuid != niluuid
                 && board.GetCachedItemById( pad->m_Uuid ) == pad && pad->GetNumber().empty()
                 && pad->GetNetCode() == NETINFO_LIST::UNCONNECTED && pad->GetNetname().empty()
                 && pad->Padstack().Mode() == PADSTACK::MODE::NORMAL && pad->IsNPTHWithNoCopper()
                 && pad->GetOffset( F_Cu ) == VECTOR2I( 0, 0 ) && pad->GetSize( F_Cu ) == drill
                 && pad->GetSecondaryDrillShape() == PAD_DRILL_SHAPE::UNDEFINED
                 && pad->GetTertiaryDrillShape() == PAD_DRILL_SHAPE::UNDEFINED
                 && drill.x > 0 && drill.y > 0
                 && ( slot ? pad->GetShape( F_Cu ) == PAD_SHAPE::OVAL
                           : pad->GetDrillShape() == PAD_DRILL_SHAPE::CIRCLE && drill.x == drill.y
                             && pad->GetShape( F_Cu ) == PAD_SHAPE::CIRCLE )
                 && result.locators.emplace( pad->m_Uuid.AsStdString(),
                         std::make_tuple( owner->m_Uuid.AsStdString(), pos.x, pos.y, drill.x, drill.y,
                                          slot, pad->GetOrientation().AsDegrees() ) ).second,
                 "Check the mounting hole. Auto-route needs a centred round hole or slot without copper or a net." );
    }
    for( PCB_TRACK* track : board.Tracks() )
    {
        if( track && track->Type() == PCB_VIA_T )
        {
            Require( OrdinaryThroughVia( *static_cast<const PCB_VIA*>( track ) ),
                     "This via needs an ordinary circular land on every copper layer and one through drill. "
                     "Review its padstack and drill in KiCad before routing." );
        }
        else
        {
            Require( track && track->Type() == PCB_TRACE_T && IsCopperLayer( track->GetLayer() )
                     && board.GetEnabledLayers().test( track->GetLayer() ),
                     "Auto-route supports straight tracks on enabled copper layers. Review other copper in KiCad." );
        }
        registerItem( track );
    }

    for( PAD* pad : pads )
    {
        if( result.locators.contains( pad->m_Uuid.AsStdString() ) ) continue;
        if( result.terminals.contains( pad->m_Uuid.AsStdString() ) )
            continue;
        std::set<std::string> members, terminals;
        // Ignore net labels while traversing physical contacts. A cluster that actually joins
        // different nets is refused, even when a named-net-only traversal would conceal the short.
        for( BOARD_CONNECTED_ITEM* item : graph->GetConnectedItems( pad, IGNORE_NETS | EXCLUDE_ZONES ) )
        {
            Require( item && item->GetNet() == pad->GetNet(), "KiCad found copper joining different named nets." );
            const auto id = item->m_Uuid.AsStdString();
            Require( objects.contains( id ) && objects.at( id ) == item,
                     "KiCad found a copper contact outside the verified pads, tracks and vias." );
            members.insert( id );
            if( item->Type() == PCB_PAD_T )
                terminals.insert( id );
        }
        Require( terminals.contains( pad->m_Uuid.AsStdString() ), "KiCad could not verify a pad's physical contacts." );
        std::vector<std::string> group( terminals.begin(), terminals.end() );
        result.pads[pad->GetNetname().ToStdString( wxConvUTF8 )].push_back( group );
        for( const auto& id : members )
            Require( result.terminals.emplace( id, group ).second, "A copper object has ambiguous terminal membership." );
    }
    if( previewPlanes )
    {
        for( const auto* zone : board.Zones() )
        {
            if( zone->GetIsRuleArea() ) continue;
            const auto found = result.pads.find( zone->GetNetname().ToStdString( wxConvUTF8 ) );
            Require( found != result.pads.end() && found->second.size() == 1,
                     "This preview cannot trace connections that depend on pours. Review them in KiCad." );
        }
    }
    Require( !result.pads.empty() && objects.size() == result.terminals.size(),
             "Some copper has no verified path to a pad through tracks and vias. Check for islands or paths through pours." );
    for( auto& [name, groups] : result.pads )
    {
        std::sort( groups.begin(), groups.end() );
        auto* net = board.FindNet( wxString::FromUTF8( name ) );
        const auto* airwires = net ? graph->GetRatsnestForNet( net->GetNetCode() ) : nullptr;
        Require( airwires && !airwires->IsDirty() && airwires->GetUnsortedEdges().size() + 1 == groups.size(),
                 "KiCad's current airwires and physical pad groups disagree. Update connectivity before Auto-route." );
        result.opens += static_cast<int>( groups.size() - 1 );
    }
    Require( static_cast<unsigned>( result.opens ) == graph->GetUnconnectedCount( false ),
             "Some open connections fall outside the verified pad groups." );
    return result;
}

// PhysicalPartition already proved that each track and via reaches a pad.
// Only a net with one pad AND no other copper is static. A connected pad
// group can have one member even when tracks on the same net are present.
inline bool WithinActiveBudget( const COPPER_PARTITION& original, size_t maximum )
{
    const size_t count = original.terminals.size() + original.locators.size();
    if( count > maximum ) return false;
    if( count <= MAX_ROUTE_ACTIVE ) return true;
    std::set<std::string> isolated;
    for( const auto& [name, groups] : original.pads )
        if( groups.size() == 1 && groups.front().size() == 1 )
            isolated.insert( groups.front().front() );
    for( const auto& [id, pins] : original.terminals )
        if( pins.size() == 1 && pins.front() != id )
            isolated.erase( pins.front() );
    return count <= MAX_ROUTE_ACTIVE + isolated.size();
}

inline bool VerifiedMerges( const COPPER_PARTITION& before, const COPPER_PARTITION& after,
                            const ROUTE& route, const std::vector<std::string>& selectedNets )
{
    if( !route.IsCombinedCopper() || !WithinActiveBudget( before, CombinedSourceLimit( route ) )
        || before.pads.size() != after.pads.size() || before.locators != after.locators
        || before.opens != route.sourceOpens || after.opens != route.remainingOpens
        || after.pads != route.padGroups || selectedNets.size() > 1
        || ( !selectedNets.empty() && route.affectedNets != selectedNets )
        || before.terminals.size() + AddedCopperCount( route ) != after.terminals.size() )
        return false;
    std::vector<std::string> improved;
    int scopeOpens = 0;
    for( const auto& [net, groups] : before.pads )
    {
        auto it = after.pads.find( net );
        if( it == after.pads.end() || it->second.size() > groups.size() )
            return false;
        if( selectedNets.empty() || selectedNets.front() == net )
            scopeOpens += static_cast<int>( groups.size() ) - 1;
        if( it->second != groups )
        {
            if( it->second.size() == groups.size() )
                return false;
            improved.push_back( net );
        }
    }
    if( improved != route.affectedNets || ( scopeOpens > 1 && before.opens - after.opens < 2 ) )
        return false;
    for( const auto& [id, oldPads] : before.terminals )
    {
        auto it = after.terminals.find( id );
        if( it == after.terminals.end() || !std::includes( it->second.begin(), it->second.end(),
                                                          oldPads.begin(), oldPads.end() ) )
            return false;
    }
    // Every added object must reach a group whose real terminals were joined.
    const auto reachesMerge = [&]( const auto& item ){
        const auto it = after.terminals.find( item.uuid );
        if( before.terminals.contains( item.uuid ) || it == after.terminals.end() )
            return false;
        const auto& netGroups = after.pads.at( item.net );
        if( !std::binary_search( netGroups.begin(), netGroups.end(), it->second ) )
            return false;
        const auto& oldGroups = before.pads.at( item.net );
        return !std::binary_search( oldGroups.begin(), oldGroups.end(), it->second );
    };
    return ( !route.via || reachesMerge( *route.via ) )
           && ( !route.returnVia || reachesMerge( *route.returnVia ) )
           && std::all_of( route.segments.begin(), route.segments.end(), reachesMerge );
}

inline std::optional<GAP_END> RetainedGapEnd( BOARD& board, PCB_TRACK& track, VECTOR2I position,
                                             const ROUTE& route, const SELECTED_GAP_WITNESS& witness )
{
    const GAP_END original{ track.m_Uuid, position.x, position.y };
    const auto layer = track.GetLayer();
    if( ( track.GetStart() != position && track.GetEnd() != position ) || track.GetStart() == track.GetEnd()
        || !IsCopperLayer( layer ) || !board.GetEnabledLayers().test( layer ) )
        return std::nullopt;
    if( route.segments.empty() || route.segments.front().layer != Layer( layer ) ) return original;
    const auto id = track.m_Uuid.AsStdString();
    const auto added = std::find_if( route.segments.begin(), route.segments.end(), [&]( const auto& s ){ return s.uuid == id; } );
    const std::array<int, 2> xy{ position.x, position.y };
    if( added != route.segments.end() && !( id == route.segments.front().uuid && xy == route.segments.front().start )
                                      && !( id == route.segments.back().uuid && xy == route.segments.back().end ) )
        return original;

    // DRC describes a track at GetStart(). Only KiCad's actual ratsnest anchor tells us
    // which end participates. Resolve its unique, directly connected pad on that copper layer.
    const auto direct = board.GetConnectivity()->GetConnectedPads( &track );
    const PAD* contact = nullptr;
    int endpointPads = 0;
    for( const PAD* pad : board.GetPads() )
    {
        if( !pad->IsOnLayer( layer )
            || ( pad->GetPosition() != track.GetStart() && pad->GetPosition() != track.GetEnd() ) )
            continue;
        ++endpointPads;
        if( pad->GetPosition() != position ) continue;
        if( contact || pad->GetNet() != track.GetNet() || pad->ShapePos( layer ) != position || !pad->FlashLayer( layer )
            || board.GetCachedItemById( pad->m_Uuid ) != pad || std::find( direct.begin(), direct.end(), pad ) == direct.end() )
            return std::nullopt;
        contact = pad;
    }
    if( !contact ) return original;
    const auto padId = contact->m_Uuid.AsStdString();
    if( endpointPads != 1 || ( added != route.segments.end() && padId != witness.endpoints[0] && padId != witness.endpoints[1] ) )
        return std::nullopt;
    if( added == route.segments.end() )
        for( const PCB_TRACK* other : board.Tracks() )
        {
            if( other == &track || other->Type() != PCB_TRACE_T || other->GetLayer() != layer
                || ( other->GetStart() != position && other->GetEnd() != position ) ) continue;
            if( std::none_of( route.segments.begin(), route.segments.end(),
                              [&]( const auto& s ){ return s.uuid == other->m_Uuid.AsStdString(); } ) )
                return std::nullopt;
        }
    return GAP_END{ contact->m_Uuid, position.x, position.y };
}

inline std::optional<GAP_END> GapEnd( BOARD& board, NETINFO_ITEM& net, BOARD_CONNECTED_ITEM* item,
                                     VECTOR2I position, const ROUTE* approved, const SELECTED_GAP_WITNESS* witness = nullptr )
{
    if( !item || item->GetNet() != &net || board.GetCachedItemById( item->m_Uuid ) != item )
        return std::nullopt;
    const GAP_END original{ item->m_Uuid, position.x, position.y };
    if( witness )
    {
        if( !approved || item->GetBoard() != &board ) return std::nullopt;
        if( witness->throughVias )
        {
            if( approved->net != item->GetNetname().ToStdString( wxConvUTF8 ) || item->Type() != PCB_TRACE_T )
                return original;
            const auto& track = *static_cast<PCB_TRACK*>( item );
            const auto layer = track.GetLayer();
            if( ( position != track.GetStart() && position != track.GetEnd() ) || track.GetStart() == track.GetEnd()
                || !IsCopperLayer( layer ) || !board.GetEnabledLayers().test( layer ) ) return std::nullopt;

            // KiCad's ratsnest may name the track end where stock DRC names the via. Both the
            // exact center and KiCad's direct copper contact must identify one of the two vias.
            const PCB_VIA* contact = nullptr;
            for( const PCB_TRACK* other : board.GetConnectivity()->GetConnectedTracks( &track ) )
            {
                const auto* via = dynamic_cast<const PCB_VIA*>( other );
                if( !via || via->GetPosition() != position ) continue;
                if( contact || via->GetNet() != &net || !BackViaContact( board, *via ) || !via->FlashLayer( layer ) )
                    return std::nullopt;
                contact = via;
            }
            if( contact && ( contact->m_Uuid.AsStdString() == witness->endpoints[0]
                          || contact->m_Uuid.AsStdString() == witness->endpoints[1] ) )
                return GAP_END{ contact->m_Uuid, position.x, position.y };
            return original;
        }
        if( item->Type() == PCB_TRACE_T )
            return RetainedGapEnd( board, *static_cast<PCB_TRACK*>( item ), position, *approved, *witness );
        if( ( item->Type() != PCB_PAD_T && item->Type() != PCB_VIA_T ) || item->GetPosition() != position )
            return std::nullopt;
        return original;
    }
    if( !approved || approved->segments.empty() || item->Type() != PCB_TRACE_T )
        return original;
    const std::array<int, 2> xy{ position.x, position.y };
    const auto& first = approved->segments.front();
    const auto& last = approved->segments.back();
    const std::string id = item->m_Uuid.AsStdString();
    if( !( first.uuid == id && first.start == xy ) && !( last.uuid == id && last.end == xy ) )
        return original;

    // KiCad can use either a pad or the end of the approved trace at its exact center
    // as the airwire anchor. Keep its coordinates and require a unique direct pad contact.
    const PAD* contact = nullptr;
    for( const PAD* pad : board.GetConnectivity()->GetConnectedPads( item ) )
    {
        if( pad->GetPosition() != position || pad->GetNet() != &net )
            continue;
        if( contact || board.GetCachedItemById( pad->m_Uuid ) != pad )
            return std::nullopt;
        contact = pad;
    }
    return contact ? GAP_END{ contact->m_Uuid, position.x, position.y } : original;
}

inline std::optional<GAPS> OpenPairs( BOARD& board, NETINFO_ITEM& net, const ROUTE* approved = nullptr,
                                      const SELECTED_GAP_WITNESS* witness = nullptr )
{
    const auto graph = board.GetConnectivity();
    const auto* ratsnest = graph ? graph->GetRatsnestForNet( net.GetNetCode() ) : nullptr;
    if( !ratsnest || ratsnest->IsDirty() )
        return std::nullopt;
    GAPS result;
    for( const auto& edge : ratsnest->GetUnsortedEdges() )
    {
        std::array<GAP_END, 2> ends;
        size_t i = 0;
        for( const auto& anchor : { edge.GetSourceNode(), edge.GetTargetNode() } )
        {
            if( !anchor || !anchor->Valid() || anchor->Dirty() )
                return std::nullopt;
            auto end = GapEnd( board, net, anchor->Parent(), anchor->Pos(), approved, witness );
            if( !end )
                return std::nullopt;
            ends[i++] = *end;
        }
        std::sort( ends.begin(), ends.end() );
        result.emplace( ends[0], ends[1] );
    }
    return result;
}

// Recheck a stock pad-pair finding against the live, unmodified ratsnest. Other ends may be
// tracks: count them in their actual physical group without converting a track's start to a pad.
inline std::optional<size_t> ReportedGapStart( BOARD& board, const REPORTED_PAD_PAIR& pair )
{
    const auto printable = []( const std::string& s, size_t limit ){
        return !s.empty() && s.size() <= limit && std::all_of( s.begin(), s.end(),
                []( unsigned char c ){ return c >= 33 && c <= 126; } );
    };
    if( !printable( pair.net, 96 ) || pair.pads[0].id == pair.pads[1].id
        || std::any_of( pair.bounds.begin(), pair.bounds.end(), []( int n ){ return n < -900000000 || n > 900000000; } )
        || !board.GetEnabledLayers().test( F_Cu ) || board.Footprints().size() > 64 )
        return std::nullopt;
    auto* net = board.FindNet( wxString::FromUTF8( pair.net ) );
    if( !net || net->GetNetCode() <= 0 || net->GetNetname().ToStdString( wxConvUTF8 ) != pair.net )
        return std::nullopt;
    std::array<GAP_END, 2> ends;
    for( size_t i = 0; i < ends.size(); ++i )
    {
        const auto& expected = pair.pads[i];
        if( expected.id.size() != 36 || !printable( expected.reference, 64 ) || !printable( expected.number, 32 ) )
            return std::nullopt;
        const auto ref = wxString::FromUTF8( expected.reference ), number = wxString::FromUTF8( expected.number );
        FOOTPRINT* owner = nullptr;
        PAD* pad = nullptr;
        for( FOOTPRINT* fp : board.Footprints() )
        {
            if( fp->GetReference().CmpNoCase( ref ) != 0 ) continue;
            if( owner || fp->GetReference() != ref ) return std::nullopt;
            owner = fp;
            for( PAD* child : fp->Pads() )
            {
                if( child->GetNumber().CmpNoCase( number ) != 0 ) continue;
                if( pad || child->GetNumber() != number ) return std::nullopt;
                pad = child;
            }
        }
        if( !pad || pad->m_Uuid == niluuid || pad->m_Uuid.AsStdString() != expected.id
            || pad->GetParentFootprint() != owner || owner->GetBoard() != &board || pad->GetNet() != net
            || pad->IsLocked() || owner->IsLocked() || pad->GetParentGroup() || owner->GetParentGroup()
            || pad->GetEditFlags() || owner->GetEditFlags()
            || ( pad->GetAttribute() != PAD_ATTRIB::SMD && pad->GetAttribute() != PAD_ATTRIB::PTH )
            || !ActiveOuterContact( board, *pad, F_Cu ) || !pad->FlashLayer( F_Cu ) )
            return std::nullopt;
        const auto copper = pad->GetLayerSet() & LSET::AllCuMask();
        const auto enabled = board.GetEnabledLayers() & LSET::AllCuMask();
        if( pad->GetAttribute() == PAD_ATTRIB::SMD ? copper.count() != 1 : ( copper & enabled ) != enabled )
            return std::nullopt;
        const VECTOR2I xy = pad->GetPosition();
        ends[i] = { pad->m_Uuid, xy.x, xy.y };
    }
    const auto& [idA, xA, yA] = ends[0];
    const auto& [idB, xB, yB] = ends[1];
    if( ( xA == xB && yA == yB ) || pair.bounds != std::array<int, 4>{
            std::min( xA, xB ), std::min( yA, yB ), std::max( xA, xB ), std::max( yA, yB ) } )
        return std::nullopt;
    try
    {
        const auto groups = PhysicalPartition( board, 64 );
        const auto wires = OpenPairs( board, *net );
        const auto exact = std::minmax( ends[0], ends[1] );
        if( !wires || wires->count( { exact.first, exact.second } ) != 1 )
            return std::nullopt;
        const auto& first = groups.terminals.at( pair.pads[0].id );
        const auto& second = groups.terminals.at( pair.pads[1].id );
        std::array<size_t, 2> degree{};
        for( const auto& [a, b] : *wires )
        {
            const auto& from = groups.terminals.at( std::get<0>( a ).AsStdString() );
            const auto& to = groups.terminals.at( std::get<0>( b ).AsStdString() );
            if( from == to ) return std::nullopt;
            degree[0] += from == first || to == first;
            degree[1] += from == second || to == second;
        }
        if( ( degree[0] == 1 ) != ( degree[1] == 1 ) )
            return degree[0] == 1 ? 0 : 1;
    }
    catch( const CAPTURE_REFUSAL& ) {}
    catch( const std::out_of_range& ) {} // An unregistered native endpoint has no verified group.
    return std::nullopt;
}

inline std::optional<GAPS> RemainingPairs( BOARD& board, NETINFO_ITEM& net, const ROUTE& route )
{
    auto remaining = OpenPairs( board, net );
    if( !remaining || remaining->empty() || !route.IsAdditiveCopper() )
        return std::nullopt;
    if( remaining->size() == 1 )
        return GAPS{};

    // With several airwires, only a selected pad incident on exactly one pair identifies the task.
    const KIID selected( route.selection );
    auto chosen = remaining->end();
    for( auto it = remaining->begin(); it != remaining->end(); ++it )
    {
        if( std::get<0>( it->first ) != selected && std::get<0>( it->second ) != selected )
            continue;
        if( chosen != remaining->end() )
            return std::nullopt;
        chosen = it;
    }
    if( chosen == remaining->end() )
        return std::nullopt;
    std::array<std::array<int, 2>, 2> pads;
    size_t i = 0;
    for( const auto& end : { chosen->first, chosen->second } )
    {
        auto* pad = dynamic_cast<PAD*>( board.GetCachedItemById( std::get<0>( end ) ) );
        if( !pad || pad->GetNet() != &net )
            return std::nullopt;
        pads[i++] = { pad->GetPosition().x, pad->GetPosition().y };
    }
    std::array<std::array<int, 2>, 2> path{ route.segments.front().start, route.segments.back().end };
    std::sort( pads.begin(), pads.end() );
    std::sort( path.begin(), path.end() );
    if( pads != path )
        return std::nullopt;
    remaining->erase( chosen );
    return remaining;
}
}

inline FOOTPRINT* IndexedPadPropertiesOwner( const BOARD& board, PAD& pad,
                                            const std::string& padId, const std::string& footprintId )
{
    auto* owner = dynamic_cast<FOOTPRINT*>( pad.GetParent() );
    if( !owner || padId != pad.m_Uuid.AsStdString() || footprintId != owner->m_Uuid.AsStdString()
        || pad.IsLocked() || owner->IsLocked() || pad.GetParentGroup() || owner->GetParentGroup()
        || pad.GetEditFlags() || owner->GetEditFlags() || pad.GetNumber().empty() || owner->GetReference().empty() )
        return nullptr;
    const auto& index = board.GetItemByIdCache();
    const auto entry = index.find( pad.m_Uuid );
    // A displaced Undo entry may support a read. Never use it to open an edit dialog.
    if( entry == index.end() || entry->second != &pad || !ReadablePcbPad( board, pad, true )
        || !FootprintIndexMatches( board, *owner ) )
        return nullptr;
    return owner;
}

inline bool SelectedPadFootprintProperties( PCB_EDIT_FRAME& frame, const wxString& document,
                                           const std::string& padId, const std::string& footprintId, bool open )
{
    if( !wxIsMainThread() || frame.IsBeingDeleted() || document.empty() )
        return false;
    auto* board = frame.GetBoard();
    auto* tools = frame.GetToolManager();
    auto* selector = tools ? tools->GetTool<PCB_SELECTION_TOOL>() : nullptr;
    if( !board || !selector || tools->GetModel() != board || !frame.GetCanvas() || !frame.GetCanvas()->GetView()
        || frame.Prj().AbsolutePath( board->GetFileName() ) != document || !frame.CanAcceptApiCommands()
        || selector->GetEnteredGroup() || !selector->GetFilter().pads || !selector->GetFilter().footprints
        || !board->IsElementVisible( LAYER_PADS ) )
        return false;
    const auto& selection = selector->GetSelection();
    if( selection.Size() != 1 || selection.IsHover() )
        return false;
    auto* pad = dynamic_cast<PAD*>( selection.Front() );
    FOOTPRINT* owner = pad ? IndexedPadPropertiesOwner( *board, *pad, padId, footprintId ) : nullptr;
    if( !owner || !selector->Selectable( pad ) || !selector->Selectable( owner ) )
        return false;
    if( open )
    {
        wxWeakRef<PCB_EDIT_FRAME> alive( &frame );
        frame.ShowFootprintPropertiesDialog( owner );
        // Match KiCad's Properties tool notification, without reusing either item after the modal.
        if( alive && !alive->IsBeingDeleted() && alive->GetBoard() == board && alive->GetToolManager() == tools )
            tools->ProcessEvent( EVENTS::SelectedItemsModified );
    }
    return true;
}

// Locate the mandatory Value by both its indexed UUID and its role on this exact
// live footprint. The const role lookup cannot create a missing mandatory field.
inline PCB_FIELD* ResistorValueField( BOARD& board, const PCB_VALUE_CHANGE& change, const std::string& literal )
{
    auto* field = dynamic_cast<PCB_FIELD*>( board.GetCachedItemById( KIID( change.fieldId ) ) );
    auto* owner = field ? field->GetParentFootprint() : nullptr;
    if( !owner || owner->GetParent() != &board || owner->m_Uuid.AsStdString() != change.footprintId
        || !FootprintIndexMatches( board, *owner ) || field->m_Uuid.AsStdString() != change.fieldId
        || static_cast<const FOOTPRINT&>( *owner ).GetField( FIELD_T::VALUE ) != field
        || !field->IsValue() || !field->IsMandatory() || !field->IsVisible() || field->GetLayer() != F_Fab
        || field->GetParentGroup() || field->IsLocked() || field->GetEditFlags()
        || field->GetText() != wxString::FromUTF8( literal ) || field->GetShownText( false ) != wxString::FromUTF8( literal )
        || owner->GetValue() != field->GetText()
        || owner->GetReference() != wxString::FromUTF8( change.reference )
        || owner->GetFPIDAsString() != wxString::FromUTF8( change.footprint )
        || owner->GetPath().AsString() != wxString::FromUTF8( change.symbolPath ) || owner->GetLayer() != F_Cu
        || owner->GetAttributes() != FP_SMD || owner->IsNetTie() || owner->GetPrivateLayers().any()
        || owner->IsLocked() || owner->GetParentGroup() || owner->GetEditFlags() || !owner->GetVariants().empty()
        || !board.GetCurrentVariant().empty() || !board.GetVariantNames().empty() || owner->Pads().size() != 2 )
        return nullptr;
    std::set<std::string> contacts;
    for( const PAD* pad : owner->Pads() )
    {
        if( !pad || pad->GetParent() != owner || pad->GetParentGroup() || pad->IsLocked() || pad->GetEditFlags()
            || pad->GetAttribute() != PAD_ATTRIB::SMD || !pad->IsOnLayer( F_Cu ) || pad->Padstack().Mode() != PADSTACK::MODE::NORMAL
            || pad->GetPinType() != wxS( "passive" ) || !pad->GetPinFunction().empty()
            || !pad->GetNet() || pad->GetNetCode() <= 0 || board.FindNet( pad->GetNetCode() ) != pad->GetNet()
            || !ReadablePcbPad( board, *pad, true ) )
            return nullptr;
        const auto number = pad->GetNumber().ToStdString( wxConvUTF8 );
        if( ( number != "1" && number != "2" ) || !contacts.insert( number ).second ) return nullptr;
        const auto& expected = change.pins[number == "1" ? 0 : 1];
        if( expected.number != number || pad->m_Uuid.AsStdString() != expected.id
            || pad->GetNetname() != wxString::FromUTF8( expected.net ) )
            return nullptr;
    }
    size_t fields = 0;
    const auto countId = [&]( const BOARD_ITEM* item ){ if( item && item->m_Uuid == field->m_Uuid ) ++fields; };
    countId( &board );
    for( const auto* net : board.GetNetInfo() ) countId( net );
    board.RunOnChildren( countId, RECURSE_MODE::RECURSE );
    return fields == 1 ? field : nullptr;
}

inline bool ShowResistorValue( PCB_EDIT_FRAME& frame, const wxString& document, const PCB_VALUE_CHANGE& change,
                               bool reveal, const std::function<bool()>& current )
{
    if( !wxIsMainThread() || frame.IsBeingDeleted() ) return false;
    auto* board = frame.GetBoard();
    auto* controls = frame.GetAppearancePanel();
    auto* canvas = frame.GetCanvas();
    auto* view = canvas ? canvas->GetView() : nullptr;
    auto* tools = frame.GetToolManager();
    auto* selector = tools ? tools->GetTool<PCB_SELECTION_TOOL>() : nullptr;
    if( !board || !controls || !view || !selector ) return false;
    wxWeakRef<PCB_EDIT_FRAME> alive( &frame );
    const auto same = [&]{
        return alive && !frame.IsBeingDeleted() && frame.GetBoard() == board && frame.GetCanvas() == canvas
               && canvas->GetView() == view && frame.GetAppearancePanel() == controls && frame.GetToolManager() == tools
               && tools->GetTool<PCB_SELECTION_TOOL>() == selector
               && document.ToStdString( wxConvUTF8 ) + "@" + std::to_string( reinterpret_cast<std::uintptr_t>( board ) ) == change.instance;
    };
    const auto eligible = [&]( bool visible ){
        if( !same() || !SelectedPadFootprintProperties( frame, document, change.padId, change.footprintId, false )
            || !LoadedPcbRoutePolicyMatches( frame ) || !selector->GetFilter().text || !board->IsLayerEnabled( F_Fab )
            || board->IsLayerVisible( F_Fab ) != visible || view->IsLayerVisible( F_Fab ) != visible
            || !view->GetPainter() || !view->GetPainter()->GetSettings() || view->GetPainter()->GetSettings()->GetHighContrast() )
            return false;
        for( auto layer : { LAYER_FOOTPRINTS_FR, LAYER_FP_VALUES, LAYER_FP_TEXT } )
            if( !board->IsElementVisible( layer ) || !view->IsLayerVisible( layer ) ) return false;
        const auto* field = ResistorValueField( *board, change, change.oldValue );
        if( !field || !view->HasItem( field ) || !view->IsVisible( field ) ) return false;
        const auto box = field->ViewBBox();
        if( !view->GetViewport().Contains( BOX2D( VECTOR2D( box.GetOrigin() ), VECTOR2D( box.GetSize() ) ) ) ) return false;
        return !visible || ( selector->Selectable( field, true ) && field->ViewGetLOD( F_Fab, view ) < view->GetScale() );
    };
    if( reveal && eligible( true ) ) return current && current() && eligible( true );
    if( !eligible( false ) ) return false;
    if( !reveal ) return true;
    if( !current || !current() || !eligible( false ) ) return false;

    auto shown = board->GetVisibleLayers();
    shown.set( F_Fab );
    const auto objects = board->GetVisibleElements();
    const auto active = frame.GetActiveLayer();
    const auto pad = selector->GetSelection().Front();
    const auto center = view->GetCenter();
    const auto scale = view->GetScale();
    const int undo = frame.GetUndoCommandCount(), redo = frame.GetRedoCommandCount();
    const auto undoName = frame.GetUndoActionDescription(), redoName = frame.GetRedoActionDescription();
    const bool dirty = frame.IsContentModified();
    try
    {
        controls->SetLayerVisible( F_Fab, true );
        canvas->Refresh();
        if( eligible( true ) && board->GetVisibleLayers() == shown && board->GetVisibleElements() == objects
            && frame.GetActiveLayer() == active && selector->GetSelection().Front() == pad
            && view->GetCenter() == center && view->GetScale() == scale && frame.IsContentModified() == dirty
            && frame.GetUndoCommandCount() == undo && frame.GetRedoCommandCount() == redo
            && frame.GetUndoActionDescription() == undoName && frame.GetRedoActionDescription() == redoName && current() )
            return true;
    }
    catch( const std::exception& ) {}
    // Roll back only this operation's bit in the same view. The operator's selection,
    // other visibility choices and editor history belong to KiCad.
    if( same() && board->GetVisibleLayers() == shown )
    {
        controls->SetLayerVisible( F_Fab, false );
        canvas->Refresh();
    }
    return false;
}

inline APPLY_RESULT CheckedResistorValue( PCB_EDIT_FRAME& frame, const wxString& document, const PCB_VALUE_CHANGE& change,
                                         const CHECKED_PCB* checked, bool apply, const std::function<bool()>& proofCurrent )
{
    using namespace PCB_ROUTE_DETAIL;
    if( !wxIsMainThread() || frame.IsBeingDeleted() || !frame.GetBoard() ) return APPLY_RESULT::REFUSED;
    auto* board = frame.GetBoard();
    const auto sameFrame = [&]{
        return !frame.IsBeingDeleted() && frame.GetBoard() == board
               && document.ToStdString( wxConvUTF8 ) + "@" + std::to_string( reinterpret_cast<std::uintptr_t>( board ) ) == change.instance
               && frame.Prj().AbsolutePath( board->GetFileName() ) == document;
    };
    const auto selected = [&]( const std::string& literal ) -> PCB_FIELD* {
        if( !sameFrame() || !SelectedPadFootprintProperties( frame, document, change.padId, change.footprintId, false )
            || !LoadedPcbRoutePolicyMatches( frame ) ) return nullptr;
        auto* field = ResistorValueField( *board, change, literal );
        auto* selector = frame.GetToolManager()->GetTool<PCB_SELECTION_TOOL>();
        return field && selector->GetFilter().text && board->IsLayerVisible( F_Fab )
               && selector->Selectable( field, true ) ? field : nullptr;
    };
    // Plain comparison only tests UI eligibility. A checked preview must additionally
    // reproduce the entire independent candidate by making this one change on a detached board.
    std::string expected;
    PCB_FIELD* field = nullptr;
    try
    {
        field = selected( change.oldValue );
        if( !field ) return APPLY_RESULT::REFUSED;
        if( !checked ) return apply ? APPLY_RESULT::REFUSED : APPLY_RESULT::VERIFIED;
        if( PcbProjectDigests( document ).dump() != change.saved || !DigestMatches( checked->before, change.sourceHash )
            || SerializePcb( *board ) != checked->before ) return APPLY_RESULT::REFUSED;
        auto before = ReadBoard( checked->before ), after = ReadBoard( checked->after );
        auto* detached = ResistorValueField( *before, change, change.oldValue );
        if( !detached || !ResistorValueField( *after, change, change.newValue )
            || !SameDetachedPcb( SerializePcb( *before ), checked->before ) ) return APPLY_RESULT::REFUSED;
        if( checked->verifyValuePartition )
        {
            // Two stock DRC runs can choose different contacts on one island. Bind each
            // original pad and copper member to its physical terminals on both untouched boards.
            if( !before->BuildConnectivity() || !after->BuildConnectivity()
                || PhysicalPartition( *before, 64 ) != PhysicalPartition( *after, 64 )
                || !SameDetachedPcb( SerializePcb( *before ), checked->before )
                || !SameDetachedPcb( SerializePcb( *after ), checked->after ) ) return APPLY_RESULT::REFUSED;
        }
        detached->SetText( wxString::FromUTF8( change.newValue ) );
        expected = SerializePcb( *before );
        if( SameDetachedPcb( expected, checked->before ) || !SameDetachedPcb( expected, checked->after )
            || !SameDetachedPcb( expected, SerializePcb( *after ) )
            || !before->BuildConnectivity() || !SameDetachedPcb( expected, SerializePcb( *before ) ) )
            return APPLY_RESULT::REFUSED;
        if( !apply ) return APPLY_RESULT::VERIFIED;
        if( !proofCurrent || !proofCurrent() || selected( change.oldValue ) != field
            || PcbProjectDigests( document ).dump() != change.saved || SerializePcb( *board ) != checked->before )
            return APPLY_RESULT::REFUSED;
    }
    catch( ... ) { return APPLY_RESULT::REFUSED; }

    auto* owner = field->GetParentFootprint();
    auto* selector = frame.GetToolManager()->GetTool<PCB_SELECTION_TOOL>();
    auto& selection = selector->GetSelection();
    const auto point = selection.HasReferencePoint() ? std::optional( selection.GetReferencePoint() ) : std::nullopt;
    const int undo = frame.GetUndoCommandCount(), redo = frame.GetRedoCommandCount();
    const auto undoName = frame.GetUndoActionDescription(), redoName = frame.GetRedoActionDescription();
    const bool dirty = frame.IsContentModified();
    const wxString label = wxS( "Copperpath PCB component value" );
    BOARD_COMMIT transaction( &frame );
    bool publishing = false;
    try
    {
        auto image = ExactPcbUndoImage( *board, *owner );
        if( !image ) return APPLY_RESULT::REFUSED;
        transaction.Modified( owner, image.get() );
        image.release();
        field->SetText( wxString::FromUTF8( change.newValue ) );
        if( selected( change.newValue ) == field && SameDetachedPcb( SerializePcb( *board ), expected )
            && PcbProjectDigests( document ).dump() == change.saved && proofCurrent() )
        {
            publishing = true;
            transaction.Push( label );
            const int cap = frame.GetMaxUndoItems();
            return sameFrame() && ResistorValueField( *board, change, change.newValue ) == field
                    && SameDetachedPcb( SerializePcb( *board ), expected )
                    && frame.GetUndoCommandCount() == ( cap > 0 && undo >= cap ? cap : undo + 1 )
                    && frame.GetRedoCommandCount() == 0 && frame.GetUndoActionDescription() == label
                    ? APPLY_RESULT::VERIFIED : APPLY_RESULT::UNCERTAIN;
        }
    }
    catch( ... ) { if( publishing ) return APPLY_RESULT::UNCERTAIN; }
    try
    {
        // Revert swaps the owner's children. Release the old selected pad before the
        // image can be reclaimed, then reselect only the exact restored attachment.
        selector->ClearSelection( true );
        transaction.Revert();
        if( !sameFrame() || SerializePcb( *board ) != checked->before || !ResistorValueField( *board, change, change.oldValue ) )
            return APPLY_RESULT::UNCERTAIN;
        auto* restored = dynamic_cast<PAD*>( board->GetCachedItemById( KIID( change.padId ) ) );
        if( restored && selection.Empty() && IndexedPadPropertiesOwner( *board, *restored, change.padId, change.footprintId )
            && selector->Selectable( restored ) ) selector->AddItemToSel( restored );
        if( point && selection.Size() == 1 && selection.Front() == restored ) selection.SetReferencePoint( *point );
        return selected( change.oldValue ) && frame.IsContentModified() == dirty
                && frame.GetUndoCommandCount() == undo && frame.GetRedoCommandCount() == redo
                && frame.GetUndoActionDescription() == undoName && frame.GetRedoActionDescription() == redoName
                ? APPLY_RESULT::REFUSED : APPLY_RESULT::UNCERTAIN;
    }
    catch( ... ) { return APPLY_RESULT::UNCERTAIN; }
}

// Keep destinations for a measured passive separate from explicitly named
// mismatches. SnapshotPad still checks exact identity and uniqueness.
inline bool PadLookupAllowed( bool snapshot, const wxString& reference, const wxString& number,
                              const std::string& expected, const std::string& liveQuestion = {} )
{
    if( !liveQuestion.empty() )
    {
        // A board/sheet comparison can navigate only to the named pad with
        // its exact live UUID, using the same address grammar as the composer.
        if( !snapshot && CanonicalPcbId( expected ) &&
            PadComparisonDraft( {}, reference.ToStdString( wxConvUTF8 ), number.ToStdString( wxConvUTF8 ) )
                    == liveQuestion )
            return true;
        std::string requested;
        return !snapshot && CanonicalPcbId( expected )
               && RequestedContactPins( liveQuestion, requested ).contains( number.ToStdString( wxConvUTF8 ) )
               && !reference.CmpNoCase( wxString::FromUTF8( requested ) );
    }
    if( snapshot || expected.empty() ) return true;
    return number == "1" && CanonicalPcbId( expected )
           && std::regex_match( reference.ToStdString( wxConvUTF8 ), std::regex( "[RC][1-9][0-9]{0,5}" ) );
}

// Only ShowSupplyPad sends a first-review or power-review receipt here.
// A raw address, template or comparison question is not a direct power review.
inline bool DirectSupplyPad( bool reader, bool detached, const wxString& reference, const wxString& number,
                             const std::string& expected, const std::string& question )
{
    return reader && !detached && ( question == PCB_FIRST_REVIEW || question == PCB_POWER_REVIEW )
           && CanonicalPcbId( expected )
           && std::regex_match( reference.ToStdString( wxConvUTF8 ), std::regex( "[A-Z]{1,6}[0-9]{1,6}" ) )
           && std::regex_match( number.ToStdString( wxConvUTF8 ), std::regex( "[1-9][0-9]{0,4}" ) );
}

inline wxString FindSnapshotPad( PCB_EDIT_FRAME& frame, const wxString& document,
                                 const wxString& reference, const wxString& number, const std::string& expected,
                                 const std::string& liveQuestion )
{
    const bool snapshot = wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr );
    const bool layoutOnly = wxGetEnv( wxS( "COPPERPATH_NATIVE_LAYOUT_ONLY" ), nullptr );
    const wxString unavailable = wxS( "Finish the current tool and return to the board opened in Copperpath." );
    const bool netReader = wxGetEnv( wxS( "COPPERPATH_NATIVE_NET_READER" ), nullptr );
    const bool supply = DirectSupplyPad( netReader, snapshot || layoutOnly, reference, number, expected, liveQuestion );
    if( !wxIsMainThread() || frame.IsBeingDeleted() || document.empty() || !IsPcbReferenceTask() )
        return unavailable;
    if( supply )
    {
        if( frame.IsContentModified() || wxGetEnv( wxS( "COPPERPATH_NATIVE_FOOTPRINT_PACKAGE_SHA256" ), nullptr ) )
            return wxS( "The saved supply review no longer matches. Keep your edits and review a saved copy." );
    }
    else if( ( !liveQuestion.empty() && netReader )
             || !PadLookupAllowed( snapshot || layoutOnly, reference, number, expected, liveQuestion ) )
        return wxS( "This pad needs a fresh review. Select it directly or ask again." );
    auto* board = frame.GetBoard();
    auto* tools = frame.GetToolManager();
    auto* selector = tools ? tools->GetTool<PCB_SELECTION_TOOL>() : nullptr;
    auto* canvas = frame.GetCanvas();
    const auto current = [&]{
        return !frame.IsBeingDeleted() && board && selector && canvas && frame.GetBoard() == board
               && frame.GetToolManager() == tools && tools->GetModel() == board
               && tools->GetTool<PCB_SELECTION_TOOL>() == selector && frame.GetCanvas() == canvas
               && canvas->GetView() && frame.Prj().AbsolutePath( board->GetFileName() ) == document
               && frame.CanAcceptApiCommands() && !selector->GetEnteredGroup()
               // SelectedEvent may activate KiCad's passive point editor. Only a
               // single idle pad qualifies, never a drag, router or group edit.
               && ( !tools->GetCurrentTool() || tools->GetCurrentTool() == selector
                    || ( tools->GetCurrentTool() == tools->GetTool<PCB_POINT_EDITOR>()
                         && selector->GetSelection().Size() == 1
                         && selector->GetSelection().Front()
                         && selector->GetSelection().Front()->Type() == PCB_PAD_T
                         && !selector->GetSelection().Front()->GetEditFlags() ) );
    };
    if( !current() ) return unavailable;
    const auto& selected = selector->GetSelection();
    if( selected.IsHover() || selected.Size() > 1 )
        return wxS( "Clear the current selection before finding one pad." );
    wxString error;
    PAD* pad = SnapshotPad( *board, reference, number, error, expected,
                            InspectionPadScan( netReader, snapshot || layoutOnly, !expected.empty() ) );
    if( !pad ) return error;
    auto* owner = pad->GetParentFootprint();
    if( !owner || owner->GetParentGroup() || pad->GetParentGroup() || owner->GetEditFlags() || pad->GetEditFlags() )
        return wxS( "Select this grouped or busy pad directly in KiCad." );
    // As in PCB_SELECTION_TOOL::itemPassesFilter, a single pad may be inspected
    // on a locked footprint. Never unlock it or switch layers for this lookup.
    if( !selector->GetFilter().pads || !board->IsElementVisible( LAYER_PADS ) || !selector->Selectable( pad ) )
        return wxS( "Check pad visibility and selection filters, then select the pad in KiCad." );
    const auto* net = pad->GetNet();
    if( !net || pad->GetNetCode() <= 0 || board->FindNet( pad->GetNetCode() ) != net || net->GetNetname().empty() )
        return wxS( "This lookup needs a pad with an assigned net. Select the pad on the board." );
    const KIID id = pad->m_Uuid;
    if( selected.Empty() || selected.Front() != pad )
    {
        selector->ClearSelection( true );
        selector->AddItemToSel( pad );
    }
    if( !current() || board->GetCachedItemById( id ) != pad || selected.IsHover()
        || selected.Size() != 1 || selected.Front() != pad )
        return wxS( "Selection changed. Check the highlighted item before continuing." );
    return {};
}

inline std::optional<size_t> FindReportedGapStart( PCB_EDIT_FRAME& frame, const wxString& document,
        const REPORTED_PAD_PAIR& pair, std::optional<size_t> requested )
{
    using namespace PCB_ROUTE_DETAIL;
    if( !wxIsMainThread() || frame.IsBeingDeleted() ) return std::nullopt;
    auto* board = frame.GetBoard();
    auto* tools = frame.GetToolManager();
    auto* selector = tools ? tools->GetTool<PCB_SELECTION_TOOL>() : nullptr;
    auto* canvas = frame.GetCanvas();
    auto* view = canvas ? canvas->GetView() : nullptr;
    const auto current = [&]{
        return !frame.IsBeingDeleted() && board && selector && view && frame.GetBoard() == board
               && frame.GetToolManager() == tools && tools->GetModel() == board
               && tools->GetTool<PCB_SELECTION_TOOL>() == selector && frame.GetCanvas() == canvas
               && canvas->GetView() == view && frame.Prj().AbsolutePath( board->GetFileName() ) == document
               && frame.CanAcceptApiCommands() && !selector->GetEnteredGroup();
    };
    if( !current() || ( tools->GetCurrentTool() && tools->GetCurrentTool() != selector )
        || selector->GetSelection().IsHover() || selector->GetSelection().Size() > 64 )
        return std::nullopt;
    const auto start = ReportedGapStart( *board, pair );
    if( !start || ( requested && requested != start ) ) return std::nullopt;
    const KIID padId( pair.pads[*start].id );
    auto* pad = dynamic_cast<PAD*>( board->GetCachedItemById( padId ) );
    const auto selectable = [&]{
        return pad && board->GetCachedItemById( padId ) == pad && selector->GetFilter().pads
               && board->IsLayerVisible( F_Cu ) && view->IsLayerVisible( F_Cu )
               && board->IsElementVisible( LAYER_PADS ) && selector->Selectable( pad );
    };
    if( !selectable() ) return std::nullopt;
    if( !requested ) return start;   // Merely showing the offer never selects or switches layers.

    const auto oldLayer = frame.GetActiveLayer();
    const auto& selection = selector->GetSelection();
    EDA_ITEMS previous( selection.begin(), selection.end() );
    std::vector<KIID> ids;
    for( auto* item : previous )
    {
        auto* old = dynamic_cast<BOARD_ITEM*>( item );
        if( !old || old->GetBoard() != board || board->GetCachedItemById( old->m_Uuid ) != old ) return std::nullopt;
        ids.push_back( old->m_Uuid );
    }
    const auto previousStillIndexed = [&]{
        for( size_t i = 0; i < ids.size(); ++i )
            if( board->GetCachedItemById( ids[i] ) != previous[i] ) return false;
        return true;
    };
    const auto onlyPad = [&]{ return selection.Size() == 1 && !selection.IsHover() && selection.Front() == pad; };
    const auto picked = [&]{
        return current() && frame.GetActiveLayer() == F_Cu && board->GetCachedItemById( padId ) == pad && onlyPad();
    };
    const auto reference = selection.HasReferencePoint() ? std::optional( selection.GetReferencePoint() ) : std::nullopt;
    wxWeakRef<wxWindow> previousFocus( wxWindow::FindFocus() );
    bool replacing = false;
    try
    {
        frame.SwitchLayer( F_Cu );
        if( current() && frame.GetActiveLayer() == F_Cu && selectable() && previousStillIndexed()
            && selection.Size() == previous.size()
            && std::all_of( previous.begin(), previous.end(), [&]( EDA_ITEM* item ){ return selection.Contains( item ); } )
            && ReportedGapStart( *board, pair ) == start )
        {
            if( !onlyPad() )
            {
                replacing = true;
                selector->ClearSelection( true );
                selector->AddItemToSel( pad );  // Normal selection event, leaving the framed viewport in place.
            }
            if( picked() )
            {
                canvas->SetFocus();
                if( picked() ) return start;
            }
        }
    }
    catch( const std::exception& ) {}

    // Restore only in the same editor and only while our temporary selection/layer still owns the view.
    if( current() && frame.GetActiveLayer() == F_Cu && ( !replacing || selection.Empty() || onlyPad() ) )
    {
        frame.SwitchLayer( oldLayer );
        if( replacing && current() && previousStillIndexed() && ( selection.Empty() || onlyPad() ) )
        {
            selector->ClearSelection( !previous.empty() );
            if( !previous.empty() ) selector->AddItemsToSel( &previous );
            if( current() && reference ) selector->GetSelection().SetReferencePoint( *reference );
        }
        if( current() && previousFocus ) previousFocus->SetFocus();
    }
    return std::nullopt;
}

// An existing pad-to-via escape exposes only that pad on the opposite face.
// KiCad must agree on physical membership independently of assigned net names.
struct VIA_LANDING
{
    ROUTE::POINT_IU via, pad;
    std::string layer;
};

inline std::optional<VIA_LANDING> ExistingViaLanding( BOARD& board, const std::string& name,
                                                      const std::vector<std::vector<std::string>>& groups,
                                                      const PCB_ROUTE_DETAIL::COPPER_PARTITION* checked = nullptr )
{
    if( groups.size() != 2 || groups[0].size() != 1 || groups[1].size() != 1 ) return {};
    const PCB_VIA* via = nullptr;
    PCB_TRACK* trace = nullptr;
    for( auto* item : board.Tracks() )
    {
        if( item->GetNetname().ToStdString( wxConvUTF8 ) != name ) continue;
        if( item->Type() == PCB_VIA_T && !via )
            via = static_cast<const PCB_VIA*>( item );
        else if( item->Type() == PCB_TRACE_T && !trace )
            trace = item;
        else
            return {};
    }
    if( !via || !trace || !PCB_ROUTE_DETAIL::BackViaContact( board, *via ) || via->IsLocked()
        || !via->IsOnLayer( F_Cu ) || !via->FlashLayer( F_Cu ) || via->GetNet() != trace->GetNet() )
        return {};
    const auto side = trace->GetLayer();
    if( side != F_Cu && side != B_Cu ) return {};
    const auto opposite = side == F_Cu ? B_Cu : F_Cu;
    const PAD* source = nullptr;
    const PAD* target = nullptr;
    for( const auto& part : groups )
    {
        const auto* pad = dynamic_cast<PAD*>( board.GetCachedItemById( KIID( part.front() ) ) );
        if( !pad || pad->GetNet() != via->GetNet() || pad->GetAttribute() != PAD_ATTRIB::SMD
            || pad->Padstack().Mode() != PADSTACK::MODE::NORMAL || !pad->GetParentFootprint()
            || pad->IsOnLayer( side ) == pad->IsOnLayer( opposite ) )
            return {};
        const auto face = pad->IsOnLayer( side ) ? side : opposite;
        if( pad->GetParentFootprint()->GetLayer() != face || !pad->FlashLayer( face )
            || pad->ShapePos( face ) != pad->GetPosition() || pad->GetPosition() == via->GetPosition() )
            return {};
        ( face == side ? source : target ) = pad;
    }
    if( !source || !target || source->GetPosition() == target->GetPosition() ) return {};
    const auto from = source->GetPosition(), hole = via->GetPosition(), to = target->GetPosition();
    if( !( ( trace->GetStart() == from && trace->GetEnd() == hole )
        || ( trace->GetStart() == hole && trace->GetEnd() == from ) ) ) return {};
    if( checked )
    {
        const std::vector<std::string> expected{ source->m_Uuid.AsStdString() };
        for( const auto& key : { via->m_Uuid.AsStdString(), trace->m_Uuid.AsStdString() } )
            if( !checked->terminals.contains( key ) || checked->terminals.at( key ) != expected ) return {};
        const auto pads = board.GetConnectivity()->GetConnectedPads( trace );
        if( pads.size() != 1 || *pads.begin() != source ) return {};
    }
    return VIA_LANDING{ { hole.x, hole.y }, { to.x, to.y }, opposite == F_Cu ? "F.Cu" : "B.Cu" };
}

struct VIA_ROUTE_PADS
{
    std::string net;
    ROUTE::POINT_IU front, other;
};

// This operation may bridge exactly one untouched pair. Resolve each terminal
// from its physical component, independently of selection and worker ordering.
inline std::optional<VIA_ROUTE_PADS> ThroughViaEnds( const BOARD& board, const PAD_GROUPS& groups, bool bridge,
                                                    const std::string& selected = {} )
{
    if( !PCB_ROUTE_DETAIL::ThroughViaStack( board ) || !PCB_ROUTE_DETAIL::TrackRuleAreas( board )
        || board.GetPads().size() + board.Tracks().size() > 64 ) return {};
    std::optional<VIA_ROUTE_PADS> ends;
    for( const auto& [name, parts] : groups )
    {
        if( !selected.empty() && name != selected ) continue;
        if( parts.size() == 1 ) continue;
        if( ends || parts.size() != 2 || parts[0].size() != 1 || parts[1].size() != 1 ) return {};
        for( const auto* trace : board.Tracks() )
            if( trace->GetNetname().ToStdString( wxConvUTF8 ) == name ) return {};
        const PAD* front = nullptr;
        const PAD* other = nullptr;
        for( const auto& part : parts )
        {
            const auto* pad = dynamic_cast<const PAD*>( board.GetCachedItemById( KIID( part.front() ) ) );
            if( !pad || pad->GetNetname().ToStdString( wxConvUTF8 ) != name || !pad->GetParentFootprint()
                || pad->GetAttribute() != PAD_ATTRIB::SMD || pad->Padstack().Mode() != PADSTACK::MODE::NORMAL
                || ( pad->GetLayerSet() & LSET::AllCuMask() ).count() != 1
                || pad->IsOnLayer( F_Cu ) == pad->IsOnLayer( B_Cu ) ) return {};
            const auto face = pad->IsOnLayer( F_Cu ) ? F_Cu : B_Cu;
            if( pad->GetParentFootprint()->GetLayer() != face || !pad->FlashLayer( face )
                || pad->ShapePos( face ) != pad->GetPosition() || !pad->HitTest( pad->GetPosition(), 0, face ) )
                return {};
            if( face == F_Cu && !front ) front = pad;
            else if( face == ( bridge ? F_Cu : B_Cu ) && !other ) other = pad;
            else return {};
        }
        if( !front || !other || front->GetPosition() == other->GetPosition() ) return {};
        const auto a = front->GetPosition(), b = other->GetPosition();
        ends = VIA_ROUTE_PADS{ name, { a.x, a.y }, { b.x, b.y } };
    }
    return ends;
}

// A separate option for the last gap on a partly routed board. Resolve the
// same physical endpoints on the live source and on the detached replay.
inline std::optional<VIA_ROUTE_PADS> TerminalViaEnds( const BOARD& board, const PAD_GROUPS& groups, int width )
{
    if( board.GetCopperLayerCount() != 2 || !PCB_ROUTE_DETAIL::ThroughViaStack( board )
        || !PCB_ROUTE_DETAIL::TrackRuleAreas( board ) || width <= 0
        || board.GetPads().size() + board.Tracks().size() > 64 ) return {};
    std::optional<VIA_ROUTE_PADS> ends;
    for( const auto& [name, parts] : groups )
    {
        if( parts.size() == 1 ) continue;
        if( ends || parts.size() != 2 ) return {};
        const auto& pair = parts[0].size() == 2 ? parts[0] : parts[1];
        const auto& single = parts[0].size() == 2 ? parts[1] : parts[0];
        if( pair.size() != 2 || single.size() != 1 ) return {};
        using POINT = ROUTE::POINT_IU;
        std::array<POINT,3> points{};
        for( int i = 0; i < 3; ++i )
        {
            const auto& id = i == 2 ? single[0] : pair[i];
            const auto* pad = dynamic_cast<const PAD*>( board.GetCachedItemById( KIID( id ) ) );
            if( !pad || pad->GetNetname().ToStdString( wxConvUTF8 ) != name || !pad->GetParentFootprint()
                || pad->GetParentFootprint()->GetLayer() != F_Cu || pad->Padstack().Mode() != PADSTACK::MODE::NORMAL
                || pad->GetAttribute() != ( i == 2 ? PAD_ATTRIB::PTH : PAD_ATTRIB::SMD )
                || !pad->IsOnLayer( F_Cu ) || pad->IsOnLayer( B_Cu ) != ( i == 2 ) ) return {};
            for( auto side : { F_Cu, B_Cu } )
                if( pad->IsOnLayer( side ) && ( !pad->FlashLayer( side ) || pad->ShapePos( side ) != pad->GetPosition()
                                              || !pad->HitTest( pad->GetPosition(), 0, side ) ) ) return {};
            points[i] = { pad->GetPosition().x, pad->GetPosition().y };
            for( int v : points[i] ) if( std::abs( std::int64_t( v ) ) > 900000000 ) return {};
        }
        std::map<POINT, std::set<POINT>> links;
        for( const auto* t : board.Tracks() )
        {
            if( t->GetNetname().ToStdString( wxConvUTF8 ) != name ) continue;
            if( t->Type() != PCB_TRACE_T || t->GetLayer() != F_Cu || t->GetWidth() != width ) return {};
            POINT a{ t->GetStart().x, t->GetStart().y }, b{ t->GetEnd().x, t->GetEnd().y };
            if( a == b || !links[a].insert( b ).second || !links[b].insert( a ).second ) return {};
        }
        if( links.contains( points[2] ) || links[points[0]].size() != 1 || links[points[1]].size() != 1 ) return {};
        auto point = points[0];
        std::set<POINT> seen;
        while( point != points[1] )
        {
            if( !seen.insert( point ).second ) return {};
            const auto& next = links.at( point );
            if( next.size() != ( point == points[0] ? 1u : 2u ) ) return {};
            point = seen.contains( *next.begin() ) ? *next.rbegin() : *next.begin();
        }
        if( seen.size()+1 != links.size() ) return {};
        const auto distance = [&]( int i ){
            auto dx = std::int64_t( points[i][0] ) - points[2][0];
            auto dy = std::int64_t( points[i][1] ) - points[2][1];
            return dx*dx + dy*dy;
        };
        if( distance( 0 ) == distance( 1 ) ) return {};
        ends = VIA_ROUTE_PADS{ name, points[distance( 0 ) < distance( 1 ) ? 0 : 1], points[2] };
    }
    return ends;
}

inline bool VerifyRouteContacts( const CHECKED_PCB&, const ROUTE&, PCB_EDIT_FRAME* );

// A staged snapshot is needed between insertion and BOARD_COMMIT::Push, when KiCad has
// not published its ratsnest yet. Apply separately compares the live partition after Push.
inline PCB_CAPTURE CaptureAutoRoute( PCB_EDIT_FRAME& frame, BOARD& board, PCB_SELECTION_TOOL& selector,
                                     const wxString& document, const std::string& request,
                                     const PAD_GROUPS* stagedGroups )
{
    using namespace PCB_ROUTE_DETAIL;
    const auto& selection = selector.GetSelection();
    Require( frame.CanAcceptApiCommands() && !selector.GetEnteredGroup()
             && ( !selection.Size() || !selection.IsHover() ) && selection.Size() <= 64,
             "Finish the current PCB operation and exit any group, then start Auto-route again." );
    wxFileName project( document );
    project.SetExt( wxS( "kicad_pro" ) );
    Require( frame.Prj().GetProjectFullName() == project.GetFullPath(),
             "Open the PCB with its matching saved KiCad project before Auto-route." );
    const bool planePreview = HasCopperPour( board );
    CheckRules( frame, true, request == PCB_AUTO_ROUTE || request == PCB_AUTO_ROUTE_OUTER );
    if( planePreview )
    {
        const auto& display = frame.GetDisplayOptions();
        Require( ThroughViaVisible( frame, board ) && board.IsElementVisible( LAYER_ZONES )
                 && frame.GetCanvas()->GetView()->IsLayerVisible( LAYER_ZONES )
                 && display.m_ZoneOpacity > 0 && display.m_ZoneDisplayMode == ZONE_DISPLAY_MODE::SHOW_FILLED,
                 "Show filled zones, all copper layers, tracks and vias before previewing a surface route." );
    }
    const bool back = request == PCB_AUTO_ROUTE_BACK;
    const bool bridge = IsBridgeRequest( request );
    const bool selectedVia = IsSelectedDrill( request );
    const bool terminal = request == PCB_AUTO_ROUTE_TERMINAL;
    const bool newVia = request == PCB_AUTO_ROUTE_VIA || bridge || selectedVia || terminal;
    Require( !terminal || ( !selection.Size() && board.GetCopperLayerCount() == 2 ),
             "Clear the selection on a two-layer board before routing the last plated connection." );
    const bool outer = IsOuterRouteRequest( request );
    if( outer )
        Require( board.GetEnabledLayers().test( B_Cu ) && board.IsLayerVisible( F_Cu ) && board.IsLayerVisible( B_Cu ),
                 "Show both F.Cu and B.Cu to review all proposed tracks." );
    Require( board.GetEnabledLayers().test( F_Cu ), "This board needs an enabled front copper layer." );
    if( back )
        Require( frame.GetActiveLayer() == B_Cu && board.GetEnabledLayers().test( B_Cu )
                 && board.IsLayerVisible( B_Cu ), "Activate and show B.Cu to preview a back route." );
    const bool selectedNet = SelectedAutoRoute( request );
    Require( !selectedNet || selection.Size() == 1, "Select one pad or straight track on the net you want to route." );
    std::set<std::string> ids;
    std::vector<std::string> nets;
    for( EDA_ITEM* item : selection )
    {
        auto* selected = dynamic_cast<BOARD_ITEM*>( item );
        Require( selected && selected->GetBoard() == &board && selected->m_Uuid != niluuid
                 && board.GetCachedItemById( selected->m_Uuid ) == selected
                 && ids.insert( selected->m_Uuid.AsStdString() ).second,
                 "KiCad could not verify the current selection. Clear it and select the intended parts again." );
        if( selectedNet )
        {
            auto* copper = dynamic_cast<BOARD_CONNECTED_ITEM*>( selected );
            Require( copper && ( copper->Type() == PCB_PAD_T || copper->Type() == PCB_TRACE_T )
                     && copper->GetNetCode() > 0 && copper->GetNet() && !copper->GetNetname().empty()
                     && board.FindNet( copper->GetNetCode() ) == copper->GetNet(),
                     "Select a pad or a straight track belonging to one named net." );
            if( selectedVia )
                Require( copper->Type() == PCB_PAD_T, "Select a pad on the net to connect with new vias." );
            if( back )
            {
                Require( copper->Type() == PCB_PAD_T, "Select a back surface pad or plated through-hole pad on B.Cu." );
                const auto* pad = static_cast<const PAD*>( copper );
                Require( pad->IsOnLayer( B_Cu ) && pad->FlashLayer( B_Cu ),
                         "Select a pad with copper on B.Cu." );
            }
            nets.push_back( copper->GetNetname().ToStdString( wxConvUTF8 ) );
        }
    }
    const auto live = SerializePcb( board );
    Require( !live.empty() && live.size() <= 512 * 1024, "Auto-route supports PCB captures up to 512 KiB." );
    const auto saved = PcbProjectDigests( document );
    wxFileName rules( document );
    rules.SetExt( wxS( "kicad_dru" ) );
    Require( !saved.contains( rules.GetFullName().ToStdString( wxConvUTF8 ) ),
             "This project has a custom rule file. Use the saved-project routing workflow." );
    const auto& settings = board.GetDesignSettings();
    const auto cls = settings.m_NetSettings->GetDefaultNetclass();
    Require( cls && cls->GetTrackWidth() > 0 && cls->GetClearance() >= 0, "Auto-route needs verified Default dimensions." );
    const int diameter = cls->GetViaDiameter(), drill = cls->GetViaDrill();
    const bool viaSize = settings.UseNetClassVia() && drill > 0 && diameter > drill
                         && diameter >= settings.m_ViasMinSize && drill >= settings.m_MinThroughDrill
                         && ( diameter - drill ) / 2 >= settings.m_ViasMinAnnularWidth;
    if( newVia )
    {
        Require( ThroughViaStack( board ) && TrackRuleAreas( board ),
                 "Through vias need a two or four layer stack. Pours and inner track exclusions need manual review." );
        Require( ThroughViaVisible( frame, board ),
                 "Show all copper layers, tracks and vias in normal contrast before reviewing the drill." );
        Require( viaSize, "Use the Default via size and check its diameter, drill and annular ring in Board Setup." );
    }
    // Captures are also used to inspect or Undo a previously approved route. New engineering
    // requests must also fit the active graph budget before preview.
    const auto originalLimit = outer || back || planePreview || newVia ? MAX_ROUTE_ACTIVE : MAX_FRONT_INVENTORY;
    const PAD_GROUPS groups = stagedGroups ? *stagedGroups
            : PhysicalPartition( board, originalLimit + ROUTE::MAX_COMBINED_SEGMENTS + newVia + bridge,
                                 true, planePreview ).pads;
    std::string wholeRouteRefusal;
    for( const auto& [name, components] : groups )
    {
        if( components.size() < 2 ) continue;
        int positive = 0, negative = 0;
        auto* net = board.FindNet( wxString::FromUTF8( name ) );
        if( net && !DRC_ENGINE::IsNetADiffPair( &board, net, positive, negative ) ) continue;
        const char* why = net ? "An open net belongs to a differential pair. Route the pair with its required constraints."
                              : "KiCad could not identify an open net for whole-board routing.";
        if( !selectedNet || name == nets.front() ) throw CAPTURE_REFUSAL( why );
        wholeRouteRefusal = why;
    }
    const auto path = document.ToStdString( wxConvUTF8 );
    const auto instance = path + "@" + std::to_string( reinterpret_cast<std::uintptr_t>( &board ) );
    nlohmann::json context{
        { "operation", "pcb.route.auto" }, { "document", path }, { "instance", instance }, { "sheet", nullptr },
        { "revision_sha256", Sha256Hex( live ) }, { "saved_sha256", saved }, { "selection", ids },
        { "target_id", board.m_Uuid.AsStdString() }, { "scope", selectedNet ? "selected_net" : "all_missing" },
        { "nets", nets }, { "layer", outer ? "outer" : back ? "B.Cu" : "F.Cu" }, { "allow_vias", newVia }, { "preserve_existing", true },
        { "netclass", "Default" }, { "width_iu", cls->GetTrackWidth() },
        { "inherit_connected_width", settings.m_UseConnectedTrackWidth }, { "min_width_iu", settings.m_TrackMinWidth },
        { "clearance_iu", cls->GetClearance() }, { "min_clearance_iu", settings.m_MinClearance }, { "pad_groups", groups }
    };
    if( newVia )
    {
        context["via_diameter_iu"] = diameter;
        context["via_drill_iu"] = drill;
        if( bridge ) context["via_count"] = 2;
        if( terminal ) context["terminal_escape"] = true;
    }
    const nlohmann::json record{ { "schema", "copperpath.editor-request/1" }, { "context", context }, { "request", request } };
    PCB_CAPTURE capture{ { instance, context.at( "selection" ).dump(), live, saved.dump(), request },
                         selectedNet ? nets.front() : "PCB routing", { 0, 0 }, record.dump() };
    if( selection.Size() == 1 )
    {
        auto* item = dynamic_cast<BOARD_CONNECTED_ITEM*>( *selection.begin() );
        if( item && ActiveOuterContact( board, *item, frame.GetActiveLayer() ) )
        {
            const auto found = groups.find( item->GetNetname().ToStdString( wxConvUTF8 ) );
            // With multiple gaps, only a selected pad can identify a particular reported pair.
            if( found != groups.end() && found->second.size() > 1
                && ( found->second.size() == 2 || item->Type() == PCB_PAD_T ) )
                capture.singleGapLayer = Layer( frame.GetActiveLayer() );
        }
    }
    std::set<std::string> frontRequired, backRequired, frontPads, backPads;
    for( const auto* pad : board.GetPads() )
    {
        const auto key = pad->GetNetname().ToStdString( wxConvUTF8 );
        const auto found = groups.find( key );
        if( found == groups.end() || found->second.size() < 2 ) continue;
        const auto id = pad->m_Uuid.AsStdString();
        for( auto face : { F_Cu, B_Cu } )
        {
            if( !pad->IsOnLayer( face ) ) continue;
            const bool surface = pad->GetAttribute() == PAD_ATTRIB::SMD && pad->GetParentFootprint()
                    && pad->GetParentFootprint()->GetLayer() == face
                    && !pad->IsOnLayer( face == F_Cu ? B_Cu : F_Cu );
            const bool eligible = ( surface || pad->GetAttribute() == PAD_ATTRIB::PTH )
                    && pad->FlashLayer( face ) && pad->Padstack().Mode() == PADSTACK::MODE::NORMAL;
            if( back && key == capture.reference )
                Require( eligible, "Check the pad type and copper layers on the selected net." );
            if( eligible ) ( face == F_Cu ? frontPads : backPads ).insert( id );
        }
        if( selectedNet && key == capture.reference && !frontPads.contains( id ) )
            capture.hasOffFrontPad = true;
    }
    // A retained connection can expose a group on the other face. Require
    // a real contact in each disconnected group, never just one per net.
    for( const auto& [key, parts] : groups )
    {
        if( parts.size() < 2 ) continue;
        for( const auto& part : parts )
        {
            if( std::none_of( part.begin(), part.end(), [&]( const auto& id ){ return frontPads.contains( id ); } ) )
                backRequired.insert( key );
            if( std::none_of( part.begin(), part.end(), [&]( const auto& id ){ return backPads.contains( id ); } ) )
                frontRequired.insert( key );
        }
    }
    if( selectedNet )
    {
        capture.needsBackPad = backRequired.contains( capture.reference );
        capture.needsFrontPad = frontRequired.contains( capture.reference );
        Require( !back || !capture.needsFrontPad,
                 "Each disconnected group needs a pad on B.Cu. Review layer changes in KiCad." );
    }
    bool selectedSplit = false;
    if( wholeRouteRefusal.empty() && !backRequired.empty() )
    {
        bool stacked = false;
        const auto split = std::find_if( backRequired.begin(), backRequired.end(),
                [&]( const auto& key ){
                    if( !frontRequired.contains( key ) ) return false;
                    if( ExistingViaLanding( board, key, groups.at( key ) ) ) return false;
                    const auto idsForJoin = PlatedJoinPads( groups.at( key ), frontPads, backPads );
                    if( idsForJoin.empty() ) return true;
                    std::set<std::pair<int,int>> centers;
                    for( const auto& uid : idsForJoin )
                    {
                        const auto* pad = dynamic_cast<PAD*>( board.GetCachedItemById( KIID( uid ) ) );
                        if( !pad || pad->Padstack().Mode() != PADSTACK::MODE::NORMAL
                            || pad->GetAttribute() != ( frontPads.contains( uid ) && backPads.contains( uid )
                                                       ? PAD_ATTRIB::PTH : PAD_ATTRIB::SMD ) ) return true;
                        const auto pt = pad->GetPosition();
                        if( !centers.emplace( pt.x, pt.y ).second )
                        {
                            stacked = true;
                            return true;
                        }
                    }
                    for( const auto* track : board.Tracks() )
                        if( track->GetNetname().ToStdString( wxConvUTF8 ) == key ) return true;
                    return false;
                } );
        if( split != backRequired.end() )
        {
            selectedSplit = selectedNet && *split == capture.reference;
            wholeRouteRefusal = RouteScopeNetName( *split ) + ( stacked
                    ? " has stacked pads. Review the layer change manually in KiCad."
                    : " needs a layer change. Use an existing plated pin or one ordinary via reached by a single pad-to-via track." );
            if( ( !outer || request == PCB_AUTO_ROUTE_VIA ) && !back && ThroughViaEnds( board, groups, false ) )
            {
                const bool visible = ThroughViaVisible( frame, board );
                capture.offerVia = visible && viaSize;
                capture.fourLayerVia = board.GetCopperLayerCount() == 4;
                wholeRouteRefusal = RouteScopeNetName( *split ) + ( !visible
                        ? " needs a layer change. Show all copper, tracks and vias in normal contrast to review the drill."
                        : !viaSize ? " needs a layer change. Check the Default via size and drill in Board Setup."
                                   : " needs a layer change. You can preview one new through via between the two pads." );
            }
        }
        else
        {
            capture.offerOuter = board.GetEnabledLayers().test( B_Cu ) && board.IsLayerVisible( F_Cu )
                                 && board.IsLayerVisible( B_Cu );
            wholeRouteRefusal = RouteScopeNetName( *backRequired.begin() ) + ( capture.offerOuter
                    ? " spans both faces. Use existing contacts only. No new holes."
                    : " needs B.Cu. Show both copper faces to route the board together." );
        }
    }
    // A bridge is an explicit alternative to a front-only route. Never infer
    // approval to drill from a failed attempt to finish the board on F.Cu.
    capture.offerBridge = !selectedNet && ( !outer || bridge ) && !back && wholeRouteRefusal.empty() && viaSize
                          && ThroughViaEnds( board, groups, true ).has_value()
                          && ThroughViaVisible( frame, board );
    if( capture.offerBridge )
        capture.fourLayerVia = board.GetCopperLayerCount() == 4;
    capture.offerTerminalVia = !selectedNet && !planePreview && !selection.Size() && ( !outer || terminal )
            && wholeRouteRefusal.empty() && viaSize && ThroughViaVisible( frame, board )
            && TerminalViaEnds( board, groups, cls->GetTrackWidth() ).has_value();
    // Scope a new drill only to a deliberately selected end pad. Do not
    // re-offer it during staged insertion, Redo or post-commit readback.
    if( selectedNet && ( selectedVia || ( !outer && !back && !capture.offerVia ) ) )
    {
        const auto selected = groups.find( capture.reference );
        if( selected != groups.end() && selected->second.size() > 1 )
        {
            const bool opposite = ThroughViaEnds( board, groups, false, capture.reference ).has_value();
            const bool frontPair = !opposite && ThroughViaEnds( board, groups, true, capture.reference ).has_value();
            if( ( opposite || frontPair ) && std::any_of( selected->second.begin(), selected->second.end(),
                        [&]( const auto& group ){ return group.size() == 1 && ids.contains( group.front() ); } ) )
            {
                const bool visible = ThroughViaVisible( frame, board );
                capture.offerSelectedVia = opposite && viaSize && visible;
                capture.offerSelectedBridge = frontPair && viaSize && visible;
                capture.fourLayerVia = board.GetCopperLayerCount() == 4;
                const std::string help = !visible
                        ? "Show all copper layers, tracks and vias in normal contrast to review the selected drill."
                        : !viaSize ? "Check the Default via size and drill in Board Setup."
                                   : "You can connect the selected pads with one new through via.";
                if( opposite )
                {
                    if( selectedSplit || wholeRouteRefusal.empty() ) wholeRouteRefusal = help;
                    else wholeRouteRefusal += "\n" + help;
                }
            }
            if( selectedVia )
                Require( bridge ? capture.offerSelectedBridge : capture.offerSelectedVia,
                         bridge ? "Select one of two isolated front surface pads and show all copper, tracks and vias."
                                : "Select one of two unconnected opposite surface pads on a net with no existing copper." );
        }
    }
    // A committed board (including Redo) must remain readable without offering more holes.
    if( newVia && !selectedVia && std::any_of( groups.begin(), groups.end(), []( const auto& entry ){ return entry.second.size() > 1; } ) )
        Require( terminal ? capture.offerTerminalVia : bridge ? capture.offerBridge : capture.offerVia,
                 terminal ? "The last gap must join a retained front path between two pads to a single plated pad."
                 : bridge ? "A bridge needs one open connection between two unrouted front surface pads."
                        : "A new via needs one open connection between two unrouted surface pads on opposite faces." );
    if( planePreview )
    {
        capture.planePreview = true;
        if( outer && !stagedGroups )
            capture.saveSurface = [&frame]( const wxString& path, const ROUTE& route, const CHECKED_PCB& checked,
                                            const std::function<bool()>& current ){
                if( !route.planePreview || !route.checkedCopy || route.preview != ROUTE_VIEW::BOTH
                    || !route.outerFaces || route.via || route.returnVia || route.remainingOpens
                    || !route.IsCombinedCopper() || !current ) return false;
                const SURFACE_OUTPUT output{ checked.after, [&]{
                    return current() && VerifyRouteContacts( checked, route, &frame );
                } };
                return SavePcbReferenceProjectCopy( frame, path, false, &output );
            };
        capture.singleGapLayer.clear();
        capture.offerBridge = capture.offerVia = capture.offerSelectedVia = capture.offerSelectedBridge = false;
        if( board.GetCopperLayerCount() == 2 )
        {
            capture.offerOuter = backRequired.empty() && wholeRouteRefusal.empty();
            wholeRouteRefusal = capture.offerOuter ? "Preview front tracks only. The back pour stays protected."
                    : "The back pour is protected. Each gap needs accessible front pads without a layer change.";
        }
        else if( wholeRouteRefusal.empty() )
        {
            capture.offerOuter = true;
            wholeRouteRefusal = "Only the outer faces can receive new tracks. Inner pours stay in place.";
        }
    }
    capture.wholeRouteRefusal = std::move( wholeRouteRefusal );
    return capture;
}

inline APPLY_RESULT CheckedPcbWidths( PCB_EDIT_FRAME&, const PCB_CAPTURE&, const WIDTH_CHANGE&,
                                     const CHECKED_PCB&, bool, const std::function<bool()>&, std::string& );

inline std::optional<PCB_CAPTURE> CapturePcbRoute( PCB_EDIT_FRAME& frame, const std::string& request,
                                                  const PAD_GROUPS* stagedGroups = nullptr )
{
    using namespace PCB_ROUTE_DETAIL;
    try
    {
        const bool projectPad = request == PCB_PROJECT_PAD_COMPARISON;
        const bool inspect = IsPcbSelectionInspection( request );
        if( !IsPcbReferenceTask() || ( !inspect && !IsPcbRouteRequest( request ) ) )
            return std::nullopt;
        BOARD* board = frame.GetBoard();
        auto* tools = frame.GetToolManager();
        auto* selector = tools ? tools->GetTool<PCB_SELECTION_TOOL>() : nullptr;
        wxString expected;
        if( !wxIsMainThread() || frame.IsBeingDeleted() || !board || !selector
            || !wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &expected )
            || frame.Prj().AbsolutePath( board->GetFileName() ) != expected )
            return std::nullopt;
        if( IsPcbAutoRouteRequest( request ) )
            return CaptureAutoRoute( frame, *board, *selector, expected, request, stagedGroups );
        if( request == PCB_SNAPSHOT_REVIEW || request == PCB_LIVE_DISTANCES || request == PCB_LIVE_CONTACTS )
        {
            // No selected subject. Bind the project question to the complete open
            // board and project, independent of any incidental selection.
            const bool reader = wxGetEnv( wxS( "COPPERPATH_NATIVE_NET_READER" ), nullptr );
            const bool snapshot = wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr );
            const bool direct = reader && !snapshot && request == PCB_SNAPSHOT_REVIEW
                                && !wxGetEnv( wxS( "COPPERPATH_NATIVE_LAYOUT_ONLY" ), nullptr )
                                && !wxGetEnv( wxS( "COPPERPATH_NATIVE_FOOTPRINT_PACKAGE_SHA256" ), nullptr );
            if( tools->GetModel() != board || ( snapshot && !reader ) || ( snapshot || direct ) != ( request == PCB_SNAPSHOT_REVIEW )
                || ( reader && request == PCB_LIVE_CONTACTS ) )
                return std::nullopt;
            Require( frame.CanAcceptApiCommands(), "Finish or cancel the active PCB operation before asking again." );
            Require( !direct || !frame.IsContentModified(),
                     "This check uses the saved PCB and schematic. Save a separate project to include your edits, "
                     "or use Inspect copper snapshot for the last saved version. Your edits stay here." );
            const auto live = SerializePcb( *board );
            Require( !live.empty() && live.size() <= PcbInspectionLimit( reader ),
                     reader ? "Could not capture the PCB within 4 MiB. Check the design in KiCad."
                            : "This PCB exceeds 512 KiB. Use Inspect copper snapshot for the saved version." );
            const auto saved = PcbProjectDigests( expected, reader, reader );
            const auto instance = expected.ToStdString( wxConvUTF8 ) + "@"
                                + std::to_string( reinterpret_cast<std::uintptr_t>( board ) );
            return PCB_CAPTURE{ { instance, "", live, saved.dump(), request }, "", { 0, 0 } };
        }
        if( projectPad && ( tools->GetModel() != board || !frame.GetCanvas() || !frame.GetCanvas()->GetView()
            || !wxGetEnv( wxS( "COPPERPATH_NATIVE_PROJECT_SYMBOLS" ), nullptr ) ) )
            return std::nullopt;
        if( selector->GetEnteredGroup() || selector->GetSelection().Size() != 1 || selector->GetSelection().IsHover() )
            return std::nullopt;
        // KiCad keeps its point editor active for a selected pad even while the board is idle.
        Require( frame.CanAcceptApiCommands(),
                 "Finish or cancel the active PCB operation, then select the pad or track again." );
        auto* item = dynamic_cast<BOARD_CONNECTED_ITEM*>( *selector->GetSelection().begin() );
        if( !item || ( item->Type() != PCB_PAD_T && item->Type() != PCB_TRACE_T && item->Type() != PCB_VIA_T )
            || item->GetBoard() != board )
            return std::nullopt;
        const bool pad = item->Type() == PCB_PAD_T;
        if( projectPad && !pad )
            return std::nullopt;
        const auto* via = dynamic_cast<const PCB_VIA*>( item );
        if( via )
            Require( BackViaContact( *board, *via ), "This operation needs an ordinary through via with a back copper land. Review its padstack in KiCad." );
        const bool netReading = request == PCB_NET_INSPECTION
                                && wxGetEnv( wxS( "COPPERPATH_NATIVE_NET_READER" ), nullptr );
        if( inspect && pad )
        {
            const bool snapshot = wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr )
                                  || wxGetEnv( wxS( "COPPERPATH_NATIVE_LAYOUT_ONLY" ), nullptr );
            Require( ReadablePcbPad( *board, *static_cast<const PAD*>( item ), true,
                                     InspectionPadScan( netReading, snapshot ) ),
                     "Could not verify this pad and its footprint within the board scan limit. "
                     "Select a straight track on the same net or use KiCad’s Net Inspector." );
        }
        else if( board->GetCachedItemById( item->m_Uuid ) != item )
            return std::nullopt;
        NETINFO_ITEM* net = item->GetNet();
        Require( net && item->GetNetCode() > 0 && !net->GetNetname().empty() && board->FindNet( item->GetNetCode() ) == net,
                 "Select a pad or a straight track assigned to a named net." );
        const auto live = SerializePcb( *board );
        Require( !live.empty() && live.size() <= ( netReading ? NET_READING_BYTES : 512 * 1024 ),
                 netReading ? "This live PCB exceeds 4 MiB. Inspect the net in KiCad’s Net Inspector."
                            : "This selection check supports PCB captures up to 512 KiB." );
        const auto saved = PcbProjectDigests( expected, projectPad || netReading, netReading );
        if( projectPad && !saved.contains( "sym-lib-table" ) )
            throw CAPTURE_REFUSAL( "Reopen the PCB with its project symbol table to compare this pin." );
        FOOTPRINT* owner = item->GetParentFootprint();
        Require( !pad || ( owner && board->GetCachedItemById( owner->m_Uuid ) == owner ),
                 "KiCad could not verify the selected pad's footprint." );
        const auto xy = item->GetPosition();
        const std::array<int, 2> origin{ xy.x, xy.y };
        const auto document = expected.ToStdString( wxConvUTF8 );
        const auto instance = document + "@" + std::to_string( reinterpret_cast<std::uintptr_t>( board ) );
        const auto selection = item->m_Uuid.AsStdString();
        const auto netName = net->GetNetname().ToStdString( wxConvUTF8 );
        if( inspect )
        {
            PCB_CAPTURE capture{ { instance, selection, live, saved.dump(), request }, netName, origin };
            wxFileName project( expected );
            project.SetExt( wxS( "kicad_pro" ) );
            auto& settings = board->GetDesignSettings();
            const auto& nets = settings.m_NetSettings;
            const auto* cls = net->GetNetClass();
            const bool widths = request == PCB_WIDTH_REVIEW;
            if( ( request == PCB_NET_INSPECTION || widths ) && nets && cls && frame.Prj().GetProjectFullName() == project.GetFullPath()
                && saved.contains( project.GetFullName().ToStdString( wxConvUTF8 ) )
                && nets->HasEffectiveNetClass( net->GetNetname() )
                && nets->GetCachedEffectiveNetClass( net->GetNetname() ).get() == cls
                && cls->GetTrackWidth() > 0 && cls->GetClearance() >= 0 && settings.m_TrackMinWidth >= 0
                && !cls->GetName().empty() )
            {
                capture.trackClass = TRACK_CLASS_READING{ cls->GetName().ToStdString( wxConvUTF8 ),
                    cls->GetTrackWidth(), cls->GetClearance(), settings.m_TrackMinWidth,
                    cls == nets->GetDefaultNetclass().get() && !PcbDefaultRouteClass( settings ).empty() };
            }
            if( widths )
            {
                wxString writes;
                int positive = 0, negative = 0;
                Require( pad && owner && !owner->GetParentGroup() && !item->GetParentGroup()
                         && wxGetEnv( wxS( "COPPERPATH_NATIVE_PROOF_WRITES" ), &writes ) && writes == "1"
                         && !wxGetEnv( wxS( "COPPERPATH_NATIVE_NET_READER" ), nullptr )
                         && !wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr )
                         && !DRC_ENGINE::IsNetADiffPair( board, net, positive, negative )
                         && capture.trackClass && capture.trackClass->defaultOnly
                         && frame.GetActiveLayer() == F_Cu && ThroughViaVisible( frame, *board ),
                         "Choose a front pad. Show the copper layers, tracks and vias. Use the saved Default rules." );
                CheckRules( frame );
                capture.changeWidths = [&frame]( const PCB_CAPTURE& state, const WIDTH_CHANGE& edit,
                                    const CHECKED_PCB& checked, bool apply, const std::function<bool()>& verify,
                                    std::string& after ){
                    return CheckedPcbWidths( frame, state, edit, checked, apply, verify, after );
                };
            }
            if( projectPad )
            {
                const auto* selected = static_cast<const PAD*>( item );
                capture.selectedPad = PcbSelectedPadSource( *board, *selected );
                Require( capture.selectedPad && std::count_if( owner->Pads().begin(), owner->Pads().end(),
                                 [&]( const PAD* p ){ return p->GetNumber() == selected->GetNumber(); } ) == 1,
                         "Choose a uniquely numbered pad on a component with a schematic reference." );
                const auto& path = capture.selectedPad->symbolPath;
                Require( path.size() == 37 && path.front() == '/' && CanonicalPcbId( path.substr( 1 ) ),
                         "This footprint needs a direct link to a symbol on the saved root sheet. Check its assignment in KiCad." );
            }
            return capture;
        }

        int positive = 0, negative = 0;
        Require( !DRC_ENGINE::IsNetADiffPair( board, net, positive, negative ),
                 "This net is part of a differential pair. Finish gaps cannot route the pair together." );
        const bool selectedClasses = !via && LoadedPcbPolicy().selectedSettings != nullptr;
        CheckRules( frame, false, false, selectedClasses );
        const auto layer = frame.GetActiveLayer();
        if( via )
            Require( layer == B_Cu, "Make B.Cu active in the Layers panel, keep the through via selected, then choose Auto-route again." );
        else
            Require( ActiveOuterContact( *board, *item, layer ),
                     "Make F.Cu or B.Cu active and select a pad or straight track on that layer." );
        auto* cls = item->GetEffectiveNetClass();
        Require( cls && cls == net->GetNetClass() && ( selectedClasses || cls->GetName() == wxS( "Default" ) )
                 && cls->GetTrackWidth() > 0 && cls->GetClearance() >= 0,
                 "Finish gaps needs KiCad's actual track width and clearance for the selected net." );
        wxFileName rules( expected );
        rules.SetExt( wxS( "kicad_dru" ) );
        Require( !saved.contains( rules.GetFullName().ToStdString( wxConvUTF8 ) ),
                 "This project has a custom rule file. Use the saved-project routing workflow." );
        const auto& settings = board->GetDesignSettings();
        nlohmann::json context{
            { "operation", "pcb.route.finish_gaps" }, { "document", document }, { "instance", instance },
            { "sheet", nullptr }, { "revision_sha256", Sha256Hex( live ) }, { "saved_sha256", saved },
            { "target_id", selection }, { "parent_id", ( pad ? owner->m_Uuid : board->m_Uuid ).AsStdString() },
            { "target_kind", via ? "via" : pad ? "pad" : "track" }, { "net", netName }, { "from_iu", origin },
            { "layer", Layer( layer ) }, { "netclass", "Default" }, { "width_iu", cls->GetTrackWidth() },
            { "inherit_connected_width", settings.m_UseConnectedTrackWidth },
            { "min_width_iu", settings.m_TrackMinWidth }, { "clearance_iu", cls->GetClearance() },
            { "min_clearance_iu", settings.m_MinClearance }
        };
        if( selectedClasses )
        {
            wxFileName project( expected );
            project.SetExt( wxS( "kicad_pro" ) );
            Require( frame.Prj().GetProjectFullName() == project.GetFullPath()
                     && saved.contains( project.GetFullName().ToStdString( wxConvUTF8 ) ),
                     "Open the saved project with its routing classes in KiCad." );
            context["selected_classes"] = SelectedRouteClasses( *board, net );
            context["netclass"] = cls->GetTrackWidthParent()->GetName().ToStdString( wxConvUTF8 );
        }
        if( via )
        {
            std::set<std::string> ids;
            for( const PCB_TRACK* track : board->Tracks() )
            {
                const auto* contact = dynamic_cast<const PCB_VIA*>( track );
                if( !contact || contact->GetNet() != net ) continue;
                Require( BackViaContact( *board, *contact ) && contact->m_Uuid != niluuid
                         && ids.insert( contact->m_Uuid.AsStdString() ).second && ids.size() <= 2,
                         "Choose a net whose open connection has two identifiable, ordinary through vias." );
            }
            Require( ids.size() == 2 && ids.contains( selection ),
                     "Choose a net with two existing through vias at the connection to repair." );
            context["via_pair"] = ids;
            context["via_max_segments"] = ROUTE::MAX_SEGMENTS;
        }
        nlohmann::json record{ { "schema", "copperpath.editor-request/1" }, { "context", context }, { "request", request } };
        return PCB_CAPTURE{ { instance, selection, live, saved.dump(), request }, netName, origin, record.dump() };
    }
    catch( const CAPTURE_REFUSAL& refusal )
    {
        PCB_CAPTURE held{};
        held.refusal = refusal.what();
        return held;
    }
}

namespace PCB_ROUTE_DETAIL
{
struct SELECTED_GAP_GRAPH
{
    COPPER_PARTITION copper;
    std::map<std::string, GAPS> airwires;
    bool operator==( const SELECTED_GAP_GRAPH& ) const = default;
};

inline SELECTED_GAP_GRAPH SelectedGapGraph( BOARD& board, size_t maximum, const ROUTE& route,
                                          const SELECTED_GAP_WITNESS& witness )
{
    SELECTED_GAP_GRAPH result{ PhysicalPartition( board, maximum ), {} };
    for( const auto& [name, groups] : result.copper.pads )
    {
        auto* net = board.FindNet( wxString::FromUTF8( name ) );
        auto pairs = net ? OpenPairs( board, *net, &route, &witness ) : std::nullopt;
        Require( pairs && pairs->size() + 1 == groups.size(), "KiCad could not identify each remaining airwire contact." );
        for( const auto& [a, b] : *pairs )
            Require( result.copper.terminals.at( std::get<0>( a ).AsStdString() )
                         != result.copper.terminals.at( std::get<0>( b ).AsStdString() ),
                     "An airwire does not join two distinct physical pad groups." );
        result.airwires.emplace( name, std::move( *pairs ) );
    }
    return result;
}

inline bool VerifiedSelectedGap( BOARD& before, const SELECTED_GAP_GRAPH& source, const SELECTED_GAP_GRAPH& candidate,
                                 const ROUTE& route, const SELECTED_GAP_WITNESS& witness )
{
    if( route.combined || !route.IsAdditiveCopper() || source.copper.opens != witness.boardOpens
        || !source.airwires.contains( route.net ) || witness.netOpens < 1
        || source.airwires.at( route.net ).size() != static_cast<size_t>( witness.netOpens )
        || ( route.selection != witness.endpoints[0] && route.selection != witness.endpoints[1] ) )
        return false;
    const auto layer = route.segments.front().layer == "F.Cu" ? F_Cu : B_Cu;
    if( witness.throughVias && ( !route.IsBackViaPath() || witness.netOpens != 1 ) )
        return false;
    std::array<GAP_END, 2> ends;
    std::array<std::array<int, 2>, 2> centers;
    for( size_t i = 0; i < ends.size(); ++i )
    {
        const KIID id( witness.endpoints[i] );
        auto* item = dynamic_cast<BOARD_CONNECTED_ITEM*>( before.GetCachedItemById( id ) );
        if( !item || item->GetBoard() != &before || id == niluuid || id.AsStdString() != witness.endpoints[i]
            || item->m_Uuid != id || item->GetNetname().ToStdString( wxConvUTF8 ) != route.net )
            return false;
        if( witness.throughVias )
        {
            const auto* via = dynamic_cast<const PCB_VIA*>( item );
            if( !via || !BackViaContact( before, *via ) ) return false;
            const auto& raw = witness.reportedItems[i];
            if( raw.size() != 36 || !source.copper.terminals.contains( raw )
                || !source.copper.terminals.contains( witness.endpoints[i] )
                || source.copper.terminals.at( raw ) != source.copper.terminals.at( witness.endpoints[i] ) ) return false;
            if( raw != witness.endpoints[i] )
            {
                auto* track = dynamic_cast<PCB_TRACK*>( before.GetCachedItemById( KIID( raw ) ) );
                const auto center = via->GetPosition();
                if( !track || track->Type() != PCB_TRACE_T || track->m_Uuid.AsStdString() != raw
                    || track->GetNet() != via->GetNet() || track->GetLayer() != F_Cu ) return false;
                const auto checked = GapEnd( before, *via->GetNet(), track, center, &route, &witness );
                if( !checked || std::get<0>( *checked ) != id ) return false;
                const auto far = track->GetStart() == center ? track->GetEnd() : track->GetStart();
                const auto pads = before.GetConnectivity()->GetConnectedPads( track );
                if( std::count_if( pads.begin(), pads.end(), [&]( const PAD* pad ){
                        return pad && pad->GetPosition() == far && pad->GetNet() == via->GetNet()
                               && pad->IsOnLayer( track->GetLayer() ) && pad->FlashLayer( track->GetLayer() )
                               && pad->ShapePos( track->GetLayer() ) == far && before.GetCachedItemById( pad->m_Uuid ) == pad;
                    } ) != 1 ) return false;
            }
        }
        else
        {
            auto* pad = dynamic_cast<PAD*>( item );
            if( !pad || !ActiveOuterContact( before, *pad, layer ) || !pad->FlashLayer( layer )
                || pad->ShapePos( layer ) != pad->GetPosition() ) return false;
        }
        const auto pos = item->GetPosition();
        ends[i] = { id, pos.x, pos.y };
        centers[i] = { pos.x, pos.y };
    }
    auto path = std::array{ route.segments.front().start, route.segments.back().end };
    std::sort( centers.begin(), centers.end() );
    std::sort( path.begin(), path.end() );
    if( centers != path || centers[0] == centers[1] ) return false;

    auto expected = source;
    auto& pairs = expected.airwires.at( route.net );
    std::sort( ends.begin(), ends.end() );
    const KIID selected( route.selection );
    const auto chosen = pairs.find( { ends[0], ends[1] } );
    if( chosen == pairs.end() || std::count_if( pairs.begin(), pairs.end(), [&]( const auto& pair ){
            return std::get<0>( pair.first ) == selected || std::get<0>( pair.second ) == selected;
        } ) != 1 )
        return false;
    pairs.erase( chosen );

    const auto& first = source.copper.terminals.at( witness.endpoints[0] );
    const auto& second = source.copper.terminals.at( witness.endpoints[1] );
    auto& groups = expected.copper.pads.at( route.net );
    if( first == second || std::erase( groups, first ) != 1 || std::erase( groups, second ) != 1 ) return false;
    std::vector<std::string> merged;
    std::set_union( first.begin(), first.end(), second.begin(), second.end(), std::back_inserter( merged ) );
    groups.push_back( merged );
    std::sort( groups.begin(), groups.end() );
    --expected.copper.opens;
    for( auto& [id, group] : expected.copper.terminals )
        if( group == first || group == second ) group = merged;
    for( const auto& segment : route.segments )
        if( !expected.copper.terminals.emplace( segment.uuid, merged ).second ) return false;
    return expected == candidate;
}

inline bool MatchesRetainedContacts( BOARD& live, BOARD& before, BOARD& after, const ROUTE& route,
                                     const SELECTED_GAP_WITNESS& witness,
                                     SELECTED_GAP_GRAPH& source, SELECTED_GAP_GRAPH& candidate )
{
    const auto original = SerializePcb( before );
    const auto proposed = SerializePcb( after );
    const auto liveBytes = SerializePcb( live );
    if( before.GetPads().size() + before.Tracks().size() > 64
        || after.GetPads().size() + after.Tracks().size() > 64 + route.segments.size()
        || !SameDetachedPcb( original, liveBytes ) || !before.BuildConnectivity() || !after.BuildConnectivity()
        || SerializePcb( before ) != original || SerializePcb( after ) != proposed )
        return false;
    source = SelectedGapGraph( before, 64, route, witness );
    candidate = SelectedGapGraph( after, 64 + route.segments.size(), route, witness );
    return SelectedGapGraph( live, 64, route, witness ) == source
           && VerifiedSelectedGap( before, source, candidate, route, witness ) && SerializePcb( live ) == liveBytes;
}

// The partition proves reachability. Also check the direct contacts of the
// new hole so a pad overlap cannot substitute for a track on either face.
inline bool ThroughViaContacts( BOARD& board, const ROUTE_VIA& addition )
{
    const auto* via = dynamic_cast<const PCB_VIA*>( board.GetCachedItemById( KIID( addition.uuid ) ) );
    const auto graph = board.GetConnectivity();
    if( !via || !graph || !ThroughViaSite( board, addition )
        || !BackViaContact( board, *via ) || !via->FlashLayer( F_Cu ) || via->IsLocked()
        || via->GetNetname().ToStdString( wxConvUTF8 ) != addition.net
        || via->GetPosition() != VECTOR2I( addition.at[0], addition.at[1] )
        || via->GetFrontWidth() != addition.diameter || via->GetDrillValue() != addition.drill
        || !graph->GetConnectedPads( via ).empty() ) return false;
    const LSET layers = board.GetEnabledLayers() & LSET::AllCuMask();
    if( ( via->GetLayerSet() & LSET::AllCuMask() ) != layers ) return false;
    for( auto layer : layers.CuStack() )
        if( !via->IsOnLayer( layer ) || !via->FlashLayer( layer ) || via->GetWidth( layer ) != addition.diameter )
            return false;
    bool front = false, back = false;
    for( const auto* trace : graph->GetConnectedTracks( via ) )
    {
        if( trace->Type() != PCB_TRACE_T || trace->GetNet() != via->GetNet()
            || ( trace->GetLayer() != F_Cu && trace->GetLayer() != B_Cu ) ) return false;
        if( trace->GetStart() != via->GetPosition() && trace->GetEnd() != via->GetPosition() ) continue;
        front |= trace->GetLayer() == F_Cu;
        back |= trace->GetLayer() == B_Cu;
    }
    return front && back;
}

inline bool NewViaContacts( BOARD& board, const ROUTE& route )
{
    for( const auto* via : NewVias( route ) )
        if( via && !ThroughViaContacts( board, *via ) ) return false;
    if( route.terminalEscape )
    {
        if( !route.via || route.returnVia ) return false;
        const auto* via = dynamic_cast<const PCB_VIA*>( board.GetCachedItemById( KIID( route.via->uuid ) ) );
        if( !via ) return false;
        std::set<std::string> expected, observed;
        for( const auto& s : route.segments )
            if( s.start == route.via->at || s.end == route.via->at )
                expected.insert( s.uuid );
        for( const auto* t : board.GetConnectivity()->GetConnectedTracks( via ) )
        {
            if( t->GetStart() != via->GetPosition() && t->GetEnd() != via->GetPosition() ) return false;
            observed.insert( t->m_Uuid.AsStdString() );
        }
        // ThroughViaContacts also proved one centred endpoint on each face.
        return expected.size() == 2 && expected == observed;
    }
    if( !route.returnVia ) return true;

    // BridgeLegs checks the ordered centerline. Actual track widths and pad
    // shapes must not join the two front legs and bypass the back connection.
    const auto graph = board.GetConnectivity();
    std::set<std::string> firstLeg{ route.via->uuid };
    for( const auto& segment : route.segments )
    {
        if( segment.layer == "B.Cu" ) break;
        firstLeg.insert( segment.uuid );
    }
    bool startPad = false, endPad = false;
    for( const auto& segment : route.segments )
    {
        if( segment.layer != "F.Cu" ) continue;
        const auto* trace = dynamic_cast<const PCB_TRACK*>( board.GetCachedItemById( KIID( segment.uuid ) ) );
        if( !trace || trace->Type() != PCB_TRACE_T || trace->GetLayer() != F_Cu ) return false;
        const bool first = firstLeg.contains( segment.uuid );
        for( const auto* contact : graph->GetConnectedTracks( trace ) )
            if( firstLeg.contains( contact->m_Uuid.AsStdString() ) != first ) return false;
        const auto& center = first ? route.segments.front().start : route.segments.back().end;
        for( const auto* pad : graph->GetConnectedPads( trace ) )
        {
            if( pad->GetPosition() != VECTOR2I( center[0], center[1] ) ) return false;
            ( first ? startPad : endPad ) = true;
        }
    }
    return startPad && endPad;
}

inline bool MatchesCombinedConnectivity( BOARD& before, BOARD& after, const nlohmann::json& context,
                                         const ROUTE& route, COPPER_PARTITION* checkedAfter = nullptr,
                                         BOARD* live = nullptr )
{
    const auto sourceBytes = SerializePcb( before );
    const auto candidateBytes = SerializePcb( after );
    if( !route.IsCombinedCopper() || context.at( "operation" ) != "pcb.route.auto"
        || context.at( "layer" ) != ( route.outerFaces ? "outer" : route.segments.front().layer )
        || context.at( "allow_vias" ) != route.via.has_value()
        || context.contains( "terminal_escape" ) != route.terminalEscape
        || ( route.terminalEscape && context.at( "terminal_escape" ) != true )
        || context.contains( "via_diameter_iu" ) != route.via.has_value()
        || context.contains( "via_drill_iu" ) != route.via.has_value()
        || context.contains( "via_count" ) != route.returnVia.has_value()
        || ( route.returnVia && ( !context.at( "via_count" ).is_number_integer() || context.at( "via_count" ) != 2 ) )
        || ( route.outerFaces && context.at( "scope" ) != ( route.selectedVia ? "selected_net" : "all_missing" ) )
        || ( !route.outerFaces && route.segments.front().layer == "B.Cu" && context.at( "scope" ) != "selected_net" )
        || context.at( "preserve_existing" ) != true || context.at( "selection" ).dump() != route.selection
        || !before.BuildConnectivity() || !after.BuildConnectivity()
        || sourceBytes != SerializePcb( before ) || candidateBytes != SerializePcb( after ) )
        return false;
    if( route.planePreview != HasCopperPour( before ) || route.planePreview != HasCopperPour( after ) )
        return false;
    const auto old = PhysicalPartition( before, CombinedSourceLimit( route ), true, route.planePreview );
    auto fresh = PhysicalPartition( after, CombinedLimit( route ), true, route.planePreview );
    if( route.planePreview )
    {
        if( !route.outerFaces || route.via || route.returnVia || !live
            || PhysicalPartition( *live, 64, true, true ) != old ) return false;
        for( const auto* zone : before.Zones() )
        {
            if( zone->GetIsRuleArea() ) continue;
            if( zone->GetFirstLayer() == B_Cu )
                for( const auto& track : route.segments )
                    if( track.layer != "F.Cu" ) return false;
            const auto name = zone->GetNetname().ToStdString( wxConvUTF8 );
            if( std::find( route.affectedNets.begin(), route.affectedNets.end(), name ) != route.affectedNets.end() )
                return false;
        }
    }
    const auto nets = context.at( "nets" ).get<std::vector<std::string>>();
    if( context.at( "scope" ) != ( nets.empty() ? "all_missing" : "selected_net" )
        || context.at( "pad_groups" ) != nlohmann::json( old.pads )
        || !VerifiedMerges( old, fresh, route, nets ) )
        return false;
    if( route.via )
    {
        if( route.selectedVia )
        {
            if( nets.size() != 1 || nets.front().empty() || !old.pads.contains( nets.front() )
                || !context.at( "selection" ).is_array() || context.at( "selection" ).size() != 1 ) return false;
            const auto& target = old.pads.at( nets.front() );
            const auto selectedPad = context.at( "selection" ).at( 0 ).get<std::string>();
            if( std::none_of( target.begin(), target.end(), [&]( const auto& part ){
                    return part.size() == 1 && part.front() == selectedPad;
                } ) ) return false;
        }
        const auto ends = route.terminalEscape
                ? TerminalViaEnds( before, old.pads, context.at( "width_iu" ).get<int>() )
                : ThroughViaEnds( before, old.pads, route.returnVia.has_value(),
                                  route.selectedVia ? nets.front() : std::string{} );
        if( !ends || !( route.returnVia ? route.BridgeLegs( ends->net, ends->front, ends->other )
                                        : route.JoinsVia( ends->net, ends->front, ends->other ) )
            || !NewViaContacts( after, route ) || !live || PhysicalPartition( *live, 64, true ) != old )
            return false;
        for( const auto* via : NewVias( route ) )
            if( via && ( context.at( "via_diameter_iu" ) != via->diameter || context.at( "via_drill_iu" ) != via->drill ) )
                return false;
    }
    else if( route.outerFaces )
    {
        // Recompute preferred reachable faces from native lands on the original board.
        std::set<std::string> front, back;
        for( const auto* pad : before.GetPads() )
            for( auto side : { F_Cu, B_Cu } )
                if( pad->IsOnLayer( side ) && pad->FlashLayer( side ) )
                    ( side == F_Cu ? front : back ).insert( pad->m_Uuid.AsStdString() );
        for( const auto& net : route.affectedNets )
        {
            const auto& groups = old.pads.at( net );
            const auto covers = [&]( const auto& pads ){
                return std::all_of( groups.begin(), groups.end(), [&]( const auto& part ){
                    return std::any_of( part.begin(), part.end(), [&]( const auto& id ){ return pads.contains( id ); } );
                } );
            };
            if( covers( front ) || covers( back ) )
            {
                const auto expected = covers( front ) ? "F.Cu" : "B.Cu";
                for( const auto& track : route.segments )
                    if( track.net == net && track.layer != expected ) return false;
                continue;
            }
            if( const auto end = ExistingViaLanding( before, net, groups, &old ) )
            {
                if( !route.FinishesVia( net, end->layer, end->via, end->pad ) ) return false;
                continue;
            }
            const auto ids = PlatedJoinPads( groups, front, back );
            if( ids.empty() ) return false;
            const auto points = ids.size() == 3 ? route.PlatedEnds( net ) : std::nullopt;
            if( ids.size() == 3 && !points ) return false;
            ROUTE::CONTACTS lands;
            std::set<ROUTE::POINT_IU> centers;
            for( const auto* oldTrack : before.Tracks() )
                if( oldTrack->GetNetname().ToStdString( wxConvUTF8 ) == net ) return false;
            for( size_t i = 0; i < ids.size(); ++i )
            {
                const auto* pad = dynamic_cast<PAD*>( before.GetCachedItemById( KIID( ids[i] ) ) );
                const bool plated = front.contains( ids[i] ) && back.contains( ids[i] );
                if( !pad || pad->GetNetname().ToStdString( wxConvUTF8 ) != net
                    || pad->Padstack().Mode() != PADSTACK::MODE::NORMAL
                    || pad->GetAttribute() != ( plated ? PAD_ATTRIB::PTH : PAD_ATTRIB::SMD ) )
                    return false;
                const auto pos = pad->GetPosition();
                const ROUTE::POINT_IU center{ pos.x, pos.y };
                if( !centers.insert( center ).second || ( points && ( *points )[i] != center ) )
                    return false;
                bool served = false;
                for( PCB_LAYER_ID side : { F_Cu, B_Cu } )
                {
                    if( !( side == F_Cu ? front : back ).contains( ids[i] ) ) continue;
                    if( pad->ShapePos( side ) != pos ) return false;
                    const std::string layer = side == F_Cu ? "F.Cu" : "B.Cu";
                    if( route.HasTrackEnd( net, layer, center ) )
                    {
                        lands[side == F_Cu ? 0 : 1].insert( center );
                        served = true;
                        continue;
                    }
                    // An unvisited land must not hide a second layer change.
                    if( !plated ) return false;
                    const auto shape = pad->GetEffectiveShape( side );
                    if( !shape ) return false;
                    for( const auto& s : route.segments )
                    {
                        if( s.net != net || s.layer != layer ) continue;
                        const SHAPE_SEGMENT stroke( VECTOR2I( s.start[0], s.start[1] ),
                                                    VECTOR2I( s.end[0], s.end[1] ), s.width );
                        if( shape->Collide( &stroke, 1 ) ) return false;
                    }
                }
                if( !served ) return false;
            }
            if( !route.PlatedTrees( net, &lands ) ) return false;
        }
    }
    if( checkedAfter )
        *checkedAfter = std::move( fresh );
    return true;
}

inline PCB_LAYER_ID RouteLayer( const ROUTE& route, const ROUTE_SEGMENT& segment, PCB_LAYER_ID single )
{
    return route.outerFaces ? ( segment.layer == "B.Cu" ? B_Cu : F_Cu ) : single;
}

// Reconstruct the declared tracks and optional through vias in a detached source board.
// Native DRC verifies layout. Exact comparison also preserves every unrelated drawing or field.
inline bool ReplayAdditions( BOARD& before, BOARD& after, const ROUTE& route, const nlohmann::json& context,
                             PCB_LAYER_ID layer )
{
    std::optional<COPPER_PARTITION> retained;
    if( route.terminalEscape )
    {
        if( !route.IsCombinedCopper() || !before.BuildConnectivity() ) return false;
        retained = PhysicalPartition( before, CombinedSourceLimit( route ), true );
        if( retained->opens != 1 || context.at( "pad_groups" ) != nlohmann::json( retained->pads ) ) return false;
    }
    const int minimum = std::max( context.at( "width_iu" ).get<int>(), context.at( "min_width_iu" ).get<int>() );
    const bool inherit = context.at( "inherit_connected_width" ).get<bool>();
    const auto requested = context.value( "required_copper", nlohmann::json::object() );
    const auto outline = before.GetBoardEdgesBoundingBox();
    for( const auto& segment : route.segments )
    {
        const auto dx = std::abs( std::int64_t( segment.end[0] ) - segment.start[0] );
        const auto dy = std::abs( std::int64_t( segment.end[1] ) - segment.start[1] );
        auto* net = before.FindNet( wxString::FromUTF8( route.combined ? segment.net : route.net ) );
        const auto side = RouteLayer( route, segment, layer );
        if( !net || segment.layer != Layer( side ) || !route.WidthAllowed( segment.width, minimum, inherit )
            || ( requested.contains( "width_nm" ) && requested.at( "width_nm" ) != segment.width )
            || ( requested.contains( "layer" ) && requested.at( "layer" ) != segment.layer )
            || segment.start == segment.end || ( dx && dy && dx != dy )
            || !outline.Contains( segment.start[0], segment.start[1] ) || !outline.Contains( segment.end[0], segment.end[1] ) )
            return false;
        for( int coordinate : { segment.start[0], segment.start[1], segment.end[0], segment.end[1] } )
            if( std::abs( std::int64_t( coordinate ) ) > 2000000000 )
                return false;
        auto track = NewTrack( before, *net, segment, side );
        InsertTrack( before, track, ADD_MODE::BULK_APPEND, true );
    }
    if( retained )
    {
        // Prove the drill is the only new link. Before inserting it, each
        // leg must reach exactly its original pads and nothing else.
        const auto bytes = SerializePcb( before );
        if( !before.BuildConnectivity() || SerializePcb( before ) != bytes ) return false;
        auto legs = PhysicalPartition( before, CombinedLimit( route ), true );
        for( const auto& s : route.segments )
        {
            const auto it = legs.terminals.find( s.uuid );
            if( it == legs.terminals.end() || it->second.size() != ( s.layer == "F.Cu" ? 2u : 1u )
                || s.net != route.via->net || s.width != context.at( "width_iu" ) )
                return false;
            legs.terminals.erase( it );
        }
        if( legs != *retained ) return false;
    }
    for( const auto* addition : NewVias( route ) )
    {
        if( !addition ) continue;
        if( !route.combined || !route.outerFaces || context.at( "allow_vias" ) != true
            || context.at( "via_diameter_iu" ) != addition->diameter || context.at( "via_drill_iu" ) != addition->drill
            || !outline.Contains( addition->at[0], addition->at[1] ) ) return false;
        auto via = NewThroughVia( before, *addition );
        InsertTrack( before, via, ADD_MODE::BULK_APPEND, true );
    }
    return SameDetachedPcb( SerializePcb( before ), SerializePcb( after ) );
}
}

inline bool VerifyRouteContacts( const CHECKED_PCB& checked, const ROUTE& route, PCB_EDIT_FRAME* frame = nullptr )
{
    using namespace PCB_ROUTE_DETAIL;
    // The stock checker has already validated layout, rules and all unrelated findings.
    // Only small multi-pad tasks need this extra readback of KiCad's actual airwire anchors.
    auto before = ReadBoard( checked.before );
    auto after = ReadBoard( checked.after );
    if( checked.accent )
    {
        const auto& path = *checked.accent;
        std::array<std::array<int, 2>, 2> ends{};
        std::array<bool, 2> found{};
        for( const PAD* pad : before->GetPads() )
        {
            const auto id = pad->m_Uuid.AsStdString();
            for( size_t i = 0; i < ends.size(); ++i )
            {
                if( path.pads[i] != id ) continue;
                if( found[i] || !pad->IsOnLayer( F_Cu ) || pad->GetNetname().ToStdString( wxConvUTF8 ) != path.net )
                    return false;
                found[i] = true;
                const auto pos = pad->GetPosition();
                ends[i] = { pos.x, pos.y };
            }
        }
        if( !found[0] || !found[1] || !path.Connects( route, ends[0], ends[1] ) )
            return false;
    }
    if( checked.retainedContacts )
    {
        const auto request = nlohmann::json::parse( checked.request );
        const auto command = request.at( "request" ).get<std::string>();
        if( !frame || route.combined || !IsPcbRouteRequest( command ) || IsPcbAutoRouteRequest( command ) ) return false;
        const auto current = CapturePcbRoute( *frame, command );
        auto sourceRequest = request;
        sourceRequest.at( "context" ).erase( "required_copper" );
        if( !current || !current->refusal.empty() || current->revision.selection != route.selection
            || current->reference != route.net || current->structuredRequest != sourceRequest.dump()
            || !DigestMatches( current->revision.live, request.at( "context" ).at( "revision_sha256" ).get<std::string>() ) )
            return false;
        SELECTED_GAP_GRAPH source, candidate;
        if( !MatchesRetainedContacts( *frame->GetBoard(), *before, *after, route, *checked.retainedContacts, source, candidate )
            || !ReplayAdditions( *before, *after, route, request.at( "context" ), frame->GetActiveLayer() ) )
            return false;
        const auto fresh = CapturePcbRoute( *frame, command );
        return fresh && fresh->refusal.empty() && fresh->revision == current->revision && fresh->structuredRequest == current->structuredRequest;
    }
    if( route.combined )
    {
        const auto request = nlohmann::json::parse( checked.request );
        const auto& context = request.at( "context" );
        const auto command = request.at( "request" ).get<std::string>();
        const auto side = command == PCB_AUTO_ROUTE_BACK ? B_Cu : F_Cu;
        if( !route.MatchesViaRequest( command ) ) return false;
        if( route.via || route.planePreview )
        {
            if( !frame ) return false;
            const auto current = CapturePcbRoute( *frame, command );
            auto sourceRequest = request;
            sourceRequest.at( "context" ).erase( "required_copper" );
            if( !current || !HasRoutingChoice( command, &*current ) || current->planePreview != route.planePreview
                || current->structuredRequest != sourceRequest.dump()
                || !SameDetachedPcb( SerializePcb( *before ), current->revision.live ) ) return false;
        }
        return route.outerFaces == IsOuterRouteRequest( command )
               && MatchesCombinedConnectivity( *before, *after, context, route, nullptr, frame ? frame->GetBoard() : nullptr )
               && ReplayAdditions( *before, *after, route, context, side );
    }
    auto bounded = []( const BOARD& board, size_t max ){
        return board.Zones().empty() && board.Footprints().size() <= max
               && board.Tracks().size() + board.GetPads().size() <= max;
    };
    if( !bounded( *before, 64 ) || !bounded( *after, 64 + route.segments.size() )
        || !before->BuildConnectivity() || !after->BuildConnectivity() )
        return false;
    auto* oldNet = before->FindNet( wxString::FromUTF8( route.net ) );
    auto* newNet = after->FindNet( wxString::FromUTF8( route.net ) );
    const auto other = oldNet ? RemainingPairs( *before, *oldNet, route ) : std::nullopt;
    return other && !other->empty() && newNet && OpenPairs( *after, *newNet, &route ) == other;
}

inline std::shared_ptr<KIGFX::VIEW_OVERLAY> DrawPcbRoute( KIGFX::VIEW& view, const ROUTE& route,
                                                         const CHECKED_PCB* contactCheck, PCB_EDIT_FRAME* frame = nullptr )
{
    if( !route.IsAdditiveCopper() || ( route.combined && !contactCheck )
        || ( ( route.planePreview || route.via || ( contactCheck && contactCheck->retainedContacts ) )
             && ( !frame || !frame->GetCanvas() || frame->GetCanvas()->GetView() != &view ) )
        || ( contactCheck && !VerifyRouteContacts( *contactCheck, route, frame ) ) )
        return {};
    auto overlay = view.MakeOverlay();
    overlay->SetIsFill( false );
    overlay->SetIsStroke( true );
    for( const auto& segment : route.segments )
    {
        if( !route.Shows( segment ) ) continue;
        const auto* focus = contactCheck && contactCheck->accent ? &contactCheck->accent->segments : nullptr;
        if( focus && std::find( focus->begin(), focus->end(), segment.uuid ) != focus->end() )
            overlay->SetStrokeColor( KIGFX::COLOR4D( 0.82, 0.59, 1.0, 1.0 ) );
        else
            overlay->SetStrokeColor( segment.layer == "F.Cu" ? KIGFX::COLOR4D( 1.0, 0.66, 0.18, 1.0 )
                                                              : KIGFX::COLOR4D( 0.20, 0.84, 1.0, 1.0 ) );
        overlay->Segment( VECTOR2D( segment.start[0], segment.start[1] ),
                          VECTOR2D( segment.end[0], segment.end[1] ), segment.width );
    }
    for( const auto* addition : PCB_ROUTE_DETAIL::NewVias( route ) )
    {
        if( !addition ) continue;
        const auto& via = *addition;
        const VECTOR2D center( via.at[0], via.at[1] );
        overlay->SetIsFill( false );
        overlay->SetIsStroke( true );
        overlay->SetStrokeColor( KIGFX::COLOR4D( 0.56, 1.0, 0.50, 1.0 ) );
        overlay->SetLineWidth( ( via.diameter - via.drill ) / 2.0 );
        overlay->Circle( center, ( double( via.diameter ) + via.drill ) / 4.0 );
        overlay->SetIsStroke( false );
        overlay->SetIsFill( true );
        overlay->SetFillColor( KIGFX::COLOR4D( 0.08, 0.10, 0.12, 1.0 ) );
        overlay->Circle( center, via.drill / 2.0 );
    }
    view.Update( overlay.get() );
    return overlay;
}

// A single width review covers a complete two-pad net. A paired review
// names four terminals on two trees and matches only the pictured paths.
// Exact replay against the independently checked board protects all branches.
inline std::vector<std::pair<PCB_TRACK*,int>> WidthChanges( BOARD& board, const WIDTH_CHANGE& change )
{
    using namespace PCB_ROUTE_DETAIL;
    using POINT = std::array<int,2>;
    using EDGE = std::pair<POINT,POINT>;
    const auto xy = []( VECTOR2I p ) -> POINT { return { p.x, p.y }; };
    auto edge = []( POINT a, POINT b ) -> EDGE { return std::minmax( a,b ); };
    Require( change.ValidPaths() && Indexed( board ), "Review the complete track paths again." );
    std::vector<std::pair<PCB_TRACK*,int>> updates;
    auto collect = [&]( const std::string& name, const auto& path, const auto& widths, size_t offset ){
        auto* net = board.FindNet( wxString::FromUTF8( name ) );
        Require( net && net->GetNetCode() > 0 && net->GetNetname().ToStdString( wxConvUTF8 ) == name
                 && widths.size() <= MAX_FRONT_INVENTORY, "Check the selected net and its copper." );
        std::set<POINT> ends;
        std::set<std::string> seen;
        bool selected = false;
        if( change.paired )
        {
            int positive = 0, negative = 0;
            Require( !DRC_ENGINE::IsNetADiffPair( &board, net, positive, negative ),
                     "Review differential-pair requirements separately." );
        }
        for( const auto* pad : board.GetPads() )
        {
            if( change.paired )
            {
                const auto* owner = pad->GetParentFootprint();
                Require( owner && !owner->IsNetTie(), "Check net ties before changing paired widths." );
                const auto id = ( owner->GetReference() + wxS( "." ) + pad->GetNumber() ).ToStdString( wxConvUTF8 );
                const auto& terminals = change.paired->terminals;
                if( id != terminals[offset] && id != terminals[offset+1] ) continue;
                Require( seen.insert( id ).second && pad->GetNet() == net && !pad->GetParentGroup() && !owner->GetParentGroup()
                         && ( pad->GetAttribute() == PAD_ATTRIB::PTH || pad->GetAttribute() == PAD_ATTRIB::SMD )
                         && pad->IsOnLayer( F_Cu ) && pad->FlashLayer( F_Cu )
                         && ends.insert( xy( pad->GetPosition() ) ).second,
                         "The reviewed pads or their nets changed." );
                if( !offset && id == terminals[0] )
                    selected = pad->m_Uuid.AsStdString() == change.selection;
            }
            else if( pad->GetNet() == net )
            {
                Require( pad->GetAttribute() == PAD_ATTRIB::SMD && pad->IsOnLayer( F_Cu )
                         && !pad->IsOnLayer( B_Cu ) && ends.insert( xy( pad->GetPosition() ) ).second,
                         "Select a two-pad surface path." );
                selected |= pad->m_Uuid.AsStdString() == change.selection;
            }
        }
        Require( ( offset || selected ) && ends == std::set<POINT>{path.front(),path.back()},
                 "The two end pads have changed." );
        std::map<EDGE,PCB_TRACK*> sections;
        for( PCB_TRACK* track : board.Tracks() )
        {
            if( track->GetNet() != net ) continue;
            Require( track->Type() == PCB_TRACE_T && track->GetLayer() == F_Cu && track->GetWidth() > 0
                     && !track->IsLocked() && !track->GetParentGroup() && !track->GetEditFlags()
                     && !track->IsMoving() && !track->IsNew()
                     && sections.emplace( edge( xy( track->GetStart() ), xy( track->GetEnd() ) ), track ).second,
                     "This track is protected or has unsupported geometry." );
        }
        Require( change.paired.has_value() || sections.size() == widths.size(), "The set of track sections changed." );
        for( size_t i = 0; i < widths.size(); ++i )
        {
            auto found = sections.find( edge( path[i], path[i+1] ) );
            Require( found != sections.end(), "Review the changed branch or missing section." );
            auto* track = found->second;
            Require( widths[i] >= track->GetWidth()
                     && ( !change.paired || widths[i] == std::max( track->GetWidth(), change.paired->floor ) ),
                     "A track width no longer matches the proposal." );
            if( widths[i] > track->GetWidth() ) updates.emplace_back( track, widths[i] );
        }
    };
    collect( change.net, change.path, change.widths, 0 );
    if( change.paired )
        collect( change.paired->net, change.paired->path, change.paired->widths, 2 );
    Require( !updates.empty() && updates.size() == change.changed, "Recheck the changed section count." );
    return updates;
}

inline APPLY_RESULT CheckedPcbWidths( PCB_EDIT_FRAME& frame, const PCB_CAPTURE& captured,
                                      const WIDTH_CHANGE& change, const CHECKED_PCB& checked,
                                      bool apply, const std::function<bool()>& proofCurrent, std::string& verified )
{
    using namespace PCB_ROUTE_DETAIL;
    if( !wxIsMainThread() || frame.IsBeingDeleted() || !change.Matches( captured.revision )
        || captured.reference != change.net || !DigestMatches( checked.before, change.beforeHash )
        || !DigestMatches( checked.after, change.afterHash ) ) return APPLY_RESULT::REFUSED;
    auto* board = frame.GetBoard();
    const auto& original = captured.revision.live;
    const auto same = [&]( const std::string& image ){
        auto state = CapturePcbRoute( frame, PCB_WIDTH_REVIEW );
        return board && frame.GetBoard() == board && state && state->refusal.empty() && state->changeWidths
               && state->reference == change.net && state->revision.selection == change.selection
               && state->from == captured.from && state->revision.document == captured.revision.document
               && state->revision.saved == captured.revision.saved && state->revision.live == image;
    };
    std::vector<std::pair<PCB_TRACK*,int>> updates;
    COPPER_PARTITION contacts;
    std::string expected;
    try
    {
        if( !same( original ) ) return APPLY_RESULT::REFUSED;
        auto before = ReadBoard( checked.before ), after = ReadBoard( checked.after );
        contacts = PhysicalPartition( *board, MAX_FRONT_INVENTORY );
        if( contacts.opens || !before->BuildConnectivity() || !after->BuildConnectivity()
            || !SameDetachedPcb( SerializePcb( *before ), original )
            || PhysicalPartition( *before, MAX_FRONT_INVENTORY ) != contacts
            || PhysicalPartition( *after, MAX_FRONT_INVENTORY ) != contacts ) return APPLY_RESULT::REFUSED;
        updates = WidthChanges( *board, change );
        const auto rehearsal = WidthChanges( *before, change );
        for( size_t k=0; k<updates.size(); ++k )
        {
            if( updates[k].first->m_Uuid != rehearsal[k].first->m_Uuid
                || updates[k].second != rehearsal[k].second ) return APPLY_RESULT::REFUSED;
            rehearsal[k].first->SetWidth( rehearsal[k].second );
        }
        expected = SerializePcb( *before );
        if( expected.empty() || SameDetachedPcb( original, expected )
            || !SameDetachedPcb( expected, SerializePcb( *after ) ) ) return APPLY_RESULT::REFUSED;
        if( !apply ) return APPLY_RESULT::VERIFIED;
        if( !proofCurrent || !proofCurrent() || !same( original ) || WidthChanges( *board, change ) != updates )
            return APPLY_RESULT::REFUSED;
    }
    catch( ... ) { return APPLY_RESULT::REFUSED; }
    const int undo = frame.GetUndoCommandCount(), redo = frame.GetRedoCommandCount();
    const wxString undoName = frame.GetUndoActionDescription(), redoName = frame.GetRedoActionDescription();
    const bool dirty = frame.IsContentModified();
    const wxString label = wxS( "Copperpath track widths" );
    BOARD_COMMIT transaction( &frame );
    bool publishing = false;
    try
    {
        for( auto [track,width] : updates )
        {
            transaction.Modify( track );
            Require( transaction.GetStatus( track ) == CHT_MODIFY, "KiCad could not record this track for Undo." );
            track->SetWidth( width );
        }
        const auto staged = SerializePcb( *board );
        if( SameDetachedPcb( expected, staged ) && proofCurrent() && same( staged ) )
        {
            publishing = true;
            transaction.Push( label );
            const int limit = frame.GetMaxUndoItems();
            if( same( staged ) && frame.IsContentModified() && frame.GetUndoActionDescription() == label
                && frame.GetRedoCommandCount() == 0 && frame.GetUndoCommandCount() == ( limit>0 && undo>=limit ? limit : undo+1 )
                && PhysicalPartition( *board, MAX_FRONT_INVENTORY ) == contacts )
            {
                verified = staged;
                return APPLY_RESULT::VERIFIED;
            }
            return APPLY_RESULT::UNCERTAIN;
        }
    }
    catch( ... ) { if( publishing ) return APPLY_RESULT::UNCERTAIN; }
    try
    {
        transaction.Revert();
        // A saved companion may have changed. Prove rollback in the actual
        // original live board without inferring that an Undo entry exists.
        return frame.GetBoard() == board && SerializePcb( *board ) == original && frame.IsContentModified() == dirty
                && frame.GetUndoCommandCount() == undo && frame.GetRedoCommandCount() == redo
                && frame.GetUndoActionDescription() == undoName && frame.GetRedoActionDescription() == redoName
                && PhysicalPartition( *board, MAX_FRONT_INVENTORY ) == contacts
                ? APPLY_RESULT::REFUSED : APPLY_RESULT::UNCERTAIN;
    }
    catch( ... ) { return APPLY_RESULT::UNCERTAIN; }
}

inline APPLY_RESULT ApplyPcbRoute( PCB_EDIT_FRAME& frame, const ROUTE& route,
                                  const PCB_CAPTURE& captured, const CHECKED_PCB& checked )
{
    using namespace PCB_ROUTE_DETAIL;
    captured.appliedRouteDigest.clear();
    BOARD* live = frame.GetBoard();
    // A preview of tracks over a pour has no transaction authority, including
    // after face changes or when called independently of the conversation UI.
    if( !live || route.planePreview || captured.planePreview || !TrackRuleAreas( *live )
        || route.preview != ROUTE_VIEW::BOTH ) return APPLY_RESULT::REFUSED;
    NETINFO_ITEM* net = nullptr;
    std::string expected;
    std::vector<std::unique_ptr<PCB_TRACK>> pending;
    std::optional<GAPS> remaining;
    COPPER_PARTITION combinedAfter;
    SELECTED_GAP_GRAPH retainedBefore, retainedAfter;
    nlohmann::json frozenRequest;
    const auto unchanged = [&]( const std::string& bytes, bool withAdditions = false, bool committed = false ){
        const bool staged = route.combined && withAdditions;
        const auto fresh = CapturePcbRoute( frame, captured.revision.request, staged ? &combinedAfter.pads : nullptr );
        if( !fresh || !fresh->refusal.empty() || fresh->revision.document != captured.revision.document
            || fresh->revision.selection != captured.revision.selection || fresh->revision.saved != captured.revision.saved
            || fresh->reference != captured.reference || fresh->from != captured.from )
            return false;
        if( fresh->revision.live != bytes
            && ( bytes == captured.revision.live || !SameDetachedPcb( fresh->revision.live, bytes ) ) )
            return false;
        auto request = nlohmann::json::parse( fresh->structuredRequest );
        request.at( "context" ).at( "revision_sha256" ) = frozenRequest.at( "context" ).at( "revision_sha256" );
        auto expectedRequest = frozenRequest;
        if( staged )
            expectedRequest.at( "context" ).at( "pad_groups" ) = combinedAfter.pads;
        if( request != expectedRequest ) return false;
        if( committed ) captured.appliedRouteDigest = Sha256Hex( fresh->revision.live );
        return true;
    };

    try
    {
        const auto fresh = CapturePcbRoute( frame, captured.revision.request );
        if( !live || !fresh || !fresh->refusal.empty() || !( fresh->revision == captured.revision )
            || fresh->structuredRequest != captured.structuredRequest || fresh->from != captured.from
            || route.selection != captured.revision.selection || route.combined != IsPcbAutoRouteRequest( captured.revision.request )
            || route.outerFaces != IsOuterRouteRequest( captured.revision.request )
            || !route.MatchesViaRequest( captured.revision.request )
            || ( route.via && ( !HasRoutingChoice( captured.revision.request, &captured )
                                || !HasRoutingChoice( captured.revision.request, &*fresh ) ) )
            || ( checked.retainedContacts && route.combined )
            || ( !route.combined && ( route.net.empty() || route.net != fresh->reference ) )
            || !route.IsAdditiveCopper() || !Indexed( *live ) )
            return APPLY_RESULT::REFUSED;

        auto before = ReadBoard( checked.before );
        auto after = ReadBoard( checked.after );
        if( !SameDetachedPcb( SerializePcb( *before ), captured.revision.live ) )
            return APPLY_RESULT::REFUSED;
        frozenRequest = nlohmann::json::parse( fresh->structuredRequest );
        const auto checkedRequest = nlohmann::json::parse( checked.request );
        auto baseRequest = checkedRequest;
        baseRequest.at( "context" ).erase( "required_copper" );
        if( baseRequest != frozenRequest )
            return APPLY_RESULT::REFUSED;
        const auto& context = checkedRequest.at( "context" );
        const auto layer = route.combined ? ( captured.revision.request == PCB_AUTO_ROUTE_BACK ? B_Cu : F_Cu )
                                          : frame.GetActiveLayer();
        if( route.combined )
        {
            if( !MatchesCombinedConnectivity( *before, *after, context, route, &combinedAfter, live ) )
                return APPLY_RESULT::REFUSED;
        }
        else
        {
            net = live->FindNet( wxString::FromUTF8( route.net ) );
            if( !net ) return APPLY_RESULT::REFUSED;
            if( checked.retainedContacts )
            {
                if( !MatchesRetainedContacts( *live, *before, *after, route, *checked.retainedContacts, retainedBefore, retainedAfter ) )
                    return APPLY_RESULT::REFUSED;
            }
            else
            {
                remaining = RemainingPairs( *live, *net, route );
                if( !remaining ) return APPLY_RESULT::REFUSED;
            }
        }
        if( !ReplayAdditions( *before, *after, route, context, layer ) )
            return APPLY_RESULT::REFUSED;
        for( const auto& segment : route.segments )
        {
            auto* assignment = route.combined ? live->FindNet( wxString::FromUTF8( segment.net ) ) : net;
            if( !assignment )
                return APPLY_RESULT::REFUSED;
            pending.push_back( NewTrack( *live, *assignment, segment, RouteLayer( route, segment, layer ) ) );
        }
        for( const auto* via : NewVias( route ) )
            if( via ) pending.push_back( NewThroughVia( *live, *via ) );
        expected = SerializePcb( *after );
        if( expected.empty() || expected == captured.revision.live || !unchanged( captured.revision.live )
            || ( checked.retainedContacts && SelectedGapGraph( *live, 64, route, *checked.retainedContacts ) != retainedBefore ) )
            return APPLY_RESULT::REFUSED;
        if( remaining && !remaining->empty() )
        {
            // Check the multi-gap prediction before publishing anything to the user's undo stack.
            auto* afterNet = after->FindNet( net->GetNetname() );
            if( !afterNet || !after->BuildConnectivity() || OpenPairs( *after, *afterNet, &route ) != remaining )
                return APPLY_RESULT::REFUSED;
        }
    }
    catch( ... )
    {
        return APPLY_RESULT::REFUSED;
    }

    const int undo = frame.GetUndoCommandCount(), redo = frame.GetRedoCommandCount();
    const wxString undoName = frame.GetUndoActionDescription(), redoName = frame.GetRedoActionDescription();
    const bool wasDirty = frame.IsContentModified();
    const wxString label = route.combined ? wxS( "Copperpath Auto-route" ) : wxS( "Copperpath Finish gaps" );
    wxString proof, abort;
    const bool rollbackTrial = wxGetEnv( wxS( "COPPERPATH_NATIVE_PROOF_READBACK" ), &proof ) && proof == "1"
            && wxGetEnv( wxS( "COPPERPATH_NATIVE_ROUTE_ROLLBACK" ), &abort ) && abort == "1";
    BOARD_COMMIT transaction( &frame );
    bool publishing = false;
    try
    {
        for( auto& owned : pending )
        {
            auto* track = owned.get();
            try
            {
                InsertTrack( *live, owned );
                transaction.Added( track );
                Require( transaction.GetStatus( track ) == ( CHT_ADD | CHT_DONE ), "KiCad could not register the track for Undo." );
            }
            catch( ... )
            {
                // A failed registration can occur between insertion and transfer
                // to the commit. Remove only this newly allocated object.
                if( transaction.GetStatus( track ) != ( CHT_ADD | CHT_DONE ) && ContainsTrack( *live, track ) )
                {
                    live->Remove( track );
                    if( !ContainsTrack( *live, track ) )
                        owned.reset( track );
                }
                throw;
            }
            // Vias are appended last. Exercise rollback with every approved hole staged.
            if( rollbackTrial && ( !route.via || &owned == &pending.back() ) )
                throw CAPTURE_REFUSAL( "The owned rollback control stopped the staged transaction." );
        }

        if( unchanged( expected, true ) && Indexed( *live ) )
        {
            if( checked.retainedContacts || route.via )
            {
                // BOARD_COMMIT publishes its live ratsnest at Push. Check the actual staged
                // board through a detached read until then, preserving the editor's Undo state.
                auto staged = ReadBoard( SerializePcb( *live ) );
                const auto bytes = SerializePcb( *staged );
                Require( SameDetachedPcb( bytes, expected ) && staged->BuildConnectivity() && SerializePcb( *staged ) == bytes,
                         "KiCad could not verify the staged copper." );
                Require( route.via ? PhysicalPartition( *staged, CombinedLimit( route ), true ) == combinedAfter
                                     && NewViaContacts( *staged, route )
                                   : SelectedGapGraph( *staged, 64 + route.segments.size(), route, *checked.retainedContacts ) == retainedAfter,
                         "The staged copper no longer matches the checked physical contacts." );
            }
            publishing = true;
            transaction.Push( label );
            const int maxUndo = frame.GetMaxUndoItems();
            const int expectedUndo = maxUndo > 0 && undo >= maxUndo ? maxUndo : undo + 1;
            const auto contactsMatch = [&]{
                if( checked.retainedContacts )
                    return SelectedGapGraph( *live, 64 + route.segments.size(), route, *checked.retainedContacts ) == retainedAfter;
                if( !route.combined )
                    return OpenPairs( *live, *net, &route ) == remaining;
                return PhysicalPartition( *live, CombinedLimit( route ), true ) == combinedAfter
                       && ( !route.via || NewViaContacts( *live, route ) );
            };
            return contactsMatch() && unchanged( expected, true, true ) && Indexed( *live )
                    && ( !route.via || frame.IsContentModified() )
                    && frame.GetUndoCommandCount() == expectedUndo && frame.GetRedoCommandCount() == 0
                    && frame.GetUndoActionDescription() == label ? APPLY_RESULT::VERIFIED : APPLY_RESULT::UNCERTAIN;
        }
    }
    catch( ... )
    {
        if( publishing )
            return APPLY_RESULT::UNCERTAIN;
    }

    try
    {
        // These entries describe only newly staged copper. No Undo stack
        // entry has been pushed, and an earlier Redo branch stays intact.
        transaction.Revert();
        return unchanged( captured.revision.live ) && Indexed( *live ) && frame.IsContentModified() == wasDirty
                && ( !checked.retainedContacts || SelectedGapGraph( *live, 64, route, *checked.retainedContacts ) == retainedBefore )
                && frame.GetUndoCommandCount() == undo && frame.GetRedoCommandCount() == redo
                && frame.GetUndoActionDescription() == undoName && frame.GetRedoActionDescription() == redoName
                ? APPLY_RESULT::REFUSED : APPLY_RESULT::UNCERTAIN;
    }
    catch( ... )
    {
        return APPLY_RESULT::UNCERTAIN;
    }
}
}
