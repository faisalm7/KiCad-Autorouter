// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_review_gate.h"
#include "copperpath_conversation_view.h"

#include <array>
#include <chrono>
#include <functional>
#include <limits>
#include <stdexcept>
#include <string>
#include <vector>

#include <kiid.h>
#include <nlohmann/json.hpp>
#include <wx/button.h>
#include <wx/collpane.h>
#include <wx/choice.h>
#include <wx/combobox.h>
#include <wx/file.h>
#include <wx/filename.h>
#include <wx/numformatter.h>
#include <wx/panel.h>
#include <wx/process.h>
#include <wx/sizer.h>
#include <wx/stattext.h>
#include <wx/statline.h>
#include <wx/stream.h>
#include <wx/textctrl.h>
#include <wx/tokenzr.h>
#include <wx/utils.h>

#ifdef __WXOSX_COCOA__
#include <CoreFoundation/CFString.h>
#include <objc/message.h>
#include <wx/app.h>
#endif

namespace COPPERPATH_NATIVE
{
struct PCB_CAPTURE
{
    REVISION revision;
    std::string reference;
    std::array<int, 2> from;
    std::string structuredRequest{};
    std::array<int, 2> proposedTo{};
    std::string refusal{};
};

struct CHECKED_PCB
{
    std::string before;
    std::string after;
    std::string request{};
};

enum class APPLY_RESULT { REFUSED, VERIFIED, UNCERTAIN };
// Only adapter-owned, user-facing messages may cross this boundary.
struct CAPTURE_REFUSAL : std::runtime_error
{
    using std::runtime_error::runtime_error;
};
inline constexpr int REVIEW_CLARIFY_EXIT = 65;  // The checker's EX_DATAERR.
inline constexpr int REVIEW_HELD_EXIT = 75;  // The checker's EX_TEMPFAIL.

inline wxString Millimetres( std::int64_t aUnits, double aUnitsPerMillimetre )
{
    return wxNumberFormatter::ToString( aUnits / aUnitsPerMillimetre, 6,
                                        wxNumberFormatter::Style_NoTrailingZeroes );
}

inline wxString MoveSummary( const wxString& aReference, const MOVE& aMove, double aUnitsPerMm = 1e6 )
{
    const auto dx = std::int64_t( aMove.to[0] ) - aMove.from[0];
    const auto dy = std::int64_t( aMove.to[1] ) - aMove.from[1];
    const wxString direction = dx ? ( dx > 0 ? wxS( "right" ) : wxS( "left" ) )
                                  : ( dy > 0 ? wxS( "down" ) : wxS( "up" ) );
    const auto distance = dx ? dx : dy;
    auto position = [aUnitsPerMm]( const std::array<int, 2>& p ){
        return wxString::Format( wxS( "X %s   Y %s" ), Millimetres( p[0], aUnitsPerMm ),
                                 Millimetres( p[1], aUnitsPerMm ) );
    };
    return wxString::Format( wxS( "Proposed move\n%s %s by %s mm\nFrom %s mm\nTo %s mm" ),
                             aReference, direction, Millimetres( distance < 0 ? -distance : distance, aUnitsPerMm ),
                             position( aMove.from ), position( aMove.to ) );
}

// Each worker receives an owned byte snapshot and a typed request. Only a
// current successful result can draw a proposal. The editor owns approval.
class PCB_MOVE_REVIEW : public wxPanel
{
public:
    using CAPTURE = std::function<std::optional<PCB_CAPTURE>( const std::string& )>;
    using PREVIEW = std::function<bool( const MOVE* )>;
    using APPLY = std::function<APPLY_RESULT( const MOVE&, const PCB_CAPTURE&, const CHECKED_PCB& )>;
    using ROUTE_APPLY = std::function<APPLY_RESULT( const ROUTE&, const PCB_CAPTURE&, const CHECKED_PCB& )>;
    using ROUTE_PREVIEW = std::function<bool( const ROUTE& )>;

