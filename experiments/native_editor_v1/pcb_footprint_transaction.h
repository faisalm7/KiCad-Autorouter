// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_pcb_route.h"

#include <component_classes/component_class_manager.h>
#include <pcb_shape.h>

namespace COPPERPATH_NATIVE
{
inline std::optional<PCB_CAPTURE> CapturePcbFootprintTransfer( PCB_EDIT_FRAME& frame,
                                                               const std::string& request )
{
    using PCB_ROUTE_DETAIL::Require;
    try
    {
        const bool fabrication = request == PCB_FABRICATION;
        if( !fabrication && !IsFootprintTransferRequest( request ) )
            return std::nullopt;
        BOARD* board = frame.GetBoard();
        auto* tools = frame.GetToolManager();
        auto* selector = tools ? tools->GetTool<PCB_SELECTION_TOOL>() : nullptr;
        wxString document;
        if( !wxIsMainThread() || frame.IsBeingDeleted() || !IsPcbReferenceTask() || !board || !selector
            || !wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &document )
            || frame.Prj().AbsolutePath( board->GetFileName() ) != document )
            return std::nullopt;
        wxFileName project( document );
        project.SetExt( wxS( "kicad_pro" ) );
        Require( frame.Prj().GetProjectFullName() == project.GetFullPath() && LoadedPcbRoutePolicyMatches( frame ),
                 "Reopen the saved PCB with its original project and Default design rules before starting this review." );
        if( !fabrication && !board->Tracks().empty() && board->GetCopperLayerCount() == 4 )
            Require( PCB_ROUTE_DETAIL::ThroughViaVisible( frame, *board ),
                     "Show all four copper layers, tracks and vias before reviewing the placement." );
        const auto& selection = selector->GetSelection();
        Require( frame.CanAcceptApiCommands() && !selector->GetEnteredGroup()
                 && ( !selection.Size() || !selection.IsHover() ) && selection.Size() <= 64,
                 "Finish the active PCB operation and exit any group before checking footprints." );
        std::set<std::string> ids;
        for( EDA_ITEM* item : selection )
        {
            auto* selected = dynamic_cast<BOARD_ITEM*>( item );
            Require( selected && selected->GetBoard() == board && board->GetCachedItemById( selected->m_Uuid ) == selected
                     && ids.insert( selected->m_Uuid.AsStdString() ).second,
                     "KiCad could not identify every selected PCB object. Clear the selection and check again." );
        }
        const auto live = SerializePcb( *board );
        Require( !live.empty() && live.size() <= 512 * 1024, "This review supports PCB captures up to 512 KiB." );
        const auto saved = PcbProjectDigests( document, fabrication );
        const auto path = document.ToStdString( wxConvUTF8 );
        const auto instance = path + "@" + std::to_string( reinterpret_cast<std::uintptr_t>( board ) );
        const nlohmann::json context{
            { "operation", fabrication ? "pcb.fabrication.review" : "pcb.footprint.transfer" }, { "document", path }, { "instance", instance },
            { "sheet", nullptr }, { "revision_sha256", Sha256Hex( live ) }, { "saved_sha256", saved },
            { "selection", ids }
        };
        const nlohmann::json record{ { "schema", "copperpath.editor-request/1" }, { "context", context }, { "request", request } };
        PCB_CAPTURE capture{ { instance, context.at( "selection" ).dump(), live, saved.dump(), request },
                            "PCB layout", { 0, 0 }, record.dump() };
        capture.boardFootprints = board->Footprints().size();
        return capture;
    }
    catch( const CAPTURE_REFUSAL& e )
    {
        PCB_CAPTURE held{};
        held.refusal = e.what();
        return held;
    }
    catch( ... )
    {
        PCB_CAPTURE held{};
        held.refusal = "KiCad could not capture this PCB and its saved project for footprint review.";
        return held;
    }
}

