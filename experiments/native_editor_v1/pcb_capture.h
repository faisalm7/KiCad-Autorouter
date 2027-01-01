// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_native_pane.h"

#include <algorithm>
#include <filesystem>
#include <iterator>
#include <memory>
#include <string_view>
#include <unordered_map>
#include <sys/stat.h>

#include <google/protobuf/any.pb.h>
#include <base_screen.h>
#include <board.h>
#include <board_design_settings.h>
#include <board_commit.h>
#include <dsnlexer.h>
#include <footprint.h>
#include <kicad_clipboard.h>
#include <pad.h>
#include <pcb_edit_frame.h>
#include <pcb_generator.h>
#include <pcb_track.h>
#include <pcb_io/kicad_sexpr/pcb_io_kicad_sexpr.h>
#include <project.h>
#include <project/net_settings.h>
#include <string_utils.h>
#include <tool/tool_manager.h>
#include <tools/pcb_selection_tool.h>

#include "copperpath_pcb_policy.h"
#define COPPERPATH_PROJECT_COPY_FILES_ONLY
#include "copperpath_pcb_project_copy.h"
#undef COPPERPATH_PROJECT_COPY_FILES_ONLY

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

inline bool OrdinaryThroughVia( const PCB_VIA& via )
{
    const auto& stack = via.Padstack();
    const auto& drill = stack.Drill();
    const auto land = stack.Size( F_Cu );
    return via.GetViaType() == VIATYPE::THROUGH && drill.start == F_Cu && drill.end == B_Cu
           && stack.Mode() == PADSTACK::MODE::NORMAL
           && stack.UnconnectedLayerMode() == UNCONNECTED_LAYER_MODE::KEEP_ALL
           && stack.Shape( F_Cu ) == PAD_SHAPE::CIRCLE && stack.Offset( F_Cu ) == VECTOR2I()
           && land.x == land.y && drill.shape == PAD_DRILL_SHAPE::CIRCLE
           && drill.size.x > 0 && drill.size.x == drill.size.y && drill.size.x < land.x
           && via.GetDrillValue() == drill.size.x && !via.GetTeardropsEnabled()
           && stack.SecondaryDrill() == PADSTACK::DRILL_PROPS{}
           && stack.TertiaryDrill() == PADSTACK::DRILL_PROPS{}
           && stack.FrontPostMachining() == PADSTACK::POST_MACHINING_PROPS{}
           && stack.BackPostMachining() == PADSTACK::POST_MACHINING_PROPS{};
}

// A footprint Properties commit can leave the pad UUID indexed to the Undo
// image. Its parent chain also names this board. Read only the pad actually
// held by a board-owned footprint; never resolve, repair or dereference the
// displaced index entry. Routing and editing still require their native index.
enum class PAD_SCAN { STANDARD, NET_READER, COPPER_SNAPSHOT };

// Live readers may check tuning-pattern ownership for a single explicit
// lookup or inspection. Keep their normal work bound. Never grant a broader
// scan to an edit, an overlay destination or an ordinary display refresh.
inline PAD_SCAN InspectionPadScan( bool netReader, bool snapshot, bool recorded = false )
{
    if( !netReader ) return PAD_SCAN::STANDARD;
    if( snapshot ) return PAD_SCAN::COPPER_SNAPSHOT;
    return recorded ? PAD_SCAN::STANDARD : PAD_SCAN::NET_READER;
}

