// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <functional>
#include <memory>
#include <optional>
#include <utility>

#include "copperpath_pcb_move_review.h"
#include "copperpath_dock_layout.h"
#define COPPERPATH_PROJECT_COPY_FILES_ONLY
#include "copperpath_pcb_project_copy.h"
#undef COPPERPATH_PROJECT_COPY_FILES_ONLY

#include <eda_base_frame.h>
#include <wx/msgdlg.h>
#include <view/view.h>
#include <view/view_overlay.h>
#include <wx/aui/aui.h>
#include <wx/button.h>
#include <wx/panel.h>
#include <wx/statline.h>
#include <wx/sizer.h>
#include <wx/stattext.h>
#include <wx/textctrl.h>
#include <wx/timer.h>
#include <wx/utils.h>

namespace COPPERPATH_NATIVE
{
inline bool ProjectGateSourceView()
{
    wxString mode, digest;
    if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_PROJECT_GATE_VIEW" ), &mode ) || mode != wxS( "1" )
        || !wxGetEnv( wxS( "COPPERPATH_NATIVE_SAVED_SYMBOL_FOCUS_SHA256" ), &digest ) ) return false;
    const auto pin = digest.ToStdString();
    return pin.size() == 64 && pin.find_first_not_of( "0123456789abcdef" ) == pin.npos;
}

// The supervisor pins the complete source map before launching this isolated sheet.
// Subsequent checks only stat the verified files and directories; a changed file needs a new reading.
inline bool ProjectSourceViewStillMatches( const wxString& session, const wxString& working )
{
    using namespace PROJECT_COPY;
    struct SAMPLE
    {
        std::map<fs::path, struct stat> entries;
        std::set<fs::path> absent;
        fs::path session, original, inspection;
        std::string recordPin, focusPin;
        bool Current() const
        {
            if( fs::canonical( session ) != session || fs::canonical( original ) != original
                || fs::canonical( inspection ) != inspection ) return false;
            for( const auto& [path, saved] : entries )
            {
                struct stat now{};
                if( lstat( path.c_str(), &now ) != 0 ) return false;
                // The supervisor and the parent PCB can create unrelated session records and locks.
                if( path == session || path == original )
                {
                    if( now.st_dev != saved.st_dev || now.st_ino != saved.st_ino || now.st_mode != saved.st_mode
                        || now.st_uid != saved.st_uid ) return false;
                }
                else if( !SameEntry( now, saved ) ) return false;
            }
            for( const auto& path : absent )
                if( fs::symlink_status( path ).type() != fs::file_type::not_found ) return false;
            return true;
        }
    };
    try
    {
        wxString source, expected, focus;
        if( !ProjectGateSourceView() || !wxGetEnv( wxS( "COPPERPATH_NATIVE_SCHEMATIC_ORIGINAL" ), &source )
            || !wxGetEnv( wxS( "COPPERPATH_NATIVE_SOURCE_VIEW_SESSION_SHA256" ), &expected )
            || !wxGetEnv( wxS( "COPPERPATH_NATIVE_SAVED_SYMBOL_FOCUS_SHA256" ), &focus ) ) return false;
        const fs::path home( session.ToStdString( wxConvUTF8 ) ), sheet( working.ToStdString( wxConvUTF8 ) ),
                       original( source.ToStdString( wxConvUTF8 ) );
        if( !home.is_absolute() || !original.is_absolute() || original == sheet || original.filename() != sheet.filename()
            || sheet.extension() != ".kicad_sch" || sheet.parent_path() != home / "inspection" ) return false;
        static std::optional<SAMPLE> first;
        if( first ) return first->session == home && first->original == original.parent_path()
                           && first->recordPin == expected.ToStdString() && first->focusPin == focus.ToStdString()
                           && first->entries.contains( original ) && first->entries.contains( sheet ) && first->Current();

        SAMPLE sample{ {}, {}, home, original.parent_path(), sheet.parent_path(), expected.ToStdString(), focus.ToStdString() };
        std::map<fs::path, std::unique_ptr<FD>> folders;
        auto directory = [&]( const fs::path& path, bool privateDir ){
            auto& dir = folders[path];
            if( !dir )
            {
                if( fs::canonical( path ) != path ) throw std::runtime_error( "Linked source folder" );
                const auto parent = folders.find( path.parent_path() );
                const int flags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC;
                dir = std::make_unique<FD>( parent != folders.end() && parent->second
                    ? openat( parent->second->fd, path.filename().c_str(), flags ) : open( path.c_str(), flags ) );
                auto& info = sample.entries[path];
                Require( fstat( dir->fd, &info ) == 0 && S_ISDIR( info.st_mode )
                         && ( !privateDir || ( info.st_uid == getuid() && !( info.st_mode & 077 ) ) ), "Changed source folder" );
            }
            return dir->fd;
        };
        auto read = [&]( const fs::path& path, bool owned, size_t limit ){
            auto& info = sample.entries[path];
            const int dir = directory( path.parent_path(), owned );
            Require( fstatat( dir, path.filename().c_str(), &info, AT_SYMLINK_NOFOLLOW ) == 0
                     && S_ISREG( info.st_mode ) && info.st_nlink == 1 && ( !owned || info.st_uid == getuid() ),
                     "Changed source file" );
            return Read( dir, path.filename().string(), limit );
        };
        const auto raw = read( home / "session.json", true, 8192 );
        if( !DigestMatches( raw, expected.ToStdString() )
            || !DigestMatches( read( home / "saved-symbol-focus.json", true, 2048 ), focus.ToStdString() ) ) return false;
        const auto record = nlohmann::json::parse( raw );
        const auto& pins = record.at( "saved_sha256" );
        const auto stem = sheet.stem().string();
        if( record.size() != 5 || record.at( "schema" ) != "copperpath.editor-session/1" || record.at( "editor" ) != "eeschema"
            || record.at( "session" ) != home.filename().string() || record.at( "document" ) != sheet.string()
            || !pins.is_object() || pins.size() > 30 || !pins.contains( "sym-lib-table" ) || !pins.contains( sheet.filename().string() )
            || !pins.contains( stem + ".kicad_pcb" ) || !pins.contains( stem + ".kicad_pro" ) ) return false;
        const std::set<std::string> base{ sheet.filename().string(), stem + ".kicad_pcb", stem + ".kicad_pro",
                                         stem + ".kicad_dru", stem + ".kicad_prl" };
        size_t libraryBytes = 0, symbols = 0;
        std::map<fs::path, std::set<std::string>> staged;
        for( const auto& [name, hash] : pins.items() )
        {
            fs::path member( name );
            const bool table = name == "sym-lib-table" || name == "fp-lib-table";
            const bool symbol = member == member.filename() && name.size() <= 128 && member.extension() == ".kicad_sym"
                                && PcbLibraryName( member.stem().string() );
            if( !base.contains( name ) && !table && !symbol && !( pins.contains( "fp-lib-table" ) && PcbFootprintMemberPath( name ) ) )
                return false;
            if( symbol ) ++symbols;
            for( bool copy : { false, true } )
            {
                auto path = copy ? sample.inspection : sample.original;
                directory( path, copy );
                for( const auto& part : member )
                {
                    if( copy ) staged[path].insert( part.string() );
                    path /= part;
                    if( path != ( copy ? sample.inspection : sample.original ) / member ) directory( path, copy );
                }
                const size_t limit = table ? 64 * 1024 : LIMIT;
                auto data = read( path, copy, limit );
                if( data.empty() || !DigestMatches( data, hash.get<std::string>() ) ) return false;
                if( !copy && !base.contains( name ) && ( libraryBytes += data.size() ) > 2 * 1024 * 1024 ) return false;
            }
        }
        if( symbols != 1 ) return false;
        for( const auto& name : { std::string( "fp-lib-table" ), std::string( "design-block-lib-table" ),
                                   stem + ".kicad_dru", stem + ".kicad_prl", stem + ".brd" } )
            if( !pins.contains( name ) ) sample.absent.insert( sample.original / name );
        for( const auto& [path, members] : staged )
        {
            auto present = Names( directory( path, true ) );
            if( path == sample.inspection )
                for( const auto& name : { "~" + sheet.filename().string() + ".lck", "~" + stem + ".kicad_pro.lck" } )
                    if( present.erase( name ) )
                    {
                        struct stat lock{};
                        if( fstatat( folders.at( path )->fd, name.c_str(), &lock, AT_SYMLINK_NOFOLLOW ) != 0
                            || !S_ISREG( lock.st_mode ) || lock.st_nlink != 1 || lock.st_uid != getuid() ) return false;
                    }
            if( present != members ) return false;
        }
        if( !sample.Current() ) return false;
        first = std::move( sample );
        return true;
    }
    catch( const std::exception& ) { return false; }
}

