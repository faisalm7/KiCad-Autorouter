// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <algorithm>
#include <cmath>
#include <string>
#include <wx/checkbox.h>
#include <wx/dialog.h>
#include <wx/sizer.h>
#include <wx/stattext.h>
#include <wx/textctrl.h>
#include <wx/timer.h>

namespace COPPERPATH_NATIVE
{
inline void ForgetKey( std::string& key )
{
    // Clear our owned bytes. UI and system libraries manage their own temporary buffers.
    std::fill( key.begin(), key.end(), '\0' );
    key.clear();
}

inline bool ConfirmAssistantData( wxWindow& owner, bool controlled, const wxString& disclosure,
                                  std::string& key, bool& retain )
{
    wxDialog dialog( &owner, wxID_ANY, controlled ? wxS( "Controlled reply · offline" )
                                                  : wxS( "Ask OpenAI · review data and cost" ) );
    const int pad = dialog.FromDIP( 10 );
    auto* layout = new wxBoxSizer( wxVERTICAL );
    auto line = [&]( const wxString& label ){
        auto* text = new wxStaticText( &dialog, wxID_ANY, label );
        text->Wrap( dialog.FromDIP( 425 ) );
        layout->Add( text, 0, wxEXPAND | wxLEFT | wxRIGHT | wxTOP, pad );
    };
    line( controlled ? wxS( "This test uses recorded tool arguments. Copperpath will check the real open design. No network request or model charge." )
                     : wxS( "One GPT-6.1 Sol request at medium effort, up to $0.05. Only the message and design facts below go to OpenAI. Review any proposed edit in KiCad." ) );
    auto* data = new wxTextCtrl( &dialog, wxID_ANY, disclosure, wxDefaultPosition,
            dialog.FromDIP( wxSize( 430, 144 ) ), wxTE_MULTILINE | wxTE_READONLY );
    data->SetName( wxS( "Data shared with the assistant" ) );
    layout->Add( data, 1, wxEXPAND | wxALL, pad );
    wxTextCtrl* field = nullptr;
    wxCheckBox* keep = nullptr;
    if( !controlled )
    {
        if( key.empty() )
        {
            line( wxS( "Dedicated project API key" ) );
            field = new wxTextCtrl( &dialog, wxID_ANY, wxEmptyString, wxDefaultPosition, wxDefaultSize, wxTE_PASSWORD );
            field->SetName( wxS( "Private API credential" ) );
            layout->Add( field, 0, wxEXPAND | wxLEFT | wxRIGHT, pad );
            keep = new wxCheckBox( &dialog, wxID_ANY, wxS( "Keep in memory for one follow-up, up to 5 minutes" ) );
            layout->Add( keep, 0, wxALL, pad );
        }
        else
            line( wxS( "Using the key you kept for this follow-up." ) );
    }
    auto* buttons = dialog.CreateSeparatedButtonSizer( wxOK | wxCANCEL );
    layout->Add( buttons, 0, wxEXPAND | wxALL, pad );
    auto* send = static_cast<wxButton*>( dialog.FindWindow( wxID_OK ) );
    send->SetLabel( controlled ? wxS( "Use controlled reply" ) : wxS( "Send one request" ) );
    if( field )
    {
        send->Disable();
        field->Bind( wxEVT_TEXT, [field,send]( wxCommandEvent& ){ send->Enable( field->GetLineLength( 0 ) >= 8 ); } );
    }
    dialog.SetSizerAndFit( layout );
    wxTimer expiry( &dialog );
    dialog.Bind( wxEVT_TIMER, [&dialog]( wxTimerEvent& ){ if( dialog.IsModal() ) dialog.EndModal( wxID_CANCEL ); }, expiry.GetId() );
    expiry.StartOnce( 90000 );
    const bool confirmed = dialog.ShowModal() == wxID_OK;
    expiry.Stop();
    retain = confirmed && keep && keep->GetValue();
    if( field )
    {
        if( confirmed )
            key = field->GetValue().ToStdString( wxConvUTF8 );
        field->ChangeValue( wxEmptyString );
    }
    return confirmed && ( controlled || ( key.size() >= 8 && key.size() <= 4096 ) );
}

inline wxString ChooseIndicator( wxWindow& owner )
{
    wxDialog dialog( &owner, wxID_ANY, wxS( "DC power indicator" ) );
    const int pad = dialog.FromDIP( 10 );
    auto* layout = new wxBoxSizer( wxVERTICAL );
    auto* intro = new wxStaticText( &dialog, wxID_ANY, wxS( "Red LED with a series resistor. Connector pin 1 is positive and pin 2 is the return." ) );
    intro->Wrap( dialog.FromDIP( 330 ) );
    layout->Add( intro, 0, wxEXPAND | wxALL, pad );
    auto* grid = new wxFlexGridSizer( 2, pad, pad );
    auto field = [&]( const wxString& name, const wxString& initial ){
        grid->Add( new wxStaticText( &dialog, wxID_ANY, name ), 0, wxALIGN_CENTER_VERTICAL );
        auto* input = new wxTextCtrl( &dialog, wxID_ANY, initial );
        input->SetName( name );
        grid->Add( input );
        return input;
    };
    auto* minimum = field( wxS( "Minimum supply (V)" ), wxS( "4.75" ) );
    auto* maximum = field( wxS( "Maximum supply (V)" ), wxS( "5.25" ) );
    auto* current = field( wxS( "Maximum current (mA)" ), wxS( "2.00" ) );
    layout->Add( grid, 0, wxEXPAND | wxLEFT | wxRIGHT, pad );
    layout->Add( dialog.CreateSeparatedButtonSizer( wxOK | wxCANCEL ), 0, wxEXPAND | wxALL, pad );
    static_cast<wxButton*>( dialog.FindWindow( wxID_OK ) )->SetLabel( wxS( "Preview circuit" ) );
    dialog.SetSizerAndFit( layout );
    if( dialog.ShowModal() != wxID_OK )
        return {};
    auto units = []( wxTextCtrl* box ){
        double value = 0;
        if( !box->GetValue().ToDouble( &value ) || !std::isfinite( value ) || value <= 0 || value > 1000 )
            return 0;
        const double scaled = value * 1000.;
        return std::abs( scaled - std::round( scaled ) ) <= 1e-6 ? static_cast<int>( std::round( scaled ) ) : 0;
    };
    return wxString::Format( wxS( "Indicator %d %d %d" ), units( minimum ), units( maximum ), units( current ) );
}
}
