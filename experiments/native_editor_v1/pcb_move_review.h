// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_review_gate.h"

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
#include <wx/file.h>
#include <wx/filename.h>
#include <wx/numformatter.h>
#include <wx/panel.h>
#include <wx/process.h>
#include <wx/sizer.h>
#include <wx/stattext.h>
#include <wx/textctrl.h>
#include <wx/utils.h>

namespace COPPERPATH_NATIVE
{
struct PCB_CAPTURE
{
    REVISION revision;
    std::string reference;
    std::array<int, 2> from;
};

struct CHECKED_PCB
{
    std::string before;
    std::string after;
};

enum class APPLY_RESULT { REFUSED, VERIFIED, UNCERTAIN };
inline constexpr int REVIEW_CLARIFY_EXIT = 65;  // The checker's EX_DATAERR.
inline constexpr int REVIEW_HELD_EXIT = 75;  // The checker's EX_TEMPFAIL.

inline wxString Millimetres( std::int64_t aUnits, double aUnitsPerMillimetre )
{
    return wxNumberFormatter::ToString( aUnits / aUnitsPerMillimetre, 6,
                                        wxNumberFormatter::Style_NoTrailingZeroes );
}

inline wxString MoveSummary( const wxString& aReference, const MOVE& aMove )
{
    const auto dx = std::int64_t( aMove.to[0] ) - aMove.from[0];
    const auto dy = std::int64_t( aMove.to[1] ) - aMove.from[1];
    const wxString direction = dx ? ( dx > 0 ? wxS( "right" ) : wxS( "left" ) )
                                  : ( dy > 0 ? wxS( "down" ) : wxS( "up" ) );
    const auto distance = dx ? dx : dy;
    auto position = []( const std::array<int, 2>& p ){
        return wxString::Format( wxS( "X %s   Y %s" ), Millimetres( p[0], 1e6 ),
                                 Millimetres( p[1], 1e6 ) );
    };
    return wxString::Format( wxS( "Proposed move\n%s %s by %s mm\nFrom %s mm\nTo %s mm" ),
                             aReference, direction, Millimetres( distance < 0 ? -distance : distance, 1e6 ),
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

    PCB_MOVE_REVIEW( wxWindow& aParent, CAPTURE aCapture, PREVIEW aPreview, APPLY aApply ) :
            wxPanel( &aParent ),
            m_capture( std::move( aCapture ) ),
            m_preview( std::move( aPreview ) ),
            m_apply( std::move( aApply ) )
    {
        wxGetEnv( wxS( "COPPERPATH_NATIVE_PYTHON" ), &m_python );
        wxGetEnv( wxS( "COPPERPATH_NATIVE_RUNTIME" ), &m_runtime );
        wxGetEnv( wxS( "COPPERPATH_NATIVE_CHECKER" ), &m_checker );
        wxGetEnv( wxS( "COPPERPATH_NATIVE_SESSION" ), &m_session );
        m_enabled = wxFileName( m_python ).IsAbsolute() && wxFileExists( m_python )
                    && wxFileName( m_checker ).IsAbsolute() && wxFileExists( m_checker )
                    && wxFileName( m_runtime ).IsAbsolute() && wxDirExists( m_runtime )
                    && wxFileName( m_session ).IsAbsolute() && wxDirExists( m_session );
        auto* layout = new wxBoxSizer( wxVERTICAL );
        auto* actions = new wxBoxSizer( wxHORIZONTAL );
        int pad = FromDIP( 8 );
        m_history = new wxTextCtrl( this, wxID_ANY, wxEmptyString, wxDefaultPosition,
                                   FromDIP( wxSize( -1, 78 ) ), wxTE_MULTILINE | wxTE_READONLY | wxTE_WORDWRAP );
        m_history->SetName( wxS( "Earlier local requests and decisions" ) );
        layout->Add( m_history, 0, wxEXPAND | wxBOTTOM, pad );
        m_history->Hide();
        m_request = new wxTextCtrl( this, wxID_ANY, wxEmptyString, wxDefaultPosition, wxDefaultSize,
                                   wxTE_PROCESS_ENTER );
        m_request->SetHint( wxS( "Move selected right by 0.5 mm" ) );
        m_request->SetName( wxS( "Local move request" ) );
        m_check = new wxButton( this, wxID_ANY, wxS( "Check move" ) );
        m_stop = new wxButton( this, wxID_ANY, wxS( "Stop" ) );
        m_accept = new wxButton( this, wxID_ANY, wxS( "Apply checked move" ) );
        m_plan = new wxStaticText( this, wxID_ANY,
                                  m_enabled ? wxS( "Select J1 or J2. Describe one local move of up to 1 mm." )
                                            : wxS( "Move checks need the prepared worker." ) );
        m_status = m_plan->GetLabelText();
        WrapStatus( FromDIP( 230 ) );
        layout->Add( m_request, 0, wxEXPAND | wxBOTTOM, pad );
        actions->Add( m_check, 0, wxRIGHT, pad );
        actions->Add( m_stop );
        layout->Add( actions, 0, wxBOTTOM, pad );
        layout->Add( m_plan, 0, wxEXPAND );
        layout->Add( m_accept, 0, wxTOP, pad );
        m_accept->Hide();
        m_reportSection = new wxCollapsiblePane( this, wxID_ANY, wxS( "Findings from this check" ),
                wxDefaultPosition, wxDefaultSize, wxCP_DEFAULT_STYLE | wxCP_NO_TLW_RESIZE );
        auto* body = m_reportSection->GetPane();
        auto* reportLayout = new wxBoxSizer( wxVERTICAL );
        m_reportText = new wxTextCtrl( body, wxID_ANY, wxEmptyString, wxDefaultPosition,
                FromDIP( wxSize( -1, 105 ) ), wxTE_MULTILINE | wxTE_READONLY | wxTE_WORDWRAP );
        m_reportText->SetName( wxS( "KiCad findings and original project check settings" ) );
        reportLayout->Add( m_reportText, 0, wxEXPAND );
        body->SetSizer( reportLayout );
        layout->Add( m_reportSection, 0, wxEXPAND | wxTOP, pad );
        m_reportSection->Hide();
        m_reportSection->Bind( wxEVT_COLLAPSIBLEPANE_CHANGED,
            [this]( wxCollapsiblePaneEvent& ){ Relayout(); } );

        m_verify = new wxButton( this, wxID_ANY, wxS( "Verify after Undo or Redo" ) );
        layout->Add( m_verify, 0, wxTOP, pad );
        m_verify->Hide();
        m_verify->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ VerifyCurrentBoard(); } );

        wxString proofReadback;

        if( m_enabled && wxGetEnv( wxS( "COPPERPATH_NATIVE_PROOF_READBACK" ), &proofReadback )
            && proofReadback == wxS( "1" ) )
        {
            auto* readback = new wxButton( this, wxID_ANY, wxS( "Record trial state" ) );
            layout->Add( readback, 0, wxTOP, pad );
            readback->Bind( wxEVT_BUTTON, [this, readback]( wxCommandEvent& ){ RecordTrialState( *readback ); } );
        }

        SetSizer( layout );
        m_request->Enable( m_enabled );
        m_check->Enable( m_enabled );
        m_stop->Disable();
        m_request->Bind( wxEVT_TEXT, [this]( wxCommandEvent& ){ Invalidate(); ShowEarlier(); } );
        m_request->Bind( wxEVT_TEXT_ENTER, [this]( wxCommandEvent& ){ Begin(); } );
        m_check->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ Begin(); } );
        m_stop->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){
            bool discarding = m_planVisible;
            Invalidate();
            if( discarding )
                Decision( wxS( "Proposal discarded. The board was left unchanged." ) );
        } );
        m_accept->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ Apply(); } );
        Bind( wxEVT_END_PROCESS, &PCB_MOVE_REVIEW::Finished, this );
        Bind( wxEVT_SIZE, [this]( wxSizeEvent& event ){
            event.Skip();
            const int width = event.GetSize().GetWidth();
            if( width > 0 && width != m_wrapWidth )
            {
                WrapStatus( width );
                GetParent()->Layout();
            }
        } );
    }

    ~PCB_MOVE_REVIEW() override
    {
        Stop();
    }

    void Invalidate()
    {
        m_gate.Invalidate();
        m_checked.reset();
        m_preview( nullptr );
        m_accept->Hide();
        if( m_enabled )
            SetReport( wxEmptyString );
        m_stop->SetLabel( wxS( "Stop" ) );
        m_stop->Disable();

        if( m_pid && !m_retired )
        {
            m_retired = true;
            m_stopDeadline = std::chrono::steady_clock::now() + std::chrono::seconds( 3 );
            SignalStop();
        }

        if( m_planVisible || m_showingReply || ( m_pid && !m_submitted.IsEmpty() ) )
            ShowStatus( m_pid ? ( m_termSent ? wxS( "Stopping the detached check…" )
                                             : wxS( "Stop signal unavailable. Waiting for the check to end." ) )
                              : wxS( "Check the current request." ) );

        m_planVisible = false;
        m_showingReply = false;
    }

    void CheckDeadline()
    {
        if( !m_pid )
            return;

        auto now = std::chrono::steady_clock::now();

        if( !m_retired && now >= m_deadline )
        {
            m_timedOut = true;
            Invalidate();
        }
        else if( m_retired && now >= m_stopDeadline && !m_stopRetried )
        {
            m_stopRetried = true;
            if( !m_termSent )
                SignalStop();

            if( !m_submitted.IsEmpty() )
                ShowStatus( wxS( "Copperpath is waiting for the check to stop. Apply is unavailable." ) );
        }
    }

    bool CanClose()
    {
        if( !m_pid )
            return true;

        if( !m_retired )
            Invalidate();

        return false;
    }

    void DocumentChanging()
    {
        Invalidate();
        ClearAppliedReadback();
        SetReport( wxEmptyString );
        m_submitted.clear();
        m_exchanges.clear();
        m_history->ChangeValue( wxEmptyString );
        m_history->Hide();
        m_request->ChangeValue( wxEmptyString );
        ShowStatus( wxS( "The document changed. Select a part in the prepared PCB." ) );
    }

    void RulesChanged()
    {
        Invalidate();
        ClearAppliedReadback();
        SetReport( wxEmptyString );
        m_submitted.clear();
        m_enabled = false;
        m_request->Disable();
        m_check->Disable();
        ShowStatus( wxS( "Board setup changed. Reopen the unchanged test project for a checked move." ) );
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
    void SignalStop()
    {
        // SIGTERM lets the shared runner retire and reap its own Native group.
        m_termSent = wxProcess::Kill( m_pid, wxSIGTERM ) == wxKILL_OK;
    }

    void WrapStatus( int aWidth )
    {
        m_wrapWidth = aWidth;
        m_plan->SetLabelText( m_status );
        m_plan->Wrap( aWidth );
        InvalidateBestSize();
    }

    void Relayout()
    {
        InvalidateBestSize();
        GetParent()->Layout();
        Layout();
    }

    void SetReport( const wxString& aDetails, bool aApplied = false )
    {
        if( aDetails.IsEmpty() && !m_reportSection->IsShown() )
            return;
        if( m_reportSection->IsExpanded() )
            m_reportSection->Collapse();
        m_reportText->ChangeValue( aDetails );
        m_reportText->ShowPosition( 0 );
        m_reportSection->SetLabel( aApplied ? wxS( "Findings at approval" ) : wxS( "Findings from this check" ) );
        m_reportSection->Show( !aDetails.IsEmpty() );
    }

    void ShowStatus( const wxString& aText )
    {
        m_status = aText;
        const int width = GetClientSize().GetWidth();
        WrapStatus( width > 0 ? width : FromDIP( 230 ) );
        Relayout();
    }

    void FinishReply( const wxString& aReply )
    {
        if( !m_submitted.IsEmpty() )
        {
            if( m_exchanges.size() == 3 )
                m_exchanges.erase( m_exchanges.begin() );
            m_exchanges.push_back( m_submitted + wxS( "\n" ) + aReply );
            m_submitted.clear();
        }
        m_showingReply = true;
        ShowStatus( aReply );
    }

    void Decision( const wxString& aText )
    {
        if( !m_exchanges.empty() )
            m_exchanges.back() += wxS( "\n" ) + aText;
        if( !m_enabled )
            ShowEarlier();
        // The selection timer will observe the new anchor after an applied move.
        // Keep the terminal outcome and native Undo guidance visible.
        m_showingReply = m_enabled;
        ShowStatus( aText );
    }

    void ShowEarlier()
    {
        if( m_exchanges.empty() )
            return;
        wxString text;
        for( const wxString& exchange : m_exchanges )
        {
            if( !text.IsEmpty() )
                text += wxS( "\n\n" );
            text += exchange;
        }
        if( text != m_history->GetValue() )
        {
            m_history->ChangeValue( text );
            m_history->ShowPosition( m_history->GetLastPosition() );
            m_history->Show();
            Relayout();
        }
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
            const wxString file = m_session + wxString::Format( wxS( "/readback-%02u.kicad_pcb" ),
                                                                m_readbackCount + 1 );

            if( !capture )
            {
                aButton.SetLabel( wxS( "Select one trial part" ) );
                return;
            }

            if( Persist( file, capture->revision.live ) )
            {
                ++m_readbackCount;
                aButton.SetLabel( wxString::Format( wxS( "Trial state %u recorded" ), m_readbackCount ) );
                return;
            }
        }
        catch( const std::exception& )
        {
            // A test readback cannot publish a move or change the live board.
        }

        aButton.SetLabel( wxS( "Trial state could not be recorded" ) );
    }

    void ClearAppliedReadback()
    {
        m_beforeApply.reset();
        m_afterApply.clear();
        m_verify->Hide();
    }

    void VerifyCurrentBoard()
    {
        if( !m_beforeApply )
            return;
        std::optional<PCB_CAPTURE> observed;
        try
        {
            observed = m_capture( "" );
        }
        catch( const std::exception& )
        {
            ShowStatus( wxS( "KiCad could not read the open board." ) );
            return;
        }
        if( !observed )
            ShowStatus( wxS( "Select the originally moved footprint to verify this board." ) );
        else if( observed->revision.document != m_beforeApply->revision.document
                 || observed->revision.saved != m_beforeApply->revision.saved )
        {
            ClearAppliedReadback();
            ShowStatus( wxS( "The project or its saved files changed. This check has expired." ) );
        }
        else if( observed->revision.selection != m_beforeApply->revision.selection )
            ShowStatus( wxS( "Select the originally moved footprint to verify this board." ) );
        else if( observed->revision.live == m_beforeApply->revision.live )
            ShowStatus( wxS( "Verified the exact board state from before the move." ) );
        else if( observed->revision.live == m_afterApply )
            ShowStatus( wxS( "Verified the exact board state after the approved move." ) );
        else
            ShowStatus( wxS( "The open board differs from both recorded states. Your current edits are preserved." ) );
    }

    void Apply()
    {
        if( !m_planVisible || m_pid || !m_checked || !m_apply || !m_accept->IsShownOnScreen() )
            return;

        std::optional<PCB_CAPTURE> now;

        try
        {
            now = m_capture( m_request->GetValue().ToStdString( wxConvUTF8 ) );
        }
        catch( const std::exception& )
        {
            now.reset();
        }

        auto move = now ? m_gate.Approve( now->revision ) : std::nullopt;
        const wxString reviewedFindings = m_reportText->GetValue();
        CHECKED_PCB checked = std::move( *m_checked );
        Invalidate();

        if( !move )
        {
            Decision( wxS( "The board changed. Check the request again." ) );
            return;
        }

        // A consumed approval can never be replayed after a failed or uncertain transaction.
        const APPLY_RESULT result = m_apply( *move, *now, checked );
        m_enabled = false;
        m_request->Disable();
        m_check->Disable();

        if( result == APPLY_RESULT::VERIFIED )
        {
            SetReport( reviewedFindings, true );
            try
            {
                auto after = m_capture( "" );
                if( after && after->revision.document == now->revision.document
                    && after->revision.selection == now->revision.selection
                    && after->revision.saved == now->revision.saved && after->from == move->to )
                {
                    m_afterApply = std::move( after->revision.live );
                    m_beforeApply = std::move( now );
                    m_verify->Show();
                }
            }
            catch( const std::exception& )
            {
                ClearAppliedReadback();
            }
            Decision( wxS( "KiCad verified the move at approval. Use Edit → Undo or Redo to change it." ) );
        }
        else if( result == APPLY_RESULT::REFUSED )
            Decision( wxS( "KiCad refused the exact move. No transaction was committed." ) );
        else
            Decision( wxS( "Move outcome uncertain. Inspect the editor and its Undo history." ) );
    }

    void Begin()
    {
        if( !m_enabled || m_pid )
            return;

        Invalidate();
        ShowEarlier();
        std::string request = m_request->GetValue().ToStdString( wxConvUTF8 );

        if( request.empty() )
        {
            ShowStatus( wxS( "Enter a direction and distance, such as “Move selected right by 0.5 mm.”" ) );
            return;
        }
        if( request.size() > 128 )
        {
            ShowStatus( wxS( "Shorten the request to one part, direction and distance." ) );
            return;
        }

        std::optional<PCB_CAPTURE> captured;

        try
        {
            captured = m_capture( request );
        }
        catch( const std::exception& )
        {
            ShowStatus( wxS( "KiCad could not capture the current PCB." ) );
            return;
        }

        if( !captured )
        {
            ShowStatus( wxS( "Select one supported footprint on the prepared PCB." ) );
            return;
        }

        wxString id = KIID().AsString();
        id.Replace( wxS( "-" ), wxEmptyString );
        m_job = m_session + wxS( "/native-jobs/" ) + id;
        if( !wxFileName::Mkdir( m_job, 0700, wxPATH_MKDIR_FULL )
            || !Persist( m_job + wxS( "/request.json" ), RequestRecord( *captured ) )
            || !Persist( m_job + wxS( "/snapshot.kicad_pcb" ), captured->revision.live ) )
        {
            ShowStatus( wxS( "The private validation copy could not be created." ) );
            return;
        }

        m_ticket = m_gate.Begin( std::move( captured->revision ) );
        m_submitted = wxString::FromUTF8( captured->reference ) + wxS( " · " ) + wxString::FromUTF8( request );
        m_retired = false;
        m_timedOut = false;
        m_termSent = false;
        m_stopRetried = false;
        m_process = new wxProcess( this );
        const std::vector<wxString> args{ m_python, wxS( "-I" ), wxS( "-B" ), m_checker,
                                         wxS( "--runtime" ), m_runtime, wxS( "--job" ), m_job };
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
            FinishReply( wxS( "Could not start the local check." ) );
            return;
        }

        m_check->Disable();
        m_stop->Enable();
        m_deadline = std::chrono::steady_clock::now() + std::chrono::seconds( 50 );
        ShowStatus( wxS( "Checking an isolated copy with KiCad…" ) );
    }

    void Finished( wxProcessEvent& aEvent )
    {
        if( aEvent.GetPid() != m_pid || !m_process )
            return;

        delete m_process;
        m_process = nullptr;
        m_pid = 0;
        m_check->Enable( m_enabled );
        m_stop->Disable();

        if( m_retired && m_submitted.IsEmpty() )
            return;  // The new document or changed rules own the pane's status.

        const int code = aEvent.GetExitCode();
        const bool expired = m_timedOut || ( !m_retired && std::chrono::steady_clock::now() >= m_deadline );
        if( m_retired || expired || code != 0 )
        {
            wxString status = wxS( "KiCad could not verify this move." );
            if( expired )
                status = wxS( "The check timed out. No proposal was kept." );
            else if( m_retired )
                status = wxS( "Check stopped. No proposal was kept." );
            else if( code == REVIEW_HELD_EXIT || code == REVIEW_CLARIFY_EXIT )
            {
                status = code == REVIEW_HELD_EXIT ? wxS( "The check was paused. Try again when the Mac is ready." )
                                                  : wxS( "Check the current selection and revise the move request." );
                try
                {
                    bool current = true;
                    if( code == REVIEW_CLARIFY_EXIT )
                    {
                        auto fresh = m_capture( m_request->GetValue().ToStdString( wxConvUTF8 ) );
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
            FinishReply( status );
            return;
        }

        try
        {
            auto fresh = m_capture( m_request->GetValue().ToStdString( wxConvUTF8 ) );

            if( !fresh )
                throw std::runtime_error( "stale check" );

            auto value = nlohmann::json::parse( ReadResult( m_job + wxS( "/checked-result.json" ), 2 * 1024 * 1024 ) );
            auto& plan = value.at( "plan" );
            auto& findings = value.at( "findings" );
            const auto details = wxString::FromUTF8( findings.at( "details" ).get<std::string>() );
            const std::string request = RequestRecord( *fresh );
            CHECKED_PCB checked{
                value.at( "before" ).get<std::string>(), value.at( "candidate" ).get<std::string>()
            };
            MOVE move{ plan.at( "uid" ).get<std::string>(), Position( plan.at( "from_nm" ) ),
                       Position( plan.at( "to_nm" ) ) };

            if( details.IsEmpty() || value.at( "schema" ) != 1 || value.at( "status" ) != "checked"
                || value.at( "request" ).dump() != request || plan.at( "ref" ) != fresh->reference
                || !DigestMatches( request, value.at( "request_sha256" ).get<std::string>() )
                || !DigestMatches( fresh->revision.live, value.at( "snapshot_sha256" ).get<std::string>() )
                || !DigestMatches( checked.before, value.at( "checked_before_sha256" ).get<std::string>() )
                || !DigestMatches( checked.after, value.at( "checked_candidate_sha256" ).get<std::string>() )
                || move.from != fresh->from || !m_gate.Receive( m_ticket, fresh->revision, move ) )
                throw std::runtime_error( "check no longer matches the selected item" );

            if( m_apply )
                m_checked = std::move( checked );

            if( !m_preview( &move ) )
                throw std::runtime_error( "proposal was not drawn on the current canvas" );
            m_planVisible = true;
            m_stop->SetLabel( wxS( "Discard" ) );
            m_stop->Enable();
            m_accept->Show( bool( m_apply ) );
            SetReport( details );
            FinishReply( MoveSummary( wxString::FromUTF8( fresh->reference ), move )
                + wxString::Format( wxS( "\nExisting findings\nOpen connections %d · Warnings %d\n%s" ),
                findings.at( "opens" ).get<int>(), findings.at( "warnings" ).get<int>(),
                m_apply ? wxS( "Review the highlighted position before applying." ) : wxS( "Preview only" ) ) );
        }
        catch( const std::exception& )
        {
            m_gate.Invalidate();
            m_checked.reset();
            m_preview( nullptr );
            m_accept->Hide();
            SetReport( wxEmptyString );
            m_planVisible = false;
            m_stop->SetLabel( wxS( "Stop" ) );
            m_stop->Disable();
            FinishReply( wxS( "This check is unavailable or stale. Check again." ) );
        }
    }

    CAPTURE             m_capture;
    PREVIEW             m_preview;
    APPLY               m_apply;
    REVIEW_GATE         m_gate;
    std::optional<CHECKED_PCB> m_checked;
    std::optional<PCB_CAPTURE> m_beforeApply;
    std::string         m_afterApply;
    REVIEW_GATE::TICKET m_ticket = 0;
    wxTextCtrl*         m_request;
    wxTextCtrl*         m_history;
    std::vector<wxString> m_exchanges;
    wxString            m_submitted;
    wxButton*           m_check;
    wxButton*           m_stop;
    wxButton*           m_accept;
    wxButton*           m_verify;
    wxStaticText*       m_plan;
    wxCollapsiblePane*  m_reportSection;
    wxTextCtrl*         m_reportText;
    wxString            m_status;
    int                 m_wrapWidth = 0;
    wxString            m_python, m_runtime, m_checker, m_session, m_job;
    wxProcess*          m_process = nullptr;
    std::chrono::steady_clock::time_point m_deadline, m_stopDeadline;
    long                m_pid = 0;
    unsigned int        m_readbackCount = 0;
    bool                m_enabled = false;
    bool                m_retired = false;
    bool                m_timedOut = false;
    bool                m_termSent = false;
    bool                m_stopRetried = false;
    bool                m_planVisible = false;
    bool                m_showingReply = false;
};
}