inline bool SavedProjectStillMatches( const wxString& session, const wxString& working )
{
    namespace fs = std::filesystem;
    try
    {
        wxString source;
        if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_SCHEMATIC_ORIGINAL" ), &source ) )
            return false;
        fs::path sheet( source.ToStdString() ), inspection( working.ToStdString() );
        auto record = nlohmann::json::parse( ReadResult( session + wxS( "/session.json" ), 8192 ) );
        const auto& pins = record.at( "saved_sha256" );
        if( record.at( "document" ) != inspection.string() || !pins.contains( sheet.filename().string() ) )
            return false;
        for( const auto& [name, pin] : pins.items() )
        {
            const fs::path member( name );
            if( member != member.filename() || member.stem() != sheet.stem() )
                return false;
            auto matches = [&]( const fs::path& path ){
                return fs::is_regular_file( fs::symlink_status( path ) ) && fs::canonical( path ) == path
                    && DigestMatches( ReadResult( wxString::FromUTF8( path.string() ), 512 * 1024 ), pin.get<std::string>() );
            };
            if( !matches( sheet.parent_path() / member ) ||
                ( member.extension() != ".kicad_prl" && !matches( inspection.parent_path() / member ) ) )
                return false;
        }
        return true;
    }
    catch( const std::exception& ) { return false; }
}

struct SELECTION_FACTS
{
    wxString document;
    wxString identity;
    wxString label;
    wxString sheet;
    VECTOR2I anchor;
    BOX2I bounds;
    double unitsPerMillimetre;
    wxString assignments;
    wxString routeNet{};
    bool resistor = false;
    bool movableSchematicReference = false;
    wxString copperGeometry{};
    std::optional<PCB_PAD_SOURCE> selectedPad{};
    bool selectedVia = false;

    bool SameTarget( const SELECTION_FACTS& aOther ) const
    {
        return document == aOther.document && identity == aOther.identity && label == aOther.label
               && sheet == aOther.sheet && anchor == aOther.anchor
               && bounds.GetOrigin() == aOther.bounds.GetOrigin()
               && bounds.GetSize() == aOther.bounds.GetSize() && routeNet == aOther.routeNet
               && resistor == aOther.resistor && movableSchematicReference == aOther.movableSchematicReference
               && copperGeometry == aOther.copperGeometry && selectedPad == aOther.selectedPad
               && selectedVia == aOther.selectedVia;
    }
};

class EDITOR_PANE : public wxPanel
{
public:
    // The open document remains identifiable when the canvas selection is empty.
    using READ = std::function<std::optional<SELECTION_FACTS>( wxString& )>;
    using VIEW = std::function<KIGFX::VIEW*()>;
    using ROUTE_DRAW = std::function<std::shared_ptr<KIGFX::VIEW_OVERLAY>( KIGFX::VIEW&, const ROUTE&, const CHECKED_PCB* )>;
    using CIRCUIT_DRAW = std::function<std::shared_ptr<KIGFX::VIEW_OVERLAY>( KIGFX::VIEW&, const INDICATOR&, const CHECKED_PCB& )>;
    using TRANSFER_DRAW = std::function<std::shared_ptr<KIGFX::VIEW_OVERLAY>( KIGFX::VIEW&, const PCB_CAPTURE&,
                                              const CHECKED_PCB&, const nlohmann::json&, BOX2I* )>;

