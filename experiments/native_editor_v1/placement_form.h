// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <algorithm>
#include <array>
#include <cstdint>
#include <optional>
#include <set>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>
#include <nlohmann/json.hpp>
#include <wx/button.h>
#include <wx/checkbox.h>
#include <wx/panel.h>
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
constexpr size_t MAX_DISTANCES = 16;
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

// Return an editable copy. Never discard another limit, guess a pad, or
// tighten/loosen a previous pair without an explicit revision.
struct LIMIT_ERROR : std::runtime_error
{
    using std::runtime_error::runtime_error;
};

inline void CheckTerminal( const json& pins, const json& terminal )
{
    const auto ref = terminal.at( 0 ).get<std::string>();
    // Local requests normalize ordinary reference prefixes to uppercase.
    // Do not let case folding choose between distinct schematic objects.
    const auto name = wxString::FromUTF8( ref );
    size_t matches = 0;
    for( const auto& entry : pins.items() )
        if( name.CmpNoCase( wxString::FromUTF8( entry.key() ) ) == 0 ) ++matches;
    if( matches > 1 )
        throw LIMIT_ERROR( "More than one reference matches " + ref + ". Choose the exact pads in Auto-place." );
    auto it = pins.find( ref );
    if( it == pins.end() || !it->is_array()
        || std::count( it->begin(), it->end(), terminal.at( 1 ) ) != 1 )
        throw LIMIT_ERROR( "This placement has no matching pad " + ref + "." + terminal.at( 1 ).get<std::string>()
                           + ". Open Auto-place and check the pad names." );
}

inline json ProposedLimits( const json& pins, json rows, const json& proposal, bool revise )
{
    Require( rows.is_array() && rows.size() <= MAX_DISTANCES && proposal.is_object()
             && proposal.size() == 3 && Stored( proposal.at( "max_nm" ) ) >= 0 );
    const auto& a = proposal.at( "a" );
    const auto& b = proposal.at( "b" );
    Require( a != b );
    for( const auto* pad : { &a, &b } )
    {
        Require( pad->is_array() && pad->size() == 2 && pad->at( 0 ).is_string() && pad->at( 1 ).is_string() );
        CheckTerminal( pins, *pad );
    }
    for( auto& row : rows )
    {
        if( !( ( row.at( "a" ) == a && row.at( "b" ) == b )
               || ( row.at( "a" ) == b && row.at( "b" ) == a ) ) ) continue;
        if( !revise && row.at( "max_nm" ) != proposal.at( "max_nm" ) )
            throw LIMIT_ERROR( "That pair already has a different limit. Edit it in Auto-place or ask to change the maximum distance." );
        row["max_nm"] = proposal.at( "max_nm" );
        return rows;
    }
    if( revise )
        throw LIMIT_ERROR( "That pair has no previous limit here. Set a new distance or check the pads in Auto-place." );
    if( rows.size() == MAX_DISTANCES )
        throw LIMIT_ERROR( "All 16 distance limits are in use. Review them in Auto-place before adding another." );
    rows.push_back( proposal );
    return rows;
}