namespace PCB_FOOTPRINT_DETAIL
{
using PCB_ROUTE_DETAIL::Require;
using PCB_ROUTE_DETAIL::ReadBoard;

enum class CHANGE { ADD, ASSOCIATE, PLACE };

struct PART
{
    CHANGE kind;
    KIID uuid;
    wxString ref;
    wxString library;
    KIID_PATH path;
    VECTOR2I at;
    int degrees = 0;
};

struct RECTANGLE { VECTOR2I min, max; };

struct DELTA
{
    std::vector<PART> parts;
    std::set<wxString> nets;
    std::optional<RECTANGLE> outline;
};

inline wxString String( const nlohmann::json& value )
{
    const auto text = value.get<std::string>();
    Require( !text.empty() && text.size() <= 512
             && std::none_of( text.begin(), text.end(), []( unsigned char c ){ return c < 32 || c == 127; } ),
             "The footprint proposal contains an invalid identifier." );
    const auto parsed = wxString::FromUTF8( text );
    Require( parsed.ToStdString( wxConvUTF8 ) == text, "The footprint proposal contains an invalid identifier." );
    return parsed;
}

inline int Number( const nlohmann::json& value )
{
    constexpr int limit = 1000000000;
    Require( value.is_number_integer() && ( !value.is_number_unsigned() || value.get<uint64_t>() <= limit ),
             "The footprint proposal contains an invalid coordinate." );
    const auto number = value.get<int64_t>();
    Require( number >= -limit && number <= limit, "The footprint proposal exceeds the supported coordinate range." );
    return static_cast<int>( number );
}

inline VECTOR2I Point( const nlohmann::json& value )
{
    Require( value.is_array() && value.size() == 2, "The footprint proposal contains an invalid point." );
    return { Number( value[0] ), Number( value[1] ) };
}

inline DELTA Decode( const PCB_CAPTURE& captured, const CHECKED_PCB& checked, const nlohmann::json& value )
{
    Require( value.is_object() && value.size() == 8 && value.at( "schema" ) == "copperpath.pcb-footprint-transfer/1"
             && DigestMatches( captured.revision.live, value.at( "source_sha256" ).get<std::string>() )
             && DigestMatches( checked.after, value.at( "candidate_sha256" ).get<std::string>() ),
             "The checked footprint proposal no longer matches this PCB or its candidate." );
    DELTA delta;
    std::set<KIID> ids;
    std::set<wxString> refs;
    std::set<KIID_PATH> paths;
    for( const auto& [key, kind] : { std::pair{ "additions", CHANGE::ADD }, { "associations", CHANGE::ASSOCIATE },
                                     { "placements", CHANGE::PLACE } } )
    {
        const auto& rows = value.at( key );
        Require( rows.is_array() && rows.size() <= 16, "The footprint proposal exceeds the supported review size." );
        for( const auto& row : rows )
        {
            const auto uuid = String( row.at( "uuid" ) );
            PART part{ kind, KIID( uuid ), String( row.at( "reference" ) ), {}, {}, {} };
            Require( row.is_object() && row.size() == ( kind == CHANGE::ADD ? 6 : kind == CHANGE::PLACE ? 4 : 3 )
                     && part.uuid != niluuid && part.uuid.AsString() == uuid
                     && ids.insert( part.uuid ).second && refs.insert( part.ref ).second,
                     "A footprint change has unknown fields or an ambiguous identity." );
            if( kind == CHANGE::ADD )
                part.library = String( row.at( "library" ) );
            if( kind != CHANGE::PLACE )
            {
                const auto path = String( row.at( "path" ) );
                part.path = KIID_PATH( path );
                Require( !part.path.empty() && part.path.AsString() == path
                         && std::find( part.path.begin(), part.path.end(), niluuid ) == part.path.end()
                         && paths.insert( part.path ).second,
                         "The proposed symbol association is missing or ambiguous." );
            }
            if( kind != CHANGE::ASSOCIATE )
            {
                part.at = Point( row.at( "at_iu" ) );
                part.degrees = Number( row.at( "angle_deg" ) );
                Require( part.degrees >= -180 && part.degrees <= 180 && part.degrees % 90 == 0,
                         "This placement check supports quarter-turn orientations." );
            }
            delta.parts.push_back( std::move( part ) );
        }
    }
    const auto& outline = value.at( "outline" );
    if( !outline.is_null() )
    {
        Require( outline.is_object() && outline.size() == 2, "The proposed board outline is invalid." );
        const auto min = Point( outline.at( "min_iu" ) ), max = Point( outline.at( "max_iu" ) );
        Require( min.x < max.x && min.y < max.y, "The rectangular outline must have positive dimensions." );
        delta.outline = RECTANGLE{ min, max };
    }
    const auto& nets = value.at( "nets" );
    Require( nets.is_array() && nets.size() <= 64 && !delta.parts.empty(),
             "The footprint proposal contains no parts or too many nets." );
    for( const auto& name : nets )
        Require( delta.nets.insert( String( name ) ).second, "A proposed net name is duplicated." );
    return delta;
}

inline FOOTPRINT& PartOn( const BOARD& board, const PART& part )
{
    auto* fp = dynamic_cast<FOOTPRINT*>( board.GetCachedItemById( part.uuid ) );
    Require( fp && fp->GetBoard() == &board && fp->GetReference() == part.ref
             && FootprintIndexMatches( board, *fp ), "The checked PCB footprint identity has changed." );
    return *fp;
}

inline bool AtPose( const FOOTPRINT& fp, const PART& part )
{
    return fp.GetPosition() == part.at && fp.GetOrientation() == EDA_ANGLE( part.degrees, DEGREES_T );
}

// A duplicate UUID can displace an earlier object from KiCad's index while
// both objects remain in their owning containers and both still serialize.
// Enumerate the owners, including drawings, before trusting any UUID lookup.
inline bool AllObjectsIndexed( const BOARD& board )
{
    if( !board.Generators().empty() )
        return false;
    std::map<KIID, const BOARD_ITEM*> owners{ { board.m_Uuid, &board } };
    bool exact = true;
    auto record = [&]( BOARD_ITEM* item ){
        if( !item || item->m_Uuid == niluuid )
        {
            exact = false;
            return;
        }
        auto [it, inserted] = owners.emplace( item->m_Uuid, item );
        exact &= inserted || it->second == item;
    };
    for( NETINFO_ITEM* net : board.GetNetInfo() )
        record( net ); // KiCad's initial no-connection net need not be in the item cache.
    board.RunOnChildren( [&]( BOARD_ITEM* item ){
        record( item );
        exact &= item && board.GetCachedItemById( item->m_Uuid ) == item;
    }, RECURSE_MODE::RECURSE );
    return exact;
}

inline bool PlacementObstacles( const BOARD& board, bool extend )
{
    if( !PCB_ROUTE_DETAIL::TrackRuleAreas( board ) )
        return false;
    if( !board.Tracks().empty() )
    {
        if( !extend || !PCB_ROUTE_DETAIL::ThroughViaStack( board ) || board.Tracks().size() > 256 )
            return false;
        for( const auto* item : board.Tracks() )
        {
            if( !item || item->GetNetCode() <= 0 ) return false;
            if( item->Type() == PCB_VIA_T )
            {
                const auto& via = *static_cast<const PCB_VIA*>( item );
                if( !OrdinaryThroughVia( via ) || via.GetIsFree()
                    || !via.FlashLayer( F_Cu ) || !via.FlashLayer( B_Cu )
                    || ( board.GetCopperLayerCount() == 4 && ( !via.FlashLayer( In1_Cu ) || !via.FlashLayer( In2_Cu ) ) ) )
                    return false;
            }
            else if( item->Type() != PCB_TRACE_T || !IsCopperLayer( item->GetLayer() )
                     || !board.GetEnabledLayers().test( item->GetLayer() ) )
                return false;
        }
    }
    for( const auto* zone : board.Zones() )
    {
        // TrackRuleAreas proves that a rule allowing tracks excludes only vias.
        // Footprint transfer never creates or moves a via.
        if( zone->GetDoNotAllowTracks()
            && ( !zone->GetDoNotAllowPads() || !zone->GetDoNotAllowFootprints() ) )
            return false;
    }
    return true;
}

inline void CheckNewNets( const std::set<wxString>& declared,
                          const std::map<wxString, std::set<wxString>>& addedOwners, bool extend )
{
    Require( declared.size() == addedOwners.size() && declared.size() <= 64,
             "The new PCB nets differ from the checked connections." );
    for( const wxString& name : declared )
    {
        const auto found = addedOwners.find( name );
        Require( found != addedOwners.end() && !found->second.empty(),
                 "The proposed nets differ from the new footprints' required pad assignments." );
        Require( !extend || found->second.size() >= 2,
                 "A new net must connect pads on at least two different added parts." );
    }
}

inline void CheckScope( BOARD& board, BOARD& candidate, const DELTA& delta )
{
    Require( board.Footprints().size() <= 64 && board.Tracks().size() <= 512
             && AllObjectsIndexed( board ) && AllObjectsIndexed( candidate ),
             "The PCB exceeds the bounded footprint operation or its object index is inconsistent." );
    const bool extend = !board.Footprints().empty() && std::any_of( delta.parts.begin(), delta.parts.end(),
                              []( const PART& p ){ return p.kind == CHANGE::ADD; } );
    if( delta.outline || std::any_of( delta.parts.begin(), delta.parts.end(),
                                      []( const PART& p ){ return p.kind != CHANGE::ASSOCIATE; } ) )
    {
        // Stage never copies or edits a zone. Prove compares the entire replay
        // with the donor, including every original rule and contour.
        Require( PlacementObstacles( board, extend ) && PlacementObstacles( candidate, extend )
                 && board.Zones().size() == candidate.Zones().size()
                 && board.Tracks().size() == candidate.Tracks().size(),
                 "Retaining tracks and through vias requires a linked two- or four-layer layout. "
                 "Use via-only areas or keepouts excluding tracks, pads and footprints together." );
    }

    if( extend )
        Require( !delta.outline && delta.parts.size() <= 8
                 && board.Footprints().size() + delta.parts.size() <= 16
                 && std::all_of( delta.parts.begin(), delta.parts.end(), []( const PART& p ){ return p.kind == CHANGE::ADD; } ),
                 "Adding to a layout must keep the existing nets, outline and parts unchanged." );
    std::map<wxString, std::set<wxString>> addedOwners;
    for( const PART& part : delta.parts )
    {
        FOOTPRINT& proposed = PartOn( candidate, part );
        Require( !proposed.IsLocked() && !proposed.GetParentGroup(), "The proposed footprint is locked or grouped." );
        for( FOOTPRINT* other : board.Footprints() )
        {
            if( other->m_Uuid == part.uuid )
                continue;
            Require( other->GetReference() != part.ref && ( part.path.empty() || other->GetPath() != part.path ),
                     "The footprint reference or symbol association is already in use." );
        }
        if( part.kind != CHANGE::PLACE )
            Require( proposed.GetPath() == part.path, "The checked symbol association differs from the proposal." );
        if( part.kind != CHANGE::ASSOCIATE )
            Require( proposed.GetLayer() == F_Cu && AtPose( proposed, part ),
                     "The checked footprint differs from its reviewed front-side pose." );
        if( part.kind != CHANGE::ADD )
        {
            FOOTPRINT& original = PartOn( board, part );
            Require( !original.IsLocked() && !original.GetParentGroup()
                     && ( part.kind == CHANGE::ASSOCIATE ? original.GetPath().empty()
                                                         : original.GetLayer() == F_Cu && !AtPose( original, part ) ),
                     "Only an empty symbol association or an unlocked, changed front-side placement can be applied." );
            continue;
        }
        // The worker checks library geometry, individual pin assignments and supplied
        // placement constraints. The receipt binds those exact candidate bytes.
        Require( !board.GetCachedItemById( part.uuid ) && proposed.GetFPID().IsValid()
                 && proposed.GetFPIDAsString() == part.library && !proposed.Pads().empty()
                 && proposed.Zones().empty() && proposed.Groups().empty() && proposed.GetEmbeddedFiles()->IsEmpty()
                 && ( !proposed.GetStaticComponentClass() || proposed.GetStaticComponentClass()->IsEmpty() ),
                 "This footprint addition has a conflicting identity or unsupported library content." );
        for( PAD* pad : proposed.Pads() )
        {
            Require( !extend || pad->GetNetCode() > 0, "Each added pad must have a checked connection." );
            if( pad->GetNetCode() <= 0 )
                continue;
            const wxString name = pad->GetNetname();
            Require( !name.empty() && candidate.FindNet( name ) == pad->GetNet(), "The checked pad has an unresolved net." );
            if( !board.FindNet( name ) )
                addedOwners[name].insert( part.ref );
        }
        proposed.RunOnChildren( [&]( BOARD_ITEM* child ){
            Require( child->m_Uuid != niluuid && child->m_Uuid != board.m_Uuid
                     && !board.GetCachedItemById( child->m_Uuid ) && !child->IsOnLayer( Edge_Cuts )
                     && ( child->Type() == PCB_FIELD_T || child->Type() == PCB_TEXT_T || child->Type() == PCB_SHAPE_T
                          || child->Type() == PCB_PAD_T ),
                     "The new footprint has an existing child identity or unsupported geometry." );
            if( auto* connected = dynamic_cast<BOARD_CONNECTED_ITEM*>( child ) )
                Require( child->Type() == PCB_PAD_T || connected->GetNetCode() <= 0,
                         "A new footprint includes a net-bearing graphic outside the reviewed pad assignments." );
        }, RECURSE_MODE::RECURSE );
    }
    CheckNewNets( delta.nets, addedOwners, extend );
}

// KiCad owns an item once it appears in the relevant board container. Keep
// that distinction even if insertion, UUID indexing or Undo registration throws.
inline bool Contains( BOARD& board, BOARD_ITEM* item )
{
    if( auto* net = dynamic_cast<NETINFO_ITEM*>( item ) )
        return board.FindNet( net->GetNetname() ) == net || board.FindNet( net->GetNetCode() ) == net;
    if( auto* fp = dynamic_cast<FOOTPRINT*>( item ) )
        return std::find( board.Footprints().begin(), board.Footprints().end(), fp ) != board.Footprints().end();
    return std::find( board.Drawings().begin(), board.Drawings().end(), item ) != board.Drawings().end();
}

inline void Insert( BOARD& board, std::unique_ptr<BOARD_ITEM> owner, BOARD_COMMIT* commit )
{
    auto* item = owner.get();
    Require( item->m_Uuid != niluuid && item->m_Uuid != board.m_Uuid && !board.GetCachedItemById( item->m_Uuid ),
             "A proposed PCB item identity is already in use." );
    if( auto* fp = dynamic_cast<FOOTPRINT*>( item ) )
        fp->RunOnChildren( [&]( BOARD_ITEM* child ){
            Require( !board.GetCachedItemById( child->m_Uuid ), "A new footprint child identity is already in use." );
        }, RECURSE_MODE::RECURSE );
    try
    {
        board.Add( item, commit ? ADD_MODE::INSERT : ADD_MODE::BULK_APPEND, !commit );
        Require( Contains( board, item ) && board.GetCachedItemById( item->m_Uuid ) == item,
                 "KiCad could not index the new item." );
        if( commit )
        {
            commit->Added( item );
            Require( commit->GetStatus( item ) == ( CHT_ADD | CHT_DONE ), "KiCad could not register the new item for Undo." );
        }
        owner.release();
    }
    catch( ... )
    {
        if( Contains( board, item ) )
        {
            owner.release();
            if( !commit || commit->GetStatus( item ) != ( CHT_ADD | CHT_DONE ) )
            {
                board.Remove( item, commit ? REMOVE_MODE::NORMAL : REMOVE_MODE::BULK );
                if( !Contains( board, item ) )
                    owner.reset( item );
            }
        }
        throw;
    }
}

inline void AddOutline( BOARD& board, BOARD& candidate, const RECTANGLE& outline, BOARD_COMMIT* commit )
{
    for( BOARD_ITEM* existing : board.Drawings() )
        Require( !existing->IsOnLayer( Edge_Cuts ), "An outline already exists on the current board." );
    for( FOOTPRINT* fp : board.Footprints() )
        fp->RunOnChildren( [&]( BOARD_ITEM* child ){
            Require( !child->IsOnLayer( Edge_Cuts ), "The board has a footprint with an existing outline or cutout." );
        }, RECURSE_MODE::RECURSE );

    const auto& [lo, hi] = outline;
    const std::array<VECTOR2I, 4> corners{ lo, VECTOR2I( hi.x, lo.y ), hi, VECTOR2I( lo.x, hi.y ) };
    std::set<int> sides;
    bool rectangle = false;
    std::vector<std::unique_ptr<BOARD_ITEM>> shapes;
    for( BOARD_ITEM* item : candidate.Drawings() )
    {
        if( !item->IsOnLayer( Edge_Cuts ) )
            continue;
        auto* edge = dynamic_cast<PCB_SHAPE*>( item );
        Require( edge && edge->GetLayer() == Edge_Cuts && edge->GetLayerSet().count() == 1 && !edge->IsLocked()
                 && !edge->GetParentGroup() && edge->GetWidth() == 50000 && edge->GetNetCode() <= 0
                 && ( edge->GetLineStyle() == LINE_STYLE::SOLID || edge->GetLineStyle() == LINE_STYLE::DEFAULT )
                 && edge->GetFillMode() == FILL_T::NO_FILL,
                 "The checked board needs a plain, unfilled 0.05 mm Edge.Cuts rectangle." );
        const auto start = edge->GetStart(), end = edge->GetEnd();
        const auto i = std::find( corners.begin(), corners.end(), start ) - corners.begin();
        const auto j = std::find( corners.begin(), corners.end(), end ) - corners.begin();
        Require( i < 4 && j < 4 && i != j, "An outline endpoint differs from the reviewed rectangle." );
        if( edge->GetShape() == SHAPE_T::RECTANGLE )
        {
            Require( !rectangle && std::abs( i - j ) == 2 && edge->GetCornerRadius() == 0,
                     "The outline has a duplicated rectangle or altered corners." );
            rectangle = true;
        }
        else
        {
            Require( edge->GetShape() == SHAPE_T::SEGMENT && std::abs( i - j ) != 2
                     && sides.insert( ( i + 1 ) % 4 == j ? i : j ).second,
                     "The outline contains an extra or incorrect edge." );
        }
        auto shape = std::make_unique<PCB_SHAPE>( &board, edge->GetShape() );
        shape->SetUuid( edge->m_Uuid );
        shape->SetStart( start );
        shape->SetEnd( end );
        shape->SetLayer( Edge_Cuts );
        shape->SetWidth( 50000 );
        shape->SetLineStyle( edge->GetLineStyle() );
        shape->SetFilled( false );
        shapes.push_back( std::move( shape ) );
    }
    Require( ( rectangle && sides.empty() ) || ( !rectangle && sides.size() == 4 ),
             "The checked outline does not form the complete supplied rectangle." );
    for( auto& shape : shapes )
        Insert( board, std::move( shape ), commit );
}

inline void Stage( BOARD& board, BOARD& donor, const DELTA& delta, BOARD_COMMIT* commit, bool rollbackTrial = false )
{
    CheckScope( board, donor, delta );
    auto staged = [&]{
        if( rollbackTrial )
            throw CAPTURE_REFUSAL( "The owned rollback control stopped the staged footprint transaction." );
    };
    // KiCad Undo traverses the list in reverse. Removed footprints keep their
    // pad pointers to these net objects until Redo inserts nets and then parts.
    for( const wxString& name : delta.nets )
    {
        Insert( board, std::make_unique<NETINFO_ITEM>( &board, name ), commit );
        staged();
    }
    if( delta.outline )
    {
        AddOutline( board, donor, *delta.outline, commit );
        staged();
    }
    for( const PART& part : delta.parts )
    {
        if( part.kind == CHANGE::ADD )
        {
            // Take only the checked new footprint. Preserve its complete object
            // and child UUIDs; the stock copy constructor renews mandatory fields.
            FOOTPRINT& fp = PartOn( donor, part );
            donor.Remove( &fp, REMOVE_MODE::BULK );
            std::unique_ptr<FOOTPRINT> owned( &fp );
            fp.SetParent( &board );
            fp.SetStaticComponentClass( board.GetComponentClassManager().GetNoneComponentClass() );
            fp.InvalidateComponentClassCache();
            fp.RunOnChildren( [&]( BOARD_ITEM* child ){
                if( auto* connected = dynamic_cast<BOARD_CONNECTED_ITEM*>( child ) )
                {
                    auto* net = connected->GetNetCode() > 0 ? board.FindNet( connected->GetNetname() ) : board.FindNet( 0 );
                    Require( net != nullptr, "KiCad could not bind the footprint's pads to this PCB." );
                    connected->SetNet( net );
                }
            }, RECURSE_MODE::RECURSE );
            Insert( board, std::move( owned ), commit );
            Require( FootprintIndexMatches( board, fp ), "KiCad could not index all new footprint children." );
        }
        else
        {
            FOOTPRINT& fp = PartOn( board, part );
            if( commit )
            {
                auto image = ExactPcbUndoImage( board, fp );
                Require( image != nullptr, "KiCad could not make an exact Undo image of the current footprint." );
                commit->Modified( &fp, image.get() );
                Require( commit->GetStatus( &fp ) == CHT_MODIFY, "KiCad could not register the footprint for Undo." );
                image.release();
            }
            if( part.kind == CHANGE::ASSOCIATE )
                fp.SetPath( part.path );
            else
            {
                fp.SetOrientationDegrees( part.degrees );
                fp.SetPosition( part.at );
            }
        }
        staged();
    }
}

struct PROOF { DELTA delta; std::string expected; };

inline PROOF Prove( const PCB_CAPTURE& captured, const CHECKED_PCB& checked, const nlohmann::json& receipt )
{
    Require( IsFootprintTransferRequest( captured.revision.request ), "A fabrication review cannot authorize PCB footprint edits." );
    DELTA delta = Decode( captured, checked, receipt );
    auto original = ReadBoard( checked.before );
    auto candidate = ReadBoard( checked.after );
    const auto before = SerializePcb( *original );
    Require( SameDetachedPcb( before, captured.revision.live ), "The native source board differs from the captured editor." );
    const auto expected = SerializePcb( *candidate );
    Require( !expected.empty() && !SameDetachedPcb( before, expected ), "The proposal does not change this board." );
    Stage( *original, *candidate, delta, nullptr );
    Require( SameDetachedPcb( SerializePcb( *original ), expected ) && original->BuildConnectivity()
             && SameDetachedPcb( SerializePcb( *original ), expected ),
             "Replaying the reviewed footprint changes did not reproduce the complete checked PCB and native nets." );
    return { std::move( delta ), expected };
}
}