    EDITOR_PANE( wxWindow& aParent, wxWindow& aCanvas, wxString aDocument, READ aRead, VIEW aView,
                 PCB_MOVE_REVIEW::CAPTURE aCapture, PCB_MOVE_REVIEW::APPLY aApply,
                 const wxString& aFieldCommand, bool aInspectOtherBoards,
                 std::function<void()> aSaveCopy, PCB_MOVE_REVIEW::ROUTE_APPLY aRouteApply, ROUTE_DRAW aRouteDraw,
                 PCB_MOVE_REVIEW::CIRCUIT_APPLY aCircuitApply, CIRCUIT_DRAW aCircuitDraw,
                 PCB_MOVE_REVIEW::CIRCUIT_SAVE aCircuitSave, PCB_MOVE_REVIEW::FOCUS_PIN aFocusPin,
                 std::function<wxString()> aFocusSavedSymbol,
                 PCB_MOVE_REVIEW::TRANSFER_APPLY aTransferApply, TRANSFER_DRAW aTransferDraw,
                 PCB_MOVE_REVIEW::SELECT_FINDING_REFERENCE aSelectFindingReference = {},
                 PCB_MOVE_REVIEW::FIND_GAP_START aFindGapStart = {}, PCB_MOVE_REVIEW::PAD_PROPERTIES aPadProperties = {},
                    PCB_MOVE_REVIEW::PAD_VALUE aPadValue = {}, PCB_MOVE_REVIEW::SHOW_PAD_VALUE aShowValue = {},
                    PCB_MOVE_REVIEW::FIND_PAD aFindPad = {} ) :
            wxPanel( &aParent, wxID_ANY ),
            m_canvas( aCanvas ),
            m_document( std::move( aDocument ) ),
            m_read( std::move( aRead ) ),
            m_view( std::move( aView ) ),
            m_selectHint( !aFieldCommand.IsEmpty() ? wxS( "Current sheet" )
                        : wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr )
                          ? wxS( "No selection · ask about saved parts" )
                          : wxS( "Select an item on the canvas." ) ),
            m_timer( this )
    {
        wxBoxSizer* layout = new wxBoxSizer( wxVERTICAL );
        const int pad = FromDIP( 12 );
        const bool sheet = !aFieldCommand.IsEmpty();
        const bool savedSymbol = sheet && wxGetEnv( wxS( "COPPERPATH_NATIVE_SAVED_SYMBOL_FOCUS_SHA256" ), nullptr );
        const bool projectView = sheet && ProjectGateSourceView();
        if( savedSymbol ) m_focusSavedSymbol = std::move( aFocusSavedSymbol );
        // The launch record selects the presentation. Capture and the worker verify its contents independently.
        const bool netReader = !sheet && wxGetEnv( wxS( "COPPERPATH_NATIVE_NET_READER" ), nullptr );
        // The reader still checks library digests, but it never exposes
        // project-library actions (Compare pin or Outputs).
        const bool projectFootprints = !sheet && !netReader
                    && wxGetEnv( wxS( "COPPERPATH_NATIVE_FOOTPRINT_PACKAGE_SHA256" ), nullptr );
        const bool projectSymbols = projectFootprints && wxGetEnv( wxS( "COPPERPATH_NATIVE_PROJECT_SYMBOLS" ), nullptr );
        auto* header = new wxBoxSizer( wxHORIZONTAL );
        m_project = new wxStaticText( this, wxID_ANY, wxFileName( m_document ).GetName(),
                                      wxDefaultPosition, wxDefaultSize, wxST_ELLIPSIZE_END );
        m_project->SetFont( m_project->GetFont().Bold() );
        header->Add( m_project, 1, wxALIGN_CENTER_VERTICAL );
        auto* role = new wxStaticText( this, wxID_ANY, projectView ? wxS( "Source view" ) : savedSymbol ? wxS( "Saved sheet copy" )
                                                : sheet ? wxS( "Schematic" ) : wxS( "PCB" ) );
        if( !sheet && wxGetEnv( wxS( "COPPERPATH_NATIVE_VIEWING_SAVED_COPY" ), nullptr ) )
        {
            m_savedCopyRole = role;
            role->SetLabelText( wxS( "Saved PCB" ) );
        }
        role->SetFont( role->GetFont().Smaller() );
        header->Add( role, 0, wxALIGN_CENTER_VERTICAL | wxLEFT, pad );
        if( !sheet && !netReader && !projectFootprints && aTransferApply )
        {
            auto* footprints = new wxButton( this, wxID_ANY, wxS( "Auto-place…" ), wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
            footprints->SetToolTip( wxS( "Place new schematic parts, keep existing parts fixed or check their symbol links" ) );
            header->Add( footprints, 0, wxALIGN_CENTER_VERTICAL | wxLEFT, FromDIP( 6 ) );
            footprints->Bind( wxEVT_UPDATE_UI, [this]( wxUpdateUIEvent& event ){
                event.Enable( m_move && m_move->CanCheckBoard() );
            } );
            footprints->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ if( m_move ) m_move->ReviewFootprints(); } );
        }
        if( !sheet && !netReader && aCapture )
        {
            auto* outputs = new wxButton( this, wxID_ANY, wxS( "Outputs…" ), wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
            outputs->SetName( wxS( "Outputs…" ) );
            outputs->SetToolTip( wxS( "Review fabrication drawings, drill files and the assembly BOM from this board and its saved schematic" ) );
            header->Add( outputs, 0, wxALIGN_CENTER_VERTICAL | wxLEFT, FromDIP( 4 ) );
            outputs->Bind( wxEVT_UPDATE_UI, [this]( wxUpdateUIEvent& event ){
                event.Enable( m_move && m_move->CanCheckBoard() );
            } );
            outputs->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ if( m_move ) m_move->ReviewFabrication(); } );
        }
        if( sheet && !projectView && aCapture )
        {
            auto* check = new wxButton( this, wxID_ANY, wxS( "Check sheet" ), wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
            check->SetToolTip( wxS( "Check the open sheet, including unsaved edits. Try “What connects to U1?” or “Are J1.1 and U2.1 on the same net?”" ) );
            header->Add( check, 0, wxALIGN_CENTER_VERTICAL | wxLEFT, FromDIP( 4 ) );
            check->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ if( m_move ) m_move->CheckSheet(); } );
        }
        PCB_MOVE_REVIEW::SCHEMATIC_PCB_GUIDANCE pcbGuidance;
        wxString handoff;
        if( sheet && !projectView && wxGetEnv( wxS( "COPPERPATH_NATIVE_PCB_HANDOFF" ), &handoff ) )
        {
            const wxString label = handoff == wxS( "prepare" ) ? wxS( "Start PCB" )
                                 : ( handoff == wxS( "available" ) || handoff == wxS( "repair" ) || handoff == wxS( "extend" ) )
                                       ? wxS( "Open PCB" ) : wxS( "PCB help" );
            auto* board = new wxButton( this, wxID_ANY, label, wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
            pcbGuidance = [this, board, handoff]( bool requested ) -> wxString {
                if( requested )
                {
                    wxString session;
                    const auto issue = PcbSwitchIssue( handoff, dynamic_cast<EDA_BASE_FRAME*>( GetParent() ), session );
                    if( !issue.empty() ) return issue;
                }
                if( handoff == wxS( "prepare" ) )
                    return wxS( "This project has no saved PCB. Choose Start PCB to begin a separate working board." );
                if( handoff == wxS( "available" ) || handoff == wxS( "repair" ) || handoff == wxS( "extend" ) )
                {
                    if( requested && board->IsShownOnScreen() && board->IsEnabled() )
                        board->SetFocusFromKbd();
                    if( handoff == wxS( "extend" ) )
                        return wxS( "Open PCB and choose Auto-place to review the new parts and their connections. Existing parts stay fixed." );
                    return handoff == wxS( "repair" )
                           ? wxS( "The saved PCB has footprint links to review. Choose Open PCB to inspect them." )
                           : wxS( "This sheet’s pin connections matched the saved PCB. Choose Open PCB to see it." );
                }
                return handoff.empty() ? wxS( "Reopen the saved project in Copperpath to check its PCB." ) : handoff;
            };
            board->SetToolTip( pcbGuidance( false ) );
            header->Add( board, 0, wxALIGN_CENTER_VERTICAL | wxLEFT, FromDIP( 6 ) );
            board->Bind( wxEVT_BUTTON, [this, handoff]( wxCommandEvent& ){
                wxString session;
                auto* frame = dynamic_cast<EDA_BASE_FRAME*>( GetParent() );
                wxString problem = PcbSwitchIssue( handoff, frame, session );
                std::string reviewed;
                if( problem.empty() )
                {
                    try
                    {
                        const auto context = m_move->HandoffContext( handoff == wxS( "available" ) );
                        reviewed = Sha256Hex( context.dump() );
                        if( reviewed.size() != 64
                            || !PCB_MOVE_REVIEW::WriteHandoff( session + wxS( "/board-context.json" ), context ) )
                            problem = wxS( "The checked project context could not be saved for the PCB editor." );
                    }
                    catch( const std::exception& reason ) { problem = wxString::FromUTF8( reason.what() ); }
                }
                if( !problem.empty() )
                {
                    wxMessageBox( problem, wxS( "Stay on this schematic" ), wxOK, this );
                    return;
                }
                // KiCad can veto a close. Only a successful clean close requests the next editor.
                const wxString ticket = session + wxS( "/open-saved-pcb" );
                if( frame->Close() )
                {
                    wxFile file( ticket, wxFile::write_excl );
                    if( !file.IsOpened() || file.Write( reviewed.data(), reviewed.size() ) != reviewed.size()
                        || !file.Close() )
                        wxLogError( wxS( "Could not switch editors. Open the saved PCB in Copperpath." ) );
                }
            } );
        }
        layout->Add( header, 0, wxEXPAND | wxLEFT | wxRIGHT | wxTOP, pad );
        if( projectFootprints || netReader )
        {
            m_libraryScope = new wxStaticText( this, wxID_ANY, netReader
                    ? ( wxGetEnv( wxS( "COPPERPATH_NATIVE_LAYOUT_ONLY" ), nullptr )
                        ? wxS( "PCB copy only · No schematic or project rules" )
                        : wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr )
                            ? wxS( "PCB snapshot · No project libraries" ) : wxS( "Live PCB · Local net inspection only" ) )
                    : projectSymbols
                    ? wxS( "Project libraries · Pins and outputs" ) : wxS( "Project footprint library · Fabrication review only" ) );
            m_libraryScope->SetFont( m_libraryScope->GetFont().Smaller() );
            layout->Add( m_libraryScope, 0, wxLEFT | wxRIGHT, pad );
        }

        if( aInspectOtherBoards )
        {
            m_inspection = new wxStaticText( this, wxID_ANY, wxS( "Live PCB · inspection only" ) );
            layout->Add( m_inspection, 0, wxLEFT | wxRIGHT, pad );
            m_inspection->Hide();
        }
        auto* selected = new wxBoxSizer( wxHORIZONTAL );
        m_selection = new wxStaticText( this, wxID_ANY, m_selectHint,
                                        wxDefaultPosition, wxDefaultSize, wxST_ELLIPSIZE_END );
        m_selection->SetName( wxS( "Current canvas selection" ) );
        m_locate = new wxButton( this, wxID_ANY, wxS( "Highlight" ), wxDefaultPosition,
                                 wxDefaultSize, wxBU_EXACTFIT );
        m_locate->SetToolTip( wxS( "Highlight the selected item on the KiCad canvas" ) );
        selected->Add( m_selection, 1, wxALIGN_CENTER_VERTICAL );
        selected->Add( m_locate, 0, wxLEFT | wxALIGN_CENTER_VERTICAL, FromDIP( 5 ) );
        layout->Add( selected, 0, wxEXPAND | wxLEFT | wxRIGHT | wxTOP, pad );
        auto* positionRow = new wxBoxSizer( wxHORIZONTAL );
        m_position = new wxStaticText( this, wxID_ANY, wxEmptyString );
        m_position->SetFont( m_position->GetFont().Smaller() );
        positionRow->Add( m_position, 1, wxALIGN_CENTER_VERTICAL );
        m_position->Hide();
        if( !sheet && !netReader && ( !projectFootprints || projectSymbols ) && aCapture )
        {
            m_comparePad = new wxButton( this, wxID_ANY, wxS( "Compare pin" ), wxDefaultPosition,
                                         wxDefaultSize, wxBU_EXACTFIT );
            m_comparePad->SetToolTip( wxS( "Compare this PCB pad with its pin on the saved schematic" ) );
            positionRow->Add( m_comparePad, 0, wxLEFT | wxALIGN_CENTER_VERTICAL, FromDIP( 5 ) );
            m_comparePad->Hide();
            m_comparePad->Bind( wxEVT_UPDATE_UI, [this]( wxUpdateUIEvent& event ){
                event.Enable( m_move && m_move->CanCompareCurrentPad() );
            } );
            m_comparePad->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){
                if( m_move && m_current && m_current->selectedPad )
                    m_move->CompareCurrentPad( m_current->identity.ToStdString( wxConvUTF8 ) );
            } );
        }
        layout->Add( positionRow, 0, wxEXPAND | wxLEFT | wxRIGHT, pad );
        if( m_inspection )
        {
            m_assignments = new wxTextCtrl( this, wxID_ANY, wxEmptyString, wxDefaultPosition,
                    wxSize( -1, FromDIP( 184 ) ), wxTE_MULTILINE | wxTE_READONLY );
            m_assignments->SetName( wxS( "Assigned nets on the open board" ) );
            layout->Add( m_assignments, 0, wxEXPAND | wxLEFT | wxRIGHT | wxTOP, pad );
            m_assignments->Hide();
        }
        layout->Add( new wxStaticLine( this ), 0, wxEXPAND | wxTOP, FromDIP( 8 ) );
        if( aCapture && !projectView )
        {
            const auto recapture = aCapture;
            PCB_MOVE_REVIEW::FIND_GAP_START gapStart;
            if( aFindGapStart )
                gapStart = [this, find = std::move( aFindGapStart )]( const REPORTED_PAD_PAIR& pair,
                                                                      std::optional<size_t> requested ){
                    const auto index = find( pair, requested );
                    // Make the ordinary Auto-route chooser see the new native selection on this event.
                    if( requested && index == requested ) ReadSelection();
                    return index;
                };
            PCB_MOVE_REVIEW::FOCUS_PAD focusPad;
            if( aFindPad )
                focusPad = [this, find = std::move( aFindPad )]( const wxString& ref, const wxString& number,
                                                                   const std::string& expected, std::string& selectedId,
                                                                   const std::string& liveQuestion ){
                    auto message = find( ref, number, expected, liveQuestion );
                    if( !message.empty() ) return message;
                    ReadSelection();
                    auto* view = m_view();
                    if( !view || !m_current || m_current->document != m_document || !m_current->selectedPad
                        || wxString::FromUTF8( m_current->selectedPad->reference ).CmpNoCase( ref )
                        || wxString::FromUTF8( m_current->selectedPad->number ).CmpNoCase( number ) )
                        return wxString( wxS( "Selection changed. Check the selected pad on the board." ) );
                    selectedId = m_current->identity.ToStdString( wxConvUTF8 );
                    BOX2D bounds( VECTOR2D( m_current->bounds.GetOrigin() ), VECTOR2D( m_current->bounds.GetSize() ) );
                    bounds.Inflate( 3.0 * m_current->unitsPerMillimetre );
                    FrameLayout( *view, bounds, m_current->unitsPerMillimetre );
                    m_canvas.Refresh();
                    return wxString();
                };
            PCB_MOVE_REVIEW::SELECT_FINDING_REFERENCE selectMarking;
            if( aSelectFindingReference )
                selectMarking = [this, select = std::move( aSelectFindingReference )](
                                        const std::string& field, const std::string& parent ){
                    if( !select( field, parent ) ) return false;
                    ReadSelection();
                    return true;
                };
            m_move = new PCB_MOVE_REVIEW( *this, [this, capture = std::move( aCapture )]( const std::string& command ){
                        auto result = capture( command );
                        if( IsPcbSelectionInspection( command ) && result && result->refusal.empty() )
                        {
                            wxString document;
                            const auto selected = m_read( document );
                            const bool same = selected && document == m_document && selected->document == document
                                              && selected->identity.ToStdString( wxConvUTF8 ) == result->revision.selection;
                            if( command == PCB_PROJECT_PAD_COMPARISON
                                && ( !same || !result->selectedPad || result->selectedPad != selected->selectedPad ) )
                                result->refusal = "The selected pad or its footprint changed. Select it again and choose Compare pin.";
                            else if( same )
                                result->selectedPad = selected->selectedPad;
                        }
                        return result;
                    },
                    [this]( const MOVE* aMove ){ return ShowMove( aMove ); }, std::move( aApply ),
                    aFieldCommand, std::move( aSaveCopy ), std::move( aRouteApply ),
                    [this, recapture, draw = std::move( aRouteDraw )]( const ROUTE& route, const CHECKED_PCB* contactCheck ){
                        wxString document;
                        const auto selection = m_read( document );
                        auto* view = m_view();
                        if( !draw || !view || document != m_document )
                            return false;
                        if( route.combined )
                        {
                            if( !contactCheck ) return false;
                            const auto request = nlohmann::json::parse( contactCheck->request );
                            const auto command = request.at( "request" ).get<std::string>();
                            if( !IsPcbAutoRouteRequest( command ) ) return false;
                            const auto current = recapture( command );
                            if( !current || !current->refusal.empty() || current->structuredRequest != contactCheck->request
                                || current->revision.selection != route.selection
                                || !DigestMatches( current->revision.live, request.at( "context" ).at( "revision_sha256" ).get<std::string>() ) )
                                return false;
                        }
                        else if( !selection || !m_current || !selection->SameTarget( *m_current )
                                 || selection->document != m_document || selection->identity.ToStdString() != route.selection )
                            return false;
                        m_proposal = draw( *view, route, contactCheck );
                        m_highlightView = view;
                        m_canvas.Refresh();
                        return bool( m_proposal );
                    }, std::move( aCircuitApply ),
                    [this, draw = std::move( aCircuitDraw )]( const INDICATOR& plan, const CHECKED_PCB& checked ){
                        wxString document;
                        m_read( document );
                        auto* view = m_view();
                        if( !draw || !view || document != m_document ) return false;
                        m_proposal = draw( *view, plan, checked );
                        m_highlightView = view;
                        m_canvas.Refresh();
                        return bool( m_proposal );
                    }, std::move( aCircuitSave ), std::move( aFocusPin ), std::move( aTransferApply ),
                    [this, draw = std::move( aTransferDraw )]( const PCB_CAPTURE& captured, const CHECKED_PCB& checked,
                                                               const nlohmann::json& plan ){
                        wxString document;
                        m_read( document );
                        auto* view = m_view();
                        if( !draw || !view || document != m_document ) return false;
                        BOX2I bounds;
                        m_proposal = draw( *view, captured, checked, plan, &bounds );
                        if( !m_proposal ) return false;
                        ClearHighlight();
                        m_highlightView = view;
                        m_footprintBounds = bounds;
                        if( m_firstPlacementView && captured.boardFootprints == 0 )
                        {
                            const BOX2D ink( VECTOR2D( bounds.GetOrigin() ), VECTOR2D( bounds.GetSize() ) );
                            const BOX2D visible = view->GetViewport();
                            if( visible.GetWidth() > 0 && visible.GetHeight() > 0 && ink.GetWidth() > 0 && ink.GetHeight() > 0 )
                            {
                                // A new PCB often opens fitted to its drawing sheet. Frame its first
                                // small layout once, leaving subsequent pan and zoom to the operator.
                                if( !visible.Contains( ink ) || ( ink.GetWidth() < 0.25 * visible.GetWidth()
                                                                 && ink.GetHeight() < 0.25 * visible.GetHeight() ) )
                                    FrameLayout( *view, ink );
                                m_firstPlacementView = false;
                            }
                        }
                        m_locate->SetLabel( wxS( "Show layout" ) );
                        m_locate->SetToolTip( wxS( "Frame the checked footprint preview on the active canvas" ) );
                        m_locate->Show();
                        Layout();
                        m_canvas.Refresh();
                        return true;
                    }, [this]( const FABRICATION_LOCATION& location ){
                        wxString document;
                        m_read( document );
                        auto* view = m_view();
                        if( !view || document != m_document ) return false;
                        const auto& bounds = location.bounds;
                        const BOX2I box( VECTOR2I( bounds[0], bounds[1] ),
                                         VECTOR2I( bounds[2] - bounds[0], bounds[3] - bounds[1] ) );
                        ClearHighlight();
                        if( location.path.empty() )
                        {
                            auto outline = box;
                            if( location.showNeighbours ) outline.Inflate( 650000 );
                            m_proposal = DrawOutline( *view, outline, KIGFX::COLOR4D( 0.1, 0.8, 0.9, 1.0 ), 1000000.0 );
                        }
                        else
                        {
                            auto path = view->MakeOverlay();
                            auto point = []( const auto& p ){ return VECTOR2D( p[0], p[1] ); };
                            path->SetIsFill( false );
                            path->SetIsStroke( true );
                            const auto span = std::max( box.GetWidth(), box.GetHeight() );
                            double stroke = location.measuredSelection
                                    ? std::clamp( span / 205.0, 35000.0, 160000.0 ) : 180000.0;
                            if( !location.trialWidths.empty() )
                            {
                                if( location.trialWidths.size() + 1 != location.path.size() ) return false;
                                const auto narrowest = *std::min_element( location.trialWidths.begin(), location.trialWidths.end() );
                                if( narrowest <= 0 ) return false;
                                stroke = std::min( stroke, narrowest / 5.0 );
                                if( location.pairedReturn )
                                {
                                    const auto& sizes = location.returnWidths;
                                    if( sizes.empty() || sizes.size()+1 != location.neighbour.size() ) return false;
                                    const auto width = *std::min_element( sizes.begin(), sizes.end() );
                                    if( width <= 0 ) return false;
                                    stroke = std::min( stroke, width / 5.0 );
                                }
                            }
                            const double radius = location.measuredSelection ? 4.0 * stroke : 1100000.0;
                            path->SetLineWidth( stroke );
                            if( !location.trialWidths.empty() )
                            {
                                // VIEW_OVERLAY::Segment is a solid stroke and changes the pen
                                // for later commands. Keep the copper and collisions visible.
                                path->SetLineWidth( stroke * 0.75 );
                                auto outline = [&]( const auto& points, const auto& sizes ){
                                    for( size_t i = 1; i < points.size(); ++i )
                                    {
                                        const auto a = point( points[i-1] ), b = point( points[i] );
                                        const double r = sizes[i-1] / 2.0;
                                        if( a == b ) return false;
                                        const auto n = ( b - a ).Perpendicular().Resize( r );
                                        const EDA_ANGLE angle( n );
                                        path->Line( a + n, b + n );
                                        path->Line( a - n, b - n );
                                        path->Arc( a, r, angle, angle + ANGLE_180 );
                                        path->Arc( b, r, angle - ANGLE_180, angle );
                                    }
                                    return true;
                                };
                                const KIGFX::COLOR4D amber( 1.0, 0.75, 0.08, 1.0 );
                                path->SetStrokeColor( location.pairedReturn ? KIGFX::COLOR4D( 0.1, 0.95, 1.0, 1.0 ) : amber );
                                if( !outline( location.path, location.trialWidths ) ) return false;
                                if( location.pairedReturn )
                                {
                                    path->SetStrokeColor( amber );
                                    if( !outline( location.neighbour, location.returnWidths ) ) return false;
                                }
                                path->SetLineWidth( stroke );
                            }
                            path->SetStrokeColor( KIGFX::COLOR4D( 0.1, 0.95, 1.0, 1.0 ) );
                            for( size_t i = 1; i < location.path.size(); ++i )
                                path->Line( point( location.path[i-1] ), point( location.path[i] ) );
                            path->Circle( point( location.path.front() ), radius );
                            path->Circle( point( location.path.back() ), radius );
                            m_highlightView = view;
                            if( location.measuredSelection )
                            {
                                if( ( location.pairedReturn || location.comparedPaths ) && location.neighbour.size() >= 2 )
                                {
                                    const auto& back = location.neighbour;
                                    path->SetStrokeColor( KIGFX::COLOR4D( 1.0, 0.75, 0.08, 1.0 ) );
                                    for( size_t i = 1; i < back.size(); ++i )
                                        path->Line( point( back[i-1] ), point( back[i] ) );
                                    path->Circle( point( back.front() ), radius );
                                    path->Circle( point( back.back() ), radius );
                                }
                                else if( location.neighbour.size() == 2 )
                                {
                                    const auto a = point( location.neighbour.front() );
                                    const auto b = point( location.neighbour.back() );
                                    path->SetStrokeColor( KIGFX::COLOR4D( 1.0, 0.75, 0.08, 1.0 ) );
                                    path->Line( a, b );
                                    path->Circle( ( a + b ) * 0.5, radius );
                                }
                                // Measurements and width outlines share the selection's
                                // clearing and invalidation, never the proposal slot.
                                m_overlay = std::move( path );
                                view->Update( m_overlay.get() );
                                m_widthTrial = !location.trialWidths.empty();
                                m_measuredPath = true;
                                m_locate->SetLabel( m_widthTrial ? wxS( "Clear trial" ) : wxS( "Clear highlight" ) );
                                if( location.comparedPaths )
                                {
                                    // Named paths don't require a selected item.
                                    m_locate->SetToolTip( wxS( "Clear the two measured paths without changing copper" ) );
                                    m_locate->Show();
                                }
                                Layout();
                            }
                            else
                            {
                                m_proposal = std::move( path );
                                view->Update( m_proposal.get() );
                            }
                        }
                        BOX2D viewport( VECTOR2D( box.GetOrigin() ), VECTOR2D( box.GetSize() ) );
                        if( !location.trialWidths.empty() )
                            viewport.Inflate( *std::max_element( location.trialWidths.begin(), location.trialWidths.end() ) / 2.0 );
                        if( location.pairedReturn || location.comparedPaths )
                            viewport.Inflate( location.returnWidths.empty() ? 1500000.0 :
                                    1500000.0 + *std::max_element( location.returnWidths.begin(), location.returnWidths.end() ) / 2.0 );
                        if( location.showNeighbours ) viewport.Inflate( 5500000.0 );
                        FrameLayout( *view, viewport );
                        m_canvas.Refresh();
                        return location.measuredSelection ? bool( m_overlay ) : bool( m_proposal );
                    }, projectFootprints, std::move( selectMarking ), std::move( pcbGuidance ),
                    std::move( gapStart ), std::move( aPadProperties ), projectSymbols, std::move( aPadValue ), std::move( aShowValue ),
                    std::move( focusPad ), [this]{ if( m_measuredPath ) ClearHighlight(); },
                    [this]{ return m_widthTrial && m_overlay && m_highlightView && m_highlightView == m_view()
                                   && m_canvas.IsShownOnScreen(); } );
            if( !sheet && !netReader && !projectFootprints && wxGetEnv( wxS( "COPPERPATH_NATIVE_PART_SWITCH" ), nullptr ) )
                m_move->SetCleanBoardSwitch( [this]( bool close ){
                    auto* frame = dynamic_cast<EDA_BASE_FRAME*>( GetParent() );
                    return frame && !frame->IsBeingDeleted() && frame->GetCurrentFileName() == m_document
                           && !frame->IsContentModified() && frame->GetUndoCommandCount() == 0
                           && frame->GetRedoCommandCount() == 0 && ( !close || frame->Close() );
                } );
            layout->Add( m_move, 1, wxEXPAND );
        }
        else if( projectView )
        {
            m_sourceStatus = new wxStaticText( this, wxID_ANY, wxS( "Locating the checked schematic unit…" ) );
            m_sourceStatus->SetName( wxS( "Saved source location" ) );
            layout->Add( m_sourceStatus, 0, wxEXPAND | wxALL, pad );
        }
        else
        {
            layout->Add( new wxStaticText( this, wxID_ANY, wxS( "Native inspection · read only" ) ),
                         0, wxLEFT | wxRIGHT | wxBOTTOM, pad );
        }
        SetSizer( layout );
        m_locate->Hide();

        m_locate->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ Locate(); } );
        Bind( wxEVT_TIMER, [this]( wxTimerEvent& ){ ReadSelection(); }, m_timer.GetId() );
        m_timer.Start( 250 );
        aParent.Bind( wxEVT_CHAR_HOOK, &EDITOR_PANE::OnNavigationKey, this );
    }

    ~EDITOR_PANE() override
    {
        GetParent()->Unbind( wxEVT_CHAR_HOOK, &EDITOR_PANE::OnNavigationKey, this );
    }

    void FocusComposer()
    {
        if( m_move && m_move->IsShownOnScreen() && m_move->IsEnabled() )
            m_move->FocusComposer();
        else
            m_canvas.SetFocus();
    }

    void SetFocus() override { FocusComposer(); }

    void DocumentEdited()
    {
        if( m_sourceCurrent ) WithdrawSourceView();
        if( m_move )
            m_move->DocumentEdited();
        ClearHighlight();
    }

    void Stop()
    {
        m_timer.Stop();
        if( m_move )
            m_move->Stop();
        m_overlay.reset();
        m_proposal.reset();
        m_highlightView = nullptr;
        m_current.reset();
    }

    void ViewChanging()
    {
        if( m_move )
            m_move->Invalidate();
        ClearHighlight();
    }

    void RulesChanged()
    {
        if( m_widthTrial ) ClearHighlight();
        if( m_move )
            m_move->RulesChanged();
    }

    void DocumentChanging()
    {
        if( m_sourceStatus && m_sourceCurrent ) WithdrawSourceView();
        m_firstPlacementView = true;
        if( m_move )
            m_move->DocumentChanging();
        ClearHighlight();
        m_current.reset();
        m_lastDocument.reset();
        m_locate->Hide();
        if( m_comparePad ) m_comparePad->Hide();
        m_position->Hide();
        if( m_move )
            m_move->Disable();
        if( m_assignments )
        {
            m_assignments->Clear();
            m_assignments->Hide();
            m_inspection->Hide();
        }
        m_selection->SetLabelText( m_selectHint );
        m_position->SetLabelText( wxEmptyString );
        Layout();
    }

    bool CanClose()
    {
        return !m_move || m_move->CanClose();
    }

