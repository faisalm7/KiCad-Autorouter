// SPDX-License-Identifier: GPL-3.0-or-later
#include <widgets/copperpath_pcb_route.h>
#include <widgets/copperpath_pcb_footprint_transaction.h>
#include <boost/test/unit_test.hpp>

BOOST_AUTO_TEST_CASE( ViaOnlyRuleProtectsTheEntireLandAcrossTheStack )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PCB_ROUTE_DETAIL;
    BOARD board;
    board.SetCopperLayerCount( 4 );
    auto* area = new ZONE( &board );
    area->SetIsRuleArea( true );
    area->SetPlacementAreaEnabled( false );
    area->SetDoNotAllowVias( true );
    area->SetDoNotAllowZoneFills( false );
    area->SetDoNotAllowTracks( false );
    area->SetDoNotAllowPads( false );
    area->SetDoNotAllowFootprints( false );
    area->SetLayerSet( LSET( { In2_Cu } ) );
    std::vector<VECTOR2I> ring{ { 5800000, 0 }, { 7000000, 0 }, { 7000000, 10000000 }, { 5800000, 10000000 } };
    area->AddPolygon( ring );
    board.Add( area );
    BOOST_REQUIRE( TrackRuleAreas( board ) );
    BOOST_CHECK( PCB_FOOTPRINT_DETAIL::PlacementObstacles( board, false ) );
    ROUTE_VIA via{ KIID().AsStdString(), "SIGNAL", { 5500000, 2000000 }, 600000, 300000 };
    BOOST_CHECK( !ThroughViaSite( board, via ) ); // Tangency counts even on an inner layer.
    via.at[0] = 6400000;
    BOOST_CHECK( !ThroughViaSite( board, via ) );
    via.at[0] = 5300000;
    BOOST_CHECK( ThroughViaSite( board, via ) );
    area->SetDoNotAllowTracks( true );
    BOOST_CHECK( !PCB_FOOTPRINT_DETAIL::PlacementObstacles( board, false ) );
    BOOST_CHECK( !TrackRuleAreas( board ) ); // Inner track exclusions are outside this operation.
    area->SetDoNotAllowTracks( false );
    area->SetDoNotAllowVias( false );
    BOOST_CHECK( !TrackRuleAreas( board ) );
    BOOST_CHECK( !PCB_FOOTPRINT_DETAIL::PlacementObstacles( board, false ) );
}

BOOST_AUTO_TEST_CASE( ReportedPadSelectionRequiresAUniqueLivePhysicalEndpoint )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PCB_ROUTE_DETAIL;
    BOARD board;
    auto* net = new NETINFO_ITEM( &board, wxS( "VDD" ), 1 );
    board.Add( net );
    const auto add = [&]( const wxString& ref, int x ){
        auto fp = std::make_unique<FOOTPRINT>( &board );
        fp->SetReference( ref );
        auto* pad = new PAD( fp.get() );
        pad->SetNumber( wxS( "1" ) );
        pad->SetAttribute( PAD_ATTRIB::SMD );
        pad->SetLayerSet( LSET( { F_Cu } ) );
        pad->SetSize( PADSTACK::ALL_LAYERS, { 500000, 500000 } );
        pad->SetPosition( { x * 1000000, 1000000 } );
        pad->SetNet( net );
        fp->Add( pad );
        board.Add( fp.release() );
        return pad;
    };
    auto* j = add( wxS( "J1" ), 1 );
    auto* r = add( wxS( "R1" ), 4 );
    REPORTED_PAD_PAIR pair{ "VDD", { REPORTED_PAD{ j->m_Uuid.AsStdString(), "J1", "1" },
                                     REPORTED_PAD{ r->m_Uuid.AsStdString(), "R1", "1" } },
                            { 1000000, 1000000, 4000000, 1000000 } };
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_CHECK( !ReportedGapStart( board, pair ) ); // Both are leaves. Neither is the unique start.
    auto* c = add( wxS( "C1" ), 12 );
    // The trace lands off-centre inside R1 and extends towards C1. The second airwire is at its
    // far end. R1's pad ID occurs only once, but its physical group has two incident airwires.
    auto trace = NewTrack( board, *net,
            { KIID().AsStdString(), "F.Cu", { 4150000, 1000000 }, { 8000000, 1000000 }, 200000 }, F_Cu );
    const auto traceId = trace->m_Uuid;
    InsertTrack( board, trace );
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto wires = OpenPairs( board, *net );
    BOOST_REQUIRE( wires && wires->size() == 2 );
    BOOST_REQUIRE( std::any_of( wires->begin(), wires->end(), [&]( const GAP& wire ){
        const GAP_END trackEnd{ traceId, 8000000, 1000000 };
        return wire.first == trackEnd || wire.second == trackEnd;
    } ) );
    BOOST_REQUIRE( ReportedGapStart( board, pair ) == 0u );
    auto changed = pair;
    std::swap( changed.pads[0], changed.pads[1] );
    BOOST_CHECK( ReportedGapStart( board, changed ) == 1u );
    changed = pair; changed.bounds[0]++;
    BOOST_CHECK( !ReportedGapStart( board, changed ) );
    changed = pair; changed.pads[0].id = traceId.AsStdString();
    BOOST_CHECK( !ReportedGapStart( board, changed ) );
    changed = pair; changed.pads[0].reference = "j1";
    BOOST_CHECK( !ReportedGapStart( board, changed ) );
    changed = pair; changed.pads[0].number = "2";
    BOOST_CHECK( !ReportedGapStart( board, changed ) );
    changed = pair; changed.net = "GND";
    BOOST_CHECK( !ReportedGapStart( board, changed ) );
    changed = pair; changed.pads[1] = { c->m_Uuid.AsStdString(), "C1", "1" }; changed.bounds[2] = 12000000;
    BOOST_CHECK( !ReportedGapStart( board, changed ) );  // Both real pads, different pair.
    j->GetParentFootprint()->SetLocked( true );
    BOOST_CHECK( !ReportedGapStart( board, pair ) );
    j->GetParentFootprint()->SetLocked( false );
    c->GetParentFootprint()->SetReference( wxS( "j1" ) );
    BOOST_CHECK( !ReportedGapStart( board, pair ) );
    c->GetParentFootprint()->SetReference( wxS( "C1" ) );
    j->SetLayerSet( LSET( { B_Cu } ) );
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_CHECK( !ReportedGapStart( board, pair ) );
    j->SetLayerSet( LSET( { F_Cu } ) );
    add( wxS( "D1" ), -8 );
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_CHECK( !ReportedGapStart( board, pair ) ); // Both target groups now have a second airwire.
}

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

