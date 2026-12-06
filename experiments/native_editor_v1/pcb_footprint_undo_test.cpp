// SPDX-License-Identifier: GPL-3.0-or-later
#include <board.h>
#include <board_commit.h>
#include <footprint.h>
#include <kicad_clipboard.h>
#include <pad.h>
#include <pcb_track.h>

#include <boost/test/unit_test.hpp>
#include <memory>
#include <set>

namespace
{
std::string FootprintDrawing( BOARD& board, const FOOTPRINT& footprint )
{
    CLIPBOARD_IO writer;
    STRING_FORMATTER output;
    writer.SetBoard( &board );
    writer.SetOutputFormatter( &output );
    writer.Format( &footprint );
    return output.GetString();
}

std::set<KIID> Identities( const FOOTPRINT& footprint )
{
    std::set<KIID> ids{ footprint.m_Uuid };
    footprint.RunOnChildren( [&]( BOARD_ITEM* item ){ BOOST_REQUIRE( ids.insert( item->m_Uuid ).second ); },
                             RECURSE_MODE::RECURSE );
    return ids;
}

void CheckOwners( BOARD& board, FOOTPRINT& footprint, FOOTPRINT& image )
{
    BOOST_REQUIRE( board.GetCachedItemById( footprint.m_Uuid ) == &footprint );
    BOOST_CHECK( !image.IsIndexedInBoard() );
    footprint.RunOnChildren( [&]( BOARD_ITEM* item )
    {
        BOOST_CHECK( item->GetParentFootprint() == &footprint );
        BOOST_CHECK( board.GetCachedItemById( item->m_Uuid ) == item );
    }, RECURSE_MODE::RECURSE );
    image.RunOnChildren( [&]( BOARD_ITEM* item )
    {
        BOOST_CHECK( item->GetParentFootprint() == &image );
        BOOST_CHECK( !item->IsIndexedInBoard() );
    }, RECURSE_MODE::RECURSE );
}
}

BOOST_AUTO_TEST_CASE( FootprintPropertiesUndoAndRedoKeepFieldIdentitiesAndLiveOwners )
{
    BOARD board;
    auto footprint = new FOOTPRINT( &board );
    footprint->SetReference( wxS( "R1" ) );
    footprint->SetValue( wxS( "4K7" ) );
    footprint->SetUnitInfo( { { wxS( "A" ), { wxS( "1" ) } } } );
    footprint->SetPosition( VECTOR2I( 10500000, 18000000 ) );
    footprint->Value().SetFPRelativePosition( VECTOR2I( 0, 1430000 ) );
    auto pad = new PAD( footprint );
    pad->SetNumber( wxS( "1" ) );
    footprint->Add( pad );
    auto note = new PCB_FIELD( footprint, FIELD_T::USER, wxS( "Assembly" ) );
    note->SetText( wxS( "Keep this note" ) );
    footprint->Add( note );
    board.Add( footprint, ADD_MODE::BULK_APPEND, true );
    auto track = new PCB_TRACK( &board );
    track->SetStart( VECTOR2I( 12000000, 13000000 ) );
    track->SetEnd( VECTOR2I( 13000000, 13000000 ) );
    board.Add( track, ADD_MODE::BULK_APPEND, true );

    const auto ids = Identities( *footprint );
    const auto initialCache = board.GetItemByIdCache();
    const std::string initial = FootprintDrawing( board, *footprint );
    std::unique_ptr<EDA_ITEM> undo( BOARD_COMMIT::MakeImage( footprint ) );
    auto* image = dynamic_cast<FOOTPRINT*>( undo.get() );
    BOOST_REQUIRE( image && image != footprint && ( image->GetFlags() & UR_TRANSIENT ) );
    BOOST_CHECK( board.GetItemByIdCache() == initialCache );
    BOOST_CHECK( Identities( *image ) == ids );
    BOOST_CHECK_EQUAL( FootprintDrawing( board, *image ), initial );
    BOOST_REQUIRE_EQUAL( image->GetUnitInfo().size(), 1U );
    BOOST_CHECK( image->GetUnitInfo().front().m_unitName == wxS( "A" ) );
    CheckOwners( board, *footprint, *image );

    footprint->SetValue( wxS( "5K1" ) );
    const std::string edited = FootprintDrawing( board, *footprint );
    BOOST_REQUIRE( initial != edited );
    for( const auto* expected : { &initial, &edited } )
    {
        // The CHANGED branch of PCB_BASE_EDIT_FRAME::PutDataInPreviousState removes the
        // live footprint, exchanges its contents with the same image, then adds it back.
        board.Remove( footprint, REMOVE_MODE::BULK );
        footprint->SwapItemData( image );
        board.Add( footprint, ADD_MODE::BULK_APPEND, true );
        BOOST_CHECK_EQUAL( FootprintDrawing( board, *footprint ), *expected );
        BOOST_CHECK( Identities( *footprint ) == ids );
        BOOST_CHECK( board.GetCachedItemById( track->m_Uuid ) == track );
        BOOST_CHECK( track->GetStart() == VECTOR2I( 12000000, 13000000 ) );
        BOOST_CHECK( track->GetEnd() == VECTOR2I( 13000000, 13000000 ) );
        CheckOwners( board, *footprint, *image );
    }
    const auto liveCache = board.GetItemByIdCache();
    undo.reset();
    BOOST_CHECK( board.GetItemByIdCache() == liveCache );
}