// Validate the entire request against a private copy. A bad last pair must
// never update the remembered constraints from an earlier review.
inline json ReviewDistances( const json& pins, json rows, const json& requests )
{
    Require( requests.is_array() && requests.size() <= MAX_DISTANCES );
    std::set<std::pair<std::string, std::string>> seen;
    for( const auto& request : requests )
    {
        Require( request.is_object() && request.size() == 2 && request.at( "revise_limit" ).is_boolean() );
        const auto& pair = request.at( "pad_limit" );
        rows = ProposedLimits( pins, std::move( rows ), pair, request.at( "revise_limit" ).get<bool>() );
        auto a = pair.at( "a" ).dump();
        auto b = pair.at( "b" ).dump();
        if( a > b ) std::swap( a, b );
        if( !seen.emplace( a, b ).second )
            throw LIMIT_ERROR( "Give one maximum distance for each pad pair." );
    }
    return rows;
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

// Keep the original choices and their order. Equal entries represent a single angle.
inline constexpr std::array<std::pair<int,int>, 10> MOVE_ANGLES{{
    { 0, 0 }, { 90, 90 }, { 0, 90 }, { -90, -90 }, { 180, 180 },
    { 0, 180 }, { 90, -90 }, { 0, -90 }, { 90, 180 }, { -90, 180 }
}};

inline json AllowedAngles( size_t index )
{
    if( index == MOVE_ANGLES.size() )
        return json::array( { 0, 90, -90, 180 } );
    const auto [a,b] = MOVE_ANGLES.at( index );
    return a == b ? json::array( { a } ) : json::array( { a,b } );
}

inline int AngleChoice( const json& angles )
{
    if( angles.is_array() && angles.size() == 4 )
    {
        std::set<NM> actual;
        for( const auto& angle : angles )
            actual.insert( Stored( angle ) );
        Require( actual == std::set<NM>{ -90, 0, 90, 180 } );
        return static_cast<int>( MOVE_ANGLES.size() );
    }
    Require( angles.is_array() && ( angles.size() == 1 || angles.size() == 2 ) );
    const NM a = Stored( angles.front() ), b = Stored( angles.back() );
    Require( angles.size() == 1 || a != b );
    for( size_t i = 0; i < MOVE_ANGLES.size(); ++i )
    {
        const auto [x,y] = MOVE_ANGLES[i];
        if( ( x == a && y == b ) || ( x == b && y == a ) )
            return static_cast<int>( i );
    }
    throw std::invalid_argument( "Review the allowed orientations in Auto-place." );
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
        if( fixed )
        {
            orientation->Append( wxS( "0°" ) );
            orientation->Append( wxS( "90°" ) );
            orientation->Append( wxS( "−90°" ) );
            orientation->Append( wxS( "180°" ) );
        }
        else if( moving )
        {
            for( const auto& [a,b] : MOVE_ANGLES )
            {
                auto label = wxString::Format( wxS( "%d" ), a ) + wxS( "°" );
                if( a != b ) label += wxString::Format( wxS( " or %d" ), b ) + wxS( "°" );
                orientation->Append( label );
            }
            orientation->Append( wxS( "Any quarter turn" ) );
        }
        orientation->SetSelection( wxNOT_FOUND );
        orientation->Enable( fixed || moving );
    }
};
constexpr size_t MAX_SAMPLED_PADS = 32;

inline bool NeedsAnchor( const json& pads, bool firstBoard, size_t& count, bool retained = false )
{
    // Existing parts do not create nets or search domains. They still
    // consume the same total pad budget as the new placement below.
    Require( pads.is_array() && !pads.empty() && ( ( retained && !firstBoard ) || pads.size() <= 64 ) );
    const bool dense = pads.size() > MAX_SAMPLED_PADS;
    Require( !dense || firstBoard || retained );
    count += pads.size();
    Require( count <= 16 * MAX_SAMPLED_PADS );
    return dense && !retained;
}

inline constexpr std::array<int, 4> FIXED_ANGLES{ 0, 90, -90, 180 };