inline bool ReadablePcbPad( const BOARD& board, const PAD& pad, bool verifyIdentity,
                            PAD_SCAN scope = PAD_SCAN::STANDARD )
{
    constexpr size_t limit = 8192;
    // A saved copper snapshot can contain thousands of tracks in addition to the
    // footprint fields and graphics. Only its explicit read gets the larger walk.
    const size_t visits = verifyIdentity && scope == PAD_SCAN::COPPER_SNAPSHOT ? 2 * limit : limit;
    const auto* owner = dynamic_cast<const FOOTPRINT*>( pad.GetParent() );
    if( !owner || owner->GetParent() != &board || owner->m_Uuid == niluuid || pad.m_Uuid == niluuid
        || owner->m_Uuid == pad.m_Uuid || owner->m_Uuid == board.m_Uuid || pad.m_Uuid == board.m_Uuid )
        return false;
    const auto& index = board.GetItemByIdCache();
    const auto parent = index.find( owner->m_Uuid );
    if( parent == index.end() || parent->second != owner )
        return false;
    const auto indexed = index.find( pad.m_Uuid );
    const BOARD_ITEM* cached = indexed == index.end() ? nullptr : indexed->second;
    const bool inspectOwners = verifyIdentity || cached != &pad;
    const bool generated = !board.Generators().empty();
    const bool checkPatterns = scope == PAD_SCAN::COPPER_SNAPSHOT || scope == PAD_SCAN::NET_READER;
    if( inspectOwners && ( ( generated && ( !verifyIdentity || !checkPatterns
                                           || cached != &pad || board.Generators().size() > limit ) )
                           || board.Footprints().size() > limit
                           || owner->Pads().size() > limit || board.GetNetCount() > limit ) )
        return false;

    const auto owns = []( const auto& members, const auto& selected ){
        bool found = false;
        for( const auto* member : members )
        {
            if( !member ) return false;
            if( member->m_Uuid == selected.m_Uuid )
            {
                if( found || member != &selected ) return false;
                found = true;
            }
        }
        return found;
    };
    if( !owns( board.Footprints(), *owner ) || !owns( owner->Pads(), pad ) )
        return false;
    if( !inspectOwners )
        return true; // Ordinary display refresh only reads the selected object's own fields.

    // A cache mismatch or an explicit inspection must bind both UUIDs
    // uniquely across live owners. RunOnChildren omits nets and generators.
    size_t visited = 0;
    struct UNVERIFIED {};
    // In KiCad 10.0.8 the board owns the generator AND each trace.
    // The generator holds non-owning links. Never dereference a link to
    // prove its identity. Resolve it against the ordinary owner walk.
    std::unordered_map<const EDA_ITEM*, const PCB_GENERATOR*> members;
    const auto indexedHere = [&]( const BOARD_ITEM* item ){
        const auto it = index.find( item->m_Uuid );
        return item->m_Uuid != niluuid && it != index.end() && it->second == item;
    };
    const auto check = [&]( const BOARD_ITEM* item ){
        if( ++visited > visits || !item
            || ( item->m_Uuid == pad.m_Uuid && item != &pad )
            || ( item->m_Uuid == owner->m_Uuid && item != owner )
            || ( cached != &pad && cached == item ) )
            throw UNVERIFIED{};
        if( !members.empty() )
        {
            const auto it = members.find( item );
            if( it == members.end() ) return;
            if( ( item->Type() != PCB_TRACE_T && item->Type() != PCB_ARC_T )
                || item->GetParent() != &board || item->GetParentGroup() != it->second
                || !indexedHere( item ) )
                throw UNVERIFIED{};
            members.erase( it );
        }
    };
    try
    {
        check( &board );
        for( const auto* net : board.GetNetInfo() )
            check( net );
        for( const auto* pattern : board.Generators() )
        {
            check( pattern );
            if( pattern->GetParent() != &board || pattern->GetParentGroup() || !indexedHere( pattern )
                || pattern->GetGeneratorType() != wxS( "tuning_pattern" ) || pattern->GetItems().empty() )
                return false;
            for( const auto* member : pattern->GetItems() )
                if( !member || members.size() >= visits || !members.emplace( member, pattern ).second )
                    return false;
        }
        board.RunOnChildren( check, RECURSE_MODE::RECURSE );
        if( !members.empty() ) return false;
    }
    catch( const UNVERIFIED& )
    {
        return false;
    }
    return true;
}