    PCB_MOVE_REVIEW( wxWindow& aParent, CAPTURE aCapture, PREVIEW aPreview, APPLY aApply,
                     const wxString& aFieldCommand = wxEmptyString,
                     std::function<void()> aSaveCopy = {}, ROUTE_APPLY aRouteApply = {},
                     ROUTE_PREVIEW aRoutePreview = {} ) :
            wxPanel( &aParent ),
            m_capture( std::move( aCapture ) ),
            m_preview( std::move( aPreview ) ),
            m_apply( std::move( aApply ) ),
            m_routeApply( std::move( aRouteApply ) ),
            m_routePreview( std::move( aRoutePreview ) ),
            m_fieldCommand( aFieldCommand )
    {
        wxGetEnv( wxS( "COPPERPATH_NATIVE_PYTHON" ), &m_python );
        wxGetEnv( wxS( "COPPERPATH_NATIVE_RUNTIME" ), &m_runtime );
        wxGetEnv( wxS( "COPPERPATH_NATIVE_CHECKER" ), &m_checker );
        wxGetEnv( wxS( "COPPERPATH_NATIVE_SESSION" ), &m_session );
        wxString operation;
        wxGetEnv( wxS( "COPPERPATH_NATIVE_OPERATION" ), &operation );
        m_pcbLabel = operation == wxS( "pcb.reference.translate" );
        m_enabled = wxFileName( m_python ).IsAbsolute() && wxFileExists( m_python )
                    && wxFileName( m_checker ).IsAbsolute() && wxFileExists( m_checker )
                    && ( IsSchematic() || ( wxFileName( m_runtime ).IsAbsolute() && wxDirExists( m_runtime ) ) )
                    && wxFileName( m_session ).IsAbsolute() && wxDirExists( m_session );
        m_save = std::move( aSaveCopy );
        auto* layout = new wxBoxSizer( wxVERTICAL );
        m_thread = new CONVERSATION_VIEW( this, [this]( auto id, auto action ){ OnAction( id, action ); } );
        layout->Add( m_thread, 1, wxEXPAND );
        layout->Add( new wxStaticLine( this ), 0, wxEXPAND );
        const int pad = FromDIP( 10 );

        auto* compose = new wxBoxSizer( wxVERTICAL );
        auto* messageLabel = new wxStaticText( this, wxID_ANY, wxS( "Message" ) );
        messageLabel->SetFont( messageLabel->GetFont().Smaller().Bold() );
        compose->Add( messageLabel, 0, wxBOTTOM, FromDIP( 3 ) );
        m_request = new wxTextCtrl( this, wxID_ANY, wxEmptyString, wxDefaultPosition,
                                    FromDIP( wxSize( -1, 48 ) ), wxTE_MULTILINE | wxTE_WORDWRAP );
        m_request->SetName( wxS( "Message to Copperpath" ) );
        m_request->SetHint( m_pcbLabel ? wxS( "Finish a gap or move reference text…" )
                                       : wxS( "Describe a move…" ) );
        m_request->SetToolTip( wxS( "Enter adds a line. Command+Enter sends. F6 switches between the canvas, message and reply." ) );
#ifdef __WXOSX__
        m_request->OSXDisableAllSmartSubstitutions();
#endif
#ifdef __WXOSX_COCOA__
        // KiCad reconstructs menu accelerators as CHAR with no event object.
        // Cocoa otherwise runs bare board shortcuts (e.g. Fill Zones on 'b')
        // before its multiline editor receives the keystroke.
        m_request->Bind( wxEVT_CHAR, [this]( wxKeyEvent& event ){
            if( event.GetEventObject() || wxWindow::FindFocus() != m_request || !IsTypingAccelerator( event ) )
            {
                event.Skip();
                return;
            }
            const auto key = event.GetKeyCode();
            if( event.CmdDown() && ( key == 'z' || key == 'Z' ) )
            {
                if( event.ShiftDown() )
                {
                    if( m_request->CanRedo() ) m_request->Redo();
                }
                else
                {
                    if( m_request->CanUndo() ) m_request->Undo();
                }
            }
            else if( !event.CmdDown() && !event.AltDown() && !event.RawControlDown()
                     && key >= 32 && key < 127 )
                m_request->WriteText( wxString( wxUniChar( key ) ) );
            else
                event.Skip();
        } );
#endif
        compose->Add( m_request, 0, wxEXPAND );
        auto* tools = new wxBoxSizer( wxHORIZONTAL );
        m_options = new wxButton( this, wxID_ANY, wxS( "Move controls…" ), wxDefaultPosition,
                                  wxDefaultSize, wxBU_EXACTFIT );
        m_options->SetToolTip( wxS( "Choose a move using direction and distance" ) );
        tools->Add( m_options, 0, wxALIGN_CENTER_VERTICAL );
        if( m_pcbLabel && m_routeApply )
        {
            m_finish = new wxButton( this, wxID_ANY, wxS( "Finish gaps" ), wxDefaultPosition,
                                     wxDefaultSize, wxBU_EXACTFIT );
            m_finish->SetToolTip( wxS( "Review new copper for the pad or track selected on the canvas" ) );
            tools->Add( m_finish, 0, wxALIGN_CENTER_VERTICAL | wxLEFT, FromDIP( 4 ) );
            m_finish->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){
                m_request->SetValue( wxS( "Finish gaps on the selected net" ) );
                Begin();
            } );
        }
        tools->AddStretchSpacer();
        m_send = new wxButton( this, wxID_ANY, wxS( "Send" ), wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
        m_send->SetFont( m_send->GetFont().Bold() );
        m_stop = new wxButton( this, wxID_ANY, wxS( "Stop" ), wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
        tools->Add( m_send, 0, wxALIGN_CENTER_VERTICAL );
        tools->Add( m_stop, 0, wxALIGN_CENTER_VERTICAL );
        compose->Add( tools, 0, wxEXPAND | wxTOP, FromDIP( 5 ) );

        m_moveControls = new wxPanel( this );
        auto* values = new wxBoxSizer( wxHORIZONTAL );
        wxArrayString directions, distances;
        if( IsSchematic() )
            directions.Add( wxS( "Right" ) );
        else
            for( const auto* name : { "Left", "Right", "Up", "Down" } )
                directions.Add( wxString::FromUTF8( name ) );
        for( const auto* n : { "0.10", "0.25", "0.50" } )
            distances.Add( wxString::FromUTF8( n ) );
        if( !IsSchematic() )
            distances.Add( wxS( "1.00" ) );
        auto* direction = new wxChoice( m_moveControls, wxID_ANY, wxDefaultPosition, wxDefaultSize, directions );
        direction->SetName( wxS( "Move direction" ) );
        direction->SetSelection( 0 );
        auto* distance = new wxComboBox( m_moveControls, wxID_ANY, wxS( "0.25" ), wxDefaultPosition,
                                         FromDIP( wxSize( 76, -1 ) ), distances );
        distance->SetName( wxS( "Distance in millimetres" ) );
        values->Add( direction, 0, wxALIGN_CENTER_VERTICAL | wxRIGHT, FromDIP( 6 ) );
        values->Add( distance, 0, wxALIGN_CENTER_VERTICAL | wxRIGHT, FromDIP( 5 ) );
        values->Add( new wxStaticText( m_moveControls, wxID_ANY, wxS( "mm" ) ), 0, wxALIGN_CENTER_VERTICAL );
        auto* useMove = new wxButton( m_moveControls, wxID_ANY, wxS( "Use move" ),
                                      wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
        useMove->SetToolTip( wxS( "Put this move into the message for review" ) );
        values->Add( useMove, 0, wxALIGN_CENTER_VERTICAL | wxLEFT, FromDIP( 6 ) );
        m_moveControls->SetSizer( values );
        compose->Add( m_moveControls, 0, wxEXPAND | wxTOP, FromDIP( 5 ) );
        m_moveControls->Hide();

        useMove->Bind( wxEVT_BUTTON, [this, direction, distance]( wxCommandEvent& ){
            const wxString subject = IsSchematic() ? wxS( "Move J1 Reference " ) : wxS( "Move selected " );
            m_request->SetValue( subject + direction->GetStringSelection().Lower()
                                 + wxS( " by " ) + distance->GetValue() + wxS( " mm" ) );
            FocusComposer();
        } );
        m_options->Bind( wxEVT_BUTTON, [this, direction, distance]( wxCommandEvent& ){
            const bool open = !m_moveControls->IsShown();
            m_moveControls->Show( open );
            m_options->SetLabel( open ? wxS( "Hide move controls" ) : wxS( "Move controls…" ) );
            if( open )
            {
                const wxString text = m_request->IsEmpty() ? m_displayRequest : m_request->GetValue();
                wxStringTokenizer tokens( text.Lower() );
                wxArrayString words;
                while( tokens.HasMoreTokens() )
                    words.Add( tokens.GetNextToken() );
                const size_t n = words.size();
                if( n >= 5 && words[n-3] == wxS( "by" ) && words[n-1] == wxS( "mm" )
                    && direction->SetStringSelection( words[n-4].Capitalize() ) )
                    distance->ChangeValue( words[n-2] );
            }
            Layout();
        } );

        wxString proofReadback;
        if( m_enabled && wxGetEnv( wxS( "COPPERPATH_NATIVE_PROOF_READBACK" ), &proofReadback )
            && proofReadback == wxS( "1" ) )
        {
            auto* readback = new wxButton( this, wxID_ANY, wxS( "Record trial state" ) );
            compose->Add( readback, 0, wxTOP, pad );
            readback->Bind( wxEVT_BUTTON, [this, readback]( wxCommandEvent& ){ RecordTrialState( *readback ); } );
        }

        m_notice = new wxStaticText( this, wxID_ANY,
                wxS( "Reopen the saved design to load its changed settings." ) );
        m_notice->Wrap( FromDIP( 235 ) );
        m_notice->Hide();
        layout->Add( m_notice, 0, wxLEFT | wxRIGHT | wxTOP, pad );
        layout->Add( compose, 0, wxEXPAND | wxALL, pad );
        SetSizer( layout );
        m_thread->SetIntroduction( wxS( "Move a reference label" ),
                m_enabled ? SelectionGuidance() : wxS( "Reopen a complete Copperpath installation to check a move." ) );
        if( m_pcbLabel && m_routeApply && m_enabled )
            m_thread->SetIntroduction( wxS( "Work on the open board" ), SelectionGuidance() );
        if( !m_pcbLabel && !IsSchematic() && m_enabled )
            m_thread->SetIntroduction( wxS( "Move a selected component" ), SelectionGuidance() );
        m_request->Bind( wxEVT_TEXT, [this]( wxCommandEvent& ){
            Invalidate( wxS( "The request changed. Send the edited message for a fresh check." ), false );
            UpdateComposer();
        } );
        m_request->Bind( wxEVT_CHAR_HOOK, [this]( wxKeyEvent& event ){
            if( ( event.GetKeyCode() == WXK_RETURN || event.GetKeyCode() == WXK_NUMPAD_ENTER )
                && event.CmdDown() )
                Begin();
            else
                event.Skip();
        } );
        m_send->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ Begin(); } );
        m_stop->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){
            if( m_pid && !m_retired )
                Retire( wxS( "Stopped" ), wxS( "The check stopped. Your design is unchanged." ), false );
        } );
        Bind( wxEVT_END_PROCESS, &PCB_MOVE_REVIEW::Finished, this );
        UpdateComposer();
    }

    ~PCB_MOVE_REVIEW() override { Stop(); }

    void SetContext( const wxString& project, const wxString& selected, const wxString& routeNet = {} )
    {
        m_context = selected.IsEmpty() ? project : project + wxS( " · " ) + selected;
        m_hasRouteSelection = !routeNet.empty();
        if( m_hasRouteSelection )
            m_context += wxS( " · " ) + routeNet;
        if( m_finish )
            m_finish->Enable( m_hasRouteSelection && m_enabled && !m_pid );
    }

    void FocusComposer() { m_request->SetFocus(); }

    bool FocusReplyFromComposer()
    {
        return wxWindow::FindFocus() == m_request && m_thread->FocusActions();
    }

    void Invalidate( const wxString& reason = wxS( "The selection or view changed. Check the selection and send again." ),
                     bool restoreDraft = true )
    {
        Retire( wxS( "Needs a fresh check" ), reason, restoreDraft );
    }

    void DocumentEdited()
    {
        Invalidate( wxS( "The open design changed. Review your draft and send it again." ) );
        QueueReadback();
    }

    void QueueReadback()
    {
        // OnModify can run within a native transaction. Read back on the next editor tick after it returns.
        m_readbackPending = m_beforeApply.has_value();
        if( m_readbackPending )
            m_thread->SetActions( m_appliedTurn, CONVERSATION_VIEW::VERIFY );
    }

    void CheckDeadline()
    {
        if( m_readbackPending && !m_pid )
        {
            m_readbackPending = false;
            VerifyCurrentBoard();
        }
        if( !m_pid )
            return;
        auto now = std::chrono::steady_clock::now();
        if( !m_retired )
        {
            wxString stage;
            if( m_pcbLabel )
            {
                if( wxFileExists( m_job + wxS( "/native/protected-artwork/candidate/drc.log" ) ) )
                    stage = wxS( "KiCad is checking the proposed board with its stored lettering." );
                else if( wxFileExists( m_job + wxS( "/native/protected-artwork/source/drc.log" ) ) )
                    stage = wxS( "KiCad is checking the original silkscreen outlines." );
                else if( wxFileExists( m_job + wxS( "/native/candidate/drc.log" ) ) )
                    stage = wxS( "KiCad is checking the proposed board." );
                else if( wxFileExists( m_job + wxS( "/native/source/drc.log" ) ) )
                    stage = wxS( "KiCad is checking the current board." );
            }
            else if( IsSchematic() )
            {
                if( wxFileExists( m_job + wxS( "/native/candidate-netlist.log" ) ) )
                    stage = wxS( "KiCad is checking the proposed schematic." );
                else if( wxFileExists( m_job + wxS( "/native/source-netlist.log" ) ) )
                    stage = wxS( "KiCad is checking the current schematic." );
            }
            if( !stage.IsEmpty() && stage != m_progress )
            {
                m_progress = stage;
                m_thread->Reply( m_jobTurn, wxS( "Checking" ), stage );
            }
        }
        if( !m_retired && now >= m_deadline )
            Retire( wxS( "Check timed out" ), wxS( "The check ran out of time. Your design is unchanged. Send again when ready." ), true );
        else if( m_retired && now >= m_stopDeadline && !m_stopRetried )
        {
            m_stopRetried = true;
            if( !m_termSent )
                SignalStop();
            m_thread->Reply( m_jobTurn, wxS( "Stopping" ), wxS( "Waiting for the local checker to close." ) );
        }
    }

    bool CanClose()
    {
        if( !m_pid )
            return true;
        if( !m_retired )
            Retire( wxS( "Stopped" ), wxS( "The editor requested that this check stop." ), false );
        return false;
    }

    void DocumentChanging()
    {
        m_changedDocument = true;
        Invalidate( wxS( "The document changed. Check the active design before sending again." ) );
        ClearAppliedReadback();
        if( m_turn )
            m_thread->SetActions( m_turn, 0 );
    }

    void RulesChanged()
    {
        Invalidate( wxS( "The design settings changed. Reopen the saved design before checking this move." ) );
        ClearAppliedReadback();
        m_enabled = false;
        if( m_turn )
            m_thread->SetActions( m_turn, 0 );
        m_thread->SetIntroduction( wxS( "Design settings changed" ),
                wxS( "Reopen this saved design before checking another move." ) );
        m_notice->Show();
        UpdateComposer();
    }

    void Stop()
    {
        m_gate.Invalidate();
        m_checked.reset();

        if( m_process )
        {
            if( !m_termSent )
                SignalStop();

            m_process->Detach();
            m_process = nullptr;
            m_pid = 0;
        }
    }

