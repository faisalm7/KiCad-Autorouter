// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <functional>
#include <memory>
#include <optional>
#include <utility>

#include "copperpath_pcb_move_review.h"

#include <view/view.h>
#include <view/view_overlay.h>
#include <wx/aui/aui.h>
#include <wx/button.h>
#include <wx/panel.h>
#include <wx/scrolwin.h>
#include <wx/sizer.h>
#include <wx/stattext.h>
#include <wx/textctrl.h>
#include <wx/timer.h>
#include <wx/utils.h>

namespace COPPERPATH_NATIVE
{
inline const wxString PANE_NAME = wxS( "CopperpathNative" );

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

    bool SameTarget( const SELECTION_FACTS& aOther ) const
    {
        return document == aOther.document && identity == aOther.identity && label == aOther.label
               && sheet == aOther.sheet && anchor == aOther.anchor
               && bounds.GetOrigin() == aOther.bounds.GetOrigin()
               && bounds.GetSize() == aOther.bounds.GetSize();
    }
};

class EDITOR_PANE : public wxScrolledWindow
{
public:
    // The open document remains identifiable when the canvas selection is empty.
    using READ = std::function<std::optional<SELECTION_FACTS>( wxString& )>;
    using VIEW = std::function<KIGFX::VIEW*()>;

    EDITOR_PANE( wxWindow& aParent, wxWindow& aCanvas, wxString aDocument, READ aRead, VIEW aView,
                 PCB_MOVE_REVIEW::CAPTURE aCapture, PCB_MOVE_REVIEW::APPLY aApply,
                 const wxString& aFieldCommand, bool aInspectOtherBoards,
                 std::function<void()> aSaveCopy ) :
            wxScrolledWindow( &aParent, wxID_ANY, wxDefaultPosition, wxDefaultSize, wxVSCROLL | wxTAB_TRAVERSAL ),
            m_canvas( aCanvas ),
            m_document( std::move( aDocument ) ),
            m_read( std::move( aRead ) ),
            m_view( std::move( aView ) ),
            m_timer( this )
    {
        wxBoxSizer* layout = new wxBoxSizer( wxVERTICAL );
        int pad = FromDIP( 10 );
        SetScrollRate( 0, FromDIP( 12 ) );
        m_project = new wxStaticText( this, wxID_ANY, wxFileName( m_document ).GetName() );
        m_project->SetFont( m_project->GetFont().Bold().Larger() );
        layout->Add( m_project, 0, wxLEFT | wxRIGHT | wxTOP, pad );
        if( aInspectOtherBoards )
        {
            m_inspection = new wxStaticText( this, wxID_ANY, wxS( "Live PCB · inspection only" ) );
            layout->Add( m_inspection, 0, wxLEFT | wxRIGHT | wxTOP, pad );
            m_inspection->Hide();
        }
        m_selection = new wxStaticText( this, wxID_ANY, wxS( "Select one item on the canvas." ) );
        m_position = new wxStaticText( this, wxID_ANY, wxEmptyString );
        m_locate = new wxButton( this, wxID_ANY, wxS( "Show selection" ) );
        layout->Add( m_selection, 0, wxLEFT | wxRIGHT | wxTOP, pad );
        layout->Add( m_position, 0, wxLEFT | wxRIGHT | wxTOP, pad );
        if( m_inspection )
        {
            m_assignments = new wxTextCtrl( this, wxID_ANY, wxEmptyString, wxDefaultPosition,
                    wxSize( -1, FromDIP( 184 ) ), wxTE_MULTILINE | wxTE_READONLY );
            m_assignments->SetName( wxS( "Assigned nets on the open board" ) );
            layout->Add( m_assignments, 0, wxEXPAND | wxLEFT | wxRIGHT | wxTOP, pad );
            m_assignments->Hide();
        }
        layout->Add( m_locate, 0, wxALL, pad );
        if( aCapture )
        {
            m_move = new PCB_MOVE_REVIEW( *this, std::move( aCapture ),
                    [this]( const MOVE* aMove ){ return ShowMove( aMove ); }, std::move( aApply ),
                    aFieldCommand, std::move( aSaveCopy ) );
            layout->Add( m_move, 0, wxEXPAND | wxLEFT | wxRIGHT | wxBOTTOM, pad );
        }
        else
        {
            layout->Add( new wxStaticText( this, wxID_ANY, wxS( "Native inspection · read only" ) ),
                         0, wxLEFT | wxRIGHT | wxBOTTOM, pad );
        }
        SetSizer( layout );
        m_locate->Disable();

        m_locate->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ Locate(); } );
        Bind( wxEVT_TIMER, [this]( wxTimerEvent& ){ ReadSelection(); }, m_timer.GetId() );
        m_timer.Start( 250 );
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
        if( m_move )
            m_move->RulesChanged();
    }

    void DocumentChanging()
    {
        if( m_move )
            m_move->DocumentChanging();
        ClearHighlight();
        m_current.reset();
        m_lastDocument.reset();
        m_locate->Disable();
        if( m_move )
            m_move->Disable();
        if( m_assignments )
        {
            m_assignments->Clear();
            m_assignments->Hide();
            m_inspection->Hide();
        }
        m_selection->SetLabelText( wxS( "Select an item on the canvas." ) );
        m_position->SetLabelText( wxEmptyString );
        Layout();
    }

    bool CanClose()
    {
        return !m_move || m_move->CanClose();
    }

