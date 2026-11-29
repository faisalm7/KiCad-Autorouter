// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_native_pane.h"

#include <algorithm>
#include <memory>

#include <board.h>
#include <board_commit.h>
#include <footprint.h>
#include <kicad_clipboard.h>
#include <pad.h>
#include <pcb_edit_frame.h>
#include <pcb_track.h>
#include <pcb_io/kicad_sexpr/pcb_io_kicad_sexpr.h>
#include <project.h>
#include <string_utils.h>
#include <tool/tool_manager.h>
#include <tools/pcb_selection_tool.h>

namespace COPPERPATH_NATIVE
{
inline wxString PcbLabel( const wxString& aText )
{
    // One readable row per pad, even when project text includes whitespace.
    wxString label = UnescapeString( aText.Left( 256 ) );
    label.Replace( wxS( "\n" ), wxS( " " ) );
    label.Replace( wxS( "\r" ), wxS( " " ) );
    label.Replace( wxS( "\t" ), wxS( " " ) );
    if( aText.Length() > 256 )
        label += wxS( "…" );
    return label;
}

inline wxString PcbAssignedNet( const BOARD& aBoard, const BOARD_CONNECTED_ITEM& aItem )
{
    const int code = aItem.GetNetCode();
    if( !aItem.GetNet() || code < 0 || aBoard.FindNet( code ) != aItem.GetNet() )
        return wxS( "Assignment unavailable" );
    if( code == 0 )
        return wxS( "No net assigned" );
    return aItem.GetNetname().IsEmpty() ? wxString( wxS( "Assignment unavailable" ) )
                                         : PcbLabel( aItem.GetNetname() );
}

inline wxString PcbPadAssignment( const BOARD& aBoard, const PAD& aPad )
{
    const wxString number = aPad.GetNumber().IsEmpty() ? wxString( wxS( "Unnumbered pad" ) )
                                                       : wxS( "Pad " ) + PcbLabel( aPad.GetNumber() );
    return number + wxS( "   " ) + PcbAssignedNet( aBoard, aPad );
}

inline std::optional<SELECTION_FACTS> ReadPcbSelection( PCB_EDIT_FRAME& aFrame,
        const wxString& aPreparedDocument, wxString& aDocument )
{
    BOARD* board = aFrame.GetBoard();
    aDocument = board ? aFrame.Prj().AbsolutePath( board->GetFileName() ) : wxString();
    auto* tools = aFrame.GetToolManager();
    auto* selector = tools ? tools->GetTool<PCB_SELECTION_TOOL>() : nullptr;
    if( !board || !selector || selector->GetSelection().Size() != 1 || selector->GetSelection().IsHover() )
        return std::nullopt;

    auto* item = dynamic_cast<BOARD_ITEM*>( *selector->GetSelection().begin() );
    if( !item || item->GetBoard() != board || board->GetCachedItemById( item->m_Uuid ) != item )
        return std::nullopt;

    const bool inspect = !aDocument.IsEmpty() && aDocument != aPreparedDocument;
    wxString label, assignments;
    if( auto* footprint = dynamic_cast<FOOTPRINT*>( item ) )
    {
        label = wxS( "Footprint " ) + PcbLabel( footprint->GetReference() );
        if( inspect )
        {
            const auto& pads = footprint->Pads();
            constexpr size_t limit = 12;
            assignments = wxString::Format( wxS( "Assigned nets · %zu pads" ), pads.size() );
            for( size_t i = 0; i < std::min( limit, pads.size() ); ++i )
                assignments += wxS( "\n" ) + PcbPadAssignment( *board, *pads[i] );
            if( pads.size() > limit )
                assignments += wxS( "\nShowing the first 12. Select a pad to inspect it." );
        }
    }
    else if( auto* pad = dynamic_cast<PAD*>( item ); inspect && pad && pad->GetParentFootprint() )
    {
        label = PcbLabel( pad->GetParentFootprint()->GetReference() ) + wxS( " · selected pad" );
        assignments = wxS( "Assigned net\n" ) + PcbPadAssignment( *board, *pad );
    }
    else if( auto* trace = dynamic_cast<PCB_TRACK*>( item ); inspect && trace )
    {
        label = trace->Type() == PCB_VIA_T ? wxS( "Via" ) : wxS( "Copper trace" );
        assignments = wxS( "Assigned net\n" ) + PcbAssignedNet( *board, *trace );
    }
    else
        return std::nullopt;

    return SELECTION_FACTS{ aDocument, item->m_Uuid.AsString(), label, wxEmptyString,
            item->GetPosition(), item->GetBoundingBox(), pcbIUScale.IU_PER_MM, assignments };
}

inline std::string SerializePcb( BOARD& aBoard )
{
    std::string content;
    CLIPBOARD_IO serializer;
    serializer.SetWriter( [&]( const wxString& aContents )
    {
        auto utf8 = aContents.ToUTF8();

        if( utf8.data() )
            content.assign( utf8.data(), utf8.length() );
    } );
    serializer.SaveBoard( wxEmptyString, &aBoard, nullptr );
    return content;
}

inline bool FootprintIndexMatches( const BOARD& aBoard, const FOOTPRINT& aFootprint )
{
    bool exact = aBoard.GetCachedItemById( aFootprint.m_Uuid ) == &aFootprint;
    aFootprint.RunOnChildren( [&]( BOARD_ITEM* aChild ){
        exact &= aBoard.GetCachedItemById( aChild->m_Uuid ) == aChild;
    }, RECURSE_MODE::RECURSE );
    return exact;
}

// KiCad 10.0.8's undo clone gives mandatory fields fresh IDs and omits unit metadata.
// Child clones can also displace live children in the board's UUID index.
inline std::unique_ptr<EDA_ITEM> ExactPcbUndoImage( BOARD& aBoard, FOOTPRINT& aFootprint )
{
    std::unique_ptr<EDA_ITEM> owner;
    try
    {
        owner.reset( BOARD_COMMIT::MakeImage( &aFootprint ) );
    }
    catch( ... )
    {
        aBoard.CacheChildrenById( &aFootprint );
        throw;
    }
    aBoard.CacheChildrenById( &aFootprint );
    auto* image = dynamic_cast<FOOTPRINT*>( owner.get() );
    if( !image || !FootprintIndexMatches( aBoard, aFootprint ) )
        return nullptr;

    bool detached = !image->IsIndexedInBoard();
    image->RunOnChildren( [&]( BOARD_ITEM* aChild ){ detached &= !aChild->IsIndexedInBoard(); },
                          RECURSE_MODE::RECURSE );
    if( !detached )
        return nullptr;

    const FOOTPRINT& original = aFootprint;
    for( PCB_FIELD* field : image->GetFields() )
    {
        if( field->IsMandatory() )
        {
            const PCB_FIELD* source = original.GetField( field->GetId() );
            if( !source )
                return nullptr;
            field->SetUuid( source->m_Uuid );
        }
    }
    image->SetUnitInfo( original.GetUnitInfo() );

    CLIPBOARD_IO writer;
    STRING_FORMATTER output;
    writer.SetBoard( &aBoard );
    writer.SetOutputFormatter( &output );
    writer.Format( &original );
    const std::string before = output.GetString();
    output.Clear();
    writer.Format( image );
    if( before.empty() || before != output.GetString() )
        return nullptr;

    return owner;
}

inline std::optional<PCB_CAPTURE> CapturePcbMove( PCB_EDIT_FRAME& aFrame, const std::string& aRequest )
{
    BOARD* board = aFrame.GetBoard();
    TOOL_MANAGER* tools = aFrame.GetToolManager();
    auto* tool = tools ? tools->GetTool<PCB_SELECTION_TOOL>() : nullptr;

    if( !board || !tool || tool->GetSelection().Size() != 1 || tool->GetSelection().IsHover()
        || ( tools->GetCurrentTool() && tools->GetCurrentTool() != tool ) )
        return std::nullopt;

    auto* footprint = dynamic_cast<FOOTPRINT*>( *tool->GetSelection().begin() );
    wxString document = aFrame.Prj().AbsolutePath( board->GetFileName() );
    wxString expected;

    if( !footprint || footprint->IsLocked() || footprint->GetParentGroup() || tool->GetEnteredGroup()
        || !footprint->Groups().empty() || !FootprintIndexMatches( *board, *footprint )
        || !wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &expected ) || document != expected
        || ( footprint->GetReference() != wxS( "J1" ) && footprint->GetReference() != wxS( "J2" ) ) )
        return std::nullopt;