inline std::shared_ptr<KIGFX::VIEW_OVERLAY> DrawPcbFootprintTransfer(
        KIGFX::VIEW& view, const PCB_CAPTURE& captured, const CHECKED_PCB& checked, const nlohmann::json& delta,
        BOX2I* proposalBounds = nullptr )
{
    using namespace PCB_FOOTPRINT_DETAIL;
    try
    {
        const auto proof = Prove( captured, checked, delta );
        auto candidate = ReadBoard( checked.after );
        BOX2I bounds;
        auto overlay = view.MakeOverlay();
        overlay->SetIsFill( false );
        overlay->SetIsStroke( true );
        overlay->SetLineWidth( 100000 );
        overlay->SetStrokeColor( KIGFX::COLOR4D( 0.18, 0.82, 0.88, 1.0 ) );
        if( proof.delta.outline )
        {
            overlay->Rectangle( VECTOR2D( proof.delta.outline->min ), VECTOR2D( proof.delta.outline->max ) );
            bounds.Merge( proof.delta.outline->min );
            bounds.Merge( proof.delta.outline->max );
        }
        overlay->SetGlyphSize( VECTOR2I( 750000, 750000 ) );
        for( const auto& part : proof.delta.parts )
        {
            const auto& fp = PartOn( *candidate, part );
            overlay->SetStrokeColor( part.kind == CHANGE::ASSOCIATE ? KIGFX::COLOR4D( 0.18, 0.82, 0.88, 1.0 )
                                                                      : KIGFX::COLOR4D( 1.0, 0.68, 0.20, 1.0 ) );
            overlay->Polygon( fp.GetBoundingHull() );
            for( const PAD* pad : fp.Pads() )
            {
                if( pad->IsOnLayer( F_Cu ) )
                    overlay->Polygon( *pad->GetEffectivePolygon( F_Cu ) );
                if( pad->GetNumber() == wxS( "1" ) )
                    overlay->Cross( VECTOR2D( pad->GetPosition() ), 450000 );
            }
            const auto bbox = fp.GetBoundingBox( false );
            bounds.Merge( bbox );
            const auto drawLabel = [&]( const PCB_FIELD& label, const KIGFX::COLOR4D& color )
            {
                // Use the donor's text transform, including the checked offset and rotation.
                // The view copies these polygons. No pointer into the donor survives.
                SHAPE_POLY_SET ink;
                label.TransformTextToPolySet( ink, 0, label.GetMaxError(), ERROR_INSIDE );
                // GAL draws only the outer contours of this uncached overlay.
                // Join the holes of glyphs such as 8 and P to their outline.
                // This is a display copy, never the candidate field geometry.
                ink.Fracture();
                Require( ink.OutlineCount() > 0, "The proposed label could not be drawn." );
                bounds.Merge( label.GetBoundingBox() );
                overlay->SetIsStroke( false );
                overlay->SetIsFill( true );
                overlay->SetFillColor( color );
                overlay->Polygon( ink );
                overlay->SetIsFill( false );
                overlay->SetIsStroke( true );
            };
            if( part.kind == CHANGE::ADD )
            {
                const auto& label = fp.Reference();
                if( label.IsVisible() && label.GetLayer() == F_SilkS )
                    drawLabel( label, KIGFX::COLOR4D( 1.0, 0.82, 0.38, 1.0 ) );

                // Show the checked fabrication field separately from the yellow
                // printed identifier. Do not expand variables into the preview.
                const auto& value = fp.Value();
                const auto& text = value.GetText();
                if( proof.delta.outline && value.IsVisible() && value.GetLayer() == F_Fab
                    && text.size() <= 32 && text.find_first_not_of( wxS( " " ) ) != wxString::npos
                    && text.find_first_not_of( wxS( "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 .%+/_-" ) )
                            == wxString::npos )
                    drawLabel( value, KIGFX::COLOR4D( 0.61, 0.87, 1.0, 1.0 ) );
            }
            else
                overlay->BitmapText( part.ref, VECTOR2I( bbox.GetCenter().x, bbox.GetTop() - 650000 ), ANGLE_0 );
        }
        view.Update( overlay.get() );
        if( proposalBounds ) *proposalBounds = bounds;
        return overlay;
    }
    catch( ... )
    {
        return {};
    }
}