private:
    void WithdrawSourceView()
    {
        m_focusSavedSymbol = {};
        m_sourceCurrent = false;
        m_sourceStatus->SetLabelText( wxS( "This source view changed.\nCompare the pin again on the PCB." ) );
        Layout();
    }

    wxString PcbSwitchIssue( const wxString& handoff, EDA_BASE_FRAME* frame, wxString& session ) const
    {
        if( handoff.empty() ) return wxS( "Reopen the saved project in Copperpath to check its PCB." );
        if( handoff != wxS( "available" ) && handoff != wxS( "prepare" ) && handoff != wxS( "repair" )
            && handoff != wxS( "extend" ) )
            return handoff;
        if( !frame || frame->GetCurrentFileName() != m_document )
            return wxS( "This sheet has a different file name or location. Keep any edits, then reopen the saved project in Copperpath to check its PCB." );
        if( frame->IsContentModified() )
            return wxS( "The PCB needs a saved revision. For an approved change, use Save project copy… in the conversation. "
                        "For manual edits, use File → Save As… in a new folder. Verify the project settings and linked files, then reopen that copy in Copperpath." );
        if( !m_move || m_move->HasPendingWork() )
            return wxS( "Finish or discard the current preview before switching. Your draft can travel with the project." );
        if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_SESSION" ), &session ) )
            return wxS( "Reopen the saved project in Copperpath to continue." );
        if( !SavedProjectStillMatches( session, m_document ) )
            return wxS( "The saved project or working copy changed. Keep this sheet open and review the changed files before switching." );
        return {};
    }

    void OnNavigationKey( wxKeyEvent& event )
    {
        if( event.GetKeyCode() != WXK_F6 || event.HasAnyModifiers() || !IsShownOnScreen()
            || !m_move || !m_move->IsShownOnScreen() || !m_move->IsEnabled() )
        {
            event.Skip();
            return;
        }

        wxWindow* focused = wxWindow::FindFocus();
        if( focused && !IsDescendant( focused ) && focused != &m_canvas && !m_canvas.IsDescendant( focused ) )
        {
            event.Skip();
            return;
        }
        if( !focused || !IsDescendant( focused ) )
            FocusComposer();
        else if( !m_move->FocusReplyFromComposer() )
            m_canvas.SetFocus();
    }

    void ClearHighlight()
    {
        m_measuredPath = false;
        m_widthTrial = false;
        if( m_overlay )
        {
            m_overlay.reset();
            if( !m_proposal )
                m_highlightView = nullptr;
            m_canvas.Refresh();
            m_locate->SetLabel( wxS( "Highlight" ) );
            if( !m_footprintBounds )
            {
                m_locate->SetToolTip( wxS( "Highlight the selected item on the KiCad canvas" ) );
                m_locate->Show( m_current.has_value() );
                Layout();
            }
        }
    }

    void ReadSelection()
    {
        if( m_move )
            m_move->CheckDeadline();

        if( !IsShownOnScreen() )
        {
            ViewChanging();
            return;
        }

        wxString document;
        auto current = m_read( document );
        const bool outside = document != m_document;
        const bool inspect = outside && !document.IsEmpty() && m_inspection;
        if( !m_lastDocument || document != *m_lastDocument )
        {
            DocumentChanging();
            m_lastDocument = document;
            const wxString name = document.IsEmpty() ? wxS( "No open design" ) : wxFileName( document ).GetName();
            m_project->SetLabelText( name );
            m_project->SetToolTip( document.IsEmpty() ? name : document );
            if( m_savedCopyRole )
                m_savedCopyRole->SetLabelText( outside ? wxS( "PCB" ) : wxS( "Saved PCB" ) );
            if( m_libraryScope )
                m_libraryScope->Show( !outside );
            if( m_move )
            {
                m_move->SetContext( name, wxEmptyString );
                m_move->Enable( !outside );
                m_move->Show( !inspect );
            }
            if( inspect )
            {
                m_inspection->Show();
                m_selection->SetLabelText( wxS( "Select a footprint, pad, trace or via." ) );
            }
            else if( outside )
                m_selection->SetLabelText( wxS( "Reopen this design in Copperpath to check changes." ) );
            Layout();
        }
        if( outside && !inspect )
            return;

        if( m_focusSavedSymbol && !outside && ( m_move || m_sourceStatus ) && m_view() )
        {
            // Run once, after the named drawing has opened. Subsequent navigation belongs to the user.
            auto focus = std::move( m_focusSavedSymbol );
            m_focusSavedSymbol = {};
            wxString reference;
            try { reference = focus(); }
            catch( const std::exception& ) {}
            if( m_move )
                m_move->OpenedSavedSchematic( reference, [working = m_document]() -> std::string {
                    try
                    {
                        wxString session, digest;
                        if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_SESSION" ), &session )
                            || !wxGetEnv( wxS( "COPPERPATH_NATIVE_SAVED_SYMBOL_FOCUS_SHA256" ), &digest ) )
                            return {};
                        const auto bytes = ReadResult( session + wxS( "/saved-symbol-focus.json" ), 2048 );
                        if( !DigestMatches( bytes, digest.ToStdString() ) ) return {};
                        const auto record = nlohmann::json::parse( bytes );
                        if( !record.contains( "pin" ) || !SavedProjectStillMatches( session, working )
                            || !PCB_MOVE_REVIEW::SavedPadReferenceCurrent( session, record ) ) return {};
                        return CheckedTerminalQuestion( record.at( "reference" ).get<std::string>(),
                                                        record.at( "pin" ).get<std::string>() );
                    }
                    catch( const std::exception& ) { return {}; }
                } );
            else
            {
                m_sourceCurrent = !reference.empty();
                m_nextSourceCheck = std::chrono::steady_clock::now() + std::chrono::seconds( 3 );
                m_sourceStatus->SetLabelText( m_sourceCurrent ? wxS( "Located " ) + reference + wxS( " on the saved root sheet." )
                    : wxS( "Could not verify the saved unit.\nCompare the pin again on the PCB." ) );
                Layout();
            }
        }
        if( m_sourceCurrent && std::chrono::steady_clock::now() >= m_nextSourceCheck )
        {
            m_nextSourceCheck = std::chrono::steady_clock::now() + std::chrono::seconds( 3 );
            wxString session;
            const auto* frame = dynamic_cast<EDA_BASE_FRAME*>( GetParent() );
            if( !frame || frame->IsContentModified() || !wxGetEnv( wxS( "COPPERPATH_NATIVE_SESSION" ), &session )
                || !ProjectSourceViewStillMatches( session, m_document ) ) WithdrawSourceView();
        }

        if( ( m_overlay || m_proposal ) && m_view() != m_highlightView )
            ViewChanging();

        if( current && current->document != document )
            current.reset();

        if( current && m_current && current->SameTarget( *m_current )
            && current->assignments == m_current->assignments )
            return;

        if( !current && !m_current )
            return;

        ViewChanging();
        if( m_move )
            m_move->QueueReadback();
        m_current = std::move( current );
        m_locate->Show( m_current.has_value() );
        m_position->Show( m_current.has_value() );
        if( m_comparePad )
            m_comparePad->Show( !outside && m_current && m_current->selectedPad && !m_current->routeNet.empty() );
        if( m_move )
            m_move->SetContext( m_project->GetLabelText(), m_current ? m_current->label : wxString(),
                                m_current ? m_current->routeNet : wxString(), m_current && m_current->resistor,
                                m_current && m_current->movableSchematicReference, m_current && m_current->selectedVia,
                                m_current && m_current->selectedPad ? m_current->identity : wxString() );

        if( m_current )
        {
            const wxString identity = m_current->routeNet.empty() || m_current->selectedVia ? m_current->label
                    : m_current->label + wxS( " · " ) + m_current->routeNet;
            m_selection->SetLabelText( identity );
            m_selection->SetToolTip( identity );
            wxString position = wxString::Format( wxS( "X %s mm   Y %s mm" ),
                    Millimetres( m_current->anchor.x, m_current->unitsPerMillimetre ),
                    Millimetres( m_current->anchor.y, m_current->unitsPerMillimetre ) );
            if( !m_current->copperGeometry.empty() )
                position += wxS( "\n" ) + m_current->copperGeometry;
            m_position->SetLabelText( position );
        }
        else
        {
            m_selection->SetLabel( inspect ? wxS( "Select a footprint, pad, trace or via." )
                                           : m_selectHint );
            m_position->SetLabel( wxEmptyString );
            m_selection->UnsetToolTip();
        }

        if( m_assignments )
        {
            m_assignments->ChangeValue( inspect && m_current ? m_current->assignments : wxString() );
            m_assignments->Show( inspect && m_current.has_value() );
        }
        Layout();
    }

    static void FrameLayout( KIGFX::VIEW& aView, BOX2D aBounds, double unitsPerMm = 1e6 )
    {
        aBounds.Inflate( std::max( 2.0 * unitsPerMm, 0.12 * std::max( aBounds.GetWidth(), aBounds.GetHeight() ) ) );
        aView.SetViewport( aBounds );
    }

    void Locate()
    {
        // Selection refresh can retire a highlight between the click and
        // this handler. A Clear click must never highlight the next item.
        const bool clearing = static_cast<bool>( m_overlay );
        ReadSelection();
        if( clearing && !m_overlay ) return;
        if( m_footprintBounds && m_proposal && m_view() == m_highlightView )
        {
            FrameLayout( *m_highlightView, BOX2D( VECTOR2D( m_footprintBounds->GetOrigin() ),
                                                  VECTOR2D( m_footprintBounds->GetSize() ) ) );
            m_canvas.Refresh();
            return;
        }

        if( m_overlay )
        {
            if( m_widthTrial && m_move && m_move->HasPendingWork() )
                m_move->Invalidate( wxS( "Trial hidden. Check the width again before changing copper." ), false );
            ClearHighlight();
            return;
        }

        KIGFX::VIEW* view = m_view();

        if( !m_current || !view )
            return;

        m_overlay = DrawOutline( *view, m_current->bounds, KIGFX::COLOR4D( 0.1, 0.7, 0.9, 1.0 ),
                                 m_current->unitsPerMillimetre );
        m_locate->SetLabel( wxS( "Clear highlight" ) );
    }

    std::shared_ptr<KIGFX::VIEW_OVERLAY> DrawOutline( KIGFX::VIEW& aView, BOX2I aBounds,
                                                     const KIGFX::COLOR4D& aColour, double units,
                                                     const MOVE* aMove = nullptr )
    {
        BOX2I frame = aBounds;
        frame.Inflate( static_cast<int>( 0.25 * units ) );
        auto outline = aView.MakeOverlay();
        m_highlightView = &aView;
        outline->SetIsFill( false );
        outline->SetIsStroke( true );
        outline->SetStrokeColor( aColour );
        outline->SetLineWidth( 0.12 * units );
        const VECTOR2I start = frame.GetOrigin();
        const VECTOR2I end = frame.GetEnd();
        outline->Rectangle( VECTOR2D( start.x, start.y ), VECTOR2D( end.x, end.y ) );
        if( aMove )
        {
            VECTOR2D target( aMove->to[0], aMove->to[1] );
            outline->Line( VECTOR2D( aMove->from[0], aMove->from[1] ), target );
            outline->Circle( target, 0.15 * units );
        }
        aView.Update( outline.get() );
        m_canvas.Refresh();
        return outline;
    }

    bool ShowMove( const MOVE* aMove )
    {
        if( m_footprintBounds )
        {
            m_footprintBounds.reset();
            m_locate->SetLabel( wxS( "Highlight" ) );
            m_locate->SetToolTip( wxS( "Highlight the selected item on the KiCad canvas" ) );
            m_locate->Show( m_current.has_value() );
            Layout();
        }
        if( m_proposal )
        {
            m_proposal.reset();
            m_canvas.Refresh();
        }

        if( !aMove )
            return true;

        wxString document;
        auto selected = m_read( document );
        if( document != m_document || !selected || !m_current || !selected->SameTarget( *m_current )
            || selected->document != m_document || selected->identity.ToStdString() != aMove->selection
            || selected->anchor != VECTOR2I( aMove->from[0], aMove->from[1] ) )
            return false;

        if( KIGFX::VIEW* view = m_view() )
        {
            BOX2I moved = m_current->bounds;
            moved.Move( VECTOR2I( aMove->to[0] - aMove->from[0], aMove->to[1] - aMove->from[1] ) );
            BOX2I extent = m_current->bounds;
            extent.Merge( moved );
            extent.Inflate( static_cast<int>( 0.4 * m_current->unitsPerMillimetre ) );
            const BOX2D span( VECTOR2D( extent.GetOrigin() ), VECTOR2D( extent.GetSize() ) );
            if( !view->GetViewport().Contains( span ) )
                FrameLayout( *view, span, m_current->unitsPerMillimetre );
            m_proposal = DrawOutline( *view, moved, KIGFX::COLOR4D( 1.0, 0.66, 0.18, 1.0 ),
                                      m_current->unitsPerMillimetre, aMove );
            return true;
        }

        return false;
    }

    wxWindow&                      m_canvas;
    wxString                       m_document;
    READ                           m_read;
    VIEW                           m_view;
    const wxString                 m_selectHint;
    wxTimer                        m_timer;
    wxStaticText*                  m_selection;
    wxStaticText*                  m_project;
    wxStaticText*                  m_savedCopyRole = nullptr;
    wxStaticText*                  m_position;
    wxButton*                      m_locate;
    wxButton*                      m_comparePad = nullptr;
    PCB_MOVE_REVIEW*               m_move = nullptr;
    std::optional<wxString>        m_lastDocument;
    wxStaticText*                  m_inspection = nullptr;
    wxStaticText*                  m_libraryScope = nullptr;
    wxStaticText*                  m_sourceStatus = nullptr;
    bool                           m_sourceCurrent = false;
    std::chrono::steady_clock::time_point m_nextSourceCheck{};
    wxTextCtrl*                    m_assignments = nullptr;
    std::optional<SELECTION_FACTS> m_current;
    std::shared_ptr<KIGFX::VIEW_OVERLAY> m_overlay;
    bool m_widthTrial = false;
    bool m_measuredPath = false;
    std::shared_ptr<KIGFX::VIEW_OVERLAY> m_proposal;
    std::optional<BOX2I>           m_footprintBounds;
    bool                           m_firstPlacementView = true;
    std::function<wxString()>      m_focusSavedSymbol;
    KIGFX::VIEW*                   m_highlightView = nullptr;
};

