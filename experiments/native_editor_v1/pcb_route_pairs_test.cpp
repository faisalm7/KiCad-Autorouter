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

BOOST_AUTO_TEST_CASE( CombinedRoutingProvesActualPadGroupsAndProtectedTracks )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PCB_ROUTE_DETAIL;
    BOARD board;
    auto* signal = new NETINFO_ITEM( &board, wxS( "Signal" ), 1 );
    auto* ground = new NETINFO_ITEM( &board, wxS( "GND" ), 2 );
    board.Add( signal );
    board.Add( ground );
    auto addPad = [&]( NETINFO_ITEM* net, int x, int y ){
        auto fp = std::make_unique<FOOTPRINT>( &board );
        auto* pad = new PAD( fp.get() );
        pad->SetAttribute( PAD_ATTRIB::SMD );
        pad->SetLayerSet( LSET( { F_Cu } ) );
        pad->SetSize( PADSTACK::ALL_LAYERS, { 500000, 500000 } );
        pad->SetPosition( { x * 1000000, y * 1000000 } );
        pad->SetNet( net );
        fp->Add( pad );
        board.Add( fp.release() );
        return pad->m_Uuid.AsStdString();
    };
    auto track = [&]( NETINFO_ITEM* net, int x, int y, int endX, int endY ){
        ROUTE_SEGMENT segment{ KIID().AsStdString(), "F.Cu", { x * 1000000, y * 1000000 },
                               { endX * 1000000, endY * 1000000 }, 200000, net->GetNetname().ToStdString() };
        auto object = NewTrack( board, *net, segment, F_Cu );
        InsertTrack( board, object );
        return segment;
    };
    std::vector<std::string> terminals;
    for( int x : { 1, 4, 9, 13, 18 } )
        terminals.push_back( addPad( signal, x, 2 ) );
    addPad( ground, 1, 10 );
    addPad( ground, 5, 10 );
    const auto existing = track( signal, 1, 2, 4, 2 );
    const auto unaffected = track( ground, 1, 10, 5, 10 );
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto before = PhysicalPartition( board, 64 );
    BOOST_REQUIRE_EQUAL( before.opens, 3 );
    BOOST_REQUIRE_EQUAL( before.terminals.at( existing.uuid ).size(), 2 );
    ROUTE route{ "[]", "", { track( signal, 4, 2, 9, 2 ), track( signal, 9, 2, 13, 2 ) } };
    route.combined = true;
    route.affectedNets = { "Signal" };
    route.sourceOpens = 3;
    route.remainingOpens = 1;
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto after = PhysicalPartition( board, 64 + route.segments.size() );
    BOOST_REQUIRE_EQUAL( after.opens, 1 );
    BOOST_CHECK( after.terminals.at( unaffected.uuid ) == before.terminals.at( unaffected.uuid ) );
    BOOST_CHECK_EQUAL( after.terminals.at( existing.uuid ).size(), 4 );
    route.padGroups = after.pads;
    BOOST_CHECK( VerifiedMerges( before, after, route, {} ) );
    BOOST_CHECK( VerifiedMerges( before, after, route, { "Signal" } ) );
    BOOST_CHECK( !VerifiedMerges( before, after, route, { "GND" } ) );
    auto wrong = route;
    wrong.padGroups["Signal"] = { { terminals[0], terminals[1], terminals[2], terminals[4] }, { terminals[3] } };
    BOOST_CHECK( !VerifiedMerges( before, after, wrong, {} ) );  // same count, wrong physical terminals
    wrong = route;
    wrong.segments.back().net = "GND";
    wrong.affectedNets = { "GND", "Signal" };
    BOOST_CHECK( !VerifiedMerges( before, after, wrong, {} ) );
    auto broken = after;
    broken.terminals.at( existing.uuid ) = { terminals[4] };
    BOOST_CHECK( !VerifiedMerges( before, broken, route, {} ) );
    track( signal, 4, 2, 4, 10 ); // actual cross-net contact with the protected ground trace
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_CHECK_THROW( PhysicalPartition( board, 64 + route.segments.size() + 1 ), CAPTURE_REFUSAL );
}