// Only seed visible controls. A brief cannot override any retained mechanical
// choice, pick a substitute pad, or initialize an already populated board.
inline json FirstBoardFields( const json& pins, const json& previous, const json& setup, bool first )
{
    Require( setup.is_object() );
    if( !first && !setup.empty() )
        throw LIMIT_ERROR( "Set board size and anchors only on an empty first PCB." );
    json draft = previous.is_null() ? json::object() : previous;
    for( const auto& [key, value] : setup.items() )
    {
        if( key == "fixed" )
        {
            Require( value.is_object() && !value.empty() && value.size() <= 16 );
            for( const auto& [ref, anchor] : value.items() )
            {
                Require( Identifier( ref ) && anchor.is_object() && anchor.size() == 3
                         && anchor.at( "pad" ).is_string() && anchor.at( "at_nm" ).is_array()
                         && anchor.at( "at_nm" ).size() == 2 );
                CheckTerminal( pins, json::array( { ref, anchor.at( "pad" ) } ) );
                for( const auto& v : anchor.at( "at_nm" ) ) Stored( v );
                const auto angle = Stored( anchor.at( "rotation_deg" ) );
                Require( std::find( FIXED_ANGLES.begin(), FIXED_ANGLES.end(), angle ) != FIXED_ANGLES.end() );
                if( !previous.is_null() && ( !previous.at( "fixed" ).contains( ref )
                                              || previous.at( "fixed" ).at( ref ) != anchor ) )
                    throw LIMIT_ERROR( ref + " has another placement setting. Open Auto-place to edit it." );
                draft["fixed"][ref] = anchor;
            }
            continue;
        }
        if( key == "outline_nm" )
        {
            Require( value.is_array() && value.size() == 4 );
            for( size_t i = 0; i < 2; ++i )
                Require( Stored( value[i] ) < Stored( value[i+2] ) );
        }
        else
            Require( key == "clearance_nm" && Stored( value ) >= 0 );
        if( !previous.is_null() && previous.at( key ) != value )
            throw LIMIT_ERROR( "That would replace the board size or clearance. Open Auto-place to edit it." );
        draft[key] = value;
    }
    return draft;
}
} // namespace PLACEMENT_FORM

