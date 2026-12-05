// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_pcb_capture.h"

#include <connectivity/connectivity_data.h>
#include <drc/drc_engine.h>
#include <ratsnest/ratsnest_data.h>
#include <teardrop/teardrop_parameters.h>
#include <cstdint>
#include <cstdlib>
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

inline void CheckRules( PCB_EDIT_FRAME& frame )
{
    auto& board = *frame.GetBoard();
    auto& settings = board.GetDesignSettings();
    Require( LoadedPcbRoutePolicyMatches( frame ),
             "Finish gaps needs the saved Default netclass and the rules loaded with this PCB. Check Board Setup and reopen the saved project." );
    Require( settings.UseNetClassTrack() && !settings.m_TempOverrideTrackWidth,
             "Finish gaps supports the netclass width and automatic connected-track width. Clear a custom track size before checking this net." );
    Require( board.Zones().empty(),
             "Finish gaps in the editor currently supports boards without zones or rule areas. Use the saved-project workflow for this board." );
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

inline std::optional<GAP_END> GapEnd( BOARD& board, NETINFO_ITEM& net, BOARD_CONNECTED_ITEM* item,
                                     VECTOR2I position, const ROUTE* approved )
{
    if( !item || item->GetNet() != &net || board.GetCachedItemById( item->m_Uuid ) != item )
        return std::nullopt;
    const GAP_END original{ item->m_Uuid, position.x, position.y };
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

inline std::optional<GAPS> OpenPairs( BOARD& board, NETINFO_ITEM& net, const ROUTE* approved = nullptr )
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
            auto end = GapEnd( board, net, anchor->Parent(), anchor->Pos(), approved );
            if( !end )
                return std::nullopt;
            ends[i++] = *end;
        }
        std::sort( ends.begin(), ends.end() );
        result.emplace( ends[0], ends[1] );
    }
    return result;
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

