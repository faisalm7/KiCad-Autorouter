// SPDX-License-Identifier: GPL-3.0-or-later
// Run in the pinned PCB test runtime, which owns the KiCad settings and wx context.
#include <widgets/copperpath_pcb_footprint_transaction.h>
#include <generators/pcb_tuning_pattern.h>

#include <boost/test/unit_test.hpp>

BOOST_AUTO_TEST_CASE( LastGapViaMustBeTheOnlyConnectionBetweenTheTwoOriginalGroups )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PCB_ROUTE_DETAIL;
    BOARD board;
    board.SetCopperLayerCount( 2 );
    auto* signal = new NETINFO_ITEM( &board, wxS( "SIG" ), 1 );
    board.Add( signal );
    for( int x : { 2, 5, 10 } )
    {
        auto fp = std::make_unique<FOOTPRINT>( &board );
        auto* pad = new PAD( fp.get() );
        pad->SetNumber( wxS( "1" ) );
        pad->SetAttribute( x == 10 ? PAD_ATTRIB::PTH : PAD_ATTRIB::SMD );
        pad->SetLayerSet( x == 10 ? LSET::AllCuMask() : LSET( { F_Cu } ) );
        pad->SetSize( PADSTACK::ALL_LAYERS, { 800000, 800000 } );
        pad->SetDrillSize( x == 10 ? VECTOR2I( 400000, 400000 ) : VECTOR2I( 0, 0 ) );
        pad->SetPosition( { x * 1000000, 3000000 } );
        pad->SetNet( signal );
        fp->Add( pad );
        board.Add( fp.release() );
    }
    const auto trace = [&]( int x, int end, PCB_LAYER_ID side, int y = 3000000 ){
        ROUTE_SEGMENT s{ KIID().AsStdString(), side == F_Cu ? "F.Cu" : "B.Cu",
                         {x,y}, {end,y}, 200000, "SIG" };
        auto t = NewTrack( board, *signal, s, side );
        InsertTrack( board, t );
        return s;
    };
    const auto retained = trace( 5000000, 2000000, F_Cu );
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto original = PhysicalPartition( board, 64, true );
    BOOST_REQUIRE_EQUAL( original.opens, 1 );
    const auto ends = TerminalViaEnds( board, original.pads, 200000 );
    BOOST_REQUIRE( ends && ends->front[0] == 5000000 && ends->other[0] == 10000000 );
    BOOST_CHECK( !ThroughViaEnds( board, original.pads, false ) );
    BOOST_CHECK( !TerminalViaEnds( board, original.pads, 210000 ) );
    ROUTE proposal{ "[]", "", { trace( 5000000, 7000000, F_Cu ), trace( 10000000, 7000000, B_Cu ) } };
    proposal.combined = proposal.outerFaces = proposal.terminalEscape = true;
    proposal.sourceOpens = 1;
    proposal.affectedNets = { "SIG" };
    proposal.via = ROUTE_VIA{ KIID().AsStdString(), "SIG", { 7000000,3000000 }, 600000,300000 };
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto legs = PhysicalPartition( board, 64, true );
    BOOST_CHECK( legs.pads == original.pads && legs.opens == 1 );
    BOOST_CHECK( legs.terminals.at( proposal.segments[0].uuid ) == original.terminals.at( retained.uuid ) );
    BOOST_CHECK_EQUAL( legs.terminals.at( proposal.segments[1].uuid ).size(), 1 );
    auto hole = NewThroughVia( board, *proposal.via );
    InsertTrack( board, hole );
    BOOST_REQUIRE( board.BuildConnectivity() );
    const auto completed = PhysicalPartition( board, 64, true );
    proposal.padGroups = completed.pads;
    BOOST_REQUIRE( completed.opens == 0 && NewViaContacts( board, proposal ) );
    BOOST_REQUIRE( VerifiedMerges( original, completed, proposal, {} ) );
    auto wrong = proposal;
    wrong.segments[0].uuid = retained.uuid;
    BOOST_CHECK( !NewViaContacts( board, wrong ) );
    trace( 7100000, 8100000, F_Cu, 3100000 );
    BOOST_REQUIRE( board.BuildConnectivity() );
    BOOST_CHECK( !NewViaContacts( board, proposal ) ); // A third, off-centre contact.
}

