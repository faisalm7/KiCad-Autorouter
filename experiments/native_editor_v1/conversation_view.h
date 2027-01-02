// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <algorithm>
#include <array>
#include <cstdint>
#include <nlohmann/json.hpp>
#include <functional>
#include <utility>
#include <vector>

#include <wx/button.h>
#include <wx/dcclient.h>
#include <wx/menu.h>
#include <wx/panel.h>
#include <wx/scrolwin.h>
#include <wx/settings.h>
#include <wx/sizer.h>
#include <wx/stattext.h>
#include <wx/weakref.h>

namespace COPPERPATH_NATIVE
{
// The editor controller owns the request, worker, revision and approval. This
// view keeps the conversation visible and sends back the ID on the clicked turn.
class CONVERSATION_VIEW : public wxScrolledWindow
{
public:
    using ID = std::uint64_t;
    using ACTION_MASK = std::uint64_t;
    enum ACTION : ACTION_MASK { APPLY = 1, DISCARD = 2, VERIFY = 4, SAVE = 8, REVISE = 16, CONSENT = 32,
                             REVEAL = 64, SHOW_COPY = 128, WORKING_COPY = 256, READ_NET = 512,
                             RECHECK_INDICATOR = 1024, RETRY_CIRCUIT = 2048, LOCATE_PIN = 4096, CHOOSE_PIN = 8192,
                             REVIEW_LIMITS = 16384, CONTINUE_PCB = 32768, NEXT_LAYOUT = 65536,
                             ROUTE_PLACED = 131072, SAVE_OUTPUTS = 262144, LOCATE_FINDING = 524288,
                             OPEN_GERBVIEW = 1048576, SELECT_FINDING_REFERENCE = 2097152, SELECT_GAP_PAD = 4194304,
                             COMPARE_PAD = 8388608, OPEN_PAD_SHEET = 16777216, PAD_PROPERTIES = 33554432,
                             OPEN_POWER_SYMBOL = 67108864, CHECK_CURRENT_PCB = 134217728, OPEN_PROJECT_SHEET = 268435456,
                             REVIEW_PCB_VALUE = 536870912, APPLY_PCB_VALUE = 1073741824, CANCEL_PCB_VALUE = 2147483648u,
                             SHOW_PCB_VALUE = ACTION_MASK{ 1 } << 32, PREVIEW_MARKING = ACTION_MASK{ 1 } << 33,
                             ROUTE_BOTH = ACTION_MASK{ 1 } << 34, ROUTE_FRONT = ACTION_MASK{ 1 } << 35,
                             ROUTE_BACK = ACTION_MASK{ 1 } << 36, ROUTE_OPTIONS = ACTION_MASK{ 1 } << 37,
                             PLACE_OPTIONS = ACTION_MASK{ 1 } << 38, REVIEW_LINKS = ACTION_MASK{ 1 } << 39,
                             REVIEW_OUTPUTS = ACTION_MASK{ 1 } << 40, ADJUST_PULLUPS = ACTION_MASK{ 1 } << 41,
                             SELECT_POWER_PAD = ACTION_MASK{ 1 } << 42, TRACE_PIN = ACTION_MASK{ 1 } << 43,
                             SAVE_ROUTE_COPY = ACTION_MASK{ 1 } << 44, PREVIEW_RANGE = ACTION_MASK{ 1 } << 45,
                             SHOW_MODEL_PART = ACTION_MASK{ 1 } << 46, FIRST_SAMPLE = ACTION_MASK{ 1 } << 47,
                             SECOND_SAMPLE = ACTION_MASK{ 1 } << 48, TRY_TOLERANCES = ACTION_MASK{ 1 } << 49,
                             SELECT_TRIAL_PAD = ACTION_MASK{ 1 } << 50, PIN_LAYOUT = ACTION_MASK{ 1 } << 51, FIND_FIT = ACTION_MASK{ 1 } << 52,
                             DRAFT_ON_SHEET = ACTION_MASK{ 1 } << 53, CHECK_WIDTH_FIT = ACTION_MASK{ 1 } << 54,
                             REVIEW_PULLUPS = ACTION_MASK{ 1 } << 55,
                             RECHECK_CHOICE = ACTION_MASK{ 1 } << 56,
                             DRAFT_COMPARISON = ACTION_MASK{ 1 } << 57 };
    using HANDLER = std::function<void( ID, ACTION )>;