BOOST_AUTO_TEST_CASE( SelectedGapWithRetainedTrackRequiresItsExactPhysicalMerge )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PCB_ROUTE_DETAIL;
    BOARD board;
    auto* net = new NETINFO_ITEM( &board, wxS( "Signal" ), 1 );
    board.Add( net );
    auto padAt = [&]( int x ){
        auto fp = std::make_unique<FOOTPRINT>( &board );
        auto* pad = new PAD( fp.get() );
        pad->SetAttribute( PAD_ATTRIB::SMD );
        pad->SetLayerSet( LSET( { F_Cu } ) );
        pad->SetSize( PADSTACK::ALL_LAYERS, { 500000, 500000 } );
        pad->SetPosition( { x * 1000000, 1000000 } );
        pad->SetNet( net );
        fp->Add( pad );
        board.Add( fp.release() );
        return pad;
    };
    auto* a = padAt( 1 );
    auto* b = padAt( 4 );
    auto* c = padAt( 9 );
    auto segment = []( int x, int y, int toX, int toY ){
        return ROUTE_SEGMENT{ KIID().AsStdString(), "F.Cu", { x * 1000000, y * 1000000 },
                              { toX * 1000000, toY * 1000000 }, 200000 };
    };
    const auto old = segment( 4, 2, 4, 1 );
    auto owner = NewTrack( board, *net, old, F_Cu );
    auto* trace = owner.get();
    InsertTrack( board, owner );
    ROUTE route{ a->m_Uuid.AsStdString(), "Signal", { segment( 1, 1, 2, 1 ), segment( 2, 1, 4, 1 ) } };
    const SELECTED_GAP_WITNESS witness{ { route.selection, b->m_Uuid.AsStdString() }, 2, 2 };
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto before = SelectedGapGraph( board, 64, route, witness );
    const GAP_END pad{ b->m_Uuid, 4000000, 1000000 };
    BOOST_CHECK( GapEnd( board, *net, trace, trace->GetEnd(), &route, &witness ) == pad );
    BOOST_CHECK( GapEnd( board, *net, trace, trace->GetStart(), &route, &witness ) != pad );
    BOOST_CHECK( !GapEnd( board, *net, trace, { 4000000, 1500000 }, &route, &witness ) );
    for( const auto& leg : route.segments )
    {
        owner = NewTrack( board, *net, leg, F_Cu );
        InsertTrack( board, owner );
    }
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto after = SelectedGapGraph( board, 64 + route.segments.size(), route, witness );
    BOOST_REQUIRE( VerifiedSelectedGap( board, before, after, route, witness ) );
    auto wrong = witness;
    wrong.pads[1] = c->m_Uuid.AsStdString();
    BOOST_CHECK( !VerifiedSelectedGap( board, before, after, route, wrong ) );
    for( const auto& id : { old.uuid, route.segments.front().uuid } )
    {
        auto changed = after;
        changed.copper.terminals.at( id ) = { c->m_Uuid.AsStdString() };
        BOOST_CHECK( !VerifiedSelectedGap( board, before, changed, route, witness ) );
    }
    auto changed = after;
    changed.airwires.at( "Signal" ).clear();
    BOOST_CHECK( !VerifiedSelectedGap( board, before, changed, route, witness ) );

    owner = NewTrack( board, *net, segment( 3, 2, 4, 1 ), F_Cu );
    auto* secondContact = owner.get();
    InsertTrack( board, owner );
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_CHECK( !GapEnd( board, *net, trace, trace->GetEnd(), &route, &witness ) );
    board.Remove( secondContact );
    delete secondContact;

    owner = NewTrack( board, *net, segment( 4, 3, 4, 1 ), B_Cu );
    auto* back = owner.get();
    InsertTrack( board, owner );
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_CHECK( GapEnd( board, *net, back, back->GetEnd(), &route, &witness ) != pad );
    BOOST_CHECK_THROW( SelectedGapGraph( board, 64 + route.segments.size(), route, witness ), CAPTURE_REFUSAL );
    padAt( 4 );
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_CHECK( !GapEnd( board, *net, trace, trace->GetEnd(), &route, &witness ) );
}