inline std::optional<PCB_CAPTURE> CapturePcbRoute( PCB_EDIT_FRAME& frame, const std::string& request )
{
    using namespace PCB_ROUTE_DETAIL;
    try
    {
        const bool inspect = request == PCB_NET_INSPECTION;
        if( !IsPcbReferenceTask() || ( !inspect && !IsPcbRouteRequest( request ) ) )
            return std::nullopt;
        BOARD* board = frame.GetBoard();
        auto* tools = frame.GetToolManager();
        auto* selector = tools ? tools->GetTool<PCB_SELECTION_TOOL>() : nullptr;
        wxString expected;
        if( !board || !selector || selector->GetEnteredGroup() || selector->GetSelection().Size() != 1
            || selector->GetSelection().IsHover()
            || !wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &expected )
            || frame.Prj().AbsolutePath( board->GetFileName() ) != expected )
            return std::nullopt;
        // KiCad keeps its point editor active for a selected pad even while the board is idle.
        Require( frame.CanAcceptApiCommands(),
                 "Finish or cancel the active PCB operation, then select the pad or track again." );
        auto* item = dynamic_cast<BOARD_CONNECTED_ITEM*>( *selector->GetSelection().begin() );
        if( !item || ( item->Type() != PCB_PAD_T && item->Type() != PCB_TRACE_T )
            || item->GetBoard() != board || board->GetCachedItemById( item->m_Uuid ) != item )
            return std::nullopt;
        NETINFO_ITEM* net = item->GetNet();
        Require( net && item->GetNetCode() > 0 && !net->GetNetname().empty() && board->FindNet( item->GetNetCode() ) == net,
                 "Select a pad or a straight track assigned to a named net." );
        const auto live = SerializePcb( *board );
        Require( !live.empty() && live.size() <= 512 * 1024, "This selection check supports PCB captures up to 512 KiB." );
        const auto saved = PcbProjectDigests( expected );
        const bool pad = item->Type() == PCB_PAD_T;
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
            return PCB_CAPTURE{ { instance, selection, live, saved.dump(), request }, netName, origin };

        int positive = 0, negative = 0;
        Require( !DRC_ENGINE::IsNetADiffPair( board, net, positive, negative ),
                 "This net is part of a differential pair. Finish gaps cannot route the pair together." );
        CheckRules( frame );
        const auto layer = frame.GetActiveLayer();
        Require( ( layer == F_Cu || layer == B_Cu ) && board->GetEnabledLayers().test( layer ) && item->IsOnLayer( layer ),
                 "Make F.Cu or B.Cu active and select a pad or straight track on that layer." );
        auto* cls = item->GetEffectiveNetClass();
        Require( cls && cls->GetName() == wxS( "Default" ) && cls->GetTrackWidth() > 0 && cls->GetClearance() >= 0,
                 "Finish gaps needs a selected net with a known Default track width and clearance." );
        wxFileName rules( expected );
        rules.SetExt( wxS( "kicad_dru" ) );
        Require( !saved.contains( rules.GetFullName().ToStdString( wxConvUTF8 ) ),
                 "This project has a custom rule file. Use the saved-project routing workflow." );
        const auto& settings = board->GetDesignSettings();
        nlohmann::json context{
            { "operation", "pcb.route.finish_gaps" }, { "document", document }, { "instance", instance },
            { "sheet", nullptr }, { "revision_sha256", Sha256Hex( live ) }, { "saved_sha256", saved },
            { "target_id", selection }, { "parent_id", ( pad ? owner->m_Uuid : board->m_Uuid ).AsStdString() },
            { "target_kind", pad ? "pad" : "track" }, { "net", netName }, { "from_iu", origin },
            { "layer", Layer( layer ) }, { "netclass", "Default" }, { "width_iu", cls->GetTrackWidth() },
            { "inherit_connected_width", settings.m_UseConnectedTrackWidth },
            { "min_width_iu", settings.m_TrackMinWidth }, { "clearance_iu", cls->GetClearance() },
            { "min_clearance_iu", settings.m_MinClearance }
        };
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

inline bool VerifyRouteContacts( const CHECKED_PCB& checked, const ROUTE& route )
{
    using namespace PCB_ROUTE_DETAIL;
    // The stock checker has already validated layout, rules and all unrelated findings.
    // Only small multi-pad tasks need this extra readback of KiCad's actual airwire anchors.
    auto before = ReadBoard( checked.before );
    auto after = ReadBoard( checked.after );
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
                                                         const CHECKED_PCB* contactCheck )
{
    if( !route.IsAdditiveCopper() || ( contactCheck && !VerifyRouteContacts( *contactCheck, route ) ) )
        return {};
    auto overlay = view.MakeOverlay();
    overlay->SetIsFill( false );
    overlay->SetIsStroke( true );
    for( const auto& segment : route.segments )
    {
        overlay->SetStrokeColor( segment.layer == "F.Cu" ? KIGFX::COLOR4D( 1.0, 0.66, 0.18, 1.0 )
                                                          : KIGFX::COLOR4D( 0.20, 0.84, 1.0, 1.0 ) );
        overlay->Segment( VECTOR2D( segment.start[0], segment.start[1] ),
                          VECTOR2D( segment.end[0], segment.end[1] ), segment.width );
    }
    view.Update( overlay.get() );
    return overlay;
}

inline APPLY_RESULT ApplyPcbRoute( PCB_EDIT_FRAME& frame, const ROUTE& route,
                                  const PCB_CAPTURE& captured, const CHECKED_PCB& checked )
{
    using namespace PCB_ROUTE_DETAIL;
    BOARD* live = frame.GetBoard();
    NETINFO_ITEM* net = nullptr;
    std::string expected;
    std::vector<std::unique_ptr<PCB_TRACK>> pending;
    std::optional<GAPS> remaining;
    nlohmann::json frozenRequest;
    const auto unchanged = [&]( const std::string& bytes ){
        const auto fresh = CapturePcbRoute( frame, captured.revision.request );
        if( !fresh || !fresh->refusal.empty() || fresh->revision.document != captured.revision.document
            || fresh->revision.selection != captured.revision.selection || fresh->revision.saved != captured.revision.saved
            || fresh->reference != captured.reference || fresh->from != captured.from )
            return false;
        if( fresh->revision.live != bytes
            && ( bytes == captured.revision.live || !SameDetachedPcb( fresh->revision.live, bytes ) ) )
            return false;
        auto request = nlohmann::json::parse( fresh->structuredRequest );
        request.at( "context" ).at( "revision_sha256" ) = frozenRequest.at( "context" ).at( "revision_sha256" );
        return request == frozenRequest;
    };

    try
    {
        const auto fresh = CapturePcbRoute( frame, captured.revision.request );
        if( !live || !fresh || !fresh->refusal.empty() || !( fresh->revision == captured.revision )
            || fresh->structuredRequest != captured.structuredRequest || fresh->from != captured.from
            || route.selection != captured.revision.selection || route.net.empty() || route.net != fresh->reference
            || !route.IsAdditiveCopper() || !Indexed( *live ) )
            return APPLY_RESULT::REFUSED;

        net = live->FindNet( wxString::FromUTF8( route.net ) );
        remaining = net ? RemainingPairs( *live, *net, route ) : std::nullopt;
        if( !remaining )
            return APPLY_RESULT::REFUSED;
        auto before = ReadBoard( checked.before );
        auto after = ReadBoard( checked.after );
        if( !SameDetachedPcb( SerializePcb( *before ), captured.revision.live ) )
            return APPLY_RESULT::REFUSED;
        auto* detachedNet = before->FindNet( net->GetNetname() );
        if( !detachedNet )
            return APPLY_RESULT::REFUSED;
        const auto layer = frame.GetActiveLayer();
        const auto outline = live->GetBoardEdgesBoundingBox();
        frozenRequest = nlohmann::json::parse( fresh->structuredRequest );
        const auto& context = frozenRequest.at( "context" );
        const int minimum = std::max( context.at( "width_iu" ).get<int>(), context.at( "min_width_iu" ).get<int>() );
        std::set<std::string> ids;
        for( const auto& segment : route.segments )
        {
            const std::int64_t dx = std::abs( std::int64_t( segment.end[0] ) - segment.start[0] );
            const std::int64_t dy = std::abs( std::int64_t( segment.end[1] ) - segment.start[1] );
            if( segment.layer != Layer( layer ) || segment.width < minimum
                || ( !context.at( "inherit_connected_width" ).get<bool>() && segment.width != minimum )
                || segment.start == segment.end
                || ( dx && dy && dx != dy ) || !ids.insert( segment.uuid ).second
                || !outline.Contains( segment.start[0], segment.start[1] ) || !outline.Contains( segment.end[0], segment.end[1] ) )
                return APPLY_RESULT::REFUSED;
            for( int coordinate : { segment.start[0], segment.start[1], segment.end[0], segment.end[1] } )
                if( std::abs( std::int64_t( coordinate ) ) > 2000000000 )
                    return APPLY_RESULT::REFUSED;

            // Build from the bounded geometric description, never copy objects
            // into the live editor from the externally prepared candidate.
            auto track = NewTrack( *before, *detachedNet, segment, layer );
            InsertTrack( *before, track, ADD_MODE::BULK_APPEND, true );
            pending.push_back( NewTrack( *live, *net, segment, layer ) );
        }
        expected = SerializePcb( *after );
        if( expected.empty() || expected == captured.revision.live || SerializePcb( *before ) != expected
            || !unchanged( captured.revision.live ) )
            return APPLY_RESULT::REFUSED;
        if( !remaining->empty() )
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
    const wxString label = wxS( "Copperpath Finish gaps" );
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
            if( rollbackTrial )
                throw CAPTURE_REFUSAL( "The owned rollback control stopped the staged transaction." );
        }

        if( unchanged( expected ) && Indexed( *live ) )
        {
            publishing = true;
            transaction.Push( label );
            const int maxUndo = frame.GetMaxUndoItems();
            const int expectedUndo = maxUndo > 0 && undo >= maxUndo ? maxUndo : undo + 1;
            return unchanged( expected ) && Indexed( *live ) && OpenPairs( *live, *net, &route ) == remaining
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
