// SPDX-License-Identifier: GPL-3.0-or-later
// Run in the pinned PCB test runtime, which owns the KiCad settings and wx context.
#include <widgets/copperpath_pcb_footprint_transaction.h>

#include <boost/test/unit_test.hpp>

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
