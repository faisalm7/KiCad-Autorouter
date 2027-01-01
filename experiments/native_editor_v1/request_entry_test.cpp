// SPDX-License-Identifier: GPL-3.0-or-later
#include "pcb_move_review.h"

#include <cassert>
#include <functional>
#include <wx/frame.h>
#include <wx/modalhook.h>

using namespace COPPERPATH_NATIVE;

class ENTRY_TEST_APP : public wxApp
{
public:
    bool OnInit() override { return true; }
};
wxIMPLEMENT_APP_NO_MAIN( ENTRY_TEST_APP );

class CONSENT_REPLY : public wxModalDialogHook
{
public:
    int result = wxID_CANCEL;
    std::function<void()> duringReview;
    int Enter( wxDialog* ) override
    {
        if( duringReview ) duringReview();
        return result;
    }
};

static void Press( wxWindow& control, wxEventType event )
{
    wxCommandEvent click( event, control.GetId() );
    click.SetEventObject( &control );
    assert( control.ProcessWindowEvent( click ) );
}

int main( int argc, char** argv )
{
    assert( argc == 2 );
    const auto session = std::filesystem::canonical( argv[1] );
    assert( std::filesystem::is_empty( session ) );
    assert( wxEntryStart( argc, argv ) && wxTheApp->CallOnInit() );
    wxSetEnv( "COPPERPATH_NATIVE_SESSION", wxString::FromUTF8( session.string() ) );
    wxSetEnv( "COPPERPATH_NATIVE_RUNTIME", wxString::FromUTF8( session.string() ) );
    wxSetEnv( "COPPERPATH_NATIVE_PYTHON", "/usr/bin/false" );
    wxSetEnv( "COPPERPATH_NATIVE_CHECKER", "/usr/bin/false" );
    wxSetEnv( "COPPERPATH_NATIVE_ASSISTANT_PROFILE", "controlled" );
    wxSetEnv( "COPPERPATH_NATIVE_OPERATION", "pcb.footprint.translate" );

    {
        wxFrame frame( nullptr, wxID_ANY, "Private synthetic entry test" );
        {
            // Exercise the real consent dialog's return handling without opening a private entry window.
            using CLOCK = PRIVATE_ENTRY_LIMIT::CLOCK;
            const auto start = CLOCK::now();
            const auto later = start + std::chrono::minutes( 10 );
            const auto entryExpires = later + std::chrono::seconds( 90 );
            PRIVATE_ENTRY_LIMIT entry;
            assert( !entry.Begin( false, start, CLOCK::time_point::max() ) && !entry.Expired( later ) );
            assert( entry.Begin( true, later, CLOCK::time_point::max() ) && entry.deadline == entryExpires );
            assert( !entry.Begin( false, later, CLOCK::time_point::max() ) );
            assert( !entry.Begin( true, entryExpires, CLOCK::time_point::max() ) && entry.Expired( entryExpires ) );
            PRIVATE_ENTRY_LIMIT followup;
            const auto earlierExpiry = start + std::chrono::seconds( 2 );
            assert( followup.Begin( true, start, earlierExpiry ) && followup.deadline == earlierExpiry );
            CONSENT_REPLY reply;
            reply.Register();
            std::string key;
            bool keep = true;
            auto response = [&]( bool controlled, CLOCK::time_point retainedUntil = CLOCK::time_point{} ){
                return ConfirmAssistantData( frame, controlled, "Example profile", "Owned example",
                                              key, keep, retainedUntil );
            };
            assert( response( false ) == ASSISTANT_CONSENT::CANCELLED && !keep && key.empty() );
            reply.result = wxID_ABORT;
            assert( response( false ) == ASSISTANT_CONSENT::EXPIRED && !keep && key.empty() );
            reply.result = wxID_OK;
            assert( response( false ) == ASSISTANT_CONSENT::CANCELLED && !keep && key.empty() );
            assert( response( true ) == ASSISTANT_CONSENT::SEND && !keep && key.empty() );
            key.assign( 12, 'x' ); // Owned synthetic bytes, never sent to a worker.
            assert( response( false, start ) == ASSISTANT_CONSENT::EXPIRED && !keep && key.empty() );
            key.assign( 12, 'x' );
            assert( response( false, later ) == ASSISTANT_CONSENT::SEND && !keep );
            reply.duringReview = [&]{ ForgetKey( key ); };
            assert( response( false, later ) == ASSISTANT_CONSENT::EXPIRED && !keep && key.empty() );
        }
        std::vector<std::string> captures;
        PCB_MOVE_REVIEW pane( frame, [&]( const std::string& command ) -> std::optional<PCB_CAPTURE> {
            captures.push_back( command );
            return std::nullopt;
        }, []( const MOVE* ) { return true; }, {} );
        auto* draft = dynamic_cast<wxTextCtrl*>( wxWindow::FindWindowByName( "Message to Copperpath", &pane ) );
        const wxString offline = wxS( "Interpret requests · offline test replies" );
        auto* ai = dynamic_cast<wxCheckBox*>( wxWindow::FindWindowByLabel( offline, &pane ) );
        auto* send = wxWindow::FindWindowByLabel( "Send", &pane );
        auto* thread = dynamic_cast<CONVERSATION_VIEW*>( pane.GetChildren().GetFirst()->GetData() );
        auto* distance = dynamic_cast<wxComboBox*>( wxWindow::FindWindowByName( "Distance in millimetres", &pane ) );
        auto* notice = wxWindow::FindWindowByName( "Editor guidance", &pane );
        assert( draft && ai && send && thread && distance && notice && send->IsShown() );
        auto resize = [&]( int width ){
            pane.SetClientSize( pane.FromDIP( wxSize( width, 550 ) ) );
            pane.Layout();
        };
        resize( 320 );
        const int compact = draft->GetSize().y;
        const wxString listing = wxS( "Compare C1 at 60 nF on these tracks; part C1608X7R1H683K080AA, 68 nF, EIA 0603, ±10%, 50 V DC" );
        draft->SetValue( listing );
        assert( draft->GetSize().y > compact && send->IsEnabled() );
        draft->SetInsertionPoint( 9 );
        resize( 740 );
        assert( draft->GetSize().y == compact && draft->GetInsertionPoint() == 9 );
        resize( 320 );
        assert( draft->GetValue() == listing && draft->GetSize().y > compact );
        draft->SetValue( "one\ntwo\nthree\nfour" );
        const int tall = draft->GetSize().y;
        assert( tall > compact );
        draft->SetValue( wxString( 'x', 1024 ) );
        assert( draft->GetSize().y == tall && draft->GetLastPosition() == 1024 );
        assert( send->GetRect().GetBottom() < pane.GetClientSize().y && thread->GetSize().y > 0 );
        draft->Clear();
        assert( draft->GetSize().y == compact && !send->IsEnabled() && captures.empty() );
        const wxString marker = wxS( "sk-" );
        const wxString invented = marker + wxS( "ant-" ) + wxS( "fixture_only" );
        const wxString natural = wxS( "Keep soldermask-defined pads unchanged." );

        draft->SetValue( "Move selected right by 0.25 mm" );
        Press( *send, wxEVT_BUTTON );
        assert( captures == std::vector<std::string>{ "Move selected right by 0.25 mm" } );
        const auto turns = thread->GetChildren().GetCount();
        for( bool enabled : { false, true } )
        {
            ai->SetValue( enabled );
            Press( *ai, wxEVT_CHECKBOX );
            draft->SetValue( wxS( "Keep R2 " ) + invented + wxS( " fixed." ) );
            Press( *send, wxEVT_BUTTON );
            assert( draft->GetValue() == wxS( "Keep R2  fixed." ) );
            assert( notice->IsShown() && notice->GetLabel().Contains( "removed" ) );
            draft->SetValue( natural );
            Press( *send, wxEVT_BUTTON );
            assert( draft->GetValue() == natural );
            assert( notice->IsShown() && notice->GetLabel().Contains( "hyphen" ) );
            assert( thread->GetChildren().GetCount() == turns && captures.size() == 1 );
        }
        assert( WithheldMessageDraft( natural + " (" + invented + ")\n" + marker + "example" ) == natural + " \n" );
        assert( WithheldMessageDraft( "prefix" + invented ) == wxEmptyString );
        assert( !WithheldMessageDraft( "Keep soldermask defined pads unchanged." ) );
        ai->SetValue( false );
        Press( *ai, wxEVT_CHECKBOX );
        draft->SetValue( "Keep soldermask defined pads unchanged." );
        Press( *send, wxEVT_BUTTON );
        assert( captures.size() == 2 && captures.back() == "Keep soldermask defined pads unchanged." );
        assert( !notice->IsShown() );

        auto* options = wxWindow::FindWindowByLabel( wxS( "Move controls…" ), &pane );
        auto* preview = wxWindow::FindWindowByLabel( "Preview move", &pane );
        assert( options && preview );
        Press( *options, wxEVT_BUTTON );
        const auto previous = thread->GetChildren().GetCount();
        distance->SetValue( invented );
        Press( *preview, wxEVT_BUTTON );
        assert( distance->GetValue().empty() && captures.size() == 2 && thread->GetChildren().GetCount() == previous );
        assert( notice->IsShown() && notice->GetLabel().Contains( "millimetres" ) );
        distance->SetValue( "0.125" );
        Press( *preview, wxEVT_BUTTON );
        assert( captures.size() == 3 && captures.back() == "Move selected left by 0.125 mm" );
        assert( !notice->IsShown() );
        pane.RulesChanged();
        distance->SetValue( "distance?" );
        Press( *preview, wxEVT_BUTTON );
        assert( notice->IsShown() && notice->GetLabel().Contains( "changed settings" ) && captures.size() == 3 );
        assert( std::filesystem::is_empty( session ) );

        wxSetEnv( "COPPERPATH_NATIVE_OPERATION", "pcb.reference.translate" );
        PCB_MOVE_REVIEW board( frame, [&]( const std::string& command ) -> std::optional<PCB_CAPTURE> {
            captures.push_back( command );
            return std::nullopt;  // A lost selection must leave the submitted wording recoverable.
        }, []( const MOVE* ) { return true; }, {}, {}, {},
           []( const ROUTE&, const PCB_CAPTURE&, const CHECKED_PCB& ) { return APPLY_RESULT::REFUSED; } );
        draft = dynamic_cast<wxTextCtrl*>( wxWindow::FindWindowByName( "Message to Copperpath", &board ) );
        send = wxWindow::FindWindowByLabel( "Send", &board );
        ai = dynamic_cast<wxCheckBox*>( wxWindow::FindWindowByLabel( offline, &board ) );
        assert( draft && send && ai );
        const wxString reading = "Could you please show this net?";
        draft->SetValue( reading );
        Press( *send, wxEVT_BUTTON );
        assert( draft->GetValue() == reading && captures.size() == 3 );
        board.SetContext( "Indicator", "J1 pad 2", "/RETURN" );
        for( bool enabled : { false, true } )
        {
            ai->SetValue( enabled );
            Press( *ai, wxEVT_CHECKBOX );
            const auto beforeRead = captures.size();
            Press( *send, wxEVT_BUTTON );
            assert( captures.size() == beforeRead + 1 && captures.back() == PCB_NET_INSPECTION );
            assert( draft->GetValue() == reading );
        }
        ai->SetValue( false );
        Press( *ai, wxEVT_CHECKBOX );
        const wxString compound = "Inspect the selected net and finish gaps";
        draft->SetValue( compound );
        const auto beforeCompound = captures.size();
        Press( *send, wxEVT_BUTTON );
        // The assistant probes live routing context, then read-only context if unavailable.
        // Neither probe may silently consume just the inspection clause or start a job.
        assert( captures.size() == beforeCompound + 2 );
        assert( captures[beforeCompound] == "Finish gaps on the selected net" );
        assert( captures.back() == PCB_NET_INSPECTION && draft->GetValue() == compound );
        assert( std::filesystem::is_empty( session ) );
        draft->SetValue( "Keep this unsent draft." );
        auto* details = wxWindow::FindWindowByLabel( "Net details", &board );
        assert( details );
        Press( *details, wxEVT_BUTTON );
        assert( captures.back() == PCB_NET_INSPECTION && draft->GetValue() == "Keep this unsent draft." );
        assert( std::filesystem::is_empty( session ) );
    }

    wxTheApp->OnExit();
    wxEntryCleanup();
}