inline void DocumentEdited( wxAuiManager& aManager )
{
    wxAuiPaneInfo& pane = aManager.GetPane( PANE_NAME );
    if( pane.IsOk() )
        static_cast<EDITOR_PANE*>( pane.window )->DocumentEdited();
}

inline void Attach( wxWindow& aParent, wxAuiManager& aManager, wxWindow& aCanvas,
                    EDITOR_PANE::READ aRead, EDITOR_PANE::VIEW aView,
                    PCB_MOVE_REVIEW::CAPTURE aCapture = {}, PCB_MOVE_REVIEW::APPLY aApply = {},
                    const wxString& aFieldCommand = wxEmptyString, bool aInspectOtherBoards = false,
                    std::function<void()> aSaveCopy = {}, PCB_MOVE_REVIEW::ROUTE_APPLY aRouteApply = {},
                    EDITOR_PANE::ROUTE_DRAW aRouteDraw = {}, PCB_MOVE_REVIEW::CIRCUIT_APPLY aCircuitApply = {},
                    EDITOR_PANE::CIRCUIT_DRAW aCircuitDraw = {}, PCB_MOVE_REVIEW::CIRCUIT_SAVE aCircuitSave = {},
                    PCB_MOVE_REVIEW::FOCUS_PIN aFocusPin = {}, std::function<wxString()> aFocusSavedSymbol = {},
                    PCB_MOVE_REVIEW::TRANSFER_APPLY aTransferApply = {},
                    EDITOR_PANE::TRANSFER_DRAW aTransferDraw = {},
                    PCB_MOVE_REVIEW::SELECT_FINDING_REFERENCE aSelectFindingReference = {},
                    PCB_MOVE_REVIEW::FIND_GAP_START aFindGapStart = {}, PCB_MOVE_REVIEW::PAD_PROPERTIES aPadProperties = {},
                    PCB_MOVE_REVIEW::PAD_VALUE aPadValue = {}, PCB_MOVE_REVIEW::SHOW_PAD_VALUE aShowValue = {},
                    PCB_MOVE_REVIEW::FIND_PAD aFindPad = {} )
{
    wxString document;

    if( wxGetEnv( wxS( "COPPERPATH_NATIVE_PROJECT_GATE_VIEW" ), nullptr )
        && ( aFieldCommand.empty() || !ProjectGateSourceView() ) ) return;
    if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &document ) || document.IsEmpty()
        || aManager.GetManagedWindow() != &aParent || aManager.GetPane( PANE_NAME ).IsOk() )
        return;

    auto* panel = new EDITOR_PANE( aParent, aCanvas, document, std::move( aRead ), std::move( aView ),
                                  std::move( aCapture ), std::move( aApply ), aFieldCommand,
                                  aInspectOtherBoards, std::move( aSaveCopy ), std::move( aRouteApply ),
                                  std::move( aRouteDraw ), std::move( aCircuitApply ), std::move( aCircuitDraw ),
                                  std::move( aCircuitSave ), std::move( aFocusPin ), std::move( aFocusSavedSymbol ),
                                  std::move( aTransferApply ), std::move( aTransferDraw ),
                                  std::move( aSelectFindingReference ), std::move( aFindGapStart ), std::move( aPadProperties ), std::move( aPadValue ), std::move( aShowValue ),
                                  std::move( aFindPad ) );
    wxAuiPaneInfo info;
    info.Name( PANE_NAME ).Caption( wxS( "Copperpath" ) ).Right().Layer( 1 )
        .MinSize( aParent.FromDIP( wxSize( 268, 140 ) ) )
        .BestSize( aParent.FromDIP( wxSize( 338, 400 ) ) )
        .TopDockable( false ).BottomDockable( false ).Floatable( false )
        .DestroyOnClose( false ).CloseButton( true );

    if( aManager.AddPane( panel, info ) )
    {
        aParent.Bind( wxEVT_AUI_PANE_CLOSE, []( wxAuiManagerEvent& event )
        {
            if( wxAuiPaneInfo* pane = event.GetPane() )
                RememberVisibleWidth( *pane );
            event.Skip();
        } );
    }
    else
        panel->Destroy();
}