    std::string saved;
    wxFileName file( document );
    file.SetExt( wxS( "kicad_dru" ) );

    if( wxFileExists( file.GetFullPath() ) )
        return std::nullopt;

    for( const wxString& suffix : { wxS( "kicad_pcb" ), wxS( "kicad_pro" ), wxS( "kicad_sch" ) } )
    {
        file.SetExt( suffix );
        wxFile input( file.GetFullPath() );
        wxFileOffset count = input.IsOpened() ? input.Length() : 0;

        if( count <= 0 || count > 512 * 1024 )
            return std::nullopt;

        std::string data( static_cast<size_t>( count ), '\0' );

        if( input.Read( data.data(), data.size() ) != count )
            return std::nullopt;

        saved += std::to_string( count ) + ":" + data;
    }

    std::string live = SerializePcb( *board );

    if( live.empty() || live.size() > 512 * 1024 )
        return std::nullopt;

    const VECTOR2I position = footprint->GetPosition();
    return PCB_CAPTURE{
        { document.ToStdString() + "@" + std::to_string( reinterpret_cast<std::uintptr_t>( board ) ),
          footprint->m_Uuid.AsStdString(), std::move( live ), std::move( saved ), aRequest },
        footprint->GetReference().ToStdString(), { position.x, position.y }
    };
}