    CONVERSATION_VIEW( wxWindow* aParent, HANDLER aHandler ) :
            wxScrolledWindow( aParent, wxID_ANY, wxDefaultPosition, wxDefaultSize,
                              wxVSCROLL | wxTAB_TRAVERSAL | wxBORDER_NONE ),
            m_handler( std::move( aHandler ) )
    {
        SetName( wxS( "Copperpath conversation" ) );
        SetMinSize( FromDIP( wxSize( 1, 42 ) ) );
        SetScrollRate( 0, FromDIP( 8 ) );
        m_stack = new wxBoxSizer( wxVERTICAL );
        SetSizer( m_stack );
        m_intro = new wxPanel( this );
        auto* intro = new wxBoxSizer( wxVERTICAL );
        m_introHeading = new TEXT( m_intro );
        m_introHeading->SetFont( GetFont().Bold().Larger() );
        m_introBody = new TEXT( m_intro );
        intro->Add( m_introHeading, 0, wxEXPAND );
        intro->Add( m_introBody, 0, wxEXPAND | wxTOP, FromDIP( 7 ) );
        m_intro->SetSizer( intro );
        m_stack->Add( m_intro, 0, wxEXPAND | wxLEFT | wxRIGHT | wxTOP, FromDIP( 12 ) );
        Bind( wxEVT_SIZE, [this]( wxSizeEvent& event ){
            event.Skip();
            if( !m_layingOut )
                Reflow( Remember( nullptr, m_layoutHeight ) );
        } );
        Bind( wxEVT_SYS_COLOUR_CHANGED, [this]( wxSysColourChangedEvent& event ){
            for( auto& turn : m_turns )
                StyleQuestion( turn );
            event.Skip();
        } );
    }

    void SetIntroduction( const wxString& aHeading, const wxString& aBody )
    {
        const bool headingChanged = m_introHeading->Text( aHeading );
        const bool bodyChanged = m_introBody->Text( aBody );
        if( m_intro->IsShown() && ( headingChanged || bodyChanged ) )
            Reflow( Remember() );
    }