BOOST_AUTO_TEST_CASE( ReloadCanMoveASegmentPastAViaOnlyWhenBothRecordsAreIntact )
{
    using namespace COPPERPATH_NATIVE;
    const std::string via = R"((via (at 3 4) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "/A") (uuid "ac50c791-5d43-433b-9289-c0564eaf791f")))";
    const std::string track = R"((segment (start 1 2) (end 3 4) (width 0.3) (layer "F.Cu") (net "/B") (uuid "8e12d374-7746-45ce-b551-06d336795758")))";
    auto board = []( const std::string& a, const std::string& b ){
        return "(kicad_pcb\n\t(title_block (title \"A\"))\n\t" + a + "\n\t" + b + "\n)";
    };
    const auto original = board( via, track );
    const auto reordered = board( track, via );
    BOOST_REQUIRE( SameDetachedPcb( original, reordered ) );
    for( const std::string value : { "0.4", "0.8", "3 4", "B.Cu", "/A", "ac50", "0.3", "/B", "8e12", "title" } )
    {
        auto changed = reordered;
        BOOST_REQUIRE( changed.find( value ) != std::string::npos );
        changed[changed.find( value ) + value.size() - 1] = '9';
        BOOST_CHECK( !SameDetachedPcb( original, changed ) );
    }

    auto duplicate = via;
    duplicate.replace( duplicate.find( "ac50" ), 36, track, track.find( "8e12" ), 36 );
    BOOST_CHECK( !SameDetachedPcb( board( duplicate, track ), board( track, duplicate ) ) );
}