inline APPLY_RESULT ApplyPcbMove( PCB_EDIT_FRAME& aFrame, const MOVE& aMove,
                                  const PCB_CAPTURE& aCaptured, const CHECKED_PCB& aChecked )
{
    if( !aMove.IsSmallTranslation() )
        return APPLY_RESULT::REFUSED;

    const VECTOR2I offset( aMove.to[0] - aMove.from[0], aMove.to[1] - aMove.from[1] );

    BOARD* live = aFrame.GetBoard();
    FOOTPRINT* selected = nullptr;
    std::string expected;

    try
    {
        auto fresh = CapturePcbMove( aFrame, aCaptured.revision.request );

        if( !live || !fresh || !( fresh->revision == aCaptured.revision )
            || fresh->revision.selection != aMove.selection || fresh->from != aMove.from )
            return APPLY_RESULT::REFUSED;

        for( FOOTPRINT* footprint : live->Footprints() )
        {
            if( footprint->m_Uuid.AsStdString() == aMove.selection )
                selected = footprint;
        }

        PCB_IO_KICAD_SEXPR parser;
        std::unique_ptr<BOARD_ITEM> before( parser.Parse( wxString::FromUTF8( aChecked.before ) ) );
        std::unique_ptr<BOARD_ITEM> after( parser.Parse( wxString::FromUTF8( aChecked.after ) ) );
        BOARD* detachedBefore = dynamic_cast<BOARD*>( before.get() );
        BOARD* detachedAfter = dynamic_cast<BOARD*>( after.get() );

        if( !selected || !detachedBefore || !detachedAfter
            || SerializePcb( *detachedBefore ) != aCaptured.revision.live )
            return APPLY_RESULT::REFUSED;

        expected = SerializePcb( *detachedAfter );

        if( expected.empty() || expected == aCaptured.revision.live )
            return APPLY_RESULT::REFUSED;
    }
    catch( ... )
    {
        return APPLY_RESULT::REFUSED;
    }

    BOARD_COMMIT commit( &aFrame );
    const int undo = aFrame.GetUndoCommandCount(), redo = aFrame.GetRedoCommandCount();
    const wxString undoName = aFrame.GetUndoActionDescription(), redoName = aFrame.GetRedoActionDescription();
    bool pushing = false;

    try
    {
        auto image = ExactPcbUndoImage( *live, *selected );
        if( !image )
            return APPLY_RESULT::REFUSED;
        commit.Modified( selected, image.get() );
        image.release();  // KiCad now owns the checked undo image.
        selected->Move( offset );

        if( SerializePcb( *live ) == expected )
        {
            pushing = true;
            commit.Push( wxS( "Copperpath checked component move" ) );
            return SerializePcb( *live ) == expected && FootprintIndexMatches( *live, *selected )
                    ? APPLY_RESULT::VERIFIED : APPLY_RESULT::UNCERTAIN;
        }
    }
    catch( ... )
    {
        if( pushing )
            return APPLY_RESULT::UNCERTAIN;
    }

    try
    {
        commit.Revert();
        return SerializePcb( *live ) == aCaptured.revision.live && FootprintIndexMatches( *live, *selected )
                && aFrame.GetUndoCommandCount() == undo && aFrame.GetRedoCommandCount() == redo
                && aFrame.GetUndoActionDescription() == undoName && aFrame.GetRedoActionDescription() == redoName
                ? APPLY_RESULT::REFUSED : APPLY_RESULT::UNCERTAIN;
    }
    catch( ... )
    {
        return APPLY_RESULT::UNCERTAIN;
    }
}
}
