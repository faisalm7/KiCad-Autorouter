// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <wx/aui/framemanager.h>
#include <wx/menu.h>
#include <wx/utils.h>

namespace COPPERPATH_NATIVE
{
// A saved "CopperpathNative" perspective describes the earlier left-hand pane.
// Give the new conversation its own entry while wxAUI restores every other pane normally.
inline const wxString PANE_NAME = wxS( "CopperpathConversation" );

inline void ShowNewConversation( wxAuiManager& aManager, const wxString& aSavedPerspective )
{
    auto& pane = aManager.GetPane( PANE_NAME );
    if( pane.IsOk() && !aSavedPerspective.Contains( wxS( "|name=" ) + PANE_NAME + wxS( ";" ) ) )
        pane.Show(); // wx 3.2 hides panes missing from a restored perspective.
}

inline void RememberVisibleWidth( wxAuiPaneInfo& aPane )
{
    // wx drops the dock's sash width when its last visible pane closes.
    if( aPane.name == PANE_NAME && aPane.IsDocked() && aPane.IsShown() )
        aPane.best_size.x = aPane.window->GetSize().x;
}

inline void AddConversationMenu( wxMenu& aMenu, wxAuiManager& aManager )
{
    if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), nullptr ) )
        return;

    auto* item = aMenu.AppendCheckItem( wxID_ANY, wxS( "Copperpath" ),
                                        wxS( "Show or hide the Copperpath conversation" ) );
    aMenu.Bind( wxEVT_MENU_OPEN, [&aManager, item]( wxMenuEvent& event )
    {
        auto& pane = aManager.GetPane( PANE_NAME );
        item->Enable( pane.IsOk() );
        item->Check( pane.IsOk() && pane.IsShown() );
        event.Skip();
    } );
    aMenu.Bind( wxEVT_MENU, [&aManager]( wxCommandEvent& )
    {
        auto& pane = aManager.GetPane( PANE_NAME );
        if( !pane.IsOk() )
            return;
        const bool show = !pane.IsShown();
        if( !show )
            RememberVisibleWidth( pane );
        pane.Show( show );
        aManager.Update();
        if( show )
            pane.window->SetFocus();
    }, item->GetId() );
}
}
