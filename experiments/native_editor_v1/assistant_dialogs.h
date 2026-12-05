// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <algorithm>
#include <chrono>
#include <optional>
#include <regex>
#include <string>
#include <wx/checkbox.h>
#include <wx/dialog.h>
#include <wx/numformatter.h>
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

// Any draft containing the marker stays in the composer until the user edits and sends again.
// A short word such as "mask-defined" can be rephrased in place. This distinction is only
// for draft recovery. It never permits sending a possible key.
inline std::optional<wxString> WithheldMessageDraft( const wxString& text )
{
    if( !text.Contains( wxS( "sk-" ) ) ) return std::nullopt;

    static const std::regex compound( R"([^A-Za-z0-9_-]*[A-Za-z][A-Za-z-]*sk-[a-z]{1,16}[^A-Za-z0-9_-]*)" );
    wxString kept;
    for( size_t start = 0; start < text.size(); )
    {
        const auto end = text.find_first_of( wxS( " \t\r\n" ), start );
        const auto word = text.substr( start, end == wxString::npos ? end : end - start );
        const auto marker = word.find( wxS( "sk-" ) );
        if( marker == wxString::npos
            || ( word.size() <= 64 && word.find( wxS( "sk-" ), marker + 3 ) == wxString::npos
                 && std::regex_match( word.ToStdString( wxConvUTF8 ), compound ) ) )
            kept += word;
        if( end == wxString::npos ) break;
        kept += text[end];
        start = end + 1;
    }
    if( kept.find_first_not_of( wxS( " \t\r\n" ) ) == wxString::npos ) kept.clear();
    return kept;
}

enum class ASSISTANT_CONSENT { SEND, CANCELLED, EXPIRED };

struct PRIVATE_ENTRY_LIMIT
{
    using CLOCK = std::chrono::steady_clock;
    std::optional<CLOCK::time_point> deadline;

    bool Begin( bool hasInput, CLOCK::time_point now, CLOCK::time_point retainedUntil )
    {
        if( !hasInput || deadline ) return false;
        deadline = std::min( now + std::chrono::seconds( 90 ), retainedUntil );
        return true;
    }

    bool Expired( CLOCK::time_point now ) const { return deadline && now >= *deadline; }
};