// A designator is a navigation hint, never an identity for editing. Resolve
// it against the visible document, including duplicate stacked pad numbers.
inline PAD* SnapshotPad( BOARD& board, const wxString& reference, const wxString& number, wxString& error,
                         const std::string& expected = {}, PAD_SCAN scope = PAD_SCAN::COPPER_SNAPSHOT )
{
    error = wxS( "I can’t verify a unique pad here. Select it on the board." );
    if( board.Footprints().size() > 8192 || number.empty() || reference.empty() ) return nullptr;
    FOOTPRINT* owner = nullptr;
    for( auto* fp : board.Footprints() )
    {
        if( !fp ) return nullptr;
        if( fp->GetReference().CmpNoCase( reference ) != 0 ) continue;
        if( owner )
        {
            error = wxS( "That reference occurs more than once. Select the pad on the board." );
            return nullptr;
        }
        owner = fp;
    }
    if( !owner )
    {
        error = wxS( "No such component on this board. Check its reference." );
        return nullptr;
    }
    if( owner->Pads().size() > 8192 ) return nullptr;
    PAD* match = nullptr;
    for( auto* pad : owner->Pads() )
    {
        if( !pad || pad->GetParent() != owner ) return nullptr;
        if( pad->GetNumber().CmpNoCase( number ) != 0 ) continue;
        if( match )
        {
            error = wxS( "Several pads share that number. Select the physical pad on the board." );
            return nullptr;
        }
        match = pad;
    }
    if( !match )
    {
        error = wxS( "No such pad on " ) + reference + wxS( ". Check the pad number." );
        return nullptr;
    }
    // Resolve a recorded destination before touching the existing selection.
    // A manual Find pad request carries no earlier destination.
    if( !expected.empty() && match->m_Uuid.AsStdString() != expected )
    {
        error = wxS( "The pad identity changed. Repeat the check before selecting this pad." );
        return nullptr;
    }
    const auto& index = board.GetItemByIdCache();
    const auto indexed = index.find( match->m_Uuid );
    if( indexed == index.end() || indexed->second != match || !ReadablePcbPad( board, *match, true, scope ) )
    {
        if( !board.Generators().empty() && scope == PAD_SCAN::NET_READER )
            error = wxS( "I couldn’t verify this pad and the generated tracks in the live view. "
                         "For the saved version, choose the project and Inspect copper snapshot." );
        else if( !board.Generators().empty() )
            error = wxS( "I can’t verify the pad and generated copper together. Select a straight track on the same net." );
        return nullptr;
    }
    error.clear();
    return match;
}