BOOST_AUTO_TEST_CASE( DuplicateAndNewFootprintsRetainIndependentIdentities )
{
    FOOTPRINT original( nullptr );
    original.SetValue( wxS( "4K7" ) );
    original.Add( new PAD( &original ) );
    const auto sourceIds = Identities( original );
    std::unique_ptr<BOARD_ITEM> copy( original.Duplicate( false ) );
    const auto* duplicate = dynamic_cast<FOOTPRINT*>( copy.get() );
    BOOST_REQUIRE( duplicate && duplicate->GetValue() == original.GetValue() );
    const auto ids = Identities( *duplicate );
    BOOST_REQUIRE_EQUAL( ids.size(), sourceIds.size() );
    for( const KIID& id : ids )
        BOOST_CHECK( !sourceIds.count( id ) );
    FOOTPRINT fresh( nullptr );
    for( const KIID& id : Identities( fresh ) )
        BOOST_CHECK( !sourceIds.count( id ) && !ids.count( id ) );
    BOOST_CHECK( Identities( original ) == sourceIds );
}

BOOST_AUTO_TEST_CASE( FootprintChildrenEnterTheBoardIndexOnAttachment )
{
    BOARD board;
    auto pending = std::make_unique<FOOTPRINT>( &board );
    FOOTPRINT& footprint = *pending;
    auto* firstPad = new PAD( &footprint );
    firstPad->SetNumber( wxS( "1" ) );
    const auto initialCache = board.GetItemByIdCache();
    footprint.Add( firstPad );
    BOOST_REQUIRE( footprint.GetBoard() == &board );
    BOOST_CHECK( !board.IsItemIndexedById( &footprint ) );
    BOOST_CHECK( !firstPad->IsIndexedInBoard() );
    BOOST_CHECK( board.GetItemByIdCache() == initialCache );

    board.Add( pending.release(), ADD_MODE::BULK_APPEND, true );
    BOOST_REQUIRE( board.GetCachedItemById( footprint.m_Uuid ) == &footprint );
    BOOST_REQUIRE( board.GetCachedItemById( firstPad->m_Uuid ) == firstPad );
    auto* secondPad = new PAD( &footprint );
    secondPad->SetNumber( wxS( "2" ) );
    footprint.Add( secondPad );
    BOOST_CHECK( board.GetCachedItemById( secondPad->m_Uuid ) == secondPad );
    BOOST_CHECK( board.GetCachedItemById( firstPad->m_Uuid ) == firstPad );
}

BOOST_AUTO_TEST_CASE( FootprintPropertiesPreviewKeepsTheSelectedPadsLiveIndex )
{
    BOARD board;
    auto* footprint = new FOOTPRINT( &board );
    footprint->SetReference( wxS( "R1" ) );
    footprint->SetValue( wxS( "4K7" ) );
    auto* pad = new PAD( footprint );
    pad->SetNumber( wxS( "1" ) );
    footprint->Add( pad );
    footprint->SetOrientation( ANGLE_90 );
    board.Add( footprint, ADD_MODE::BULK_APPEND, true );
    pad->SetSelected();
    const std::string original = FootprintDrawing( board, *footprint );
    const auto liveCache = board.GetItemByIdCache();

    {
        // PANEL_PREVIEW_3D_MODEL copies the footprint before adding it to a footprint holder.
        BOARD holder;
        holder.SetBoardUse( BOARD_USE::FPHOLDER );
        auto preview = std::make_unique<FOOTPRINT>( *footprint );
        FOOTPRINT& copy = *preview;
        BOOST_CHECK( copy.GetBoard() == &board );
        BOOST_CHECK( copy.m_Uuid == footprint->m_Uuid );
        CheckOwners( board, *footprint, copy );
        BOOST_CHECK( board.GetItemByIdCache() == liveCache );

        copy.SetParentGroup( nullptr );
        copy.SetOrientation( ANGLE_0 );
        holder.Add( preview.release() );
        BOOST_CHECK( copy.GetBoard() == &holder );
        CheckOwners( board, *footprint, copy );
        BOOST_CHECK( board.GetItemByIdCache() == liveCache );
    }

    BOOST_CHECK( board.GetItemByIdCache() == liveCache );
    BOOST_CHECK( board.GetCachedItemById( pad->m_Uuid ) == pad );
    BOOST_CHECK( pad->IsSelected() );
    BOOST_CHECK_EQUAL( FootprintDrawing( board, *footprint ), original );
}