inline ASSISTANT_CONSENT ConfirmAssistantData( wxWindow& owner, bool controlled,
                                               const wxString& profile, const wxString& disclosure,
                                               std::string& key, bool& retain,
                                               PRIVATE_ENTRY_LIMIT::CLOCK::time_point retainedUntil )
{
    using CLOCK = PRIVATE_ENTRY_LIMIT::CLOCK;
    retain = false;
    const bool usingRetainedKey = !controlled && !key.empty();
    auto expire = [&]{
        ForgetKey( key );
        return ASSISTANT_CONSENT::EXPIRED;
    };
    if( usingRetainedKey && CLOCK::now() >= retainedUntil )
        return expire();
    wxDialog dialog( &owner, wxID_ANY, controlled ? wxS( "Controlled reply · offline" )
                                                  : wxS( "Ask the assistant · review data and cost" ) );
    const int pad = dialog.FromDIP( 10 );
    auto* layout = new wxBoxSizer( wxVERTICAL );
    auto line = [&]( const wxString& label ){
        auto* text = new wxStaticText( &dialog, wxID_ANY, label );
        text->Wrap( dialog.FromDIP( 425 ) );
        layout->Add( text, 0, wxEXPAND | wxLEFT | wxRIGHT | wxTOP, pad );
    };
    line( controlled ? wxS( "This test uses recorded tool arguments. Copperpath will check the real open design. No network request or model charge." )
                     : profile );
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
            line( wxS( "Project API key · the 90-second timer starts when you begin entering your key." ) );
            field = new wxTextCtrl( &dialog, wxID_ANY, wxEmptyString, wxDefaultPosition, wxDefaultSize, wxTE_PASSWORD );
            field->SetName( wxS( "Private API credential" ) );
            layout->Add( field, 0, wxEXPAND | wxLEFT | wxRIGHT, pad );
            keep = new wxCheckBox( &dialog, wxID_ANY, wxS( "Keep in memory for one follow-up, up to 5 minutes" ) );
            layout->Add( keep, 0, wxALL, pad );
        }
        else
            line( wxS( "Using the key you kept for this follow-up. Review the data and cost before sending." ) );
    }
    auto* buttons = dialog.CreateSeparatedButtonSizer( wxOK | wxCANCEL );
    layout->Add( buttons, 0, wxEXPAND | wxALL, pad );
    auto* send = static_cast<wxButton*>( dialog.FindWindow( wxID_OK ) );
    send->SetLabel( controlled ? wxS( "Use controlled reply" ) : wxS( "Send one request" ) );
    dialog.SetSizerAndFit( layout );
    PRIVATE_ENTRY_LIMIT limit;
    wxTimer expiry( &dialog );
    dialog.Bind( wxEVT_TIMER, [&dialog]( wxTimerEvent& ){
        if( dialog.IsModal() ) dialog.EndModal( wxID_ABORT );
    }, expiry.GetId() );
    auto arm = [&]( bool hasInput ){
        const auto now = CLOCK::now();
        if( !limit.Begin( hasInput, now, usingRetainedKey ? retainedUntil : CLOCK::time_point::max() ) )
            return true;
        const auto delay = std::chrono::ceil<std::chrono::milliseconds>( *limit.deadline - now );
        return delay.count() > 0 && expiry.StartOnce( static_cast<int>( delay.count() ) );
    };
    if( field )
    {
        send->Disable();
        field->Bind( wxEVT_TEXT, [&]( wxCommandEvent& ){
            const long length = field->GetLineLength( 0 );
            if( !arm( length > 0 ) )
            {
                dialog.EndModal( wxID_ABORT );
                return;
            }
            send->Enable( length >= 8 && length <= 4096 );
        } );
    }
    else if( !arm( true ) ) return expire();
    const int result = dialog.ShowModal();
    expiry.Stop();
    const bool expired = result == wxID_ABORT
            || ( result == wxID_OK && ( limit.Expired( CLOCK::now() ) || ( usingRetainedKey && key.empty() ) ) );
    const bool confirmed = result == wxID_OK && !expired;
    if( field )
    {
        if( confirmed )
            key = field->GetValue().ToStdString( wxConvUTF8 );
        field->ChangeValue( wxEmptyString );
    }
    if( expired ) return expire();
    if( confirmed && ( controlled || ( key.size() >= 8 && key.size() <= 4096 ) ) )
    {
        retain = keep && keep->GetValue();
        return ASSISTANT_CONSENT::SEND;
    }
    ForgetKey( key );
    return ASSISTANT_CONSENT::CANCELLED;
}

struct INDICATOR_INPUTS
{
    int minimumMv = 4750;
    int maximumMv = 5250;
    int maximumUa = 2000;

    static wxString Decimal( int milliunits )
    {
        const int fraction = milliunits % 1000;
        const wxString places = fraction % 10 ? wxString::Format( wxS( "%03d" ), fraction )
                                              : wxString::Format( wxS( "%02d" ), fraction / 10 );
        return wxString::Format( wxS( "%d" ), milliunits / 1000 ) + wxNumberFormatter::GetDecimalSeparator() + places;
    }

    static int Milliunits( wxString input )
    {
        input.Trim().Trim( false );
        if( input.empty() || input.length() > 1024 )
            return 0;
        const wxChar separator = wxNumberFormatter::GetDecimalSeparator();
        if( separator != '.' )
            input.Replace( wxString( separator ), wxS( "." ) );
        const std::string text = input.ToStdString( wxConvUTF8 );
        static const std::regex decimal( R"(\+?([0-9]*)(?:\.([0-9]*))?(?:[eE]([+-]?[0-9]+))?)" );
        std::smatch fields;
        if( !std::regex_match( text, fields, decimal ) )
            return 0;
        std::string digits = fields[1].str() + fields[2].str();
        const size_t first = digits.find_first_not_of( '0' );
        if( first == std::string::npos )
            return 0;
        long exponent = 0;
        if( fields[3].matched && ( !wxString::FromUTF8( fields[3].str() ).ToLong( &exponent )
                                  || exponent < -1024 || exponent > 1024 ) )
            return 0;

        // Nonzero digits beyond a whole milliunit cannot be rounded into the requested limit.
        const size_t last = digits.find_last_not_of( '0' );
        const long shift = 3 + exponent - static_cast<long>( fields[2].length() )
                           + static_cast<long>( digits.size() - last - 1 );
        digits = digits.substr( first, last - first + 1 );
        if( shift < 0 || digits.size() + static_cast<size_t>( shift ) > 7 )
            return 0;
        digits.append( static_cast<size_t>( shift ), '0' );
        const int value = std::stoi( digits );
        return value <= 1'000'000 ? value : 0;
    }

