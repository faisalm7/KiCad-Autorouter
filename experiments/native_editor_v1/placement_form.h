// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <algorithm>
#include <array>
#include <cstdint>
#include <optional>
#include <set>
#include <stdexcept>
#include <string>
#include <vector>
#include <nlohmann/json.hpp>
#include <wx/button.h>
#include <wx/checkbox.h>
#include <wx/choice.h>
#include <wx/dialog.h>
#include <wx/display.h>
#include <wx/numformatter.h>
#include <wx/scrolwin.h>
#include <wx/sizer.h>
#include <wx/stattext.h>
#include <wx/textctrl.h>

namespace COPPERPATH_NATIVE
{
namespace PLACEMENT_FORM
{
using json = nlohmann::json;
using NM = std::int64_t;
constexpr NM COORD_LIMIT = 2'000'000'000;

inline std::optional<NM> Nanometres( wxString input, NM limit = COORD_LIMIT )
{
    input.Trim().Trim( false );
    if( input.empty() || input.size() > 24 )
        return {};
    const wxChar separator = wxNumberFormatter::GetDecimalSeparator();
    if( separator != '.' )
        input.Replace( wxString( separator ), wxS( "." ) );
    const std::string text = input.ToStdString( wxConvUTF8 );
    if( text.empty() )
        return {};
    const bool negative = text.front() == '-';
    size_t index = negative || text.front() == '+' ? 1 : 0;
    bool decimal = false, digit = false;
    int fractional = 0;
    NM value = 0;
    for( ; index < text.size(); ++index )
    {
        const char c = text[index];
        if( c == '.' && !decimal )
        {
            decimal = true;
            continue;
        }
        if( c < '0' || c > '9' || ( decimal && ++fractional > 6 ) )
            return {};
        digit = true;
        value = value * 10 + ( c - '0' );
        if( value > limit )
            return {};
    }
    for( int i = fractional; i < 6; ++i )
        value *= 10;
    if( !digit || value > limit )
        return {};
    return negative ? -value : value;
}

inline wxString Millimetres( NM value )
{
    const NM absolute = value < 0 ? -value : value;
    wxString text = wxString::FromUTF8( ( value < 0 ? "-" : "" ) + std::to_string( absolute / 1'000'000 ) );
    if( const NM fraction = absolute % 1'000'000 )
    {
        std::string places = std::to_string( 1'000'000 + fraction ).substr( 1 );
        places.erase( places.find_last_not_of( '0' ) + 1 );
        text += wxNumberFormatter::GetDecimalSeparator();
        text += wxString::FromUTF8( places );
    }
    return text;
}

inline void Require( bool ok )
{
    if( !ok )
        throw std::invalid_argument( "Inspect the current sheet again. Its pad list or saved placement settings have changed." );
}

inline NM Stored( const json& value )
{
    Require( value.is_number_integer() && value >= -COORD_LIMIT && value <= COORD_LIMIT );
    return value.get<NM>();
}

inline bool Identifier( const std::string& name )
{
    return !name.empty() && name.size() <= 128 && std::all_of( name.begin(), name.end(),
            []( unsigned char c ){ return c >= 32 && c != 127; } );
}

struct FIELD_ERROR
{
    wxWindow* field;
    wxString  message;
};

inline NM Read( wxTextCtrl* field, NM limit = COORD_LIMIT )
{
    if( field->GetValue().empty() )
        throw FIELD_ERROR{ field, wxS( "Enter " ) + field->GetName() + wxS( " to continue." ) };
    const auto value = Nanometres( field->GetValue(), limit );
    if( !value )
        throw FIELD_ERROR{ field, wxS( "Enter " ) + field->GetName() + wxS( " with up to six decimal places." ) };
    return *value;
}

inline std::array<NM, 4> ReadOutline( const std::array<wxTextCtrl*, 4>& fields )
{
    std::array<NM, 4> box{ Read( fields[0] ), Read( fields[1] ), 0, 0 };
    for( size_t i = 2; i < box.size(); ++i )
    {
        const NM length = Read( fields[i], 2 * COORD_LIMIT );
        if( length <= 0 || box[i-2] + length > COORD_LIMIT )
            throw FIELD_ERROR{ fields[i], wxS( "Enter a positive board size whose far edge is within 2000 mm." ) };
        box[i] = box[i-2] + length;
    }
    return box;
}

struct PART
{
    std::string ref;
    wxChoice* mode;
    wxChoice* pad;
    wxTextCtrl* x;
    wxTextCtrl* y;
    wxChoice* orientation;