private:
    void ClearHighlight()
    {
        if( m_overlay )
        {
            m_overlay.reset();
            if( !m_proposal )
                m_highlightView = nullptr;
            m_canvas.Refresh();
            m_locate->SetLabel( wxS( "Show selection" ) );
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
            m_project->SetLabelText( document.IsEmpty() ? wxS( "No open design" ) : wxFileName( document ).GetName() );
            if( m_move )
            {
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
        m_current = std::move( current );
        m_locate->Enable( m_current.has_value() );

        if( m_current )
        {
            m_selection->SetLabelText( m_current->label );
            m_position->SetLabelText( wxString::Format( wxS( "X %s mm   Y %s mm" ),
                Millimetres( m_current->anchor.x, m_current->unitsPerMillimetre ),
                Millimetres( m_current->anchor.y, m_current->unitsPerMillimetre ) ) );
        }
        else
        {
            m_selection->SetLabel( inspect ? wxS( "Select a footprint, pad, trace or via." )
                                           : wxS( "Select an item on the canvas." ) );
            m_position->SetLabel( wxEmptyString );
        }

        if( m_assignments )
        {
            m_assignments->ChangeValue( inspect && m_current ? m_current->assignments : wxString() );
            m_assignments->Show( inspect && m_current.has_value() );
        }
        Layout();
    }

    void Locate()
    {
        ReadSelection();

        if( m_overlay )
        {
            ClearHighlight();
            return;
        }

        KIGFX::VIEW* view = m_view();

        if( !m_current || !view )
            return;

        m_overlay = DrawOutline( *view, m_current->bounds, KIGFX::COLOR4D( 0.1, 0.7, 0.9, 1.0 ) );
        m_locate->SetLabel( wxS( "Clear highlight" ) );
    }

    std::shared_ptr<KIGFX::VIEW_OVERLAY> DrawOutline( KIGFX::VIEW& aView, BOX2I aBounds,
                                                     const KIGFX::COLOR4D& aColour,
                                                     const MOVE* aMove = nullptr )
    {
        const double units = m_current->unitsPerMillimetre;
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
            m_proposal = DrawOutline( *view, moved, KIGFX::COLOR4D( 1.0, 0.66, 0.18, 1.0 ), aMove );
            return true;
        }

        return false;
    }

    wxWindow&                      m_canvas;
    wxString                       m_document;
    READ                           m_read;
    VIEW                           m_view;
    wxTimer                        m_timer;
    wxStaticText*                  m_selection;
    wxStaticText*                  m_project;
    wxStaticText*                  m_position;
    wxButton*                      m_locate;
    PCB_MOVE_REVIEW*               m_move = nullptr;
    std::optional<wxString>        m_lastDocument;
    wxStaticText*                  m_inspection = nullptr;
    wxTextCtrl*                    m_assignments = nullptr;
    std::optional<SELECTION_FACTS> m_current;
    std::shared_ptr<KIGFX::VIEW_OVERLAY> m_overlay;
    std::shared_ptr<KIGFX::VIEW_OVERLAY> m_proposal;
    KIGFX::VIEW*                   m_highlightView = nullptr;
};

inline void Attach( wxWindow& aParent, wxAuiManager& aManager, wxWindow& aCanvas,
                    EDITOR_PANE::READ aRead, EDITOR_PANE::VIEW aView,
                    PCB_MOVE_REVIEW::CAPTURE aCapture = {}, PCB_MOVE_REVIEW::APPLY aApply = {},
                    const wxString& aFieldCommand = wxEmptyString, bool aInspectOtherBoards = false,
                    std::function<void()> aSaveCopy = {} )
{
    wxString document;

    if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &document ) || document.IsEmpty()
        || aManager.GetManagedWindow() != &aParent || aManager.GetPane( PANE_NAME ).IsOk() )
        return;

    auto* panel = new EDITOR_PANE( aParent, aCanvas, document, std::move( aRead ), std::move( aView ),
                                  std::move( aCapture ), std::move( aApply ), aFieldCommand,
                                  aInspectOtherBoards, std::move( aSaveCopy ) );
    wxAuiPaneInfo info;
    info.Name( PANE_NAME ).Caption( wxS( "Copperpath" ) ).Left().Layer( 1 )
        .MinSize( aParent.FromDIP( wxSize( 230, 128 ) ) )
        .BestSize( aParent.FromDIP( wxSize( 270, 200 ) ) )
        .Floatable( false ).CloseButton( false );

    if( !aManager.AddPane( panel, info ) )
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