BOOST_AUTO_TEST_CASE( FabricationCaptureUsesOnlyThePinnedNativeFootprintMembers )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PROJECT_COPY;
    const auto root = fs::canonical( fs::temp_directory_path() ) / ( "copperpath-pcb-footprints-" + KIID().AsStdString() );
    BOOST_REQUIRE( mkdir( root.c_str(), 0700 ) == 0 );
    FD project( open( root.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
    const fs::path board = root / "Example.kicad_pcb";
    const std::string path = "lib.pretty/Connector.kicad_mod";
    const std::string table = "(fp_lib_table (version 7))", part = "(footprint \"Connector\")";
    Write( project.fd, "fp-lib-table", table );
    BOOST_REQUIRE( mkdirat( project.fd, "lib.pretty", 0700 ) == 0 );
    FD lib( openat( project.fd, "lib.pretty", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
    const auto session = [&]( const char* name, const nlohmann::json& pins ){
        BOOST_REQUIRE( mkdirat( project.fd, name, 0700 ) == 0 );
        FD dir( openat( project.fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
        const auto record = nlohmann::json{ { "schema", 1 }, { "document", board.string() }, { "members", pins } }.dump();
        Write( dir.fd, "project-footprints.json", record );
        return std::pair{ root / name, Sha256Hex( record ) };
    };
    nlohmann::json pins{ { "fp-lib-table", Sha256Hex( table ) }, { path, "missing" } };
    auto [missing, missingHash] = session( "missing", pins );
    BOOST_CHECK( PcbFootprintPackageDigests( board, missing, missingHash ) == pins );
    BOOST_REQUIRE( symlinkat( "absent.kicad_mod", lib.fd, "Connector.kicad_mod" ) == 0 );
    BOOST_CHECK_THROW( PcbFootprintPackageDigests( board, missing, missingHash ), CAPTURE_REFUSAL );
    BOOST_REQUIRE( unlinkat( lib.fd, "Connector.kicad_mod", 0 ) == 0 );
    Write( lib.fd, "Connector.kicad_mod", part );
    BOOST_CHECK_THROW( PcbFootprintPackageDigests( board, missing, missingHash ), CAPTURE_REFUSAL );
    pins[path] = Sha256Hex( part );
    auto [complete, completeHash] = session( "complete", pins );
    BOOST_CHECK( PcbFootprintPackageDigests( board, complete, completeHash ) == pins );
    BOOST_CHECK_THROW( PcbProjectDigests( wxString::FromUTF8( board.string() ) ), CAPTURE_REFUSAL );
    BOOST_CHECK_THROW( PcbFootprintPackageDigests( root / "Other.kicad_pcb", complete, completeHash ), CAPTURE_REFUSAL );
    BOOST_REQUIRE( renameat( lib.fd, "Connector.kicad_mod", lib.fd, "original" ) == 0 );
    Write( lib.fd, "Connector.kicad_mod", part );
    BOOST_CHECK_THROW( PcbFootprintPackageDigests( board, complete, completeHash ), CAPTURE_REFUSAL );
    fs::remove_all( root );
}

BOOST_AUTO_TEST_CASE( FabricationCaptureRequiresPortableProjectRelativePaths )
{
    using COPPERPATH_NATIVE::PcbFootprintMemberPath;
    BOOST_CHECK( PcbFootprintMemberPath( "Subfolder/Parts/Headers.pretty/J1 - rev[2].kicad_mod" ) );
    for( const auto* bad : { "../lib.pretty/A.kicad_mod", "/lib.pretty/A.kicad_mod", "a//lib.pretty/A.kicad_mod",
                             "a.pretty/nested.pretty/A.kicad_mod", "a/b/c/d/e.pretty/A.kicad_mod",
                             "a.pretty/../A.kicad_mod", "a.pretty/A:.kicad_mod", "a.pretty/A .kicad_mod" } )
        BOOST_CHECK( !PcbFootprintMemberPath( bad ) );
}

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

namespace
{
PAD& AddReadbackPad( BOARD& board, const wxString& reference, const KIID* id = nullptr )
{
    auto footprint = std::make_unique<FOOTPRINT>( &board );
    footprint->SetReference( reference );
    footprint->SetValue( wxS( "4K7" ) );
    auto pad = std::make_unique<PAD>( footprint.get() );
    pad->SetNumber( wxS( "1" ) );
    if( id ) pad->SetUuid( *id );
    PAD& result = *pad;
    footprint->Add( pad.release(), ADD_MODE::BULK_APPEND );
    board.Add( footprint.release(), ADD_MODE::BULK_APPEND, true );
    return result;
}
}

BOOST_AUTO_TEST_CASE( TrackWidthApprovalRequiresTheEntireUnlockedPath )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PCB_ROUTE_DETAIL;
    BOARD board;
    auto* net = new NETINFO_ITEM( &board, wxS( "Feed" ), 1 );
    board.Add( net );
    auto endpoint = [&]( const char* name, int x ) -> std::string {
        auto& pad = AddReadbackPad( board, name );
        pad.SetAttribute( PAD_ATTRIB::SMD );
        pad.SetLayerSet( LSET( { F_Cu } ) );
        pad.SetPosition( { x, 1000000 } );
        pad.SetNet( net );
        return pad.m_Uuid.AsStdString();
    };
    auto pin = endpoint( "R1", 1000000 );
    endpoint( "R2", 3000000 );
    WIDTH_CHANGE change{ pin, "Feed", {}, {}, {}, {},
                         {{1000000,1000000},{2000000,1000000},{3000000,1000000}},
                         {350000,500000}, 2 };
    for( int i : {1,0} )
    {
        auto trace = NewTrack( board, *net, { KIID().AsStdString(), "F.Cu",
                         change.path[i+1], change.path[i], 300000 }, F_Cu );
        InsertTrack( board, trace );
    }
    const auto updates = WidthChanges( board, change );
    BOOST_REQUIRE_EQUAL( updates.size(), 2 );
    BOOST_CHECK( updates.front().first->GetStart().x == 2000000 && updates.front().second == 350000 );
    BOOST_CHECK( updates.back().first->GetStart().x == 3000000 && updates.back().second == 500000 );
    auto* first = updates.front().first;
    first->SetLocked( true );
    BOOST_CHECK_THROW( WidthChanges( board, change ), CAPTURE_REFUSAL );
    first->SetLocked( false );
    change.widths.front() = 299999;
    BOOST_CHECK_THROW( WidthChanges( board, change ), CAPTURE_REFUSAL );
    change.widths.front() = 350000;
    change.selection = KIID().AsStdString();
    BOOST_CHECK_THROW( WidthChanges( board, change ), CAPTURE_REFUSAL );
    change.selection = pin;
    BOOST_CHECK( WidthChanges( board, change ) == updates );
    auto branch = NewTrack( board, *net, { KIID().AsStdString(), "F.Cu",
                            change.path[1], {2000000,2000000}, 300000 }, F_Cu );
    InsertTrack( board, branch );
    BOOST_CHECK_THROW( WidthChanges( board, change ), CAPTURE_REFUSAL );
    BOOST_CHECK( first->GetWidth() == 300000 );
}

BOOST_AUTO_TEST_CASE( PairedWidthsOnlyTouchTheReviewedBranches )
{
    using namespace COPPERPATH_NATIVE;
    using namespace PCB_ROUTE_DETAIL;
    BOARD board;
    auto* feed = new NETINFO_ITEM( &board, wxS( "A" ), 1 );
    auto* back = new NETINFO_ITEM( &board, wxS( "B" ), 2 );
    board.Add( feed );
    board.Add( back );
    auto endpoint = [&]( NETINFO_ITEM* net, const char* ref, int x, int y ){
        auto& pad = AddReadbackPad( board, ref );
        pad.SetAttribute( PAD_ATTRIB::SMD );
        pad.SetLayerSet( LSET( { F_Cu } ) );
        pad.SetPosition( { x, y } );
        pad.SetNet( net );
        return pad.m_Uuid.AsStdString();
    };
    const int mm = 1000000;
    auto selected = endpoint( feed, "R1", mm, mm );
    endpoint( feed, "R2", 3*mm, mm );
    endpoint( feed, "R3", 2*mm, 2*mm );
    endpoint( back, "R4", mm, 4*mm );
    endpoint( back, "R5", 3*mm, 4*mm );
    WIDTH_CHANGE change{ selected, "A", {}, {}, {}, {},
                    {{mm,mm},{2*mm,mm},{3*mm,mm}}, {400000,500000}, 2,
                    RETURN_WIDTHS{ "B", {"R1.1","R2.1","R5.1","R4.1"},
                                    {{mm,4*mm},{3*mm,4*mm}}, {400000},400000 } };
    auto add = [&]( NETINFO_ITEM* net, std::array<int,2> u, std::array<int,2> v, int width ){
        auto t = NewTrack( board, *net, { KIID().AsStdString(), "F.Cu", u, v, width }, F_Cu );
        InsertTrack( board, t );
    };
    add( feed, change.path[2], change.path[1], 500000 );
    add( feed, change.path[1], {2*mm,2*mm}, 300000 );
    add( feed, change.path[0], change.path[1], 300000 );
    add( back, change.paired->path[1], change.paired->path[0], 300000 );
    const auto edits = WidthChanges( board, change );
    BOOST_REQUIRE_EQUAL( edits.size(), 2 );
    BOOST_CHECK( edits.front().first->GetStart().x == mm && edits.back().first->GetNet() == back );
    edits.back().first->SetLocked( true );
    BOOST_CHECK_THROW( WidthChanges( board, change ), CAPTURE_REFUSAL );
    edits.back().first->SetLocked( false );
    for( int i=0; i<5; ++i )
    {
        auto stale = change;
        if( i == 0 ) stale.paired->terminals[2] = "R3.1";
        if( i == 1 ) stale.paired->path[0][1]++;
        if( i == 2 ) stale.paired->widths[0]++;
        if( i == 3 ) stale.widths[1]--;
        if( i == 4 ) stale.path[2] = {2*mm,2*mm};
        BOOST_CHECK_THROW( WidthChanges( board, stale ), CAPTURE_REFUSAL );
    }
    BOOST_CHECK( edits.front().first->GetWidth() == 300000 && edits.back().first->GetWidth() == 300000 );
}

BOOST_AUTO_TEST_CASE( OnlyExplicitReaderScansCanResolvePadsAroundIndexedTuningTraces )
{
    using namespace COPPERPATH_NATIVE;
    BOARD board;
    PAD& pad = AddReadbackPad( board, "R7" );
    auto* pattern = new PCB_TUNING_PATTERN( &board );
    auto* track = new PCB_TRACK( &board );
    board.Add( pattern, ADD_MODE::BULK_APPEND, true );
    board.Add( track, ADD_MODE::BULK_APPEND, true );
    wxString reason;
    const auto lookup = [&]{
        return SnapshotPad( board, "R7", "1", reason, pad.m_Uuid.AsStdString(), PAD_SCAN::COPPER_SNAPSHOT );
    };
    BOOST_CHECK( InspectionPadScan( false, false ) == PAD_SCAN::STANDARD );
    BOOST_CHECK( InspectionPadScan( false, true ) == PAD_SCAN::STANDARD );
    BOOST_CHECK( InspectionPadScan( true, false, true ) == PAD_SCAN::STANDARD );
    BOOST_CHECK( InspectionPadScan( true, true, true ) == PAD_SCAN::COPPER_SNAPSHOT );
    const auto live = [&]{
        return SnapshotPad( board, "R7", "1", reason, {}, InspectionPadScan( true, false ) );
    };
    BOOST_CHECK( !lookup() ); // no members
    BOOST_CHECK( !live() );
    pattern->AddItem( track );
    BOOST_REQUIRE( lookup() == &pad );
    BOOST_REQUIRE( live() == &pad );
    BOOST_CHECK( !SnapshotPad( board, "R7", "1", reason, {}, PAD_SCAN::STANDARD ) );
    BOOST_CHECK( !ReadablePcbPad( board, pad, true ) );
    PCB_TRACK outside( &board );
    pattern->AddItem( &outside );
    BOOST_CHECK( !lookup() );
    BOOST_CHECK( !live() );
    pattern->RemoveItem( &outside );
    pattern->AddItem( &pad );
    BOOST_CHECK( !lookup() );
    BOOST_CHECK( !live() );
    pattern->RemoveItem( &pad );
    track->SetParentGroup( nullptr );
    BOOST_CHECK( !lookup() );
    BOOST_CHECK( !live() );
    track->SetParentGroup( pattern );
    BOOST_REQUIRE( lookup() == &pad );
    board.UncacheItemById( track->m_Uuid );
    BOOST_CHECK( !lookup() );
    BOOST_CHECK( !live() );
    pattern->RemoveItem( track );

    BOARD collision;
    auto* ambiguous = new PCB_TUNING_PATTERN( &collision );
    auto* member = new PCB_TRACK( &collision );
    collision.Add( ambiguous, ADD_MODE::BULK_APPEND, true );
    collision.Add( member, ADD_MODE::BULK_APPEND, true );
    ambiguous->AddItem( member );
    // The setter rejects duplicates after attachment. Construct the conflicting
    // pad before insertion, as a malformed imported footprint could do.
    PAD& another = AddReadbackPad( collision, "U3", &ambiguous->m_Uuid );
    BOOST_REQUIRE( ambiguous->m_Uuid == another.m_Uuid );
    BOOST_REQUIRE( collision.GetCachedItemById( another.m_Uuid ) == &another );
    BOOST_CHECK( !ReadablePcbPad( collision, another, true, PAD_SCAN::COPPER_SNAPSHOT ) );
    BOOST_CHECK( !ReadablePcbPad( collision, another, true, PAD_SCAN::NET_READER ) );
    ambiguous->RemoveItem( member );
}

BOOST_AUTO_TEST_CASE( AddressLookupRequiresUniqueFootprintAndPhysicalPad )
{
    using namespace COPPERPATH_NATIVE;
    BOARD board;
    wxString error;
    PAD& pad = AddReadbackPad( board, wxS( "J8" ) );
    auto* fp = pad.GetParentFootprint();
    fp->SetLocked( true );
    pad.SetNumber( wxS( "A06" ) );
    BOOST_CHECK( SnapshotPad( board, "j8", "a06", error ) == &pad && error.empty() );
    BOOST_CHECK( SnapshotPad( board, "j8", "a06", error, {}, PAD_SCAN::STANDARD ) == &pad && error.empty() );
    BOOST_CHECK( fp->IsLocked() );
    BOOST_CHECK( SnapshotPad( board, "J8", "A06", error, pad.m_Uuid.AsStdString() ) == &pad && error.empty() );
    BOOST_CHECK( !SnapshotPad( board, "J8", "A06", error, pad.GetParentFootprint()->m_Uuid.AsStdString() )
                 && error.Contains( "identity changed" ) );
    BOOST_CHECK( !SnapshotPad( board, "J8", "A6", error ) && error.Contains( "No such pad" ) );
    BOOST_CHECK( !SnapshotPad( board, "J9", "A06", error ) && error.Contains( "component" ) );
    auto stacked = std::make_unique<PAD>( fp );
    stacked->SetNumber( "a06" );
    fp->Add( stacked.release(), ADD_MODE::BULK_APPEND );
    BOOST_CHECK( !SnapshotPad( board, "J8", "A06", error ) && error.Contains( "Several" ) );
    BOOST_CHECK( !SnapshotPad( board, "J8", "A06", error, {}, PAD_SCAN::STANDARD ) && error.Contains( "Several" ) );
    AddReadbackPad( board, "j8" );
    BOOST_CHECK( !SnapshotPad( board, "J8", "1", error ) && error.Contains( "more than once" ) );
    BOARD collision;
    PAD& first = AddReadbackPad( collision, "R1" );
    AddReadbackPad( collision, "R2", &first.m_Uuid );
    BOOST_CHECK( !SnapshotPad( collision, "R1", "1", error ) && !error.empty() );
    BOOST_CHECK( !SnapshotPad( collision, "R2", "1", error ) && !error.empty() );
    BOOST_CHECK( !SnapshotPad( collision, "R2", "1", error, {}, PAD_SCAN::STANDARD ) && !error.empty() );
    BOARD inspected;
    PAD& measured = AddReadbackPad( inspected, "R22" );
    const auto destination = measured.m_Uuid.AsStdString();
    BOOST_CHECK( !PadLookupAllowed( false, "U1", "5", destination ) );
    BOOST_CHECK( DirectSupplyPad( true, false, "U1", "5", destination, PCB_FIRST_REVIEW ) );
    BOOST_CHECK( DirectSupplyPad( true, false, "U1", "8", destination, PCB_POWER_REVIEW ) );
    BOOST_CHECK( !DirectSupplyPad( false, false, "U1", "5", destination, PCB_FIRST_REVIEW ) );
    BOOST_CHECK( !DirectSupplyPad( true, true, "U1", "5", destination, PCB_FIRST_REVIEW ) );
    BOOST_CHECK( !DirectSupplyPad( true, false, "U1", "5", {}, PCB_FIRST_REVIEW ) );
    BOOST_CHECK( !DirectSupplyPad( true, false, "U1", "A", destination, PCB_FIRST_REVIEW ) );
    BOOST_CHECK( !DirectSupplyPad( true, false, "U1", "5", destination, "Compare pad U1.5" ) );
    BOOST_CHECK( !DirectSupplyPad( true, false, "U1", "5", destination, PCB_ASSEMBLY_REVIEW ) );
    BOOST_REQUIRE( PadLookupAllowed( false, "R22", "1", destination ) );
    BOOST_CHECK( PadLookupAllowed( false, "C8", "1", destination ) );
    BOOST_CHECK( !PadLookupAllowed( false, "J8", "1", destination ) );
    BOOST_CHECK( PadLookupAllowed( false, "J8", "1", destination, "Compare pad J8.1" ) );
    BOOST_CHECK( !PadLookupAllowed( true, "J8", "1", destination, "Compare pad J8.1" ) );
    BOOST_CHECK( !PadLookupAllowed( false, "J8", "2", destination, "Compare pad J8.1" ) );
    BOOST_CHECK( !PadLookupAllowed( false, "J7", "1", destination, "Compare pad J8.1" ) );
    BOOST_CHECK( !PadLookupAllowed( false, "J8", "1", "", "Compare pad J8.1" ) );
    BOOST_CHECK( !PadLookupAllowed( false, "J8", "1", destination, "Compare pad J8.1 and edit" ) );
    const std::string cable = "Check j8 against 1=GND, 3=/DATA";
    BOOST_CHECK( PadLookupAllowed( false, "J8", "3", destination, cable ) );
    BOOST_CHECK( !PadLookupAllowed( false, "R22", "1", destination, cable ) );
    BOOST_CHECK( !PadLookupAllowed( false, "J8", "2", destination, cable ) );
    BOOST_CHECK( !PadLookupAllowed( false, "J8", "3", {}, cable ) );
    BOOST_CHECK( !PadLookupAllowed( true, "J8", "3", destination, cable ) );
    BOOST_CHECK( !PadLookupAllowed( false, "C8", "2", destination ) );
    BOOST_CHECK( !PadLookupAllowed( false, "C8", "1", "stale" ) );
    BOOST_CHECK( PadLookupAllowed( false, "J8", "A06", {} ) );
    BOOST_CHECK( PadLookupAllowed( true, "J8", "A06", destination ) );
    BOOST_CHECK( SnapshotPad( inspected, "R22", "1", error, destination, PAD_SCAN::STANDARD ) == &measured );
    BOOST_CHECK( !SnapshotPad( inspected, "R22", "1", error, pad.m_Uuid.AsStdString(), PAD_SCAN::STANDARD )
                 && error.Contains( "identity changed" ) );
    BOOST_CHECK( !SnapshotPad( collision, "R2", "1", error, first.m_Uuid.AsStdString(), PAD_SCAN::STANDARD ) );
}

BOOST_AUTO_TEST_CASE( ReadOnlyPadSelectionFollowsAttachedOwnerAfterFootprintUndoImage )
{
    using namespace COPPERPATH_NATIVE;
    BOARD board;
    PAD& pad = AddReadbackPad( board, wxS( "R1" ) );
    FOOTPRINT* owner = pad.GetParentFootprint();
    BOOST_REQUIRE( FootprintIndexMatches( board, *owner ) );
    BOOST_REQUIRE( ReadablePcbPad( board, pad, false ) && ReadablePcbPad( board, pad, true ) );

    std::unique_ptr<EDA_ITEM> undo( BOARD_COMMIT::MakeImage( owner ) );
    auto* image = dynamic_cast<FOOTPRINT*>( undo.get() );
    BOOST_REQUIRE( image && image != owner && image->m_Uuid == owner->m_Uuid );
    BOOST_REQUIRE_EQUAL( image->Pads().size(), 1U );
    PAD& detached = *image->Pads().front();
    BOOST_REQUIRE( &detached != &pad && detached.m_Uuid == pad.m_Uuid && detached.GetBoard() == &board );
    // Reproduce the legacy index state even in an editor with the corrected Undo image.
    board.CacheItemById( &detached );
    BOOST_REQUIRE( board.GetCachedItemById( pad.m_Uuid ) == &detached );
    owner->SetValue( wxS( "5K1" ) );
    BOOST_REQUIRE( owner->GetValue() == wxS( "5K1" ) && image->GetValue() == wxS( "4K7" ) );
    const auto index = board.GetItemByIdCache();
    const int timestamp = board.GetTimeStamp();
    for( bool verifyIdentity : { false, true } )
    {
        BOOST_CHECK( ReadablePcbPad( board, pad, verifyIdentity ) );
        BOOST_CHECK( !ReadablePcbPad( board, detached, verifyIdentity ) );
    }
    BOOST_CHECK( board.GetItemByIdCache() == index );
    BOOST_CHECK_EQUAL( board.GetTimeStamp(), timestamp );
    BOOST_CHECK( !FootprintIndexMatches( board, *owner ) );
    BOOST_CHECK( !IndexedPadPropertiesOwner( board, pad, pad.m_Uuid.AsStdString(), owner->m_Uuid.AsStdString() ) );
    BOOST_CHECK( !IndexedPadPropertiesOwner( board, detached, pad.m_Uuid.AsStdString(), owner->m_Uuid.AsStdString() ) );
    BOOST_CHECK( board.GetItemByIdCache() == index );

    undo.reset(); // Destruction also leaves a valid live pad without an index entry.
    BOOST_REQUIRE( !board.GetItemByIdCache().contains( pad.m_Uuid ) );
    BOOST_CHECK( ReadablePcbPad( board, pad, true ) );
    BOOST_CHECK( !board.GetItemByIdCache().contains( pad.m_Uuid ) );

    std::unique_ptr<EDA_ITEM> padImage( BOARD_COMMIT::MakeImage( &pad ) );
    auto* loose = dynamic_cast<PAD*>( padImage.get() );
    BOOST_REQUIRE( loose && loose->GetParent() == owner && loose->m_Uuid == pad.m_Uuid );
    board.CacheItemById( loose ); // Even an indexed clone naming the live footprint is still detached.
    BOOST_CHECK( !ReadablePcbPad( board, *loose, false ) );
    BOOST_CHECK( !ReadablePcbPad( board, *loose, true ) );
    BOOST_CHECK( ReadablePcbPad( board, pad, true ) );
    BOOST_CHECK( board.GetCachedItemById( pad.m_Uuid ) == loose );
}

BOOST_AUTO_TEST_CASE( ReadOnlyPadSelectionRejectsAmbiguousLiveIdentity )
{
    using namespace COPPERPATH_NATIVE;
    BOARD board;
    PAD& first = AddReadbackPad( board, wxS( "R1" ) );
    PAD& second = AddReadbackPad( board, wxS( "R2" ), &first.m_Uuid );
    BOOST_REQUIRE( board.GetCachedItemById( first.m_Uuid ) == &second );
    BOOST_CHECK( !ReadablePcbPad( board, first, false ) );
    BOOST_CHECK( !ReadablePcbPad( board, first, true ) );
    BOOST_CHECK( !ReadablePcbPad( board, second, true ) );

    second.SetUuid( KIID() );
    BOOST_REQUIRE( ReadablePcbPad( board, first, true ) );
    auto outline = std::make_unique<PCB_SHAPE>( &board, SHAPE_T::RECTANGLE );
    outline->SetLayer( Edge_Cuts );
    outline->SetUuid( first.GetParentFootprint()->m_Uuid );
    board.Add( outline.release(), ADD_MODE::BULK_APPEND, true );
    BOOST_CHECK( !ReadablePcbPad( board, first, false ) );
    BOOST_CHECK( !ReadablePcbPad( board, first, true ) );
}

BOOST_AUTO_TEST_CASE( PadPropertiesRequiresTheExactSelectedPadAndCompleteFootprintIndex )
{
    using namespace COPPERPATH_NATIVE;
    BOARD board;
    PAD& pad = AddReadbackPad( board, wxS( "R1" ) );
    FOOTPRINT* owner = pad.GetParentFootprint();
    PAD& other = AddReadbackPad( board, wxS( "R2" ) );
    const auto padId = pad.m_Uuid.AsStdString(), ownerId = owner->m_Uuid.AsStdString();
    const auto check = [&]{ return IndexedPadPropertiesOwner( board, pad, padId, ownerId ); };
    BOOST_REQUIRE( check() == owner );
    BOOST_CHECK( !IndexedPadPropertiesOwner( board, other, padId, ownerId ) );
    BOOST_CHECK( !IndexedPadPropertiesOwner( board, pad, padId, other.GetParentFootprint()->m_Uuid.AsStdString() ) );
    pad.SetLocked( true );
    BOOST_CHECK( !check() );
    pad.SetLocked( false );
    owner->SetLocked( true );
    BOOST_CHECK( !check() );
    owner->SetLocked( false );
    BOOST_REQUIRE( check() == owner );

    board.UncacheItemById( owner->Value().m_Uuid );
    const auto index = board.GetItemByIdCache();
    BOOST_REQUIRE( ReadablePcbPad( board, pad, true ) );
    BOOST_CHECK( !check() );
    BOOST_CHECK( board.GetItemByIdCache() == index );
}

BOOST_AUTO_TEST_CASE( DenseSnapshotVerifiesLateOwnersAndRefusesIncompleteScans )
{
    using namespace COPPERPATH_NATIVE;
    BOARD board;
    PAD& pad = AddReadbackPad( board, wxS( "J1" ) );
    const auto inspect = [&]{ return ReadablePcbPad( board, pad, true, PAD_SCAN::COPPER_SNAPSHOT ); };
    const auto addDrawing = [&]() {
        auto* shape = new PCB_SHAPE( &board, SHAPE_T::RECTANGLE );
        shape->SetLayer( Edge_Cuts );
        board.Add( shape, ADD_MODE::BULK_APPEND, true );
        return shape;
    };
    size_t count = 1;
    for( const auto* net : board.GetNetInfo() )
        if( net ) ++count;
    board.RunOnChildren( [&]( const BOARD_ITEM* ){ ++count; }, RECURSE_MODE::RECURSE );
    BOOST_REQUIRE_LT( count, 8192u );
    for( ; count < 8192; ++count ) addDrawing();
    BOOST_REQUIRE( ReadablePcbPad( board, pad, true ) );
    BOOST_REQUIRE( ReadablePcbPad( board, pad, true, PAD_SCAN::NET_READER ) );
    for( ; count < 16383; ++count ) addDrawing();
    auto* late = addDrawing();
    BOOST_CHECK( !ReadablePcbPad( board, pad, true ) );
    BOOST_CHECK( !ReadablePcbPad( board, pad, true, PAD_SCAN::NET_READER ) );
    BOOST_REQUIRE( inspect() );
    const KIID before = late->m_Uuid;
    // Preserve the cache entry for the real pad while an additional owner uses its ID.
    board.UncacheItemById( before ); // Simulate a live drawing missing from the index.
    late->SetUuid( pad.m_Uuid );
    BOOST_REQUIRE( late->m_Uuid == pad.m_Uuid );
    BOOST_REQUIRE( board.GetCachedItemById( pad.m_Uuid ) == &pad );
    BOOST_CHECK( !inspect() );
    late->SetUuid( pad.GetParentFootprint()->m_Uuid );
    BOOST_CHECK( !inspect() );
    late->SetUuid( before );
    board.CacheItemById( late );
    BOOST_REQUIRE( inspect() );
    addDrawing();
    BOOST_CHECK( !inspect() );
}

BOOST_AUTO_TEST_CASE( ExtendingTheBoardRequiresExactOwnershipOfNewNets )
{
    using namespace COPPERPATH_NATIVE;
    using PCB_FOOTPRINT_DETAIL::CheckNewNets;
    const std::set<wxString> declared{ wxS( "/MID" ) };
    std::map<wxString, std::set<wxString>> owners;
    // A live-only collision leaves no missing donor net. Never overwrite that net.
    BOOST_CHECK_THROW( CheckNewNets( declared, owners, true ), CAPTURE_REFUSAL );
    owners[wxS( "/MID" )].insert( wxS( "R3" ) );
    BOOST_CHECK_NO_THROW( CheckNewNets( declared, owners, false ) );
    BOOST_CHECK_THROW( CheckNewNets( declared, owners, true ), CAPTURE_REFUSAL );
    owners[wxS( "/MID" )].insert( wxS( "R4" ) );
    BOOST_CHECK_NO_THROW( CheckNewNets( declared, owners, true ) );
    const std::set<wxString> wrong{ wxS( "/OTHER" ) };
    BOOST_CHECK_THROW( CheckNewNets( wrong, owners, true ), CAPTURE_REFUSAL );
}