BOOST_AUTO_TEST_CASE( FrontInventoryRetainsSinglePadNetsAsStaticObstacles )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PCB_ROUTE_DETAIL;
    BOARD board;
    auto fp = std::make_unique<FOOTPRINT>( &board );
    for( int i = 1; i <= 100; ++i )
    {
        auto* net = new NETINFO_ITEM( &board, wxString::Format( "Pad%d", i ), i );
        board.Add( net );
        auto* pad = new PAD( fp.get() );
        pad->SetAttribute( PAD_ATTRIB::SMD );
        pad->SetLayerSet( LSET( { F_Cu } ) );
        pad->SetSize( PADSTACK::ALL_LAYERS, { 300000, 300000 } );
        pad->SetPosition( { i * 500000, 2000000 } );
        pad->SetNet( net );
        fp->Add( pad );
    }
    board.Add( fp.release() );
    BOOST_REQUIRE( board.BuildConnectivity() );
    auto actual = PhysicalPartition( board, MAX_FRONT_INVENTORY, true );
    BOOST_CHECK_EQUAL( actual.terminals.size(), 100 );
    BOOST_CHECK( WithinActiveBudget( actual, MAX_FRONT_INVENTORY ) );
    BOOST_CHECK( !WithinActiveBudget( actual, MAX_ROUTE_ACTIVE ) );

    // A track on a singleton makes both the pad and track active.
    COPPER_PARTITION test;
    for( int i = 0; i < 34; ++i )
    {
        const auto id = std::to_string( i );
        test.pads[id] = { { id } };
        test.terminals[id] = { id };
        if( i < 32 ) test.terminals["trace" + id] = { id };
    }
    BOOST_CHECK( WithinActiveBudget( test, MAX_FRONT_INVENTORY ) );
    test.terminals["via"] = { "33" };
    BOOST_CHECK( !WithinActiveBudget( test, MAX_FRONT_INVENTORY ) );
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
    auto mount = std::make_unique<FOOTPRINT>( &board );
    auto* slot = new PAD( mount.get() );
    slot->SetAttribute( PAD_ATTRIB::NPTH );
    slot->SetShape( PADSTACK::ALL_LAYERS, PAD_SHAPE::OVAL );
    slot->SetDrillShape( PAD_DRILL_SHAPE::OBLONG );
    slot->SetDrillSize( { 500000, 800000 } );
    slot->SetSize( PADSTACK::ALL_LAYERS, slot->GetDrillSize() );
    slot->SetPosition( { 16000000, 7000000 } );
    mount->Add( slot );
    board.Add( mount.release() );
    BOOST_REQUIRE( board.BuildConnectivity() );
    auto located = PhysicalPartition( board, 64, true );
    BOOST_REQUIRE_EQUAL( located.locators.size(), 1 );
    BOOST_CHECK( located.pads == after.pads && located.terminals == after.terminals );
    BOOST_CHECK( !VerifiedMerges( before, located, route, {} ) );
    auto original = before;
    original.locators = located.locators;
    BOOST_CHECK( VerifiedMerges( original, located, route, {} ) );
    slot->SetPosition( { 16000001, 7000000 } );
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_CHECK( !VerifiedMerges( original, PhysicalPartition( board, 64, true ), route, {} ) );
    slot->SetSize( PADSTACK::ALL_LAYERS, { 600000, 800000 } );
    BOOST_CHECK_THROW( PhysicalPartition( board, 64, true ), CAPTURE_REFUSAL );
    slot->SetSize( PADSTACK::ALL_LAYERS, slot->GetDrillSize() );
    track( signal, 4, 2, 4, 10 ); // actual cross-net contact with the protected ground trace
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_CHECK_THROW( PhysicalPartition( board, 64 + route.segments.size() + 1, true ), CAPTURE_REFUSAL );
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
    wrong.endpoints[1] = c->m_Uuid.AsStdString();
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

