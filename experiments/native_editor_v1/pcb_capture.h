// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_native_pane.h"

#include <algorithm>
#include <filesystem>
#include <memory>
#include <string_view>
#include <sys/stat.h>

#include <google/protobuf/any.pb.h>
#include <base_screen.h>
#include <board.h>
#include <board_design_settings.h>
#include <board_commit.h>
#include <footprint.h>
#include <kicad_clipboard.h>
#include <pad.h>
#include <pcb_edit_frame.h>
#include <pcb_track.h>
#include <pcb_io/kicad_sexpr/pcb_io_kicad_sexpr.h>
#include <project.h>
#include <project/net_settings.h>
#include <string_utils.h>
#include <tool/tool_manager.h>
#include <tools/pcb_selection_tool.h>

namespace COPPERPATH_NATIVE
{
inline bool IsPcbReferenceTask()
{
    static const bool active = []{
        wxString operation;
        return wxGetEnv( wxS( "COPPERPATH_NATIVE_OPERATION" ), &operation )
                && operation == wxS( "pcb.reference.translate" );
    }();
    return active;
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
                          settings.m_DrcExclusionComments };
    auto& loaded = LoadedPcbPolicy();
    try
    {
        loaded.defaultRouteClass = PcbDefaultRouteClass( settings );
        if( !loaded.defaultRouteClass.empty() )
        {
            // The native copy constructor registers against the source project's
            // settings. Assign to a detached instance to keep inspection read-only.
            loaded.routeSettings = std::make_shared<BOARD_DESIGN_SETTINGS>( nullptr, "" );
            *loaded.routeSettings = settings;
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
    return settings == *loaded.routeSettings && PcbDefaultRouteClass( settings ) == loaded.defaultRouteClass;
}

inline FOOTPRINT* ReferenceOwner( BOARD_ITEM* aItem )
{
    if( auto* fp = dynamic_cast<FOOTPRINT*>( aItem ) )
        return fp;
    auto* field = dynamic_cast<PCB_FIELD*>( aItem );
    return field && field->IsReference() ? field->GetParentFootprint() : nullptr;
}

inline wxString PcbLabel( const wxString& aText )
{
    // One readable row per pad, even when project text includes whitespace.
    wxString label = UnescapeString( aText.Left( 256 ) );
    label.Replace( wxS( "\n" ), wxS( " " ) );
    label.Replace( wxS( "\r" ), wxS( " " ) );
    label.Replace( wxS( "\t" ), wxS( " " ) );
    if( aText.Length() > 256 )
        label += wxS( "…" );
    return label;
}

inline wxString PcbAssignedNet( const BOARD& aBoard, const BOARD_CONNECTED_ITEM& aItem )
{
    const int code = aItem.GetNetCode();
    if( !aItem.GetNet() || code < 0 || aBoard.FindNet( code ) != aItem.GetNet() )
        return wxS( "Assignment unavailable" );
    if( code == 0 )
        return wxS( "No net assigned" );
    return aItem.GetNetname().IsEmpty() ? wxString( wxS( "Assignment unavailable" ) )
                                         : PcbLabel( aItem.GetNetname() );
}

inline wxString PcbPadAssignment( const BOARD& aBoard, const PAD& aPad )
{
    const wxString number = aPad.GetNumber().IsEmpty() ? wxString( wxS( "Unnumbered pad" ) )
                                                       : wxS( "Pad " ) + PcbLabel( aPad.GetNumber() );
    return number + wxS( "   " ) + PcbAssignedNet( aBoard, aPad );
}

inline std::optional<SELECTION_FACTS> ReadPcbSelection( PCB_EDIT_FRAME& aFrame,
        const wxString& aPreparedDocument, wxString& aDocument )
{
    BOARD* board = aFrame.GetBoard();
    aDocument = board ? aFrame.Prj().AbsolutePath( board->GetFileName() ) : wxString();
    auto* tools = aFrame.GetToolManager();
    auto* selector = tools ? tools->GetTool<PCB_SELECTION_TOOL>() : nullptr;
    if( !board || !selector || selector->GetSelection().Size() != 1 || selector->GetSelection().IsHover() )
        return std::nullopt;

    auto* item = dynamic_cast<BOARD_ITEM*>( *selector->GetSelection().begin() );
    if( !item || item->GetBoard() != board || board->GetCachedItemById( item->m_Uuid ) != item )
        return std::nullopt;

    const bool referenceTask = IsPcbReferenceTask() && aDocument == aPreparedDocument;
    const bool inspect = !aDocument.IsEmpty() && ( aDocument != aPreparedDocument || referenceTask );
    wxString label, assignments;
    if( referenceTask )
    {
        if( FOOTPRINT* owner = ReferenceOwner( item ) )
        {
            PCB_FIELD& field = owner->Reference();
            return SELECTION_FACTS{ aDocument, field.m_Uuid.AsString(),
                    PcbLabel( owner->GetReference() ) + wxS( " · Reference label" ), wxEmptyString,
                    field.GetPosition(), field.GetBoundingBox(), pcbIUScale.IU_PER_MM,
                    aFrame.GetBoard()->GetLayerName( field.GetLayer() ) };
        }
    }
    if( auto* footprint = dynamic_cast<FOOTPRINT*>( item ) )
    {
        label = wxS( "Footprint " ) + PcbLabel( footprint->GetReference() );
        if( inspect )
        {
            const auto& pads = footprint->Pads();
            constexpr size_t limit = 12;
            assignments = wxString::Format( wxS( "Assigned nets · %zu pads" ), pads.size() );
            for( size_t i = 0; i < std::min( limit, pads.size() ); ++i )
                assignments += wxS( "\n" ) + PcbPadAssignment( *board, *pads[i] );
            if( pads.size() > limit )
                assignments += wxS( "\nShowing the first 12. Select a pad to inspect it." );
        }
    }
    else if( auto* pad = dynamic_cast<PAD*>( item ); inspect && pad && pad->GetParentFootprint() )
    {
        label = PcbLabel( pad->GetParentFootprint()->GetReference() ) + wxS( " · selected pad" );
        assignments = wxS( "Assigned net\n" ) + PcbPadAssignment( *board, *pad );
    }
    else if( auto* trace = dynamic_cast<PCB_TRACK*>( item ); inspect && trace )
    {
        label = trace->Type() == PCB_VIA_T ? wxS( "Via" ) : wxS( "Copper trace" );
        assignments = wxS( "Assigned net\n" ) + PcbAssignedNet( *board, *trace );
    }
    else
        return std::nullopt;

    wxString routeNet;
    if( referenceTask && !selector->GetEnteredGroup() && ( item->Type() == PCB_PAD_T || item->Type() == PCB_TRACE_T ) )
    {
        auto* connected = static_cast<BOARD_CONNECTED_ITEM*>( item );
        auto* net = connected->GetNet();
        if( net && connected->GetNetCode() > 0 && board->FindNet( connected->GetNetCode() ) == net
            && !net->GetNetname().IsEmpty() )
            routeNet = PcbLabel( net->GetNetname() );
    }
    return SELECTION_FACTS{ aDocument, item->m_Uuid.AsString(), label, wxEmptyString,
            item->GetPosition(), item->GetBoundingBox(), pcbIUScale.IU_PER_MM, assignments, routeNet };
}

inline std::string SerializePcb( BOARD& aBoard )
{
    std::string content;
    CLIPBOARD_IO serializer;
    serializer.SetWriter( [&]( const wxString& aContents )
    {
        auto utf8 = aContents.ToUTF8();

        if( utf8.data() )
            content.assign( utf8.data(), utf8.length() );
    } );
    serializer.SaveBoard( wxEmptyString, &aBoard, nullptr );
    return content;
}

inline bool FootprintIndexMatches( const BOARD& aBoard, const FOOTPRINT& aFootprint )
{
    bool exact = aBoard.GetCachedItemById( aFootprint.m_Uuid ) == &aFootprint;
    aFootprint.RunOnChildren( [&]( BOARD_ITEM* aChild ){
        exact &= aBoard.GetCachedItemById( aChild->m_Uuid ) == aChild;
    }, RECURSE_MODE::RECURSE );
    return exact;
}

inline nlohmann::json PcbProjectDigests( const wxString& aDocument )
{
    wxFileName file( aDocument );
    nlohmann::json hashes = nlohmann::json::object();
    const std::filesystem::path folder( file.GetPath().ToStdString( wxConvUTF8 ) );
    for( const auto* table : { "fp-lib-table", "sym-lib-table" } )
        if( std::filesystem::symlink_status( folder / table ).type() != std::filesystem::file_type::not_found )
            throw CAPTURE_REFUSAL( "This label check requires the shipped libraries. The project has a local library table." );
    for( const auto* ext : { "kicad_pcb", "kicad_pro", "kicad_sch", "kicad_dru", "kicad_prl" } )
    {
        file.SetExt( wxString::FromUTF8( ext ) );
        const auto path = std::filesystem::path( file.GetFullPath().ToStdString( wxConvUTF8 ) );
        if( !std::filesystem::exists( std::filesystem::symlink_status( path ) )
            && ( std::string_view( ext ) == "kicad_dru" || std::string_view( ext ) == "kicad_prl" ) )
            continue;
        struct stat st{};
        if( std::filesystem::canonical( path ) != path || lstat( path.c_str(), &st ) != 0
            || !S_ISREG( st.st_mode ) || st.st_nlink != 1 || st.st_size <= 0 || st.st_size > 512 * 1024 )
            throw CAPTURE_REFUSAL( "Choose a complete saved project with unlinked design files up to 512 KiB each." );
        wxFile input( file.GetFullPath() );
        std::string data( st.st_size, '\0' );
        if( !input.IsOpened() || input.Read( data.data(), data.size() ) != st.st_size )
            throw CAPTURE_REFUSAL( "The saved project changed while Copperpath was reading it." );
        hashes[file.GetFullName().ToStdString( wxConvUTF8 )] = Sha256Hex( data );
    }
    return hashes;
}

inline PCB_CAPTURE CapturePcbReference( PCB_EDIT_FRAME& aFrame, FOOTPRINT& aOwner, const wxString& aDocument,
                                        const std::string& aRequest )
{
    PCB_FIELD& field = aOwner.Reference();
    if( !LivePcbPolicyMatches( aFrame ) )
        throw CAPTURE_REFUSAL( "The drawing sheet or design rules changed. Restore the saved settings or reopen the project before checking a move." );
    BOARD& board = *aFrame.GetBoard();
    if( aOwner.GetLayer() != F_Cu || aOwner.GetOrientation() != ANGLE_0
        || aOwner.IsLocked() || aOwner.GetParentGroup() || !aOwner.Groups().empty()
        || field.IsLocked() || field.GetParentGroup() || !FootprintIndexMatches( board, aOwner )
        || field.GetLayer() != F_SilkS || !field.IsVisible() )
        throw CAPTURE_REFUSAL( "Choose a visible, unlocked reference on an ungrouped, unrotated front footprint." );
    const auto live = SerializePcb( board );
    if( live.empty() || live.size() > 512 * 1024 )
        throw CAPTURE_REFUSAL( "The current PCB capture exceeds the 512 KiB live-check limit." );
    const auto saved = PcbProjectDigests( aDocument );
    const auto ref = aOwner.GetReference().ToStdString( wxConvUTF8 );
    const auto document = aDocument.ToStdString( wxConvUTF8 );
    const auto instance = document + "@" + std::to_string( reinterpret_cast<std::uintptr_t>( &board ) );
    const std::array<int, 2> origin{ field.GetPosition().x, field.GetPosition().y };
    const auto id = field.m_Uuid.AsStdString();
    nlohmann::json context{
        { "operation", "pcb.reference.translate" }, { "document", document }, { "instance", instance },
        { "sheet", nullptr }, { "revision_sha256", Sha256Hex( live ) }, { "saved_sha256", saved },
        { "target_id", id }, { "parent_id", aOwner.m_Uuid.AsStdString() }, { "reference", ref },
        { "from_iu", origin }
    };
    nlohmann::json request{ { "schema", "copperpath.editor-request/1" }, { "context", context },
                            { "request", aRequest } };
    return { { instance, id, live, saved.dump(), aRequest }, ref, origin, request.dump() };
}

// KiCad 10.0.8's undo clone gives mandatory fields fresh IDs and omits unit metadata.
// Child clones can also displace live children in the board's UUID index.
inline std::unique_ptr<EDA_ITEM> ExactPcbUndoImage( BOARD& aBoard, FOOTPRINT& aFootprint )
{
    std::unique_ptr<EDA_ITEM> owner;
    try
    {
        owner.reset( BOARD_COMMIT::MakeImage( &aFootprint ) );
    }
    catch( ... )
    {
        aBoard.CacheChildrenById( &aFootprint );
        throw;
    }
    aBoard.CacheChildrenById( &aFootprint );
    auto* image = dynamic_cast<FOOTPRINT*>( owner.get() );
    if( !image || !FootprintIndexMatches( aBoard, aFootprint ) )
        return nullptr;

    bool detached = !image->IsIndexedInBoard();
    image->RunOnChildren( [&]( BOARD_ITEM* aChild ){ detached &= !aChild->IsIndexedInBoard(); },
                          RECURSE_MODE::RECURSE );
    if( !detached )
        return nullptr;

    const FOOTPRINT& original = aFootprint;
    for( PCB_FIELD* field : image->GetFields() )
    {
        if( field->IsMandatory() )
        {
            const PCB_FIELD* source = original.GetField( field->GetId() );
            if( !source )
                return nullptr;
            field->SetUuid( source->m_Uuid );
        }
    }
    image->SetUnitInfo( original.GetUnitInfo() );

    CLIPBOARD_IO writer;
    STRING_FORMATTER output;
    writer.SetBoard( &aBoard );
    writer.SetOutputFormatter( &output );
    writer.Format( &original );
    const std::string before = output.GetString();
    output.Clear();
    writer.Format( image );
    if( before.empty() || before != output.GetString() )
        return nullptr;

    return owner;
}

inline std::optional<PCB_CAPTURE> CapturePcbMove( PCB_EDIT_FRAME& aFrame, const std::string& aRequest )
{
    BOARD* board = aFrame.GetBoard();
    TOOL_MANAGER* tools = aFrame.GetToolManager();
    auto* tool = tools ? tools->GetTool<PCB_SELECTION_TOOL>() : nullptr;

    if( !board || !tool || tool->GetSelection().Size() != 1 || tool->GetSelection().IsHover()
        || ( tools->GetCurrentTool() && tools->GetCurrentTool() != tool ) )
        return std::nullopt;

    auto* item = dynamic_cast<BOARD_ITEM*>( *tool->GetSelection().begin() );
    auto* footprint = dynamic_cast<FOOTPRINT*>( item );
    wxString document = aFrame.Prj().AbsolutePath( board->GetFileName() );
    wxString expected;

    if( IsPcbReferenceTask() )
    {
        if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &expected ) || expected != document
            || !item || item->GetBoard() != board || tool->GetEnteredGroup() )
            return std::nullopt;
        FOOTPRINT* owner = ReferenceOwner( item );
        if( !owner )
            throw CAPTURE_REFUSAL( "Select a footprint or its Reference text. Pads and traces can be inspected." );
        return CapturePcbReference( aFrame, *owner, document, aRequest );
    }
    if( !footprint || footprint->IsLocked() || footprint->GetParentGroup() || tool->GetEnteredGroup()
        || !footprint->Groups().empty() || !FootprintIndexMatches( *board, *footprint )
        || !wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &expected ) || document != expected
        || ( footprint->GetReference() != wxS( "J1" ) && footprint->GetReference() != wxS( "J2" ) ) )
        return std::nullopt;

    std::string saved;
    wxFileName file( document );
    file.SetExt( wxS( "kicad_dru" ) );

    if( wxFileExists( file.GetFullPath() ) )
        return std::nullopt;

    for( const wxString& suffix : { wxS( "kicad_pcb" ), wxS( "kicad_pro" ), wxS( "kicad_sch" ) } )
    {
        file.SetExt( suffix );
        wxFile input( file.GetFullPath() );
        wxFileOffset count = input.IsOpened() ? input.Length() : 0;

        if( count <= 0 || count > 512 * 1024 )
            return std::nullopt;

        std::string data( static_cast<size_t>( count ), '\0' );

        if( input.Read( data.data(), data.size() ) != count )
            return std::nullopt;

        saved += std::to_string( count ) + ":" + data;
    }

    std::string live = SerializePcb( *board );

    if( live.empty() || live.size() > 512 * 1024 )
        return std::nullopt;

    const VECTOR2I position = footprint->GetPosition();
    return PCB_CAPTURE{
        { document.ToStdString() + "@" + std::to_string( reinterpret_cast<std::uintptr_t>( board ) ),
          footprint->m_Uuid.AsStdString(), std::move( live ), std::move( saved ), aRequest },
        footprint->GetReference().ToStdString(), { position.x, position.y }
    };
}