// The caller binds the inspected pin map and the returned mechanics to the current
// document. Nothing in this dialog changes the board or approves a transaction.
inline std::optional<nlohmann::json> PromptFootprintPlacement(
        wxWindow& owner, const nlohmann::json& pinsByReference, const nlohmann::json& previous = nullptr,
        const nlohmann::json& proposedRegion = nullptr, const nlohmann::json& extension = nullptr,
        const nlohmann::json& distancesAsked = nlohmann::json::array(),
        const nlohmann::json& setup = nlohmann::json::object() )
{
    using namespace PLACEMENT_FORM;
    Require( pinsByReference.is_object() && !pinsByReference.empty() && pinsByReference.size() <= 16 );
    std::set<std::string> kept;
    if( !extension.is_null() )
    {
        Require( extension.at( "kept" ).is_array() );
        for( const auto& item : extension.at( "kept" ) )
        {
            auto ref = item.get<std::string>();
            Require( pinsByReference.contains( ref ) && kept.insert( ref ).second );
        }
        Require( !kept.empty() && kept.size() < pinsByReference.size() );
    }
    size_t terminalCount = 0;
    std::set<std::string> anchors;
    for( const auto& [ref, pads] : pinsByReference.items() )
    {
        Require( Identifier( ref ) );
        if( NeedsAnchor( pads, extension.is_null(), terminalCount, kept.count( ref ) != 0 ) )
            anchors.insert( ref );
        std::set<std::string> seen;
        for( const auto& pin : pads )
            Require( pin.is_string() && Identifier( pin.get<std::string>() )
                     && seen.insert( pin.get<std::string>() ).second );
    }
    const auto additions = pinsByReference.size() - kept.size();
    const bool restore = !previous.is_null();
    if( restore )
        Require( previous.is_object() && previous.size() == 6 && previous.at( "fixed" ).is_object()
                 && previous.at( "movable" ).is_object()
                 && previous.at( "fixed" ).size() + previous.at( "movable" ).size() == additions
                 && previous.at( "distances" ).is_array() && previous.at( "distances" ).size() <= MAX_DISTANCES );

    const auto fields = FirstBoardFields( pinsByReference, previous, setup, extension.is_null() );
    const auto limitsToReview = ReviewDistances( pinsByReference,
            restore ? previous.at( "distances" ) : json::array(), distancesAsked );

    wxDialog dialog( &owner, wxID_ANY, wxS( "Footprint placement" ), wxDefaultPosition, wxDefaultSize,
                     wxDEFAULT_DIALOG_STYLE | wxRESIZE_BORDER );
    dialog.SetName( wxS( "Footprint placement" ) );
    if( !distancesAsked.empty() )
        dialog.SetTitle( wxS( "Review placement and pad distances" ) );
    const int pad = dialog.FromDIP( 8 );
    auto* layout = new wxBoxSizer( wxVERTICAL );
    auto* page = new wxScrolledWindow( &dialog, wxID_ANY, wxDefaultPosition, wxDefaultSize, wxHSCROLL | wxVSCROLL );
    auto* content = new wxBoxSizer( wxVERTICAL );
    page->SetScrollRate( pad, pad );
    auto label = [&]( const wxString& text ){ return new wxStaticText( page, wxID_ANY, text ); };
    if( !setup.empty() )
    {
        auto* note = label( wxS( "From your message · Check positions, then choose how remaining parts can move." ) );
        note->Wrap( dialog.FromDIP( 540 ) );
        content->Add( note, 0, wxLEFT | wxTOP, pad );
    }
    if( distancesAsked.size() > 2 )
    {
        auto* note = label( wxString::FromUTF8( std::to_string( distancesAsked.size() ) )
                            + wxS( " requested pad distances · Review all limits below" ) );
        note->SetFont( note->GetFont().Bold() );
        content->Add( note, 0, wxLEFT | wxTOP, pad );
    }
    else for( const auto& request : distancesAsked )
    {
        const auto& padLimit = request.at( "pad_limit" );
        const auto terminal = [&]( const char* side ){
            const auto& item = padLimit.at( side );
            return wxString::FromUTF8( item.at( 0 ).get<std::string>() + "." + item.at( 1 ).get<std::string>() );
        };
        auto* proposed = label( ( request.at( "revise_limit" ).get<bool>() ? wxS( "Revise · " ) : wxS( "Requested · " ) )
                + terminal( "a" ) + wxS( " to " ) + terminal( "b" ) + wxS( " ≤ " )
                + Millimetres( Stored( padLimit.at( "max_nm" ) ) ) + wxS( " mm" ) );
        proposed->SetFont( proposed->GetFont().Bold() );
        content->Add( proposed, 0, wxLEFT | wxTOP, pad );
    }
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

    if( !kept.empty() )
    {
        auto* help = label( wxS( "Place only new parts. Existing parts stay fixed. You can limit the distance to any existing pad." ) );
        help->Wrap( dialog.FromDIP( 540 ) );
        content->Add( help, 0, wxALL, pad );
    }
    if( !anchors.empty() )
    {
        auto* help = label( wxS( "Over 32 pads · anchor these surface-mount parts by pad position and angle. "
                                 "Auto-place will position the smaller parts around them." ) );
        help->Wrap( dialog.FromDIP( 540 ) );
        content->Add( help, 0, wxALL, pad );
    }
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
    if( fields.contains( "outline_nm" ) )
    {
        const auto& box = fields.at( "outline_nm" );
        Require( box.is_array() && box.size() == 4 );
        for( size_t i = 0; i < 4; ++i )
        {
            auto n = Stored( box[i] );
            outline[i]->SetValue( Millimetres( i < 2 ? n : n - Stored( box[i-2] ) ) );
        }
    }
    if( restore )
    {
        const auto& area = previous.at( "region_nm" );
        Require( area.is_array() && area.size() == 4 );
        for( size_t i = 0; i < 4; ++i ) region[i]->SetValue( Millimetres( Stored( area[i] ) ) );
    }
    if( fields.contains( "clearance_nm" ) )
        clearance->SetValue( Millimetres( Stored( fields.at( "clearance_nm" ) ) ) );
    if( !kept.empty() )
    {
        const auto& box = extension.at( "outline" );
        Require( box.is_array() && box.size() == 4 );
        for( size_t i = 0; i < 4; ++i )
        {
            const auto n = Stored( box[i] );
            outline[i]->SetValue( Millimetres( i < 2 ? n : n - Stored( box[i-2] ) ) );
            outline[i]->SetEditable( false );
        }
    }
    if( !proposedRegion.is_null() )
    {
        Require( proposedRegion.is_array() && proposedRegion.size() == region.size() );
        for( size_t i = 0; i < region.size(); ++i )
            region[i]->SetValue( Millimetres( Stored( proposedRegion[i] ) ) );
    }

    if( additions > 8 )
        content->Add( label( wxS( "Fix the interfaces first. Up to eight parts can move. "
                                  "Larger layouts use a limited search." ) ), 0, wxLEFT | wxRIGHT | wxBOTTOM, pad );
    wxButton* fillMoves = nullptr;
    wxButton* fillQuarter = nullptr;
    if( additions >= 3 )
    {
        auto* shortcuts = new wxBoxSizer( wxHORIZONTAL );
        shortcuts->Add( label( wxS( "Move unassigned parts in region" ) ), 0, wxALIGN_CENTER_VERTICAL | wxRIGHT, pad );
        fillMoves = new wxButton( page, wxID_ANY, wxS( "0° or 90°" ) );
        fillQuarter = new wxButton( page, wxID_ANY, wxS( "Any quarter turn" ) );
        for( auto* button : { fillMoves, fillQuarter } )
        {
            button->SetToolTip( wxS( "Use these orientations for unassigned parts. Keep all current choices and anchors." ) );
            shortcuts->Add( button, 0, wxRIGHT, pad / 2 );
        }
        content->Add( shortcuts, 0, wxLEFT | wxRIGHT | wxBOTTOM, pad );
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
        for( const auto& pin : pads )
        {
            terminalNames.Add( name + wxS( " · " ) + wxString::FromUTF8( pin.get<std::string>() )
                               + ( kept.count( ref ) ? wxS( " (existing)" ) : wxS( "" ) ) );
            terminals.push_back( json::array( { ref, pin } ) );
        }
        if( kept.count( ref ) ) continue;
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
        }
        const bool needsAnchor = anchors.count( ref ) != 0;
        row.mode->SetSelection( needsAnchor ? 1 : 0 );
        row.mode->Enable( !needsAnchor );
        row.pad->SetSelection( wxNOT_FOUND );
        const bool fixed = fields.contains( "fixed" ) && fields.at( "fixed" ).contains( ref );
        if( restore )
        {
            Require( fixed != previous.at( "movable" ).contains( ref ) && ( fixed || !needsAnchor ) );
            row.mode->SetSelection( fixed ? 1 : 2 );
        }
        else if( fixed )
            row.mode->SetSelection( 1 );
        row.Update();
        if( fixed )
        {
            const auto& item = fields.at( "fixed" ).at( ref );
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
            row.orientation->SetSelection( AngleChoice( previous.at( "movable" ).at( ref ) ) );
        }
        row.mode->Bind( wxEVT_CHOICE, [row]( wxCommandEvent& ){ row.Update(); } );
        row.mode->SetMinSize( wxSize( row.mode->GetTextExtent( wxS( "Move in region" ) ).x
                                     + dialog.FromDIP( 48 ), -1 ) );
        grid->Add( row.mode, 0, wxEXPAND );
        grid->Add( row.pad, 0, wxEXPAND );
        grid->Add( row.x );
        grid->Add( row.y );
        const int widest = std::max( row.orientation->GetTextExtent( wxS( "Any quarter turn" ) ).x,
                                     row.orientation->GetTextExtent( wxS( "-90° or 180°" ) ).x );
        row.orientation->SetMinSize( wxSize( widest + dialog.FromDIP( 48 ), -1 ) );
        grid->Add( row.orientation, 0, wxEXPAND );
        parts.push_back( row );
    }
    content->Add( grid, 0, wxALL, pad );

    // Only create editors for requested limits. The visible rows are the
    // complete list submitted for review, including on a restored proposal.
    struct PAIR_ROW
    {
        wxPanel* panel;
        wxChoice* first;
        wxChoice* second;
        wxTextCtrl* maximum;
    };
    std::vector<PAIR_ROW> pairs;
    auto* distanceHeader = new wxBoxSizer( wxHORIZONTAL );
    auto* addPair = new wxButton( page, wxID_ANY, wxS( "Add pad distance limit" ) );
    addPair->SetName( wxS( "Add pad distance limit" ) );
    distanceHeader->Add( addPair, 0, wxRIGHT, pad );
    distanceHeader->Add( label( wxS( "Centre to centre in mm. All limits must hold." ) ), 0, wxALIGN_CENTER_VERTICAL );
    content->Add( distanceHeader, 0, wxLEFT | wxRIGHT | wxBOTTOM, pad );
    auto* distances = new wxBoxSizer( wxVERTICAL );
    content->Add( distances, 0, wxEXPAND | wxLEFT | wxRIGHT, pad );
    auto addLimit = [&]( const json& saved ){
        Require( pairs.size() < MAX_DISTANCES );
        auto* panel = new wxPanel( page );
        auto* line = new wxBoxSizer( wxHORIZONTAL );
        auto* first = new wxChoice( panel, wxID_ANY );
        auto* second = new wxChoice( panel, wxID_ANY );
        auto* maximum = new wxTextCtrl( panel, wxID_ANY, wxEmptyString, wxDefaultPosition,
                                        dialog.FromDIP( wxSize( 88, -1 ) ) );
        auto* remove = new wxButton( panel, wxID_ANY, wxS( "Remove" ), wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
        first->SetName( wxS( "First distance pad" ) );
        second->SetName( wxS( "Second distance pad" ) );
        maximum->SetName( wxS( "Maximum pad distance (mm)" ) );
        maximum->SetMaxLength( 24 );
        remove->SetName( wxS( "Remove pad distance limit" ) );
        for( auto* picker : { first, second } )
        {
            picker->Append( terminalNames );
            picker->SetSelection( wxNOT_FOUND );
            picker->SetMinSize( dialog.FromDIP( wxSize( 108, -1 ) ) );
        }
        if( !saved.is_null() )
        {
            Require( saved.is_object() && saved.size() == 3 );
            auto a = std::find( terminals.begin(), terminals.end(), saved.at( "a" ) );
            auto b = std::find( terminals.begin(), terminals.end(), saved.at( "b" ) );
            Require( a != terminals.end() && b != terminals.end() && a != b );
            const NM limit = Stored( saved.at( "max_nm" ) );
            Require( limit >= 0 );
            first->SetSelection( static_cast<int>( a - terminals.begin() ) );
            second->SetSelection( static_cast<int>( b - terminals.begin() ) );
            maximum->ChangeValue( Millimetres( limit ) );
        }
        auto caption = [&]( const wxString& text ){ return new wxStaticText( panel, wxID_ANY, text ); };
        for( wxWindow* control : std::array<wxWindow*,7>{ first, caption( wxS( "to" ) ), second,
                caption( wxS( "≤" ) ), maximum, caption( wxS( "mm" ) ), remove } )
            line->Add( control, ( control == first || control == second ) ? 1 : 0,
                       wxALIGN_CENTER_VERTICAL | wxRIGHT, pad / 2 );
        panel->SetSizer( line );
        distances->Add( panel, 0, wxEXPAND | wxBOTTOM, pad );
        pairs.push_back( { panel, first, second, maximum } );
        addPair->Enable( pairs.size() < MAX_DISTANCES );
        remove->Bind( wxEVT_BUTTON, [&, panel]( wxCommandEvent& ){
            auto row = std::find_if( pairs.begin(), pairs.end(), [panel]( const PAIR_ROW& r ){ return r.panel == panel; } );
            if( row == pairs.end() ) return;
            pairs.erase( row );
            distances->Detach( panel );
            panel->Hide();
            panel->Destroy();
            addPair->Enable();
            page->FitInside();
            page->Layout();
            addPair->SetFocus();
        } );
    };
    for( const auto& saved : limitsToReview )
    {
        Require( saved.is_object() );
        addLimit( saved );
    }
    addPair->Bind( wxEVT_BUTTON, [&]( wxCommandEvent& ){
        if( pairs.size() >= MAX_DISTANCES ) return;
        addLimit( nullptr );
        page->FitInside();
        page->Layout();
        const int overflow = page->GetVirtualSize().y - page->GetClientSize().y;
        if( overflow > 0 ) page->Scroll( -1, ( overflow + pad - 1 ) / pad );
        pairs.back().first->SetFocus();
    } );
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
    for( auto* batch : { fillMoves, fillQuarter } )
        if( batch ) batch->Bind( wxEVT_BUTTON, [&, batch]( wxCommandEvent& ){
            std::vector<const PART*> unassigned;
            size_t movable = 0;
            for( const auto& row : parts )
            {
                if( row.mode->GetSelection() == 2 ) ++movable;
                if( row.mode->GetSelection() != 0 ) continue;
                if( row.pad->GetSelection() != wxNOT_FOUND || !row.x->IsEmpty() || !row.y->IsEmpty() )
                {
                    showError( { row.mode, wxS( "This part has anchor details. Choose its placement first." ) } );
                    return;
                }
                unassigned.push_back( &row );
            }
            const int extra = static_cast<int>( movable + unassigned.size() ) - 8;
            if( extra > 0 )
            {
                showError( { batch, wxString::Format(
                        wxS( "Up to eight parts can move. Choose fixed positions first (%d more needed)." ), extra ) } );
                return;
            }
            for( const auto* row : unassigned )
            {
                row->mode->SetSelection( 2 );
                row->Update();
                row->orientation->SetSelection( batch == fillQuarter ? AngleChoice( AllowedAngles( MOVE_ANGLES.size() ) )
                                                                      : AngleChoice( json::array( { 0, 90 } ) ) );
            }
            message->SetLabel( unassigned.empty() ? wxS( "Every part already has a placement choice." )
                    : wxS( "Check each movable part and its allowed rotations, then preview." ) );
            dialog.Layout();
        } );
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
                    if( moving.size() >= 8 )
                        throw FIELD_ERROR{ row.mode, wxS( "Up to eight parts can move. Fix the parts whose positions you know." ) };
                    moving[row.ref] = AllowedAngles( angle );
                }
            }
            std::set<std::pair<int, int>> seenPairs;
            for( const auto& row : pairs )
            {
                const int a = row.first->GetSelection(), b = row.second->GetSelection();
                if( a == wxNOT_FOUND || b == wxNOT_FOUND || a == b )
                    throw FIELD_ERROR{ a == wxNOT_FOUND ? row.first : row.second,
                                       wxS( "Select two distinct numbered pads or remove this limit." ) };
                if( !seenPairs.emplace( std::min( a, b ), std::max( a, b ) ).second )
                    throw FIELD_ERROR{ row.second, wxS( "This pair already has a limit. Keep one limit for the pair." ) };
                const NM maximum = Read( row.maximum );
                if( maximum < 0 )
                    throw FIELD_ERROR{ row.maximum, wxS( "Enter a nonnegative maximum pad distance." ) };
                limits.push_back( { { "a", terminals.at( a ) }, { "b", terminals.at( b ) }, { "max_nm", maximum } } );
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
    ( kept.empty() ? outline[0] : region[0] )->SetFocus();
    return dialog.ShowModal() == wxID_OK ? result : std::nullopt;
}
} // namespace COPPERPATH_NATIVE
