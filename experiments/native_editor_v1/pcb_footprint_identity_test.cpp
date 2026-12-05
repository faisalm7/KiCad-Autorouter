// SPDX-License-Identifier: GPL-3.0-or-later
// Run in the pinned PCB test runtime, which owns the KiCad settings and wx context.
#include <widgets/copperpath_pcb_footprint_transaction.h>

#include <boost/test/unit_test.hpp>

BOOST_AUTO_TEST_CASE( AnOutlineCannotShareAnIdentityWithANewFootprintPad )
{
    using namespace COPPERPATH_NATIVE;
    for( bool collide : { false, true } )
    {
        BOARD candidate;
        auto outline = std::make_unique<PCB_SHAPE>( &candidate, SHAPE_T::RECTANGLE );
        outline->SetLayer( Edge_Cuts );
        outline->SetStart( { 20000000, 20000000 } );
        outline->SetEnd( { 44000000, 36000000 } );
        const KIID edgeId = outline->m_Uuid;
        candidate.Add( outline.release(), ADD_MODE::BULK_APPEND, true );

        auto footprint = std::make_unique<FOOTPRINT>( &candidate );
        auto pad = std::make_unique<PAD>( footprint.get() );
        pad->SetNumber( wxS( "1" ) );
        if( collide )
            pad->SetUuid( edgeId );
        footprint->Add( pad.release(), ADD_MODE::BULK_APPEND );
        candidate.Add( footprint.release(), ADD_MODE::BULK_APPEND, true );

        // Both native containers retain their objects even when the later
        // cached pad has displaced the outline from the item-by-UUID map.
        BOOST_REQUIRE_EQUAL( candidate.Drawings().size(), 1U );
        BOOST_REQUIRE_EQUAL( candidate.Footprints().size(), 1U );
        auto* cached = candidate.GetCachedItemById( edgeId );
        BOOST_REQUIRE( cached );
        const bool oldIndex = PCB_ROUTE_DETAIL::Indexed( candidate );
        const bool allOwners = PCB_FOOTPRINT_DETAIL::AllObjectsIndexed( candidate );
        BOOST_TEST_MESSAGE( ( collide ? "colliding outline and pad" : "distinct outline and pad" )
                            << ", cache owner=" << ( cached->Type() == PCB_PAD_T ? "pad" : "drawing" )
                            << ", previous index=" << oldIndex << ", transfer index=" << allOwners );
        BOOST_CHECK( cached->Type() == ( collide ? PCB_PAD_T : PCB_SHAPE_T ) );
        BOOST_CHECK( oldIndex );
        BOOST_CHECK_EQUAL( allOwners, !collide );
    }
}
