// SPDX-License-Identifier: GPL-3.0-or-later
#include <widgets/copperpath_pcb_route.h>
#include <boost/test/unit_test.hpp>

BOOST_AUTO_TEST_CASE( MultipleAirwiresRequireTheSelectedPadAndItsExactPair )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PCB_ROUTE_DETAIL;
    BOARD board;
    auto* net = new NETINFO_ITEM( &board, wxS( "Signal" ), 1 );
    board.Add( net );
    std::vector<PAD*> pads;
    for( int x : { 1000000, 4000000, 12000000 } )
    {
        auto fp = std::make_unique<FOOTPRINT>( &board );
        auto* pad = new PAD( fp.get() );
        pad->SetAttribute( PAD_ATTRIB::SMD );
        pad->SetLayerSet( LSET( { F_Cu } ) );
        pad->SetSize( PADSTACK::ALL_LAYERS, { 500000, 500000 } );
        pad->SetPosition( { x, 1000000 } );
        pad->SetNet( net );
        fp->Add( pad );
        board.Add( fp.release() );
        pads.push_back( pad );
    }
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto initial = OpenPairs( board, *net );
    BOOST_REQUIRE( initial && initial->size() == 2 );
    ROUTE action{ pads.front()->m_Uuid.AsStdString(), "Signal",
                  { { KIID().AsStdString(), "F.Cu", { 1000000, 1000000 }, { 4000000, 1000000 }, 200000 } } };
    const auto remaining = RemainingPairs( board, *net, action );
    BOOST_REQUIRE( remaining && remaining->size() == 1 );
    BOOST_CHECK( !RemainingPairs( board, *net, ROUTE{ pads[1]->m_Uuid.AsStdString(), "Signal", action.segments } ) );
    action.segments.front().end[0] = 12000000;
    BOOST_CHECK( !RemainingPairs( board, *net, action ) );
    BOOST_CHECK( OpenPairs( board, *net ) == initial );

    action.segments.front().end[0] = 4000000;
    auto added = NewTrack( board, *net, action.segments.front(), F_Cu );
    PCB_TRACK* track = added.get();
    InsertTrack( board, added );
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto pad = GapEnd( board, *net, pads[1], pads[1]->GetPosition(), &action );
    const auto atEnd = GapEnd( board, *net, track, track->GetEnd(), &action );
    BOOST_REQUIRE( pad && atEnd );
    BOOST_CHECK( pad == atEnd );
    BOOST_CHECK( GapEnd( board, *net, track, track->GetEnd(), nullptr ) != pad );
    BOOST_CHECK( GapEnd( board, *net, track, track->GetStart(), &action ) != pad );
    BOOST_CHECK( OpenPairs( board, *net, &action ) == remaining );
}