private:
#ifdef __WXOSX_COCOA__
    static bool IsTypingAccelerator( const wxKeyEvent& key )
    {
        // An explicit menu choice can generate the same wxCHAR as a shortcut.
        // Only consume the matching physical key in the current Cocoa event.
        id native = reinterpret_cast<id>( wxTheApp->MacGetCurrentEvent() );
        if( !native )
            return false;
        // NSEventTypeKeyDown in AppKit/NSEvent.h. The editors compile this header as C++.
        constexpr unsigned long keyDown = 10;
        auto type = reinterpret_cast<unsigned long (*)( id, SEL )>( objc_msgSend );
        if( type( native, sel_registerName( "type" ) ) != keyDown )
            return false;
        auto characters = reinterpret_cast<CFStringRef (*)( id, SEL )>( objc_msgSend );
        CFStringRef text = characters( native, sel_registerName( "charactersIgnoringModifiers" ) );
        return text && CFStringGetLength( text ) == 1
               && wxToupper( CFStringGetCharacterAtIndex( text, 0 ) ) == wxToupper( key.GetKeyCode() );
    }
#endif

    bool IsSchematic() const { return !m_fieldCommand.IsEmpty(); }

    wxString SelectionGuidance() const
    {
        if( m_pcbLabel )
        {
            if( m_routeApply )
                return wxS( "Select a pad or track and choose Finish gaps to preview copper on its net. To move a front reference label, select its text and choose Move controls." );
            return wxS( "Select front reference text on the canvas. Try “Move selected left by 0.25 mm”, or choose Move controls. The component and copper stay in place." );
        }
        if( IsSchematic() )
            return wxS( "Select J1 on this sheet. Try “Move J1 Reference right by 0.25 mm”, or choose Move controls. This local tool moves the text up to 0.5 mm." );
        return wxS( "Select J1 or J2. Try “Move selected right by 0.5 mm”. This local tool checks a single component move." );
    }

    void UpdateComposer()
    {
        m_request->Enable( m_enabled );
        m_options->Enable( m_enabled );
        if( m_finish )
            m_finish->Enable( m_hasRouteSelection && m_enabled && !m_pid );
        m_send->Show( !m_pid );
        m_send->Enable( m_enabled && !m_pid && m_request->GetValue().find_first_not_of( wxS( " \t\r\n" ) ) != wxString::npos );
        m_stop->Show( m_pid != 0 );
        m_stop->Enable( m_pid && !m_retired );
        Layout();
    }

    void RestoreDraft()
    {
        if( m_request->IsEmpty() )
        {
            m_request->ChangeValue( m_displayRequest );
            m_request->SetInsertionPointEnd();
        }
    }

    void ReleaseProposal()
    {
        m_gate.Invalidate();
        m_checked.reset();
        m_preview( nullptr );
        m_planVisible = false;
    }

    void Retire( const wxString& title, const wxString& reason, bool restoreDraft )
    {
        if( !m_planVisible && ( !m_pid || m_retired ) )
            return;
        if( restoreDraft )
            RestoreDraft();
        ReleaseProposal();
        if( m_pid )
        {
            m_retired = true;
            m_retireTitle = title;
            m_retireMessage = reason;
            m_stopDeadline = std::chrono::steady_clock::now() + std::chrono::seconds( 3 );
            SignalStop();
            m_thread->Reply( m_jobTurn, wxS( "Stopping" ), wxS( "Waiting for the local checker to close." ) );
        }
        else
            m_thread->Reply( m_turn, title, reason, m_details, CONVERSATION_VIEW::REVISE );
        UpdateComposer();
    }

    void OnAction( CONVERSATION_VIEW::ID id, CONVERSATION_VIEW::ACTION action )
    {
        if( !m_thread->HasAction( id, action ) )
            return;
        if( action == CONVERSATION_VIEW::VERIFY && id == m_appliedTurn )
            VerifyCurrentBoard();
        else if( action == CONVERSATION_VIEW::SAVE && id == m_appliedTurn && m_save && VerifyCurrentBoard() )
            m_save();
        else if( id == m_turn && !m_pid && IsEnabled() && m_enabled )
        {
            if( action == CONVERSATION_VIEW::APPLY )
                Apply();
            else if( action == CONVERSATION_VIEW::DISCARD && m_planVisible )
                Retire( wxS( "Discarded" ), wxS( "The preview was removed. Your design is unchanged." ), false );
            else if( action == CONVERSATION_VIEW::REVISE )
            {
                Invalidate( wxS( "Edit your message and send it again to check the new proposal." ) );
                if( m_request->IsEmpty() )
                    RestoreDraft();
                UpdateComposer();
                FocusComposer();
            }
        }
    }

    void SignalStop()
    {
        if( ( IsSchematic() || m_pcbLabel ) && !m_job.IsEmpty() )
            Persist( m_job + wxS( "/cancel" ), "stop" );
        // SIGTERM lets the shared runner retire and reap its own Native group.
        m_termSent = wxProcess::Kill( m_pid, wxSIGTERM ) == wxKILL_OK;
    }

    static bool Persist( const wxString& aName, const std::string& aText )
    {
        wxFile file( aName, wxFile::write_excl );
        return file.IsOpened() && file.Write( aText.data(), aText.size() ) == aText.size()
               && file.Close();
    }

    static std::string ReadResult( const wxString& aName, wxFileOffset aLimit )
    {
        wxFile file( aName );
        wxFileOffset count = file.IsOpened() ? file.Length() : 0;

        if( count <= 0 || count > aLimit )
            throw std::runtime_error( "missing or oversized result" );

        std::string data( static_cast<size_t>( count ), '\0' );

        if( file.Read( data.data(), data.size() ) != count )
            throw std::runtime_error( "incomplete result" );

        return data;
    }

    // The worker's own pipe binds the displayed findings to the in-memory result.
    static std::string WorkerRecord( wxProcess& aProcess )
    {
        auto* stream = aProcess.GetInputStream();
        if( !stream || !aProcess.IsInputAvailable() )
            return {};
        char data[193]{};
        stream->Read( data, sizeof( data ) );
        const auto count = stream->LastRead();
        if( count < 2 || count == sizeof( data ) || data[count - 1] != '\n' )
            return {};
        for( size_t i = 0; i + 1 < count; ++i )
        {
            if( static_cast<unsigned char>( data[i] ) < 32 || static_cast<unsigned char>( data[i] ) > 126 )
                return {};
        }
        return std::string( data, count - 1 );
    }

    static std::array<int, 2> Position( const nlohmann::json& aValue )
    {
        if( !aValue.is_array() || aValue.size() != 2 )
            throw std::runtime_error( "checked position has the wrong shape" );

        std::array<int, 2> result;

        for( size_t i = 0; i < result.size(); ++i )
        {
            if( !aValue[i].is_number_integer() )
                throw std::runtime_error( "checked position must use integer nanometres" );

            auto number = aValue[i].get<std::int64_t>();

            if( number < std::numeric_limits<int>::min() || number > std::numeric_limits<int>::max() )
                throw std::runtime_error( "checked position is out of range" );

            result[i] = static_cast<int>( number );
        }

        return result;
    }

    static std::string RequestRecord( const PCB_CAPTURE& aState )
    {
        if( !aState.structuredRequest.empty() )
            return aState.structuredRequest;
        return nlohmann::json{
            { "schema", 1 }, { "editor_format", "clipboard" }, { "request", aState.revision.request },
            { "selection", { { "ref", aState.reference }, { "uid", aState.revision.selection },
                              { "from_nm", aState.from } } }
        }.dump();
    }

    void RecordTrialState( wxButton& aButton )
    {
        if( m_pid || m_readbackCount >= 16 )
        {
            aButton.SetLabel( m_pid ? wxS( "Wait for the check" ) : wxS( "Trial recording limit reached" ) );
            return;
        }

        try
        {
            auto capture = m_capture( "" );
            const wxString file = m_session + wxString::Format( wxS( "/readback-%02u" ), m_readbackCount + 1 )
                                  + ( IsSchematic() ? wxS( ".kicad_sch" ) : wxS( ".kicad_pcb" ) );

            if( !capture )
            {
                aButton.SetLabel( IsSchematic() ? wxS( "Readback unavailable" ) : wxS( "Select one trial part" ) );
                return;
            }

            if( Persist( file, capture->revision.live ) )
            {
                ++m_readbackCount;
                aButton.SetLabel( wxString::Format( wxS( "Trial state %u recorded" ), m_readbackCount ) );
                return;
            }
        }
        catch( const CAPTURE_REFUSAL& refusal )
        {
            aButton.SetLabel( wxS( "Readback unavailable" ) );
            aButton.SetToolTip( wxString::FromUTF8( refusal.what() ) );
            return;
        }
        catch( const std::exception& )
        {
            // A test readback cannot publish a move or change the live board.
        }

        aButton.SetLabel( wxS( "Trial state could not be recorded" ) );
    }

    void ClearAppliedReadback()
    {
        if( m_appliedTurn )
            m_thread->SetActions( m_appliedTurn, 0 );
        m_appliedTurn = 0;
        m_beforeApply.reset();
        m_afterApply.clear();
        m_appliedDetails.clear();
        m_readbackPending = false;
    }

    void ReadbackReply( const wxString& heading, const wxString& body, bool canSave )
    {
        m_thread->Reply( m_appliedTurn, heading, body, m_appliedDetails,
                CONVERSATION_VIEW::VERIFY | ( canSave && m_save ? CONVERSATION_VIEW::SAVE : 0 ) );
    }

    bool VerifyCurrentBoard()
    {
        if( !m_appliedTurn || !m_beforeApply )
            return false;
        std::optional<PCB_CAPTURE> observed;
        try
        {
            const auto& command = m_beforeApply->revision.request;
            observed = m_capture( IsPcbRouteRequest( command ) ? command : "" );
        }
        catch( const std::exception& )
        {
            ReadbackReply( wxS( "Readback unavailable" ), wxS( "Select the original item on the canvas to check its state." ), false );
            return false;
        }
        if( !observed || !observed->refusal.empty() )
            ReadbackReply( wxS( "Check current position" ), wxS( "Select the original item to verify the open design." ), false );
        else if( observed->revision.document != m_beforeApply->revision.document
                 || observed->revision.saved != m_beforeApply->revision.saved )
        {
            m_thread->Reply( m_appliedTurn, wxS( "Earlier document" ),
                             wxS( "The project or its saved files changed. Inspect the current design before continuing." ), m_appliedDetails );
            ClearAppliedReadback();
        }
        else if( observed->revision.selection != m_beforeApply->revision.selection )
            ReadbackReply( wxS( "Check current position" ), wxS( "Select the original item to verify the open design." ), false );
        else if( observed->revision.live == m_beforeApply->revision.live )
            ReadbackReply( IsPcbRouteRequest( m_beforeApply->revision.request ) ? wxS( "Original copper restored" )
                                                                              : wxS( "Original position restored" ),
                    wxS( "Verified the complete design from before approval, including edits that were already present." ), false );
        else if( !m_afterApply.empty() && observed->revision.live == m_afterApply )
        {
            ReadbackReply( wxS( "Applied in this editor" ), m_appliedMessage, true );
            return true;
        }
        else
            ReadbackReply( wxS( "Editor has changed" ),
                    wxS( "The current design differs from the recorded states. Inspect it in KiCad before saving." ), false );
        return false;
    }

    void Apply()
    {
        if( !m_planVisible || m_pid || !m_checked
            || !m_thread->HasAction( m_turn, CONVERSATION_VIEW::APPLY ) )
            return;
        std::optional<PCB_CAPTURE> now;
        try { now = m_capture( m_command ); } catch( const std::exception& ) {}
        auto edit = now && now->refusal.empty() && RequestRecord( *now ) == m_checked->request
                ? m_gate.ApproveEdit( now->revision ) : std::nullopt;
        CHECKED_PCB checked = std::move( *m_checked );
        ReleaseProposal();
        m_thread->SetActions( m_turn, 0 );
        if( !edit )
        {
            RestoreDraft();
            m_thread->Reply( m_turn, wxS( "Needs a fresh check" ),
                wxS( "The design changed after this preview. Review your draft and send it again." ), m_details, CONVERSATION_VIEW::REVISE );
            UpdateComposer();
            return;
        }

        const auto* move = std::get_if<MOVE>( &*edit );
        const auto* route = std::get_if<ROUTE>( &*edit );
        const APPLY_RESULT result = move && m_apply ? m_apply( *move, *now, checked )
                : route && m_routeApply ? m_routeApply( *route, *now, checked ) : APPLY_RESULT::REFUSED;
        if( result == APPLY_RESULT::REFUSED )
        {
            m_thread->Reply( m_turn, route ? wxS( "Copper addition refused" ) : wxS( "Move refused" ),
                    wxS( "KiCad declined the change before commit. Inspect the selection and revise your request." ),
                    m_details, CONVERSATION_VIEW::REVISE );
            return;
        }
        ClearAppliedReadback();
        m_appliedTurn = m_turn;
        m_appliedDetails = m_details;
        m_beforeApply = std::move( now );
        if( result == APPLY_RESULT::UNCERTAIN )
        {
            m_enabled = false;
            ReadbackReply( wxS( "Check the editor" ),
                    wxS( "The change could not be confirmed. Select the original item and verify before continuing. Native Undo remains available." ), false );
            UpdateComposer();
            return;
        }
        try
        {
            auto after = m_capture( route ? m_beforeApply->revision.request : "" );
            if( after && after->refusal.empty() && after->revision.document == m_beforeApply->revision.document
                && after->revision.selection == m_beforeApply->revision.selection
                && after->revision.saved == m_beforeApply->revision.saved
                && ( route ? after->revision.live != m_beforeApply->revision.live : after->from == move->to ) )
                m_afterApply = std::move( after->revision.live );
        }
        catch( const std::exception& ) {}
        const double scale = IsSchematic() ? 10000.0 : 1e6;
        m_appliedMessage = ( route ? wxString::Format( wxS( "Added the checked copper to %s. " ), m_target )
                : wxString::Format( wxS( "%s moved to X %s, Y %s mm. " ), m_target,
                Millimetres( move->to[0], scale ), Millimetres( move->to[1], scale ) ) )
                + ( m_save ? wxS( "Save a project copy to keep your changes." )
                           : wxS( "Use KiCad’s Save to keep this session’s example. The bundled original stays protected." ) );
        if( m_afterApply.empty() )
            ReadbackReply( wxS( "Check the editor" ),
                    wxS( "KiCad committed the change, but its final state could not be read back. Inspect the design before continuing." ), false );
        else
            ReadbackReply( wxS( "Applied in this editor" ), m_appliedMessage, true );
        if( m_moveControls->IsShown() )
        {
            m_moveControls->Hide();
            m_options->SetLabel( wxS( "Move controls…" ) );
        }
        UpdateComposer();
    }

    void Begin()
    {
        if( !IsEnabled() || !m_enabled || m_pid )
            return;
        const wxString typed = m_request->GetValue();
        if( typed.find_first_not_of( wxS( " \t\r\n" ) ) == wxString::npos )
            return;

        Invalidate( wxS( "A new request replaced this preview." ), false );
        const bool tooLong = typed.length() > 128 || typed.utf8_str().length() > 128;
        m_turn = m_thread->Append( tooLong ? typed.Left( 128 ) + wxS( "…" ) : typed, m_context );
        m_displayRequest = typed;
        m_details.clear();
        m_target.clear();
        m_command.clear();
        auto refuse = [this]( const wxString& why ){
            m_thread->Reply( m_turn, IsPcbRouteRequest( m_command ) ? wxS( "Routing needs attention" )
                                                                   : wxS( "Move needs attention" ),
                             why, {}, CONVERSATION_VIEW::REVISE );
            UpdateComposer();
        };
        if( tooLong )
        {
            refuse( wxS( "Shorten your request to one item, direction and distance. Your draft is still below." ) );
            return;
        }

        wxStringTokenizer words( typed );
        while( words.HasMoreTokens() )
        {
            if( !m_command.empty() )
                m_command += ' ';
            m_command += words.GetNextToken().ToStdString( wxConvUTF8 );
        }
        m_request->ChangeValue( wxEmptyString );
        if( m_moveControls->IsShown() )
        {
            m_moveControls->Hide();
            m_options->SetLabel( wxS( "Move controls…" ) );
        }
        m_thread->Reply( m_turn, wxS( "Preparing" ), wxS( "Reading the current selection and design." ) );
        std::optional<PCB_CAPTURE> captured;

        try
        {
            captured = m_capture( m_command );
        }
        catch( const CAPTURE_REFUSAL& refusal )
        {
            refuse( wxString::FromUTF8( refusal.what() ) );
            return;
        }
        catch( const std::exception& )
        {
            refuse( wxS( "KiCad could not read this selection. Reselect the item before sending again." ) );
            return;
        }

        if( !captured || !captured->refusal.empty() )
        {
            refuse( captured ? wxString::FromUTF8( captured->refusal ) : SelectionGuidance() );
            return;
        }

        wxString id = KIID().AsString();
        id.Replace( wxS( "-" ), wxEmptyString );
        m_job = m_session + wxS( "/native-jobs/" ) + id;
        if( !wxFileName::Mkdir( m_job, 0700, wxPATH_MKDIR_FULL )
            || !Persist( m_job + wxS( "/request.json" ), RequestRecord( *captured ) )
            || !Persist( m_job + ( IsSchematic() ? wxS( "/snapshot.kicad_sch" ) : wxS( "/snapshot.kicad_pcb" ) ),
                         captured->revision.live ) )
        {
            refuse( wxS( "The private check copy could not be created. Check available storage before sending again." ) );
            return;
        }

        m_ticket = m_gate.Begin( std::move( captured->revision ) );
        m_jobTurn = m_turn;
        m_changedDocument = false;
        m_retired = false;
        m_termSent = false;
        m_stopRetried = false;
        m_process = new wxProcess( this );
        m_process->Redirect();
        std::vector<wxString> args{ m_python, wxS( "-I" ), wxS( "-B" ), m_checker };
        if( !IsSchematic() )
            args.insert( args.end(), { wxS( "--runtime" ), m_runtime } );
        args.insert( args.end(), { wxS( "--job" ), m_job } );
        std::vector<std::wstring> wideArgs;
        std::vector<const wchar_t*> argv;

        for( const wxString& arg : args )
            wideArgs.push_back( arg.ToStdWstring() );

        for( const std::wstring& arg : wideArgs )
            argv.push_back( arg.c_str() );
        argv.push_back( nullptr );
        wxExecuteEnv env;
        env.cwd = m_job;
        for( const wxString& key : { wxS( "HOME" ), wxS( "PATH" ), wxS( "TMPDIR" ), wxS( "USER" ),
                                    wxS( "LANG" ), wxS( "LC_ALL" ), wxS( "KICAD_CONFIG_HOME" ),
                                    wxS( "KICAD_CACHE_HOME" ), wxS( "KICAD_DOCUMENTS_HOME" ) } )
        {
            wxString value;

            if( wxGetEnv( key, &value ) )
                env.env[key] = value;
        }
        m_pid = wxExecute( argv.data(), wxEXEC_ASYNC | wxEXEC_HIDE_CONSOLE, m_process, &env );

        if( !m_pid )
        {
            delete m_process;
            m_process = nullptr;
            m_gate.Invalidate();
            refuse( wxS( "The local checker could not start. Reopen the installed editors before trying again." ) );
            return;
        }

        m_deadline = std::chrono::steady_clock::now() + std::chrono::seconds( IsSchematic() ? 100 : 50 );
        m_progress = wxS( "The local checker is preparing a private copy." );
        m_thread->Reply( m_jobTurn, wxS( "Checking" ), m_progress );
        UpdateComposer();
    }

    void Finished( wxProcessEvent& aEvent )
    {
        if( aEvent.GetPid() != m_pid || !m_process )
            return;

        const std::string worker = WorkerRecord( *m_process );
        delete m_process;
        m_process = nullptr;
        m_pid = 0;
        UpdateComposer();
        if( !m_jobTurn || m_jobTurn != m_turn )
            return;
        if( m_retired )
        {
            m_thread->Reply( m_jobTurn, m_retireTitle, m_retireMessage, m_details,
                             m_enabled && !m_changedDocument ? CONVERSATION_VIEW::REVISE : 0 );
            return;
        }
        const int code = aEvent.GetExitCode();
        const bool expired = std::chrono::steady_clock::now() >= m_deadline;
        if( expired || code != 0 )
        {
            wxString status = wxS( "KiCad could not verify this move. Inspect the selected item before sending again." );
            if( expired )
                status = wxS( "The check ran out of time. Your design is unchanged. Send again when ready." );
            else if( IsSchematic() || m_pcbLabel )
            {
                const std::string prefix = code == REVIEW_HELD_EXIT ? "held " : "refused ";
                if( worker.rfind( prefix, 0 ) == 0 && worker.size() > prefix.size() )
                    status = wxString::FromUTF8( worker.substr( prefix.size() ) );
            }
            else if( code == REVIEW_HELD_EXIT || code == REVIEW_CLARIFY_EXIT )
            {
                status = code == REVIEW_HELD_EXIT ? wxS( "The check was paused. Try again when the Mac is ready." )
                                                  : wxS( "Check the current selection and revise the move request." );
                try
                {
                    bool current = true;
                    if( code == REVIEW_CLARIFY_EXIT )
                    {
                        auto fresh = m_capture( m_command );
                        current = fresh && m_gate.IsCurrent( m_ticket, fresh->revision );
                    }
                    if( current )
                    {
                        const auto name = code == REVIEW_HELD_EXIT ? wxS( "/held.txt" ) : wxS( "/clarify.txt" );
                        auto reason = wxString::FromUTF8( ReadResult( m_job + name, 256 ) );
                        if( !reason.IsEmpty() )
                            status = reason;
                    }
                }
                catch( const std::exception& )
                {
                    // Missing guidance cannot create a proposal.
                }
            }
            m_gate.Invalidate();
            m_thread->Reply( m_jobTurn, expired ? wxS( "Check timed out" )
                    : code == REVIEW_HELD_EXIT ? wxS( "Check paused" )
                    : IsPcbRouteRequest( m_command ) ? wxS( "Routing refused" ) : wxS( "Move refused" ),
                    status, {}, CONVERSATION_VIEW::REVISE );
            return;
        }

        try
        {
            auto fresh = m_capture( m_command );

            if( !fresh || !fresh->refusal.empty() )
                throw std::runtime_error( "stale check" );

            const auto payload = ReadResult( m_job + wxS( "/checked-result.json" ), 2 * 1024 * 1024 );
            if( worker.rfind( "checked ", 0 ) != 0 || !DigestMatches( payload, worker.substr( 8 ) ) )
                throw std::runtime_error( "worker report changed before review" );
            auto value = nlohmann::json::parse( payload );
            auto& plan = value.at( "plan" );
            auto& findings = value.at( "findings" );
            const auto details = wxString::FromUTF8( findings.at( "details" ).get<std::string>() );
            const std::string request = RequestRecord( *fresh );
            const bool sheet = IsSchematic();
            CHECKED_PCB checked{
                sheet ? fresh->revision.live : value.at( "before" ).get<std::string>(),
                value.at( "candidate" ).get<std::string>(), request
            };
            if( details.IsEmpty() || value.at( "schema" ) != 1 || value.at( "status" ) != "checked"
                || value.at( "request" ).dump() != request
                || !DigestMatches( request, value.at( "request_sha256" ).get<std::string>() )
                || !DigestMatches( fresh->revision.live, value.at( "snapshot_sha256" ).get<std::string>() )
                || !DigestMatches( checked.before, value.at( "checked_before_sha256" ).get<std::string>() )
                || !DigestMatches( checked.after, value.at( "checked_candidate_sha256" ).get<std::string>() ) )
                throw std::runtime_error( "the checked board or request has changed" );

            if( !sheet && IsPcbRouteRequest( m_command ) )
            {
                ShowCheckedRoute( *fresh, value, std::move( checked ), details );
                return;
            }
            MOVE move{ plan.at( sheet ? "symbol_uuid" : "uid" ).get<std::string>(),
                       Position( plan.at( sheet ? "from_iu" : "from_nm" ) ),
                       Position( plan.at( sheet ? "to_iu" : "to_nm" ) ) };

            wxString summary;
            if( sheet )
            {
                const auto& input = value.at( "request" );
                const auto& native = value.at( "native" );
                const auto separator = fresh->revision.document.rfind( '@' );
                if( input.value( "schema", 0 ) == 3 )
                {
                    const auto& action = value.at( "action" );
                    for( const auto& [key, expected] : input.at( "editor_context" ).items() )
                        if( action.at( key ) != expected )
                            throw std::runtime_error( "the checked schematic context changed" );
                    if( action.at( "schema" ) != "copperpath.editor-action/1"
                        || action.at( "requires_editor_approval" ) != true || action.at( "state" ) != "proposed"
                        || action.at( "iu_per_mm" ) != 10000 || Position( action.at( "to_iu" ) ) != move.to )
                        throw std::runtime_error( "schematic proposal is unavailable" );
                }
                if( separator == std::string::npos || value.at( "document" ) != fresh->revision.document.substr( 0, separator )
                    || value.at( "saved_inputs_sha256" ).dump() != fresh->revision.saved
                    || plan.at( "field" ) != "Reference" || plan.at( "iu_per_mm" ) != 10000
                    || plan.at( "sheet_path" ) != input.at( "sheet_path" )
                    || plan.at( "sheet_uuid" ) != input.at( "sheet_uuid" )
                    || plan.at( "reference" ) != input.at( "reference" )
                    || move.to != fresh->proposedTo
                    || native.at( "source" ).at( "observation" ) != native.at( "candidate" ).at( "observation" ) )
                    throw std::runtime_error( "schematic report no longer matches the live sheet" );
                summary = wxString::FromUTF8( findings.at( "summary" ).get<std::string>() );
                if( !summary.IsEmpty() )
                    summary = wxS( "Unchanged from the current sheet\n" ) + summary;
            }
            else
            {
                if( plan.at( "ref" ) != fresh->reference )
                    throw std::runtime_error( "footprint changed" );
                if( m_pcbLabel )
                {
                    const auto& action = value.at( "action" );
                    const auto context = nlohmann::json::parse( request ).at( "context" );
                    for( const auto& [key, expected] : context.items() )
                        if( action.at( key ) != expected )
                            throw std::runtime_error( "label context changed" );
                    if( action.at( "schema" ) != "copperpath.editor-action/1"
                        || action.at( "state" ) != "proposed" || action.at( "requires_editor_approval" ) != true
                        || action.at( "iu_per_mm" ) != 1000000 || Position( action.at( "to_iu" ) ) != move.to )
                        throw std::runtime_error( "label proposal is unavailable" );
                }
                summary = wxString::Format( wxS( "No new findings. Existing open connections %d · Warnings %d" ),
                                            findings.at( "opens" ).get<int>(), findings.at( "warnings" ).get<int>() );
            }

            if( summary.IsEmpty() || move.from != fresh->from || !m_gate.Receive( m_ticket, fresh->revision, move ) )
                throw std::runtime_error( "check no longer matches the selected item" );

            if( m_apply )
                m_checked = std::move( checked );

            if( !m_preview( &move ) )
                throw std::runtime_error( "proposal was not drawn on the current canvas" );
            m_planVisible = true;
            m_target = wxString::FromUTF8( fresh->reference )
                       + ( sheet || m_pcbLabel ? wxS( " Reference text" ) : wxString() );
            m_details = details;
            m_thread->Reply( m_turn, m_apply ? wxS( "Ready to apply" ) : wxS( "Preview only" ),
                    MoveSummary( m_target, move, sheet ? 10000.0 : 1e6 ).AfterFirst( '\n' )
                    + wxS( "\n" ) + summary, details,
                    ( m_apply ? CONVERSATION_VIEW::APPLY : 0 ) | CONVERSATION_VIEW::DISCARD | CONVERSATION_VIEW::REVISE );
        }
        catch( const std::exception& )
        {
            ReleaseProposal();
            RestoreDraft();
            m_thread->Reply( m_turn, wxS( "Needs a fresh check" ),
                    wxS( "The result could not be verified against this selection and design. Review the draft and send again." ),
                    {}, CONVERSATION_VIEW::REVISE );
            UpdateComposer();
        }
    }

    void ShowCheckedRoute( const PCB_CAPTURE& aFresh, const nlohmann::json& aResult,
                           CHECKED_PCB aChecked, const wxString& aDetails )
    {
        const auto& context = aResult.at( "request" ).at( "context" );
        const auto& action = aResult.at( "action" );
        if( !m_pcbLabel || !m_routeApply || !m_routePreview
            || context.at( "operation" ) != "pcb.route.finish_gaps"
            || action.at( "schema" ) != "copperpath.editor-route/1"
            || action.at( "state" ) != "proposed" || action.at( "requires_editor_approval" ) != true )
            throw std::runtime_error( "selected-net routing is unavailable" );
        for( const auto& [key, expected] : context.items() )
            if( action.at( key ) != expected )
                throw std::runtime_error( "selected-net scope has changed" );

        ROUTE route{ context.at( "target_id" ).get<std::string>(), context.at( "net" ).get<std::string>(), {} };
        const auto& segments = action.at( "segments" );
        if( !segments.is_array() || segments.empty() || segments.size() > 2 )
            throw std::runtime_error( "no bounded additive route" );
        for( const auto& segment : segments )
        {
            const auto& width = segment.at( "width" );
            if( !width.is_number_integer() || width <= 0 || width > std::numeric_limits<int>::max() )
                throw std::runtime_error( "invalid copper width" );
            route.segments.push_back( { segment.at( "uuid" ).get<std::string>(),
                    segment.at( "layer" ).get<std::string>(), Position( segment.at( "start" ) ),
                    Position( segment.at( "end" ) ), width.get<int>() } );
        }
        const auto summary = wxString::FromUTF8( aResult.at( "findings" ).at( "summary" ).get<std::string>() );
        if( summary.empty() || !m_gate.Receive( m_ticket, aFresh.revision, route ) || !m_routePreview( route ) )
            throw std::runtime_error( "route preview no longer matches this canvas" );
        m_checked = std::move( aChecked );
        m_planVisible = true;
        m_target = wxString::FromUTF8( route.net );
        m_details = aDetails;
        m_thread->SetApplyLabel( m_turn, wxS( "Apply copper" ) );
        m_thread->Reply( m_turn, wxString::Format( wxS( "Preview copper on %s" ), m_target ),
                         summary, aDetails, CONVERSATION_VIEW::APPLY | CONVERSATION_VIEW::DISCARD | CONVERSATION_VIEW::REVISE );
    }

    CAPTURE             m_capture;
    PREVIEW             m_preview;
    APPLY               m_apply;
    ROUTE_APPLY         m_routeApply;
    ROUTE_PREVIEW       m_routePreview;
    const wxString      m_fieldCommand;
    REVIEW_GATE         m_gate;
    std::optional<CHECKED_PCB> m_checked;
    std::optional<PCB_CAPTURE> m_beforeApply;
    std::string         m_afterApply;
    REVIEW_GATE::TICKET m_ticket = 0;
    CONVERSATION_VIEW*  m_thread;
    CONVERSATION_VIEW::ID m_turn = 0, m_jobTurn = 0, m_appliedTurn = 0;
    std::function<void()> m_save;
    std::string         m_command;
    wxString            m_context, m_displayRequest, m_target, m_progress, m_details;
    wxString            m_appliedDetails, m_appliedMessage, m_retireTitle, m_retireMessage;
    wxTextCtrl*         m_request;
    wxStaticText*       m_notice;
    wxButton*           m_options;
    wxButton*           m_finish = nullptr;
    wxButton*           m_send;
    wxButton*           m_stop;
    wxPanel*            m_moveControls;
    bool                m_readbackPending = false;
    bool                m_hasRouteSelection = false;
    bool                m_changedDocument = false;
    wxString            m_python, m_runtime, m_checker, m_session, m_job;
    wxProcess*          m_process = nullptr;
    std::chrono::steady_clock::time_point m_deadline, m_stopDeadline;
    long                m_pid = 0;
    unsigned int        m_readbackCount = 0;
    bool                m_pcbLabel = false;
    bool                m_enabled = false;
    bool                m_retired = false;
    bool                m_termSent = false;
    bool                m_stopRetried = false;
    bool                m_planVisible = false;
};
}