BOOST_AUTO_TEST_CASE( BackViaConnectionRequiresItsActualTwoIslandsAndOnlyOneBackTrack )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PCB_ROUTE_DETAIL;
    BOARD board;
    auto* net = new NETINFO_ITEM( &board, wxS( "Supply" ), 1 );
    board.Add( net );
    const auto makeBranch = [&]( int padX, int viaX ){
        auto footprint = std::make_unique<FOOTPRINT>( &board );
        auto* pad = new PAD( footprint.get() );
        pad->SetAttribute( PAD_ATTRIB::SMD );
        pad->SetLayerSet( LSET( { F_Cu } ) );
        pad->SetSize( PADSTACK::ALL_LAYERS, { 400000, 400000 } );
        pad->SetPosition( { padX, 1000000 } );
        pad->SetNet( net );
        footprint->Add( pad );
        board.Add( footprint.release() );

        auto* via = new PCB_VIA( &board );
        via->SetViaType( VIATYPE::THROUGH );
        via->SetLayerPair( F_Cu, B_Cu );
        via->SetWidth( 800000 );
        via->SetDrill( 400000 );
        via->SetPosition( { viaX, 1000000 } );
        via->SetNet( net );
        board.Add( via );
        auto trace = NewTrack( board, *net,
                { KIID().AsStdString(), "F.Cu", { padX, 1000000 }, { viaX, 1000000 }, 300000 }, F_Cu );
        InsertTrack( board, trace );
        return via;
    };
    auto* left = makeBranch( 1000000, 2000000 );
    auto* right = makeBranch( 5000000, 4000000 );
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_REQUIRE( BackViaContact( board, *left ) && BackViaContact( board, *right ) );
    SELECTED_GAP_WITNESS witness{ { left->m_Uuid.AsStdString(), right->m_Uuid.AsStdString() }, 1, 1, true };
    witness.reportedItems = witness.endpoints;
    ROUTE route{ left->m_Uuid.AsStdString(), "Supply", { { KIID().AsStdString(), "B.Cu",
                { 2000000, 1000000 }, { 4000000, 1000000 }, 300000 } } };
    auto asReportedTracks = witness;
    for( PCB_VIA* via : { left, right } )
    {
        const auto tracks = board.GetConnectivity()->GetConnectedTracks( via );
        BOOST_REQUIRE_EQUAL( tracks.size(), 1u );
        auto* track = tracks.front();
        BOOST_REQUIRE( track->Type() == PCB_TRACE_T );
        asReportedTracks.reportedItems[via == left ? 0 : 1] = track->m_Uuid.AsStdString();
        const auto center = via->GetPosition();
        const auto asVia = GapEnd( board, *net, via, center, &route, &witness );
        const auto asTrace = GapEnd( board, *net, track, center, &route, &witness );
        BOOST_REQUIRE( asVia && std::get<0>( *asVia ) == via->m_Uuid );
        BOOST_CHECK( asTrace == asVia );
        BOOST_CHECK( !GapEnd( board, *net, track, center + VECTOR2I( 1, 0 ), &route, &witness ) );
        const auto farEnd = track->GetEnd() == center ? track->GetStart() : track->GetEnd();
        const auto other = GapEnd( board, *net, track, farEnd, &route, &witness );
        BOOST_CHECK( other && std::get<0>( *other ) == track->m_Uuid );
    }
    const auto source = SelectedGapGraph( board, 64, route, witness );
    auto newTrack = NewTrack( board, *net, route.segments.front(), B_Cu );
    InsertTrack( board, newTrack );
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto joined = SelectedGapGraph( board, 65, route, witness );
    BOOST_REQUIRE_EQUAL( source.copper.opens, 1 );
    BOOST_REQUIRE_EQUAL( joined.copper.opens, 0 );
    BOOST_REQUIRE_EQUAL( source.airwires.at( route.net ).size(), 1u );
    BOOST_REQUIRE( VerifiedSelectedGap( board, source, joined, route, witness ) );
    BOOST_CHECK( VerifiedSelectedGap( board, source, joined, route, asReportedTracks ) );
    auto mixed = witness;
    mixed.reportedItems[1] = asReportedTracks.reportedItems[1];
    BOOST_CHECK( VerifiedSelectedGap( board, source, joined, route, mixed ) );
    auto misplaced = asReportedTracks;
    std::swap( misplaced.reportedItems[0], misplaced.reportedItems[1] );
    BOOST_CHECK( !VerifiedSelectedGap( board, source, joined, route, misplaced ) );
    misplaced = asReportedTracks;
    misplaced.reportedItems[0] = route.segments.front().uuid;
    BOOST_CHECK( !VerifiedSelectedGap( board, source, joined, route, misplaced ) );
    auto wrong = route;
    wrong.segments.front().layer = "F.Cu";
    BOOST_CHECK( !VerifiedSelectedGap( board, source, joined, wrong, witness ) );
    wrong = route;
    wrong.segments.front().end[0] += 1;
    BOOST_CHECK( !VerifiedSelectedGap( board, source, joined, wrong, witness ) );
    wrong = route;
    wrong.net = "Other";
    BOOST_CHECK( !VerifiedSelectedGap( board, source, joined, wrong, witness ) );
    auto lost = joined;
    lost.copper.terminals.erase( right->m_Uuid.AsStdString() );
    BOOST_CHECK( !VerifiedSelectedGap( board, source, lost, route, witness ) );
    left->SetIsFree( true );
    BOOST_CHECK( !VerifiedSelectedGap( board, source, joined, route, witness ) );
}