inline APPLY_RESULT ApplyPcbFootprintTransfer( PCB_EDIT_FRAME& frame, const PCB_CAPTURE& captured,
                                               const CHECKED_PCB& checked, const nlohmann::json& delta,
                                               std::string* verifiedLive = nullptr )
{
    using namespace PCB_FOOTPRINT_DETAIL;
    BOARD* live = frame.GetBoard();
    PROOF proof;
    std::unique_ptr<BOARD> donor;
    std::map<wxString, std::pair<const NETINFO_ITEM*, int>> originalNets;
    const auto state = [&]{ return CapturePcbFootprintTransfer( frame, captured.revision.request ); };
    const auto matches = [&]( const std::string& bytes, bool after ){
        auto fresh = state();
        if( !fresh || !fresh->refusal.empty() || live != frame.GetBoard()
            || fresh->revision.document != captured.revision.document || fresh->revision.saved != captured.revision.saved
            || fresh->revision.selection != captured.revision.selection || !AllObjectsIndexed( *live )
            || !( after ? SameDetachedPcb( fresh->revision.live, bytes ) : fresh->revision.live == bytes ) )
            return false;
        if( live->GetNetInfo().GetNetCount() != originalNets.size() + ( after ? proof.delta.nets.size() : 0 ) )
            return false;
        for( const auto& [name, original] : originalNets )
            if( live->FindNet( name ) != original.first || live->FindNet( original.second ) != original.first )
                return false;
        if( after )
        {
            for( const auto& name : proof.delta.nets )
                if( !live->FindNet( name ) )
                    return false;
            for( const PART& part : proof.delta.parts )
                for( PAD* pad : PartOn( *live, part ).Pads() )
                    if( pad->GetNetCode() > 0 && pad->GetNet() != live->FindNet( pad->GetNetname() ) )
                        return false;
            if( verifiedLive ) *verifiedLive = std::move( fresh->revision.live );
        }
        return true;
    };
    try
    {
        auto fresh = state();
        if( !live || !fresh || !fresh->refusal.empty() || !( fresh->revision == captured.revision )
            || fresh->structuredRequest != captured.structuredRequest )
            return APPLY_RESULT::REFUSED;
        proof = Prove( captured, checked, delta );
        donor = ReadBoard( checked.after );
        for( auto* net : live->GetNetInfo() )
            originalNets.emplace( net->GetNetname(), std::pair{ net, net->GetNetCode() } );
        // A footprint swap during pre-publication Revert replaces its owned
        // children. A retained selection must never point into a discarded image.
        auto* selector = frame.GetToolManager()->GetTool<PCB_SELECTION_TOOL>();
        for( EDA_ITEM* item : selector->GetSelection() )
            if( FOOTPRINT* owner = static_cast<BOARD_ITEM*>( item )->GetParentFootprint() )
                for( const PART& part : proof.delta.parts )
                    if( owner->m_Uuid == part.uuid )
                        return APPLY_RESULT::REFUSED;
        if( !matches( captured.revision.live, false ) )
            return APPLY_RESULT::REFUSED;
    }
    catch( ... )
    {
        return APPLY_RESULT::REFUSED;
    }

    const int undo = frame.GetUndoCommandCount(), redo = frame.GetRedoCommandCount();
    const auto undoName = frame.GetUndoActionDescription(), redoName = frame.GetRedoActionDescription();
    const bool wasDirty = frame.IsContentModified();
    wxString probe, abort;
    const bool rollbackTrial = wxGetEnv( wxS( "COPPERPATH_NATIVE_PROOF_READBACK" ), &probe ) && probe == "1"
            && wxGetEnv( wxS( "COPPERPATH_NATIVE_FOOTPRINT_ROLLBACK" ), &abort ) && abort == "1";
    const wxString label = wxS( "Copperpath checked footprints" );
    BOARD_COMMIT commit( &frame );
    bool publishing = false;
    try
    {
        Stage( *live, *donor, proof.delta, &commit, rollbackTrial );
        if( matches( proof.expected, true ) )
        {
            publishing = true;
            commit.Push( label, SKIP_TEARDROPS | SKIP_ENTERED_GROUP | ZONE_FILL_OP );
            const int limit = frame.GetMaxUndoItems();
            const int expectedUndo = limit > 0 && undo >= limit ? limit : undo + 1;
            return matches( proof.expected, true ) && frame.GetUndoCommandCount() == expectedUndo
                   && frame.GetRedoCommandCount() == 0 && frame.GetUndoActionDescription() == label
                   ? APPLY_RESULT::VERIFIED : APPLY_RESULT::UNCERTAIN;
        }
    }
    catch( ... )
    {
        if( publishing )
            return APPLY_RESULT::UNCERTAIN;
    }
    try
    {
        if( !commit.Empty() )
            commit.Revert();
        return matches( captured.revision.live, false ) && frame.IsContentModified() == wasDirty
               && frame.GetUndoCommandCount() == undo && frame.GetRedoCommandCount() == redo
               && frame.GetUndoActionDescription() == undoName && frame.GetRedoActionDescription() == redoName
               ? APPLY_RESULT::REFUSED : APPLY_RESULT::UNCERTAIN;
    }
    catch( ... )
    {
        return APPLY_RESULT::UNCERTAIN;
    }
}
} // namespace COPPERPATH_NATIVE