    ID Append( const wxString& aRequest, const wxString& aContext )
    {
        if( !m_turns.empty() )
        {
            TURN& previous = m_turns.back();
            previous.speaker->SetLabelText( wxS( "Copperpath · earlier reply" ) );
            ShowActions( previous, 0 );
        }

        m_intro->Hide();
        const ID id = m_turns.size() + 1;
        TURN& turn = m_turns.emplace_back();
        turn.box = new wxPanel( this );
        auto* column = new wxBoxSizer( wxVERTICAL );
        turn.box->SetSizer( column );
        m_stack->Add( turn.box, 0, wxEXPAND | wxLEFT | wxRIGHT | wxTOP, FromDIP( 12 ) );

        // The inset, explicit speaker and quiet native-theme surface identify
        // the user's message independently of colour.
        turn.question = new wxPanel( turn.box );
        auto* question = new wxBoxSizer( wxVERTICAL );
        turn.user = new TEXT( turn.question );
        turn.user->SetFont( GetFont().Smaller().Bold() );
        turn.user->Text( aContext.empty() ? wxS( "You" ) : wxS( "You · " ) + aContext );
        turn.request = new TEXT( turn.question );
        turn.request->Text( aRequest );
        const int inset = FromDIP( 9 );
        question->Add( turn.user, 0, wxEXPAND | wxLEFT | wxRIGHT | wxTOP, inset );
        question->Add( turn.request, 0, wxEXPAND | wxLEFT | wxRIGHT | wxBOTTOM, inset );
        turn.question->SetSizer( question );
        StyleQuestion( turn );
        column->Add( turn.question, 0, wxEXPAND | wxLEFT, FromDIP( 19 ) );

        turn.speaker = new wxStaticText( turn.box, wxID_ANY, wxS( "Copperpath" ) );
        turn.speaker->SetFont( GetFont().Smaller().Bold() );
        column->Add( turn.speaker, 0, wxTOP, FromDIP( 10 ) );
        turn.heading = new TEXT( turn.box );
        turn.heading->SetFont( GetFont().Bold() );
        column->Add( turn.heading, 0, wxEXPAND | wxTOP, FromDIP( 2 ) );
        turn.body = new TEXT( turn.box );
        column->Add( turn.body, 0, wxEXPAND | wxTOP, FromDIP( 3 ) );
        turn.actions = new wxBoxSizer( wxVERTICAL );
        column->Add( turn.actions, 0, wxEXPAND | wxTOP, FromDIP( 5 ) );
        column->Hide( turn.actions );
        turn.disclose = new wxButton( turn.box, wxID_ANY, wxS( "Show findings" ),
                                      wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
        turn.disclose->SetWindowVariant( wxWINDOW_VARIANT_SMALL );
        turn.disclose->Hide();
        column->Add( turn.disclose, 0, wxTOP, FromDIP( 5 ) );
        turn.detail = new TEXT( turn.box );
        turn.detail->Hide();
        column->Add( turn.detail, 0, wxEXPAND | wxTOP, FromDIP( 5 ) );
        turn.disclose->Bind( wxEVT_BUTTON, [this, id]( wxCommandEvent& ){
            TURN& message = m_turns[id - 1];
            const auto position = Remember( message.disclose );
            const bool expand = !message.detail->IsShown();
            message.disclose->SetLabel( expand ? wxS( "Hide findings" ) : wxS( "Show findings" ) );
            message.detail->Show( expand );
            message.box->InvalidateBestSize();
            Reflow( position );
            if( expand )
                Reveal( message.detail, std::min( message.detail->GetSize().y, FromDIP( 64 ) ) );
        } );

        BOOKMARK tail;
        tail.follow = true;  // An explicit Send brings its new turn into view.
        Reflow( tail );
        return id;
    }

    void Reply( ID aId, const wxString& aHeading, const wxString& aBody,
                const wxString& aFindings = {}, ACTION_MASK aActions = 0, bool keepHistory = false )
    {
        if( !aId || aId > m_turns.size() )
            return;

        const auto position = Remember();
        TURN& turn = m_turns[aId - 1];
        if( turn.comparison && !keepHistory ) turn.comparison->Hide();
        turn.heading->Text( aHeading );
        turn.body->Text( aBody );
        // Some reports begin with the exact summary already visible above the disclosure.
        wxString findings = aFindings;
        if( !aBody.empty() )
        {
            if( aFindings == aBody )
                findings.clear();
            else
                aFindings.StartsWith( aBody + wxS( "\n\n" ), &findings );
        }
        turn.detail->Text( findings );
        turn.disclose->Show( !findings.empty() );
        if( findings.empty() )
        {
            turn.detail->Hide();
            turn.disclose->SetLabel( wxS( "Show findings" ) );
        }
        // Superseded turns can keep their own findings but never regain actions.
        ShowActions( turn, aId == m_turns.size() ? aActions : 0 );
        turn.box->InvalidateBestSize();
        Reflow( position );
    }

    // Only text displayed in ordinary conversation crosses to the next editor.
    // Native actions, provider consent and approval tickets are owned by this session.
    nlohmann::json History() const
    {
        auto history = nlohmann::json::array();
        for( const auto& turn : m_turns )
            history.push_back( { { "request", turn.request->Value() }, { "context", turn.user->Value() },
                                 { "title", turn.heading->Value() }, { "body", turn.body->Value() },
                                 { "details", turn.detail->Value() } } );
        return history;
    }

    void RestoreHistory( const nlohmann::json& history, bool fromBoard = false )
    {
        if( !history.is_array() || history.size() > 64 || history.dump().size() > 180 * 1024 )
            throw std::runtime_error( "The earlier conversation exceeds the editor handoff limit." );
        for( const auto& row : history )
            for( const char* key : { "request", "context", "title", "body", "details" } )
                if( !row.at( key ).is_string() )
                    throw std::runtime_error( "The earlier conversation is unreadable." );
        for( const auto& row : history )
        {
            auto text = [&]( const char* key ){ return wxString::FromUTF8( row.at( key ).get<std::string>() ); };
            const auto id = Append( text( "request" ), fromBoard ? wxS( "Earlier PCB" ) : wxS( "Earlier schematic" ) );
            m_turns.back().user->Text( text( "context" ) );
            // Keep findings accessible. An earlier card never regains action buttons.
            wxString title = text( "title" ), body = text( "body" ), details = text( "details" );
            if( title == wxS( "Applied in this editor" ) ) title = wxS( "Change applied" );
            if( !fromBoard && body.Contains( wxS( "Continue to PCB" ) ) )
            {
                // Keep the old instructions available as history, never as a current PCB action.
                details = wxS( "Earlier schematic message\n" ) + body + wxS( "\n" ) + details;
                body = wxS( "Now in the PCB editor. Board changes need a separate review." );
            }
            // A return trip must retain the original speaker, without double labelling.
            wxString subject;
            if( !fromBoard && title.EndsWith( wxS( " · open sheet" ), &subject ) )
                title = subject + wxS( " · earlier check" );
            if( !title.StartsWith( wxS( "PCB · " ) ) && !title.StartsWith( wxS( "Schematic · " ) ) )
                title = ( fromBoard ? wxS( "PCB · " ) : wxS( "Schematic · " ) ) + title;
            Reply( id, title, body, details, 0 );
        }
    }

    // Optional read-only table, built only for a measured comparison. Keep
    // paired rows aligned when one of the labels wraps in a narrow pane.
    void SetComparison( ID aId, const nlohmann::json& columns, bool conclusionLast = false )
    {
        if( !aId || aId != m_turns.size() || !columns.is_array() || columns.size() != 2
            || !columns[0].is_array() || !columns[1].is_array()
            || columns[0].size() != columns[1].size() || columns[0].size() < 2 || columns[0].size() > 10 )
            throw std::runtime_error( "Incomplete comparison." );
        std::vector<wxString> labels;
        for( size_t i = 0; i < columns[0].size(); ++i )
            for( const auto& column : columns )
            {
                const auto& label = column.at( i ).get_ref<const std::string&>();
                if( label.empty() || label.size() > 120 || label.find_first_of( "\r\n" ) != std::string::npos )
                    throw std::runtime_error( "Invalid comparison row." );
                labels.push_back( wxString::FromUTF8( label ) );
            }
        const auto position = Remember();
        TURN& turn = m_turns.back();
        if( !turn.comparison )
        {
            turn.comparison = new wxPanel( turn.box );
            turn.comparison->SetName( wxS( "Fitted and trial values" ) );
            auto* grid = new wxFlexGridSizer( 2, FromDIP( 2 ), FromDIP( 8 ) );
            for( int column : { 0, 1 } ) grid->AddGrowableCol( column, 1 );
            for( size_t i = 0; i < labels.size(); ++i )
            {
                auto* cell = new TEXT( turn.comparison );
                cell->SetFont( i < 2 ? GetFont().Bold() : GetFont().Smaller() );
                cell->SetMinSize( wxSize( 1, 1 ) );
                grid->Add( cell, 0, wxEXPAND );
                turn.cells.push_back( cell );
            }
            auto* panel = new wxBoxSizer( wxVERTICAL );
            panel->Add( grid, 0, wxEXPAND | wxALL, FromDIP( 7 ) );
            turn.comparison->SetSizer( panel );
            // Keep the decision beside its controls when a tall table needs scrolling.
            turn.box->GetSizer()->Insert( conclusionLast ? 3 : 4, turn.comparison, 0, wxEXPAND | wxTOP, FromDIP( 5 ) );
            StyleQuestion( turn );
        }
        if( labels.size() != turn.cells.size() ) throw std::runtime_error( "Changed comparison." );
        for( size_t i = 0; i < labels.size(); ++i ) turn.cells[i]->Text( labels[i] );
        turn.comparison->Show();
        turn.box->InvalidateBestSize();
        Reflow( position );
    }

    void SetApplyLabel( ID aId, const wxString& aLabel )
    {
        if( aId && aId == m_turns.size() )
            m_turns.back().applyLabel = aLabel;
    }

    void MarkEarlierReading( ID aId, const wxString& aHeading = wxS( "Earlier resistor reading" ) )
    {
        if( !aId || aId > m_turns.size() ) return;
        const auto position = Remember();
        auto& turn = m_turns[aId - 1];
        turn.heading->Text( aHeading );
        ShowActions( turn, turn.mask & ~( PREVIEW_RANGE | TRACE_PIN | LOCATE_PIN | CHOOSE_PIN | COMPARE_PAD | OPEN_PAD_SHEET | OPEN_PROJECT_SHEET | PAD_PROPERTIES | REVIEW_PCB_VALUE | APPLY_PCB_VALUE | CANCEL_PCB_VALUE | SHOW_PCB_VALUE ) );
        turn.box->InvalidateBestSize();
        Reflow( position );
    }

    void SetActions( ID aId, ACTION_MASK aActions, const wxString& aHeading = {} )
    {
        if( aId && aId == m_turns.size() && ( m_turns.back().mask != aActions || !aHeading.empty() ) )
        {
            const auto position = Remember();
            auto& turn = m_turns.back();
            if( !aHeading.empty() )
            {
                turn.heading->Text( aHeading );
                turn.box->InvalidateBestSize();
            }
            ShowActions( turn, aActions );
            Reflow( position );
        }
    }

    bool IsLatest( ID id ) const { return id && id == m_turns.size(); }

    bool HasCurrentActions() const { return !m_turns.empty() && m_turns.back().mask != 0; }

    bool HasAction( ID aId, ACTION aAction ) const
    {
        if( !aId || aId != m_turns.size() || !( m_turns.back().mask & aAction ) )
            return false;
        auto* button = ActionButton( aId, aAction );
        return button && button->IsShownOnScreen() && button->IsEnabled();
    }

    void RemoveAction( ID aId, ACTION aAction )
    {
        if( aId && aId == m_turns.size() )
            SetActions( aId, m_turns.back().mask & ~aAction );
    }

    void SetActionTip( ID aId, ACTION aAction, const wxString& aTip )
    {
        if( auto* button = ActionButton( aId, aAction ) ) button->SetToolTip( aTip );
    }

    void SetFindingTarget( ID aId, const wxString& target, ACTION action = LOCATE_FINDING, bool next = false )
    {
        if( action != LOCATE_FINDING && action != SHOW_MODEL_PART && action != SELECT_GAP_PAD
            && action != SELECT_POWER_PAD && action != SELECT_TRIAL_PAD && action != COMPARE_PAD ) return;
        if( auto* button = ActionButton( aId, action ) )
        {
            const auto position = Remember();
            if( action == COMPARE_PAD )
            {
                button->SetLabelText( wxS( "Compare " ) + target );
                button->SetToolTip( wxS( "Select this pad and check its saved schematic pin. No edits." ) );
            }
            else if( action == SELECT_TRIAL_PAD )
            {
                button->SetLabelText( wxS( "Find " ) + target + wxS( " on board" ) );
                button->SetToolTip( wxS( "Select pad 1 of the component you compared. No values will change." ) );
            }
            else if( action == SELECT_POWER_PAD )
            {
                button->SetLabelText( ( next ? wxS( "Next pad · " ) : wxS( "Select " ) ) + target );
                button->SetToolTip( wxS( "Select and zoom to this pad on the checked board." ) );
            }
            else if( action == SELECT_GAP_PAD )
            {
                button->SetLabelText( wxS( "Select " ) + target + wxS( " on F.Cu" ) );
                button->SetToolTip( wxS( "Activate front copper and select " ) + target + wxS( " on the PCB" ) );
            }
            else
            {
                button->SetLabelText( ( next ? wxS( "Next · " ) : wxS( "Show " ) ) + target );
                button->SetToolTip( wxS( "Frame this finding on the PCB and keep the current selection" ) );
            }
            m_turns.back().actionWidth = -1;
            Reflow( position );
        }
    }

    void SetFrequencyChoices( ID id, const std::array<std::string, 2>& labels )
    {
        const auto position = Remember();
        for( const auto action : { FIRST_SAMPLE, SECOND_SAMPLE } )
        {
            if( auto* button = ActionButton( id, action ) )
            {
                button->SetLabelText( wxString::FromUTF8( labels[action == FIRST_SAMPLE ? 0 : 1] ) );
                button->SetToolTip( wxS( "Check this frequency with the same model and limit" ) );
            }
        }
        m_turns.back().actionWidth = -1;
        Reflow( position );
    }

    void SetCloseReading( ID aId, const wxString& label )
    {
        if( auto* button = ActionButton( aId, DISCARD ) )
        {
            const auto position = Remember();
            button->SetLabelText( label );
            button->SetToolTip( wxS( "Close this comparison without changing the board" ) );
            m_turns.back().actionWidth = -1;
            Reflow( position );
        }
    }

    int ChoosePin( ID aId, const std::vector<wxString>& labels )
    {
        if( labels.size() < 2 || labels.size() > 8 || !HasAction( aId, CHOOSE_PIN ) )
            return wxNOT_FOUND;
        auto* button = ActionButton( aId, CHOOSE_PIN );
        wxMenu menu;
        std::vector<int> itemIds;
        for( const auto& label : labels )
            itemIds.push_back( menu.Append( wxID_ANY, label )->GetId() );

        const auto below = button->ClientToScreen( wxPoint( 0, button->GetSize().y ) );
        wxWeakRef<CONVERSATION_VIEW> self( this );
        const int chosen = GetPopupMenuSelectionFromUser( menu, ScreenToClient( below ) );
        if( !self || chosen == wxID_NONE || !HasAction( aId, CHOOSE_PIN ) )
            return wxNOT_FOUND;
        const auto found = std::find( itemIds.begin(), itemIds.end(), chosen );
        return found == itemIds.end() ? wxNOT_FOUND : static_cast<int>( found - itemIds.begin() );
    }

    bool FocusActions()
    {
        const ID id = m_turns.size();
        const auto buttons = ReplyButtons( id );
        if( buttons.empty() )
            return false;

        auto* first = buttons.front();
        Reveal( first, first->GetSize().y );
        first->SetFocusFromKbd();
        if( wxWindow::FindFocus() == first )
            return true;

        // Cocoa can omit push buttons from the keyboard focus chain. A native
        // menu is keyboard accessible under that preference and only appears on F6.
        wxMenu menu;
        for( auto* button : buttons )
            menu.Append( button->GetId(), button->GetLabel() );
        const wxPoint below = first->ClientToScreen( wxPoint( 0, first->GetSize().y ) );
        wxWeakRef<CONVERSATION_VIEW> self( this );
        const int chosen = GetPopupMenuSelectionFromUser( menu, ScreenToClient( below ) );
        if( !self )
            return true;
        if( chosen == wxID_NONE )
            return false; // The editor's F6 cycle returns to the canvas after Escape.

        // The native menu pumps events. Resolve the turn and the clicked button
        // again; a changed board, reply or disclosure may have retired the choice.
        for( auto* button : ReplyButtons( id ) )
        {
            if( button->GetId() == chosen && button->GetLabel() == menu.GetLabel( chosen ) )
            {
                wxCommandEvent click( wxEVT_BUTTON, chosen );
                click.SetEventObject( button );
                button->HandleWindowEvent( click );
                break;
            }
        }
        return true;
    }

    // Cocoa's wxTextCtrl line count misses soft wraps. Measure with the same
    // font and word breaks as the thread, without rewriting the editable text.
    static int DraftRows( wxWindow& aField, const wxString& aValue, int aWidth )
    {
        constexpr int maxRows = 4;
        const int usable = aWidth - aField.FromDIP( 16 );
        if( aValue.empty() || usable < aField.FromDIP( 12 ) )
            return 1;
        // Bound layout work on paste. Longer drafts keep native scrolling.
        if( aValue.size() > 512 )
            return maxRows;
        wxClientDC dc( &aField );
        dc.SetFont( aField.GetFont() );
        return std::min( maxRows, 1 + int( TEXT::Wrapped( dc, usable, aValue ).Freq( '\n' ) ) );
    }

private:
    // Keep the original string for every reflow. Wrapped native labels remain
    // readable by accessibility clients, including long unbroken KiCad IDs.
    class TEXT : public wxStaticText
    {
    public:
        explicit TEXT( wxWindow* aParent ) :
                wxStaticText( aParent, wxID_ANY, wxEmptyString, wxDefaultPosition, wxDefaultSize,
                              wxST_NO_AUTORESIZE )
        {}

        std::string Value() const { return m_value.ToStdString( wxConvUTF8 ); }

        bool Text( const wxString& aValue )
        {
            if( aValue == m_value )
                return false;
            m_value = aValue;
            m_width = -1;
            return true;
        }

        void Rewrap()
        {
            const int allocated = GetClientSize().x;
            if( allocated < FromDIP( 12 ) || m_width == allocated )
                return;
            m_width = allocated;
            wxClientDC dc( this );
            dc.SetFont( GetFont() );
            // NSTextField reserves space at both sides of its native text cell.
            const int usable = allocated - FromDIP( 8 );
            wxString display = Wrapped( dc, usable, m_value );
            SetLabelText( display );
            wxSize native = DoGetBestSize();
            if( native.x > allocated )
            {
                // Native glyphs and Core Graphics' measured advances can differ.
                display = Wrapped( dc, std::max( 1, usable - ( native.x - allocated ) ), m_value );
                SetLabelText( display );
                native = DoGetBestSize();
            }
            const int height = std::max( dc.GetMultiLineTextExtent( display ).y, native.y );
            SetMinSize( wxSize( 1, display.empty() ? 0 : height + FromDIP( 2 ) ) );
        }

        static wxString Wrapped( wxDC& aDC, int aWidth, const wxString& aValue )
        {
            wxString display;
            const auto lines = wxSplit( aValue, '\n', '\0' );
            for( size_t n = 0; n < lines.size(); ++n )
            {
                if( n )
                    display += '\n';
                const wxString& line = lines[n];
                wxArrayInt extents;
                if( line.empty() || !aDC.GetPartialTextExtents( line, extents ) || extents.size() != line.size() )
                {
                    display += line;
                    continue;
                }
                size_t start = 0;
                while( start < line.size() )
                {
                    const int base = start ? extents[start - 1] : 0;
                    size_t end = start + 1;
                    while( end < line.size() && extents[end] - base <= aWidth )
                        ++end;
                    if( end < line.size() && line[end] != ' ' )
                    {
                        size_t word = end;
                        while( word > start && line[word - 1] != ' ' )
                            --word;
                        if( word > start + 1 )
                            end = word - 1;
                    }
                    display += line.Mid( start, end - start );
                    start = end;
                    if( start < line.size() && line[start] == ' ' )
                        ++start;
                    if( start < line.size() )
                        display += '\n';
                }
            }
            return display;
        }

    private:
        wxString m_value;
        int      m_width = -1;
    };

    inline static constexpr std::array<ACTION, 58> ACTIONS{
        CHECK_WIDTH_FIT, REVIEW_PULLUPS, RECHECK_CHOICE, DRAFT_COMPARISON,
        APPLY, FIRST_SAMPLE, SECOND_SAMPLE, TRY_TOLERANCES, FIND_FIT, DRAFT_ON_SHEET, PREVIEW_RANGE, SAVE_ROUTE_COPY, ROUTE_BOTH, ROUTE_FRONT, ROUTE_BACK, RETRY_CIRCUIT, REVIEW_LIMITS, ROUTE_OPTIONS, PLACE_OPTIONS, REVIEW_LINKS, REVIEW_OUTPUTS, ADJUST_PULLUPS, REVISE, WORKING_COPY, DISCARD, SHOW_COPY, SAVE, VERIFY, CONSENT, REVEAL, READ_NET, RECHECK_INDICATOR, LOCATE_PIN, CHOOSE_PIN, CONTINUE_PCB, NEXT_LAYOUT, ROUTE_PLACED, SAVE_OUTPUTS, LOCATE_FINDING, SHOW_MODEL_PART, SELECT_FINDING_REFERENCE, SELECT_GAP_PAD, OPEN_GERBVIEW, COMPARE_PAD, OPEN_PAD_SHEET, PAD_PROPERTIES, OPEN_POWER_SYMBOL, CHECK_CURRENT_PCB, OPEN_PROJECT_SHEET, SHOW_PCB_VALUE, REVIEW_PCB_VALUE, APPLY_PCB_VALUE, CANCEL_PCB_VALUE, PREVIEW_MARKING, SELECT_POWER_PAD, TRACE_PIN, SELECT_TRIAL_PAD, PIN_LAYOUT };
    inline static constexpr std::array<const char*, ACTIONS.size()> LABELS{
        "Check fit in KiCad", "Check pull-ups…", "Check selected part", "Compare suggestion…",
        "Apply move", "First frequency", "Second frequency", "Compare tolerances", "Find a fit", "Switch to sheet…", "Preview value", "Save routed copy…", "Show both", "Inspect front", "Inspect back", "Check circuit locally", "Review my limits…", "Auto-route…", "Auto-place…", "Review footprints", "Review outputs", "Adjust inputs…", "Edit request", "Save working copy…", "Discard", "Show in Finder", "Save project copy…",
        "Verify after Undo or Redo", "Review request…", "Show working folder", "Inspect selected net", "Preview circuit again",
        "Show on schematic", "Show a pin…", "Continue to PCB", "Next layout", "Preview remaining routes", "Save reviewed files…", "Show finding on board", "Show component", "Select reference text", "Select start pad on F.Cu", "View Gerbers and drills", "Compare with schematic", "Show on saved schematic", "Footprint Properties…", "Show power symbol…", "Check current PCB", "Open saved schematic", "Show value on board", "Review PCB value…", "Apply PCB value…", "Cancel value change", "Preview marking position", "Select supply pad", "Trace a pin…", "Locate part", "Pin layout" };

    struct TURN
    {
        wxPanel*                 box = nullptr;
        wxPanel*                 question = nullptr;
        TEXT*                    user = nullptr;
        TEXT*                    request = nullptr;
        wxStaticText*            speaker = nullptr;
        TEXT*                    heading = nullptr;
        TEXT*                    body = nullptr;
        wxPanel*                 comparison = nullptr;
        std::vector<TEXT*>       cells;
        TEXT*                    detail = nullptr;
        wxButton*                disclose = nullptr;
        wxBoxSizer*              actions = nullptr;
        wxString                 applyLabel;
        std::array<wxButton*, ACTIONS.size()> buttons{};
        ACTION_MASK              mask = 0;
        int                      actionWidth = -1;
    };

    struct BOOKMARK
    {
        wxWindow* anchor = nullptr;
        int       clientY = 0;
        int       scroll = 0;
        bool      follow = false;
    };

    wxButton* ActionButton( ID aId, ACTION aAction ) const
    {
        if( aId && aId == m_turns.size() )
            for( size_t i = 0; i < ACTIONS.size(); ++i )
                if( ACTIONS[i] == aAction ) return m_turns.back().buttons[i];
        return nullptr;
    }

    std::vector<wxButton*> ReplyButtons( ID aId ) const
    {
        std::vector<wxButton*> buttons;
        if( !aId || aId != m_turns.size() )
            return buttons;
        const auto& turn = m_turns.back();
        for( size_t i = 0; i < ACTIONS.size(); ++i )
            if( HasAction( aId, ACTIONS[i] ) )
                buttons.push_back( turn.buttons[i] );
        if( turn.disclose->IsShownOnScreen() && turn.disclose->IsEnabled() )
            buttons.push_back( turn.disclose );
        return buttons;
    }

    void StyleQuestion( TURN& aTurn )
    {
        const auto surface = GetBackgroundColour();
        const auto background = surface.IsOk() ? surface : wxSystemSettings::GetColour( wxSYS_COLOUR_WINDOW );
        const auto accent = wxSystemSettings::GetColour( wxSYS_COLOUR_HIGHLIGHT );
        const auto tint = []( int base, int colour ){ return ( base * 7 + colour ) / 8; };
        aTurn.question->SetBackgroundColour( wxColour( tint( background.Red(), accent.Red() ),
                    tint( background.Green(), accent.Green() ), tint( background.Blue(), accent.Blue() ) ) );
        if( aTurn.comparison ) aTurn.comparison->SetBackgroundColour( aTurn.question->GetBackgroundColour() );
    }

    void ShowActions( TURN& aTurn, ACTION_MASK aMask )
    {
        if( aTurn.mask == aMask )
            return;
        // Keep the reversible input editor next to the heading. A long
        // inherited warning can fill the remaining height of a laptop pane.
        // Never put a design-changing action above its review.
        if( ( aTurn.mask == ADJUST_PULLUPS ) != ( aMask == ADJUST_PULLUPS )
            && !aTurn.comparison )
        {
            wxSizer* column = aTurn.box->GetSizer();
            if( column->Detach( aTurn.actions ) )
                column->Insert( aMask == ADJUST_PULLUPS ? 3 : 4, aTurn.actions,
                                0, wxEXPAND | wxTOP, FromDIP( 5 ) );
        }
        aTurn.mask = aMask;
        aTurn.actionWidth = -1;
        const ID id = m_turns.size();
        wxButton* previous = nullptr;
        for( size_t i = 0; i < ACTIONS.size(); ++i )
        {
            const ACTION action = ACTIONS[i];
            if( ( aMask & action ) && !aTurn.buttons[i] )
            {
                const wxString label = action == APPLY && !aTurn.applyLabel.empty()
                        ? aTurn.applyLabel : wxString::FromUTF8( LABELS[i] );
                auto* button = new wxButton( aTurn.box, wxID_ANY, label,
                                             wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
                aTurn.buttons[i] = button;
                if( action == APPLY || action == SAVE_ROUTE_COPY )
                    button->SetFont( GetFont().Bold() );
                button->Bind( wxEVT_BUTTON, [this, id, action]( wxCommandEvent& ){
                    if( HasAction( id, action ) )
                        m_handler( id, action );
                } );
            }
            if( aTurn.buttons[i] )
            {
                aTurn.buttons[i]->Enable( ( aMask & action ) != 0 );
                aTurn.buttons[i]->Show( ( aMask & action ) != 0 );
                if( aMask & action )
                {
                    if( previous )
                        aTurn.buttons[i]->MoveAfterInTabOrder( previous );
                    previous = aTurn.buttons[i];
                }
            }
        }
        if( previous )
            aTurn.disclose->MoveAfterInTabOrder( previous );
        aTurn.box->InvalidateBestSize();
    }

    void WrapActions( TURN& aTurn, int aWidth )
    {
        if( aTurn.actionWidth == aWidth )
            return;
        aTurn.actionWidth = aWidth;
        aTurn.actions->Clear( false );
        wxBoxSizer* row = nullptr;
        int used = 0;
        const int gap = FromDIP( 5 );
        for( size_t i = 0; i < ACTIONS.size(); ++i )
        {
            if( !( aTurn.mask & ACTIONS[i] ) )
                continue;
            auto* button = aTurn.buttons[i];
            const int size = button->GetBestSize().x;
            if( !row || used + gap + size > aWidth )
            {
                row = new wxBoxSizer( wxHORIZONTAL );
                aTurn.actions->Add( row, 0, wxTOP, used ? gap : 0 );
                used = 0;
            }
            row->Add( button, 0, wxLEFT, used ? gap : 0 );
            used += size + ( used ? gap : 0 );
        }
        aTurn.box->GetSizer()->Show( aTurn.actions, aTurn.mask != 0 );
    }

    int Offset( wxWindow* aChild ) const
    {
        return ScreenToClient( aChild->ClientToScreen( wxPoint( 0, 0 ) ) ).y;
    }

    void Reveal( wxWindow* aChild, int aHeight )
    {
        const int y = Offset( aChild );
        const int delta = y < 0 ? y : std::max( 0, y + aHeight - GetClientSize().y );
        if( delta )
        {
            const int unit = FromDIP( 8 );
            const int scroll = ( delta < 0 ? delta - unit + 1 : delta + unit - 1 ) / unit;
            Scroll( -1, std::max( 0, GetViewStart().y + scroll ) );
        }
    }

    BOOKMARK Remember( wxWindow* aAnchor = nullptr, int aPriorHeight = 0 ) const
    {
        BOOKMARK saved;
        saved.scroll = GetViewStart().y;
        const int unit = FromDIP( 8 );
        // A smaller viewport can make a reader at the end appear to have scrolled up.
        const int height = aPriorHeight > 0 ? aPriorHeight : GetClientSize().y;
        saved.follow = !aAnchor && saved.scroll * unit + height + unit >= GetVirtualSize().y;
        saved.anchor = aAnchor;
        if( !aAnchor && !saved.follow )
            for( const auto& turn : m_turns )
                if( Offset( turn.box ) + turn.box->GetSize().y > 0 )
                {
                    saved.anchor = turn.box;
                    break;
                }
        if( saved.anchor )
            saved.clientY = Offset( saved.anchor );
        return saved;
    }

    void Reflow( const BOOKMARK& aPosition )
    {
        if( m_layingOut || !m_stack )
            return;
        m_layingOut = true;
        const int unit = FromDIP( 8 );
        // A scrollbar can appear after remeasurement. Account for its actual
        // width on systems using space-consuming rather than overlay bars.
        for( int pass = 0; pass < 2; ++pass )
        {
            const wxSize client = GetClientSize();
            // Allocate child widths first, including the actual scrollbar and
            // nested question margins, then measure each native label in place.
            Layout();
            if( m_intro->IsShown() )
            {
                m_introHeading->Rewrap();
                m_introBody->Rewrap();
                m_intro->InvalidateBestSize();
            }
            for( auto& turn : m_turns )
            {
                turn.user->Rewrap();
                turn.request->Rewrap();
                turn.heading->Rewrap();
                turn.body->Rewrap();
                if( turn.comparison && turn.comparison->IsShown() )
                {
                    turn.comparison->Layout();
                    for( auto* cell : turn.cells ) cell->Rewrap();
                    turn.comparison->InvalidateBestSize();
                }
                if( turn.detail->IsShown() )
                    turn.detail->Rewrap();
                WrapActions( turn, turn.box->GetClientSize().x );
                turn.question->InvalidateBestSize();
                turn.box->InvalidateBestSize();
            }
            SetVirtualSize( std::max( 1, client.x ), std::max( client.y, m_stack->GetMinSize().y + FromDIP( 10 ) ) );
            Layout();
            if( GetClientSize().x == client.x )
                break;
        }
        const int last = std::max( 0, ( GetVirtualSize().y - GetClientSize().y + unit - 1 ) / unit );
        int target = aPosition.scroll;
        if( aPosition.follow )
        {
            target = last;
            // Start a long answer at its question-specific heading. Warnings
            // can wrap to several lines on a laptop. Keep them in full below
            // the answer rather than scrolling the result off the top.
            if( last > 0 && !m_turns.empty() )
            {
                const auto& turn = m_turns.back();
                const int top = GetViewStart().y * unit + Offset( turn.heading );
                if( !turn.heading->Value().empty() && !turn.detail->IsShown()
                    && !( turn.comparison && turn.comparison->IsShown() ) )
                    target = std::min( last, top / unit );
                else if( top >= ( last - 1 ) * unit && top < last * unit )
                    --target;
            }
        }
        else if( aPosition.anchor )
            target = GetViewStart().y + ( Offset( aPosition.anchor ) - aPosition.clientY ) / unit;
        Scroll( -1, std::clamp( target, 0, last ) );
        m_layoutHeight = GetClientSize().y;
        m_layingOut = false;
    }

    HANDLER           m_handler;
    wxBoxSizer*       m_stack = nullptr;
    wxPanel*          m_intro = nullptr;
    TEXT*             m_introHeading = nullptr;
    TEXT*             m_introBody = nullptr;
    std::vector<TURN> m_turns;
    bool              m_layingOut = false;
    int               m_layoutHeight = 0;
};
}