inline std::optional<PCB_PAD_SOURCE> PcbSelectedPadSource( const BOARD& board, const PAD& pad )
{
    const auto* owner = pad.GetParentFootprint();
    if( !owner || owner->GetBoard() != &board || board.GetCachedItemById( owner->m_Uuid ) != owner
        || owner->GetReference().empty() || pad.GetNumber().empty() )
        return std::nullopt;
    return PCB_PAD_SOURCE{ owner->m_Uuid.AsStdString(), owner->GetReference().ToStdString( wxConvUTF8 ),
            pad.GetNumber().ToStdString( wxConvUTF8 ), owner->GetPath().AsString().ToStdString( wxConvUTF8 ),
            owner->GetValue().ToStdString( wxConvUTF8 ), owner->GetFPIDAsString().ToStdString( wxConvUTF8 ),
            pad.GetPinType().ToStdString( wxConvUTF8 ), pad.GetPinFunction().ToStdString( wxConvUTF8 ) };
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
    if( !item || item->GetBoard() != board )
        return std::nullopt;
    const auto* selectedPad = dynamic_cast<const PAD*>( item );
    if( selectedPad ? !ReadablePcbPad( *board, *selectedPad, false )
                    : board->GetCachedItemById( item->m_Uuid ) != item )
        return std::nullopt;

    const bool referenceTask = IsPcbReferenceTask() && aDocument == aPreparedDocument;
    const bool inspect = !aDocument.IsEmpty() && ( aDocument != aPreparedDocument || referenceTask );
    wxString label, assignments, copperGeometry;
    if( referenceTask )
    {
        if( FOOTPRINT* owner = ReferenceOwner( item ) )
        {
            PCB_FIELD& field = owner->Reference();
            return SELECTION_FACTS{ aDocument, field.m_Uuid.AsString(),
                    PcbLabel( owner->GetReference() ) + ( item == owner ? wxS( " · Footprint · label only" )
                                                                      : wxS( " · Reference label" ) ), wxEmptyString,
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
            assignments = wxS( "Assigned nets · " ) + wxString::Format( wxS( "%zu pads" ), pads.size() );
            for( size_t i = 0; i < std::min( limit, pads.size() ); ++i )
                assignments += wxS( "\n" ) + PcbPadAssignment( *board, *pads[i] );
            if( pads.size() > limit )
                assignments += wxS( "\nShowing the first 12. Select a pad to inspect it." );
        }
    }
    else if( auto* pad = dynamic_cast<PAD*>( item ); inspect && pad && pad->GetParentFootprint() )
    {
        label = PcbLabel( pad->GetParentFootprint()->GetReference() );
        label += pad->GetNumber().empty() ? wxS( " · unnumbered pad" )
                                          : wxS( " pad " ) + PcbLabel( pad->GetNumber() );
        assignments = wxS( "Assigned net\n" ) + PcbPadAssignment( *board, *pad );
    }
    else if( auto* trace = dynamic_cast<PCB_TRACK*>( item ); inspect && trace )
    {
        const wxString net = PcbAssignedNet( *board, *trace );
        assignments = wxS( "Assigned net\n" ) + net;
        if( const auto* via = dynamic_cast<const PCB_VIA*>( trace ) )
        {
            label = ( via->GetViaType() == VIATYPE::THROUGH ? wxS( "Through via · " ) : wxS( "Via · " ) ) + net;
            copperGeometry = BOARD::GetStandardLayerName( via->TopLayer() ) + wxS( " → " )
                             + BOARD::GetStandardLayerName( via->BottomLayer() );
            if( OrdinaryThroughVia( *via ) )
                copperGeometry += wxS( "  ·  " ) + Millimetres( via->GetFrontWidth(), pcbIUScale.IU_PER_MM )
                        + wxS( " mm land  ·  " ) + Millimetres( via->GetDrillValue(), pcbIUScale.IU_PER_MM )
                        + wxS( " mm drill" );
            else
                copperGeometry += wxS( "  ·  See padstack in KiCad Properties" );
        }
        else
        {
            label = wxS( "Copper trace" );
            copperGeometry = wxS( "To pick an overlapping pad, press and hold on the PCB." );
        }
    }
    else
        return std::nullopt;

    wxString routeNet;
    const bool viaSelection = item->Type() == PCB_VIA_T;
    if( referenceTask && !selector->GetEnteredGroup()
        && ( item->Type() == PCB_PAD_T || item->Type() == PCB_TRACE_T || viaSelection ) )
    {
        auto* connected = static_cast<BOARD_CONNECTED_ITEM*>( item );
        auto* net = connected->GetNet();
        if( net && connected->GetNetCode() > 0 && board->FindNet( connected->GetNetCode() ) == net
            && !net->GetNetname().IsEmpty() )
            routeNet = PcbLabel( net->GetNetname() );
    }
    SELECTION_FACTS facts{ aDocument, item->m_Uuid.AsString(), label, wxEmptyString,
            item->GetPosition(), item->GetBoundingBox(), pcbIUScale.IU_PER_MM, assignments, routeNet };
    facts.copperGeometry = copperGeometry;
    facts.selectedVia = viaSelection;
    if( !routeNet.empty() && selectedPad )
        facts.selectedPad = PcbSelectedPadSource( *board, *selectedPad );
    return facts;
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

// The stock board writer sorts tracks by session-local numeric net codes. A
// detached reader assigns those codes anew when loading the named-net format.
// Segments and vias share that sort. An unchanged segment may cross a via
// in the file when reloaded. Index both kinds by their unique UUID, retaining
// the complete record bytes (including the kind, net, drill and layer span).
// Keep everything else, including footprint internals, byte-for-byte in order.
inline auto PcbTrackRecords( const std::string& data )
{
    struct RECORDS { std::string rest; std::map<std::string, std::string> tracks; };
    RECORDS proof;
    std::vector<size_t> lines{ 0 };
    for( size_t i = 0; i < data.size(); ++i )
        if( data[i] == '\n' )
            lines.push_back( i + 1 );
    DSNLEXER lex( data );
    auto require = []( bool ok ){
        if( !ok )
            throw CAPTURE_REFUSAL( "KiCad could not identify the complete track records for readback." );
    };
    auto offset = [&]{
        return lines.at( lex.CurLineNumber() - 1 ) + static_cast<size_t>( lex.CurOffset() - 1 );
    };
    require( lex.NextTok() == DSN_LEFT && lex.NextTok() == DSN_SYMBOL && lex.CurStr() == "kicad_pcb" );
    size_t last = 0;
    int token;
    while( ( token = lex.NextTok() ) != DSN_RIGHT )
    {
        require( token == DSN_LEFT );
        const size_t start = offset();
        require( lex.NextTok() == DSN_SYMBOL );
        const bool track = lex.CurStr() == "segment" || lex.CurStr() == "via";
        std::string id;
        int depth = 1;
        while( depth )
        {
            token = lex.NextTok();
            require( token != DSN_EOF && depth <= 128 );
            if( token == DSN_RIGHT )
                --depth;
            else if( token == DSN_LEFT )
            {
                ++depth;
                if( track && depth == 2 )
                {
                    require( lex.NextTok() == DSN_SYMBOL );
                    if( lex.CurStr() == "uuid" )
                    {
                        require( id.empty() && lex.NextTok() == DSN_STRING );
                        id = lex.CurStr();
                        require( id.size() == 36 && KIID( id ).AsStdString() == id && KIID( id ) != niluuid
                                 && lex.NextTok() == DSN_RIGHT );
                        --depth;
                    }
                }
            }
        }
        if( track )
        {
            const size_t end = offset();
            require( !id.empty() && start >= last && end >= start && end < data.size()
                     && data[start] == '(' && data[end] == ')' );
            require( proof.tracks.emplace( id, data.substr( start, end - start + 1 ) ).second );
            proof.rest.append( data, last, start - last );
            last = end + 1;
        }
    }
    require( lex.NextTok() == DSN_EOF );
    proof.rest.append( data, last, std::string::npos );
    return proof;
}

inline bool SameDetachedPcb( const std::string& data, const std::string& other )
{
    if( data.empty() || data.size() > 2 * 1024 * 1024 || data.size() != other.size() )
        return false;
    if( data == other )
        return true;
    try
    {
        const auto a = PcbTrackRecords( data );
        const auto b = PcbTrackRecords( other );
        return !a.tracks.empty() && a.rest == b.rest && a.tracks == b.tracks;
    }
    catch( ... )
    {
        return false;
    }
}

inline bool FootprintIndexMatches( const BOARD& aBoard, const FOOTPRINT& aFootprint )
{
    bool exact = aBoard.GetCachedItemById( aFootprint.m_Uuid ) == &aFootprint;
    aFootprint.RunOnChildren( [&]( BOARD_ITEM* aChild ){
        exact &= aBoard.GetCachedItemById( aChild->m_Uuid ) == aChild;
    }, RECURSE_MODE::RECURSE );
    return exact;
}

inline nlohmann::json PcbFootprintPackageDigests( const std::filesystem::path& document,
                                                  const std::filesystem::path& session, const std::string& digest )
{
    using namespace PROJECT_COPY;
    const auto stale = wxGetEnv( wxS( "COPPERPATH_NATIVE_PROJECT_SYMBOLS" ), nullptr )
            ? "The project symbol table or a library file changed. Reopen the original PCB to review its current libraries."
            : "The project footprint table or a referenced file changed. Reopen the original PCB to review its current libraries.";
    const auto check = [=]( bool condition ){ if( !condition ) throw CAPTURE_REFUSAL( stale ); };
    try
    {
        const auto root = document.parent_path();
        FD project( open( root.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
        FD work( open( session.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
        struct stat projectID{}, sessionID{};
        check( root.is_absolute() && session.is_absolute() && fs::canonical( root ) == root && fs::canonical( session ) == session
               && fstat( project.fd, &projectID ) == 0 && fstat( work.fd, &sessionID ) == 0
               && sessionID.st_uid == getuid() && !( sessionID.st_mode & 077 ) );
        const std::string recordName = "project-footprints.json";
        struct stat recordID{};
        check( fstatat( work.fd, recordName.c_str(), &recordID, AT_SYMLINK_NOFOLLOW ) == 0
               && S_ISREG( recordID.st_mode ) && recordID.st_nlink == 1 && recordID.st_uid == getuid() );
        auto bytes = Read( work.fd, recordName, 8192 );
        check( DigestMatches( bytes, digest ) );
        auto record = nlohmann::json::parse( bytes );
        check( record.is_object() && record.size() == 3 && record.at( "schema" ).is_number_integer()
               && record.at( "schema" ) == 1 && record.at( "document" ) == document.string() );
        const auto& pins = record.at( "members" );
        check( pins.is_object() && ( pins.contains( "fp-lib-table" ) || pins.contains( "sym-lib-table" ) )
               && pins.size() <= 25 );
        const auto checkTables = [&]{
            for( const auto* name : { "fp-lib-table", "sym-lib-table" } )
            {
                struct stat tableID{};
                const bool found = fstatat( project.fd, name, &tableID, AT_SYMLINK_NOFOLLOW ) == 0;
                check( ( found || errno == ENOENT ) && found == pins.contains( name ) );
            }
        };
        checkTables();

        struct ENTRY { int parent; std::string leaf; struct stat identity; bool missing; };
        std::vector<ENTRY> files;
        std::map<fs::path, std::unique_ptr<FD>> dirs;
        std::map<std::string, std::string> spellings;
        const auto checkSpelling = [&]( const fs::path& relative ){
            const auto text = relative.generic_string();
            check( spellings.emplace( FoldPcbLibraryPath( text ), text ).first->second == text );
        };
        // Capture runs on the editor thread. Use physical identity to detect later same-byte replacements.
        using IDENTITIES = std::map<fs::path, std::pair<dev_t, ino_t>>;
        IDENTITIES ids;
        ids[root] = { projectID.st_dev, projectID.st_ino };
        ids[session] = { sessionID.st_dev, sessionID.st_ino };
        ids[session / recordName] = { recordID.st_dev, recordID.st_ino };
        size_t total = 0;
        size_t pinLength = pins.dump().size();
        size_t symbolFiles = 0;
        for( const auto& [name, pin] : pins.items() )
        {
            const auto relative = fs::path( name );
            const bool table = name == "fp-lib-table" || name == "sym-lib-table";
            const bool symbol = !relative.has_parent_path() && name.size() <= 128 && relative.extension() == ".kicad_sym"
                                && PcbLibraryName( relative.stem().string() );
            if( symbol ) ++symbolFiles;
            check( ( table || ( symbol && pins.contains( "sym-lib-table" ) )
                           || ( pins.contains( "fp-lib-table" ) && PcbFootprintMemberPath( name ) ) ) && pin.is_string() );
            const auto leaf = relative.filename().string();
            checkSpelling( relative );
            int parent = project.fd;
            fs::path prefix;
            for( const auto& component : relative.parent_path() )
            {
                prefix /= component;
                checkSpelling( prefix );
                auto& dir = dirs[prefix];
                if( !dir )
                {
                    dir = std::make_unique<FD>( openat( parent, component.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
                    struct stat info{};
                    check( fstat( dir->fd, &info ) == 0 && S_ISDIR( info.st_mode ) );
                    ids[prefix] = { info.st_dev, info.st_ino };
                }
                parent = dir->fd;
            }
            const auto& expected = pin.get_ref<const std::string&>();
            ENTRY entry{ parent, leaf, {}, expected == "missing" };
            const int status = fstatat( parent, leaf.c_str(), &entry.identity, AT_SYMLINK_NOFOLLOW );
            if( entry.missing )
            {
                check( !table && status < 0 && errno == ENOENT );
                pinLength += 64 - expected.size();
            }
            else
            {
                check( status == 0 && S_ISREG( entry.identity.st_mode ) && entry.identity.st_nlink == 1 );
                auto data = Read( parent, leaf, std::min<size_t>( table ? 64 * 1024 : LIMIT, 2 * 1024 * 1024 - total ) );
                check( !data.empty() && DigestMatches( data, expected ) );
                total += data.size();
                ids[relative] = { entry.identity.st_dev, entry.identity.st_ino };
            }
            files.push_back( std::move( entry ) );
        }
        check( pinLength <= 3072 && symbolFiles == ( pins.contains( "sym-lib-table" ) ? 1u : 0u ) );
        for( const auto& entry : files )
        {
            struct stat now{};
            const int result = fstatat( entry.parent, entry.leaf.c_str(), &now, AT_SYMLINK_NOFOLLOW );
            check( entry.missing ? result < 0 && errno == ENOENT : result == 0 && SameEntry( now, entry.identity ) );
        }
        for( const auto& [path, dir] : dirs )
        {
            const auto parent = path.parent_path();
            struct stat now{};
            check( fstatat( parent.empty() ? project.fd : dirs.at( parent )->fd, path.filename().c_str(), &now,
                            AT_SYMLINK_NOFOLLOW ) == 0 && S_ISDIR( now.st_mode ) && ids.at( path ) == std::pair{ now.st_dev, now.st_ino } );
        }
        struct stat live{};
        check( fs::canonical( session ) == session && lstat( session.c_str(), &live ) == 0
               && live.st_dev == sessionID.st_dev && live.st_ino == sessionID.st_ino
               && Read( work.fd, recordName, 8192 ) == bytes
               && fstatat( work.fd, recordName.c_str(), &live, AT_SYMLINK_NOFOLLOW ) == 0 && SameEntry( live, recordID )
               && fs::canonical( root ) == root
               && lstat( root.c_str(), &live ) == 0 && live.st_dev == projectID.st_dev && live.st_ino == projectID.st_ino );

        checkTables();
        struct SAMPLE { fs::path session, document; std::string pin; IDENTITIES ids; };
        static std::optional<SAMPLE> first;
        if( first && first->session == session )
            check( first->document == document && first->pin == digest && first->ids == ids );
        else
            first = SAMPLE{ session, document, digest, std::move( ids ) };
        return pins;
    }
    catch( const std::exception& )
    {
        throw CAPTURE_REFUSAL( stale );
    }
}

inline nlohmann::json PcbProjectDigests( const wxString& aDocument, bool allowProjectLibraries = false,
                                         bool netReading = false )
{
    wxFileName file( aDocument );
    nlohmann::json hashes = nlohmann::json::object();
    const std::filesystem::path folder( file.GetPath().ToStdString( wxConvUTF8 ) );
    wxString session, packageDigest;
    const bool haveSession = wxGetEnv( wxS( "COPPERPATH_NATIVE_SESSION" ), &session );
    const bool havePin = wxGetEnv( wxS( "COPPERPATH_NATIVE_FOOTPRINT_PACKAGE_SHA256" ), &packageDigest );
    const std::filesystem::path sessionPath( session.ToStdString( wxConvUTF8 ) );
    const auto present = []( const std::filesystem::path& path ){
        return std::filesystem::symlink_status( path ).type() != std::filesystem::file_type::not_found;
    };
    const bool tablePresent = present( folder / "fp-lib-table" ) || present( folder / "sym-lib-table" );
    const bool haveRecord = haveSession && present( sessionPath / "project-footprints.json" );
    const bool layoutOnly = wxGetEnv( wxS( "COPPERPATH_NATIVE_LAYOUT_ONLY" ), nullptr );
    if( layoutOnly )
    {
        // Never substitute a single layout for the project hashes of an edit.
        if( !netReading || !haveSession || folder != sessionPath / "inspection" || tablePresent || haveRecord || havePin
            || !wxGetEnv( wxS( "COPPERPATH_NATIVE_NET_READER" ), nullptr )
            || wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr ) )
            throw CAPTURE_REFUSAL( "Open the complete saved project for this operation." );
        for( const char* ext : { "kicad_sch", "kicad_pro", "kicad_dru", "kicad_prl", "brd", "sch", "pro" } )
        {
            file.SetExt( wxString::FromUTF8( ext ) );
            if( present( file.GetFullPath().ToStdString( wxConvUTF8 ) ) )
                throw CAPTURE_REFUSAL( "The isolated PCB folder changed. Open the saved board again." );
        }
    }
    if( havePin || haveRecord || tablePresent )
    {
        if( !allowProjectLibraries )
            throw CAPTURE_REFUSAL( wxGetEnv( wxS( "COPPERPATH_NATIVE_PROJECT_SYMBOLS" ), nullptr )
                    ? "Choose Compare pin to read a linked project symbol or Outputs to review fabrication files."
                    : "Project libraries are available for fabrication review only. Choose Outputs to review this board." );
        if( !tablePresent || !havePin || !haveRecord )
            throw CAPTURE_REFUSAL( "The project library tables differ from the installed session. Reopen the original PCB before reviewing outputs." );
        hashes = PcbFootprintPackageDigests( aDocument.ToStdString( wxConvUTF8 ), sessionPath, packageDigest.ToStdString() );
    }
    for( const auto* ext : { "kicad_pcb", "kicad_pro", "kicad_sch", "kicad_dru", "kicad_prl" } )
    {
        if( layoutOnly && std::string_view( ext ) != "kicad_pcb" )
            continue;
        file.SetExt( wxString::FromUTF8( ext ) );
        const auto path = std::filesystem::path( file.GetFullPath().ToStdString( wxConvUTF8 ) );
        if( !std::filesystem::exists( std::filesystem::symlink_status( path ) )
            && ( std::string_view( ext ) == "kicad_dru" || std::string_view( ext ) == "kicad_prl" ) )
            continue;
        const bool large = netReading && ( std::string_view( ext ) == "kicad_pcb" || std::string_view( ext ) == "kicad_sch" );
        struct stat st{};
        if( std::filesystem::canonical( path ) != path || lstat( path.c_str(), &st ) != 0
            || !S_ISREG( st.st_mode ) || st.st_nlink != 1 || st.st_size <= 0
            || static_cast<size_t>( st.st_size ) > ( large ? NET_READING_BYTES : 512 * 1024 ) )
            throw CAPTURE_REFUSAL( large ? "Net details needs regular, unlinked PCB and root sheet files up to 4 MiB each."
                                         : "Choose a complete saved project with unlinked design files up to 512 KiB each." );
        wxFile input( file.GetFullPath() );
        std::string data( st.st_size, '\0' );
        if( !input.IsOpened() || input.Read( data.data(), data.size() ) != st.st_size )
            throw CAPTURE_REFUSAL( "The saved project changed while Copperpath was reading it." );
        hashes[file.GetFullName().ToStdString( wxConvUTF8 )] = Sha256Hex( data, large );
    }
    if( haveSession )
    {
        const wxString origin = session + wxS( "/footprint-origin.json" );
        const auto type = std::filesystem::symlink_status( origin.ToStdString() ).type();
        wxString expectedOrigin;
        if( wxGetEnv( wxS( "COPPERPATH_NATIVE_ORIGIN_SHA256" ), &expectedOrigin ) || type != std::filesystem::file_type::not_found )
        {
            const auto changed = "The original source project changed after opening this PCB. Review the current schematic before applying.";
            if( type != std::filesystem::file_type::regular )
                throw CAPTURE_REFUSAL( changed );
            const auto bytes = ReadResult( origin, 8192 );
            if( !DigestMatches( bytes, expectedOrigin.ToStdString() ) ) throw CAPTURE_REFUSAL( changed );
            const auto record = nlohmann::json::parse( bytes );
            const auto sheet = std::filesystem::path( record.at( "sheet" ).get<std::string>() );
            const auto& pins = record.at( "files" );
            if( !pins.is_object() || !sheet.is_absolute() || sheet.extension() != ".kicad_sch"
                || std::filesystem::canonical( sheet ) != sheet || !pins.contains( sheet.filename().string() ) )
                throw CAPTURE_REFUSAL( changed );
            for( const char* ext : { ".kicad_sch", ".kicad_pro", ".kicad_pcb", ".kicad_prl", ".kicad_dru", ".brd" } )
            {
                const auto path = std::filesystem::path( sheet ).replace_extension( ext );
                const auto name = path.filename().string();
                const auto entry = std::filesystem::symlink_status( path ).type();
                if( entry == std::filesystem::file_type::not_found && !pins.contains( name ) )
                    continue;
                if( entry != std::filesystem::file_type::regular || !pins.contains( name )
                    || !hashes.contains( name ) || hashes.at( name ) != pins.at( name )
                    || !DigestMatches( ReadResult( wxString::FromUTF8( path.string() ), 512 * 1024 ), pins.at( name ).get<std::string>() ) )
                    throw CAPTURE_REFUSAL( changed );
            }
        }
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
    if( aRequest == PCB_MARKING_REPAIR )
    {
        const auto box = field.GetBoundingBox();
        context["ink_bounds_nm"] = { box.GetLeft(), box.GetTop(), box.GetRight(), box.GetBottom() };
    }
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
    if( !aMove.FitsRequest( aCaptured.revision.request )
        || ( aCaptured.revision.request == PCB_MARKING_REPAIR && !IsPcbReferenceTask() ) )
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
            || !SameDetachedPcb( SerializePcb( *detachedBefore ), aCaptured.revision.live ) )
            return APPLY_RESULT::REFUSED;

        expected = SerializePcb( *detachedAfter );

        if( expected.empty() || SameDetachedPcb( expected, aCaptured.revision.live ) )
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

        if( SameDetachedPcb( SerializePcb( *live ), expected ) )
        {
            pushing = true;
            commit.Push( IsPcbReferenceTask() ? wxS( "Copperpath Reference label move" )
                                               : wxS( "Copperpath checked component move" ) );
            return SameDetachedPcb( SerializePcb( *live ), expected ) && FootprintIndexMatches( *live, *selected )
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