    void Update() const
    {
        const bool fixed = mode->GetSelection() == 1;
        const bool moving = mode->GetSelection() == 2;
        pad->Enable( fixed );
        x->Enable( fixed );
        y->Enable( fixed );
        orientation->Clear();
        if( fixed || moving )
        {
            orientation->Append( wxS( "0°" ) );
            orientation->Append( wxS( "90°" ) );
            if( fixed )
            {
                orientation->Append( wxS( "−90°" ) );
                orientation->Append( wxS( "180°" ) );
            }
            else
                orientation->Append( wxS( "0° or 90°" ) );
        }
        orientation->SetSelection( wxNOT_FOUND );
        orientation->Enable( fixed || moving );
    }
};
inline constexpr std::array<int, 4> FIXED_ANGLES{ 0, 90, -90, 180 };
} // namespace PLACEMENT_FORM

// The caller binds the inspected pin map and the returned mechanics to the current
// document. Nothing in this dialog changes the board or approves a transaction.
inline std::optional<nlohmann::json> PromptFootprintPlacement(
        wxWindow& owner, const nlohmann::json& pinsByReference, const nlohmann::json& previous = nullptr,
        const nlohmann::json& proposedRegion = nullptr )
{
    using namespace PLACEMENT_FORM;
    Require( pinsByReference.is_object() && !pinsByReference.empty() && pinsByReference.size() <= 8 );
    for( const auto& [ref, pads] : pinsByReference.items() )
    {
        Require( Identifier( ref ) && pads.is_array() && !pads.empty() && pads.size() <= 32 );
        std::set<std::string> seen;
        for( const auto& pin : pads )
            Require( pin.is_string() && Identifier( pin.get<std::string>() )
                     && seen.insert( pin.get<std::string>() ).second );
    }
    const bool restore = !previous.is_null();
    if( restore )
        Require( previous.is_object() && previous.size() == 6 && previous.at( "fixed" ).is_object()
                 && previous.at( "movable" ).is_object() && previous.at( "movable" ).size() <= 2
                 && previous.at( "fixed" ).size() + previous.at( "movable" ).size() == pinsByReference.size()
                 && previous.at( "distances" ).is_array() && previous.at( "distances" ).size() <= 1 );

    wxDialog dialog( &owner, wxID_ANY, wxS( "Footprint placement" ), wxDefaultPosition, wxDefaultSize,
                     wxDEFAULT_DIALOG_STYLE | wxRESIZE_BORDER );
    dialog.SetName( wxS( "Footprint placement" ) );
    const int pad = dialog.FromDIP( 8 );
    auto* layout = new wxBoxSizer( wxVERTICAL );
    auto* page = new wxScrolledWindow( &dialog, wxID_ANY, wxDefaultPosition, wxDefaultSize, wxHSCROLL | wxVSCROLL );
    auto* content = new wxBoxSizer( wxVERTICAL );
    page->SetScrollRate( pad, pad );
    auto label = [&]( const wxString& text ){ return new wxStaticText( page, wxID_ANY, text ); };
    auto field = [&]( const wxString& name ){
        auto* control = new wxTextCtrl( page, wxID_ANY, wxEmptyString, wxDefaultPosition, dialog.FromDIP( wxSize( 79, -1 ) ) );
        control->SetName( name );
        control->SetMaxLength( 24 );
        return control;
    };
    auto choice = [&]( const wxString& name ){
        auto* control = new wxChoice( page, wxID_ANY );
        control->SetName( name );
        return control;
    };

    auto* boxes = new wxFlexGridSizer( 5, pad, pad );
    auto boxFields = [&]( const wxString& title, const wxString& prefix, const std::array<wxString, 4>& labels ){
        boxes->Add( label( title ), 0, wxALIGN_CENTER_VERTICAL );
        std::array<wxTextCtrl*, 4> cells{};
        for( size_t i = 0; i < cells.size(); ++i )
        {
            auto* pair = new wxBoxSizer( wxVERTICAL );
            pair->Add( label( labels[i] ) );
            cells[i] = field( prefix + wxS( " " ) + labels[i] + wxS( " (mm)" ) );
            pair->Add( cells[i] );
            boxes->Add( pair );
        }
        return cells;
    };
    auto outline = boxFields( wxS( "Board outline (mm)" ), wxS( "Board" ),
                              { wxS( "Origin X" ), wxS( "Origin Y" ), wxS( "Width" ), wxS( "Height" ) } );
    auto region = boxFields( wxS( "Movement region (mm)" ), wxS( "Region" ),
                             { wxS( "Left" ), wxS( "Top" ), wxS( "Right" ), wxS( "Bottom" ) } );
    content->Add( boxes, 0, wxALL, pad );
    auto* useOutline = new wxButton( page, wxID_ANY, wxS( "Use board outline for movement region" ) );
    useOutline->SetToolTip( wxS( "Copy the board edges into an empty movement region. You can edit the four coordinates before previewing." ) );
    content->Add( useOutline, 0, wxLEFT | wxRIGHT | wxBOTTOM, pad );
    auto* gapRow = new wxBoxSizer( wxHORIZONTAL );
    gapRow->Add( label( wxS( "Board, footprint and copper clearance (mm)" ) ), 0, wxALIGN_CENTER_VERTICAL | wxRIGHT, pad );
    auto* clearance = field( wxS( "Minimum clearance (mm)" ) );
    gapRow->Add( clearance );
    content->Add( gapRow, 0, wxLEFT | wxRIGHT | wxBOTTOM, pad );
    if( restore )
    {
        const auto& box = previous.at( "outline_nm" );
        const auto& area = previous.at( "region_nm" );
        Require( box.is_array() && box.size() == 4 && area.is_array() && area.size() == 4 );
        for( size_t i = 0; i < 4; ++i )
        {
            auto n = Stored( box[i] );
            outline[i]->SetValue( Millimetres( i < 2 ? n : n - Stored( box[i-2] ) ) );
            region[i]->SetValue( Millimetres( Stored( area[i] ) ) );
        }
        clearance->SetValue( Millimetres( Stored( previous.at( "clearance_nm" ) ) ) );
    }
    if( !proposedRegion.is_null() )
    {
        Require( proposedRegion.is_array() && proposedRegion.size() == region.size() );
        for( size_t i = 0; i < region.size(); ++i )
            region[i]->SetValue( Millimetres( Stored( proposedRegion[i] ) ) );
    }

    auto* grid = new wxFlexGridSizer( 6, pad / 2, pad );
    for( auto name : { wxS( "Part" ), wxS( "Front-side placement" ), wxS( "Anchor pad" ),
                       wxS( "X (mm)" ), wxS( "Y (mm)" ), wxS( "Orientation" ) } )
        grid->Add( label( name ), 0, wxALIGN_CENTER_VERTICAL );
    std::vector<PART> parts;
    std::vector<json> terminals;
    wxArrayString terminalNames;
    for( const auto& [ref, pads] : pinsByReference.items() )
    {
        const auto name = wxString::FromUTF8( ref );
        PART row{ ref, choice( name + wxS( " placement" ) ), choice( name + wxS( " anchor pad" ) ),
                  field( name + wxS( " anchor X (mm)" ) ), field( name + wxS( " anchor Y (mm)" ) ),
                  choice( name + wxS( " orientation" ) ) };
        grid->Add( label( name ), 0, wxALIGN_CENTER_VERTICAL );
        for( auto mode : { wxS( "Choose…" ), wxS( "Fix pad at X, Y" ), wxS( "Move in region" ) } )
            row.mode->Append( mode );
        for( const auto& pin : pads )
        {
            const auto num = wxString::FromUTF8( pin.get<std::string>() );
            row.pad->Append( num );
            terminalNames.Add( name + wxS( " · " ) + num );
            terminals.push_back( json::array( { ref, pin } ) );
        }
        row.mode->SetSelection( 0 );
        row.pad->SetSelection( wxNOT_FOUND );
        if( restore )
        {
            const bool fixed = previous.at( "fixed" ).contains( ref );
            Require( fixed != previous.at( "movable" ).contains( ref ) );
            row.mode->SetSelection( fixed ? 1 : 2 );
        }
        row.Update();
        if( restore && row.mode->GetSelection() == 1 )
        {
            const auto& item = previous.at( "fixed" ).at( ref );
            Require( item.is_object() && item.size() == 3 && item.at( "pad" ).is_string()
                     && item.at( "at_nm" ).is_array() && item.at( "at_nm" ).size() == 2
                     && item.at( "rotation_deg" ).is_number_integer() );
            const auto angle = Stored( item.at( "rotation_deg" ) );
            auto found = std::find( FIXED_ANGLES.begin(), FIXED_ANGLES.end(), angle );
            const int index = row.pad->FindString( wxString::FromUTF8( item.at( "pad" ).get<std::string>() ), true );
            Require( index != wxNOT_FOUND && found != FIXED_ANGLES.end() );
            row.pad->SetSelection( index );
            row.x->SetValue( Millimetres( Stored( item.at( "at_nm" ).at( 0 ) ) ) );
            row.y->SetValue( Millimetres( Stored( item.at( "at_nm" ).at( 1 ) ) ) );
            row.orientation->SetSelection( static_cast<int>( found - FIXED_ANGLES.begin() ) );
        }
        else if( restore )
        {
            auto angles = previous.at( "movable" ).at( ref );
            Require( angles.is_array() && !angles.empty() && angles.size() <= 2 );
            for( const auto& angle : angles )
                Require( angle.is_number_integer() && ( angle == 0 || angle == 90 ) );
            if( angles.size() == 2 )
                Require( angles[0] != angles[1] );
            row.orientation->SetSelection( angles.size() == 2 ? 2 : angles[0] == 0 ? 0 : 1 );
        }
        row.mode->Bind( wxEVT_CHOICE, [row]( wxCommandEvent& ){ row.Update(); } );
        grid->Add( row.mode );
        grid->Add( row.pad, 0, wxEXPAND );
        grid->Add( row.x );
        grid->Add( row.y );
        row.orientation->SetMinSize( dialog.FromDIP( wxSize( 102, -1 ) ) );
        grid->Add( row.orientation, 0, wxEXPAND );
        parts.push_back( row );
    }
    content->Add( grid, 0, wxALL, pad );

    auto* distance = new wxBoxSizer( wxHORIZONTAL );
    auto* restrictDistance = new wxCheckBox( page, wxID_ANY, wxS( "Limit pad distance" ) );
    restrictDistance->SetName( wxS( "Limit pad distance" ) );
    auto* first = choice( wxS( "First distance pad" ) );
    auto* second = choice( wxS( "Second distance pad" ) );
    auto* maximum = field( wxS( "Maximum pad distance (mm)" ) );
    for( auto* picker : { first, second } )
    {
        picker->Append( terminalNames );
        picker->SetSelection( wxNOT_FOUND );
    }
    if( restore && !previous.at( "distances" ).empty() )
    {
        const auto& item = previous.at( "distances" ).at( 0 );
        Require( item.is_object() && item.size() == 3 );
        auto a = std::find( terminals.begin(), terminals.end(), item.at( "a" ) );
        auto b = std::find( terminals.begin(), terminals.end(), item.at( "b" ) );
        Require( a != terminals.end() && b != terminals.end() && a != b );
        first->SetSelection( static_cast<int>( a - terminals.begin() ) );
        second->SetSelection( static_cast<int>( b - terminals.begin() ) );
        maximum->SetValue( Millimetres( Stored( item.at( "max_nm" ) ) ) );
        restrictDistance->SetValue( true );
    }
    auto distanceState = [&]{
        for( wxWindow* input : std::array<wxWindow*,3>{ first, second, maximum } )
            input->Enable( restrictDistance->GetValue() );
    };
    restrictDistance->Bind( wxEVT_CHECKBOX, [&]( wxCommandEvent& ){ distanceState(); } );
    distanceState();
    for( wxWindow* control : std::array<wxWindow*,7>{ restrictDistance, first, label( wxS( "to" ) ), second,
                                                       label( wxS( "≤" ) ), maximum, label( wxS( "mm" ) ) } )
        distance->Add( control, 0, wxALIGN_CENTER_VERTICAL | wxRIGHT, pad / 2 );
    content->Add( distance, 0, wxALL, pad );
    page->SetSizer( content );
    const auto natural = content->CalcMin();
    const auto screen = wxDisplay( &owner ).GetClientArea();
    page->SetMinSize( wxSize( std::min( natural.x + pad * 2, screen.width - pad * 8 ),
                              std::min( natural.y + pad, screen.height - dialog.FromDIP( 170 ) ) ) );
    layout->Add( page, 1, wxEXPAND );
    auto* message = new wxStaticText( &dialog, wxID_ANY, wxEmptyString );
    message->SetName( wxS( "Placement input guidance" ) );
    message->SetMinSize( wxSize( -1, 2 * message->GetCharHeight() + pad / 2 ) );
    layout->Add( message, 0, wxEXPAND | wxLEFT | wxRIGHT, pad );
    layout->Add( dialog.CreateSeparatedButtonSizer( wxOK | wxCANCEL ), 0, wxEXPAND | wxALL, pad );
    auto* preview = static_cast<wxButton*>( dialog.FindWindow( wxID_OK ) );
    preview->SetLabel( wxS( "Preview placement" ) );
    preview->SetName( wxS( "Preview placement" ) );
    auto regionEmpty = [&]{
        return std::all_of( region.begin(), region.end(), []( wxTextCtrl* field ){ return field->IsEmpty(); } );
    };
    auto showError = [&]( const FIELD_ERROR& issue ){
        message->SetLabel( issue.message );
        message->Wrap( std::max( dialog.FromDIP( 200 ), dialog.GetClientSize().x - pad * 2 ) );
        dialog.Layout();
        issue.field->SetFocus();
        if( auto* text = dynamic_cast<wxTextCtrl*>( issue.field ) ) text->SelectAll();
    };
    useOutline->Enable( regionEmpty() );
    for( auto* field : region )
        field->Bind( wxEVT_TEXT, [&]( wxCommandEvent& event ){ useOutline->Enable( regionEmpty() ); event.Skip(); } );
    useOutline->Bind( wxEVT_BUTTON, [&]( wxCommandEvent& ){
        if( !regionEmpty() ) return;
        try
        {
            const auto box = ReadOutline( outline );
            for( size_t i = 0; i < box.size(); ++i )
                region[i]->ChangeValue( Millimetres( box[i] ) );
            useOutline->Disable();
            message->SetLabel( wxS( "Board edges copied. Adjust the region or continue with clearance and component positions." ) );
            message->Wrap( std::max( dialog.FromDIP( 200 ), dialog.GetClientSize().x - pad * 2 ) );
            dialog.Layout();
            clearance->SetFocus();
        }
        catch( const FIELD_ERROR& issue ) { showError( issue ); }
    } );
    std::optional<json> result;
    preview->Bind( wxEVT_BUTTON, [&]( wxCommandEvent& ){
        try
        {
            const auto boardBox = ReadOutline( outline );
            std::array<NM,4> area{};
            for( size_t i = 0; i < area.size(); ++i ) area[i] = Read( region[i] );
            for( size_t i = 0; i < 2; ++i )
            {
                if( area[i] < boardBox[i] || area[i] >= boardBox[i+2] )
                    throw FIELD_ERROR{ region[i], wxS( "Start the movement region inside the board outline." ) };
                if( area[i+2] <= area[i] || area[i+2] > boardBox[i+2] )
                    throw FIELD_ERROR{ region[i+2], wxS( "End the region within the board and beyond its starting coordinate." ) };
            }
            NM gap = Read( clearance );
            if( gap < 0 )
                throw FIELD_ERROR{ clearance, wxS( "Enter a nonnegative minimum clearance." ) };
            json fixed = json::object(), moving = json::object(), limits = json::array();
            for( const auto& row : parts )
            {
                int mode = row.mode->GetSelection(), angle = row.orientation->GetSelection();
                if( mode != 1 && mode != 2 )
                    throw FIELD_ERROR{ row.mode, wxS( "Choose fixed or movable for " ) + wxString::FromUTF8( row.ref ) + "." };
                if( mode == 1 && row.pad->GetSelection() == wxNOT_FOUND )
                    throw FIELD_ERROR{ row.pad, wxS( "Choose the pad whose position is fixed." ) };
                if( angle == wxNOT_FOUND )
                    throw FIELD_ERROR{ row.orientation, wxS( "Choose the allowed orientation for " ) + wxString::FromUTF8( row.ref ) + "." };
                if( mode == 1 )
                    fixed[row.ref] = { { "pad", row.pad->GetStringSelection().ToStdString( wxConvUTF8 ) },
                                       { "at_nm", { Read( row.x ), Read( row.y ) } }, { "rotation_deg", FIXED_ANGLES.at( angle ) } };
                else
                {
                    if( moving.size() == 2 )
                        throw FIELD_ERROR{ row.mode, wxS( "This placement search supports two movable footprints." ) };
                    moving[row.ref] = angle == 2 ? json::array( { 0, 90 } ) : json::array( { angle == 0 ? 0 : 90 } );
                }
            }
            if( restrictDistance->GetValue() )
            {
                int a = first->GetSelection(), b = second->GetSelection();
                if( a == wxNOT_FOUND || b == wxNOT_FOUND || a == b )
                    throw FIELD_ERROR{ a == wxNOT_FOUND ? first : second, wxS( "Select two distinct numbered pads." ) };
                const NM max = Read( maximum );
                if( max < 0 )
                    throw FIELD_ERROR{ maximum, wxS( "Enter a nonnegative maximum pad distance." ) };
                limits.push_back( { { "a", terminals.at( a ) }, { "b", terminals.at( b ) }, { "max_nm", max } } );
            }
            result = json{ { "outline_nm", boardBox }, { "region_nm", area }, { "clearance_nm", gap },
                           { "fixed", fixed }, { "movable", moving }, { "distances", limits } };
            dialog.EndModal( wxID_OK );
        }
        catch( const FIELD_ERROR& issue )
        {
            showError( issue );
        }
    } );
    dialog.SetSizerAndFit( layout );
    dialog.CentreOnParent();
    outline[0]->SetFocus();
    return dialog.ShowModal() == wxID_OK ? result : std::nullopt;
}
} // namespace COPPERPATH_NATIVE