BOOST_AUTO_TEST_CASE( SelectedBridgeResolvesOnlyTheTwoIsolatedFrontPads )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PCB_ROUTE_DETAIL;
    BOARD board;
    board.SetCopperLayerCount( 4 );
    auto* line = new NETINFO_ITEM( &board, wxS( "LINE" ), 1 );
    auto* other = new NETINFO_ITEM( &board, wxS( "OTHER" ), 2 );
    board.Add( line );
    board.Add( other );
    const auto add = [&]( NETINFO_ITEM* net, int x, int y ){
        auto fp = std::make_unique<FOOTPRINT>( &board );
        auto* pad = new PAD( fp.get() );
        pad->SetNumber( wxS( "1" ) );
        pad->SetAttribute( PAD_ATTRIB::SMD );
        pad->SetLayerSet( LSET( { F_Cu } ) );
        pad->SetSize( PADSTACK::ALL_LAYERS, { 500000, 500000 } );
        pad->SetPosition( { x * 1000000, y * 1000000 } );
        pad->SetNet( net );
        fp->Add( pad );
        board.Add( fp.release() );
    };
    for( int x : { 2, 9 } )
    {
        add( line, x, 2 );
        add( other, x, 6 );
    }
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto original = PhysicalPartition( board, 64, true );
    BOOST_REQUIRE_EQUAL( original.opens, 2 );
    BOOST_CHECK( !ThroughViaEnds( board, original.pads, true ) );
    BOOST_CHECK( !ThroughViaEnds( board, original.pads, false, "LINE" ) );
    const auto ends = ThroughViaEnds( board, original.pads, true, "LINE" );
    BOOST_REQUIRE( ends && ends->net == "LINE" );
    auto trace = NewTrack( board, *line,
            { KIID().AsStdString(), "F.Cu", { 2000000, 2000000 }, { 3000000, 2000000 }, 200000 }, F_Cu );
    InsertTrack( board, trace );
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_CHECK( !ThroughViaEnds( board, original.pads, true, "LINE" ) );
    BOOST_CHECK( ThroughViaEnds( board, original.pads, true, "OTHER" ).has_value() );
}