    wxString Request() const
    {
        auto supply = Decimal( minimumMv );
        if( maximumMv != minimumMv )
            supply += wxS( "–" ) + Decimal( maximumMv );
        return wxString::Format( wxS( "Add an indicator for %s V DC with a %s mA current limit." ),
                                 supply, Decimal( maximumUa ) );
    }

    wxString Command() const
    {
        return wxString::Format( wxS( "Indicator %d %d %d" ), minimumMv, maximumMv, maximumUa );
    }
};

inline std::optional<INDICATOR_INPUTS> ChooseIndicator( wxWindow& owner, const INDICATOR_INPUTS& initial,
                                                        bool fromRequest = false )
{
    wxDialog dialog( &owner, wxID_ANY, wxS( "DC power indicator" ) );
    const int pad = dialog.FromDIP( 10 );
    auto* layout = new wxBoxSizer( wxVERTICAL );
    wxString description = wxS( "Red LED with a series resistor. Connector pin 1 is positive and pin 2 is the return." );
    if( fromRequest )
        description.Prepend( wxS( "These limits come from your message. You can edit them before checking the circuit.\n\n" ) );
    auto* intro = new wxStaticText( &dialog, wxID_ANY, description );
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
    auto* minimum = field( wxS( "Minimum supply (V)" ), INDICATOR_INPUTS::Decimal( initial.minimumMv ) );
    auto* maximum = field( wxS( "Maximum supply (V)" ), INDICATOR_INPUTS::Decimal( initial.maximumMv ) );
    auto* current = field( wxS( "Maximum current (mA)" ), INDICATOR_INPUTS::Decimal( initial.maximumUa ) );
    layout->Add( grid, 0, wxEXPAND | wxLEFT | wxRIGHT, pad );
    auto* guidance = new wxStaticText( &dialog, wxID_ANY, wxEmptyString );
    layout->Add( guidance, 0, wxEXPAND | wxLEFT | wxRIGHT | wxTOP, pad );
    guidance->Hide();
    layout->Add( dialog.CreateSeparatedButtonSizer( wxOK | wxCANCEL ), 0, wxEXPAND | wxALL, pad );
    auto* preview = static_cast<wxButton*>( dialog.FindWindow( wxID_OK ) );
    preview->SetLabel( wxS( "Preview circuit" ) );
    std::optional<INDICATOR_INPUTS> choice;
    auto invalid = [&]( wxTextCtrl* field, const wxString& reason ){
        guidance->SetLabel( reason );
        guidance->Wrap( dialog.FromDIP( 330 ) );
        guidance->Show();
        dialog.Layout();
        dialog.Fit();
        field->SetFocus();
        field->SelectAll();
    };
    preview->Bind( wxEVT_BUTTON, [&]( wxCommandEvent& ){
        const INDICATOR_INPUTS values{ INDICATOR_INPUTS::Milliunits( minimum->GetValue() ),
                                      INDICATOR_INPUTS::Milliunits( maximum->GetValue() ),
                                      INDICATOR_INPUTS::Milliunits( current->GetValue() ) };
        if( !values.minimumMv || !values.maximumMv )
            invalid( !values.minimumMv ? minimum : maximum, wxS( "Enter the supply in volts, with up to three decimal places." ) );
        else if( values.minimumMv < 4750 || values.minimumMv > 5250 || values.maximumMv < 4750 || values.maximumMv > 5250 )
            invalid( values.minimumMv < 4750 || values.minimumMv > 5250 ? minimum : maximum,
                     wxS( "This indicator supports supplies from 4.75 to 5.25 V DC." ) );
        else if( values.minimumMv > values.maximumMv )
            invalid( maximum, wxS( "The maximum supply must be at least the minimum supply." ) );
        else if( !values.maximumUa || values.maximumUa > 100000 )
            invalid( current, wxS( "Enter a positive current limit up to 100 mA, with up to three decimal places." ) );
        else
        {
            choice = values;
            dialog.EndModal( wxID_OK );
        }
    } );
    dialog.SetSizerAndFit( layout );
    if( dialog.ShowModal() == wxID_OK )
        return choice;
    return {};
}
}