inline APPLY_RESULT ApplyPcbMove( PCB_EDIT_FRAME& aFrame, const MOVE& aMove,
                                  const PCB_CAPTURE& aCaptured, const CHECKED_PCB& aChecked )
{
    if( !aMove.IsSmallTranslation() )
        return APPLY_RESULT::REFUSED;

    const VECTOR2I offset( aMove.to[0] - aMove.from[0], aMove.to[1] - aMove.from[1] );

    BOARD* live = aFrame.GetBoard();
    FOOTPRINT* selected = nullptr;
    std::string expected;

    try
    {
        auto fresh = CapturePcbMove( aFrame, aCaptured.revision.request );

        if( !live || !fresh || !( fresh->revision == aCaptured.revision )
            || fresh->revision.selection != aMove.selection || fresh->from != aMove.from )
            return APPLY_RESULT::REFUSED;

        for( FOOTPRINT* footprint : live->Footprints() )
        {
            const auto& id = IsPcbReferenceTask() ? footprint->Reference().m_Uuid : footprint->m_Uuid;
            if( id.AsStdString() == aMove.selection )
                selected = footprint;
        }

        PCB_IO_KICAD_SEXPR parser;
        std::unique_ptr<BOARD_ITEM> before( parser.Parse( wxString::FromUTF8( aChecked.before ) ) );
        std::unique_ptr<BOARD_ITEM> after( parser.Parse( wxString::FromUTF8( aChecked.after ) ) );
        BOARD* detachedBefore = dynamic_cast<BOARD*>( before.get() );
        BOARD* detachedAfter = dynamic_cast<BOARD*>( after.get() );

        if( !selected || !detachedBefore || !detachedAfter
            || SerializePcb( *detachedBefore ) != aCaptured.revision.live )
            return APPLY_RESULT::REFUSED;

        expected = SerializePcb( *detachedAfter );

        if( expected.empty() || expected == aCaptured.revision.live )
            return APPLY_RESULT::REFUSED;
    }
    catch( ... )
    {
        return APPLY_RESULT::REFUSED;
    }

    BOARD_COMMIT commit( &aFrame );
    const int undo = aFrame.GetUndoCommandCount(), redo = aFrame.GetRedoCommandCount();
    const wxString undoName = aFrame.GetUndoActionDescription(), redoName = aFrame.GetRedoActionDescription();
    bool pushing = false;

    try
    {
        auto image = ExactPcbUndoImage( *live, *selected );
        if( !image )
            return APPLY_RESULT::REFUSED;
        commit.Modified( selected, image.get() );
        image.release();  // KiCad now owns the checked undo image.
        if( IsPcbReferenceTask() )
            selected->Reference().Move( offset );
        else
            selected->Move( offset );

        if( SerializePcb( *live ) == expected )
        {
            pushing = true;
            commit.Push( IsPcbReferenceTask() ? wxS( "Copperpath Reference label move" )
                                               : wxS( "Copperpath checked component move" ) );
            return SerializePcb( *live ) == expected && FootprintIndexMatches( *live, *selected )
                    ? APPLY_RESULT::VERIFIED : APPLY_RESULT::UNCERTAIN;
        }
    }
    catch( ... )
    {
        if( pushing )
            return APPLY_RESULT::UNCERTAIN;
    }

    try
    {
        commit.Revert();
        return SerializePcb( *live ) == aCaptured.revision.live && FootprintIndexMatches( *live, *selected )
                && aFrame.GetUndoCommandCount() == undo && aFrame.GetRedoCommandCount() == redo
                && aFrame.GetUndoActionDescription() == undoName && aFrame.GetRedoActionDescription() == redoName
                ? APPLY_RESULT::REFUSED : APPLY_RESULT::UNCERTAIN;
    }
    catch( ... )
    {
        return APPLY_RESULT::UNCERTAIN;
    }
}
}