inline void Stop( wxAuiManager& aManager )
{
    wxAuiPaneInfo& pane = aManager.GetPane( PANE_NAME );

    if( pane.IsOk() )
        static_cast<EDITOR_PANE*>( pane.window )->Stop();
}

inline void ViewChanging( wxAuiManager& aManager )
{
    wxAuiPaneInfo& pane = aManager.GetPane( PANE_NAME );

    if( pane.IsOk() )
        static_cast<EDITOR_PANE*>( pane.window )->ViewChanging();
}

inline void DocumentChanging( wxAuiManager& aManager )
{
    wxAuiPaneInfo& pane = aManager.GetPane( PANE_NAME );

    if( pane.IsOk() )
        static_cast<EDITOR_PANE*>( pane.window )->DocumentChanging();
}

inline void RulesChanged( wxAuiManager& aManager )
{
    wxAuiPaneInfo& pane = aManager.GetPane( PANE_NAME );

    if( pane.IsOk() )
        static_cast<EDITOR_PANE*>( pane.window )->RulesChanged();
}

inline bool CanClose( wxAuiManager& aManager )
{
    wxAuiPaneInfo& pane = aManager.GetPane( PANE_NAME );
    return !pane.IsOk() || static_cast<EDITOR_PANE*>( pane.window )->CanClose();
}
}
