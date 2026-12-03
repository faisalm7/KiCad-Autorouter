// SPDX-License-Identifier: GPL-3.0-or-later
#include "pcb_move_review.h"

#include <cassert>
#include <fstream>

using namespace COPPERPATH_NATIVE;

static nlohmann::json Proposal( int ceiling )
{
    nlohmann::json limits = { { "min_mv", 4750 }, { "max_mv", 5250 }, { "max_ua", ceiling } };
    return { { "operation", "schematic.indicator.insert" }, { "status", "proposed" },
             { "requires_editor_approval", true }, { "command", "Indicator 4750 5250 " + std::to_string( ceiling ) },
             { "parameters", limits }, { "requirements", limits }, { "conversation", { { "requirements", limits } } } };
}

static void CheckHeldCircuit()
{
    namespace fs = std::filesystem;
    assert( HasResourceHold( 75, "held Another engineering check is running." ) );
    assert( !HasResourceHold( 75, "" ) && !HasResourceHold( 75, "held  " ) );
    assert( !HasResourceHold( 65, "held Memory" ) && !HasResourceHold( 75, "refused Memory" ) );
    assert( IndicatorProposalInputs( Proposal( 2000 ) ).maximumUa == 2000 );
    const auto decision = Proposal( 1800 );
    assert( IndicatorProposalInputs( decision ).maximumUa == 1800 );
    for( const auto& changed : { nlohmann::json{ { "command", "Indicator 4750 5250 2000" } },
                                 nlohmann::json{ { "parameters", { { "max_ua", 2000 } } } },
                                 nlohmann::json{ { "conversation", { { "requirements", { { "max_ua", 1800.0 } } } } } },
                                 nlohmann::json{ { "requirements", { { "min_mv", nullptr } } } } } )
    {
        auto invalid = decision;
        invalid.merge_patch( changed );
        bool refused = false;
        try { IndicatorProposalInputs( invalid ); }
        catch( const std::exception& ) { refused = true; }
        assert( refused );
    }

    const auto root = fs::canonical( fs::temp_directory_path() )
                      / ( "copperpath-held-" + std::to_string( std::chrono::steady_clock::now().time_since_epoch().count() ) );
    const std::string id( 32, 'a' );
    const auto original = root / id, held = root / std::string( 32, 'b' );
    assert( fs::create_directory( root ) && fs::create_directory( original ) && fs::create_directory( held ) );
    const auto write = []( const fs::path& path, const std::string& bytes ){
        std::ofstream file( path, std::ios::binary | std::ios::trunc );
        file << bytes;
        file.close();
        assert( file );
    };
    const auto command = decision.at( "command" ).get<std::string>();
    const std::string sheet = "unsaved source", candidate = "private candidate", send = "original request";
    const auto receipt = nlohmann::json{ { "schema", "copperpath.native-assistant-result/1" }, { "phase", "send" },
                                      { "decision", decision }, { "request_sha256", Sha256Hex( send ) },
                                      { "snapshot_sha256", Sha256Hex( sheet ) } }.dump();
    const auto request = nlohmann::json{ { "request", command }, { "context", {
                { "revision_sha256", Sha256Hex( sheet ) }, { "candidate_sha256", Sha256Hex( candidate ) } } } }.dump();
    const nlohmann::json link{ { "job", id }, { "sha256", Sha256Hex( receipt ) } };
    const std::vector<std::pair<fs::path, std::string>> files{
        { original / "checked-result.json", receipt }, { original / "request.json", send },
        { original / "snapshot.kicad_sch", sheet }, { held / "request.json", request },
        { held / "snapshot.kicad_sch", sheet }, { held / "proposed.kicad_sch", candidate } };
    for( const auto& [path, bytes] : files ) write( path, bytes );
    const auto current = [&](){ return RetainedIndicatorReply( held, link, command, request ); };
    assert( current() );
    for( const auto& [path, bytes] : files )
    {
        write( path, bytes + " changed" );
        assert( !current() );
        write( path, bytes );
    }
    for( const auto& marker : { original / "cancel", held / "cancel", held / "checked-result.json" } )
    {
        write( marker, "stop" );
        assert( !current() );
        fs::remove( marker );
    }
    fs::create_symlink( "absent", held / "cancel" );
    assert( !current() );
    fs::remove( held / "cancel" );
    assert( !RetainedIndicatorReply( held, link, "Indicator 4750 5250 2000", request ) );
    assert( current() );
    for( const auto& file : files ) fs::remove( file.first );
    fs::remove( held );
    fs::remove( original );
    fs::remove( root );
}

int main( int argc, char** argv )
{
    // Verify a captured hold against its actual earlier send without launching a window.
    if( argc == 4 )
    {
        const std::filesystem::path held( argv[1] );
        const auto request = ReadResult( wxString::FromUTF8( ( held / "request.json" ).string() ), 32 * 1024 );
        return RetainedIndicatorReply( held, { { "job", argv[2] }, { "sha256", argv[3] } },
                       nlohmann::json::parse( request ).at( "request" ).get<std::string>(), request ) ? 0 : 1;
    }
    assert( argc == 1 );
    CheckHeldCircuit();
    const wxString decimal = wxNumberFormatter::GetDecimalSeparator();
    for( int expected : { 1, 1607, 1800, 1965, 2000, 4750, 4751, 5250, 100000 } )
        assert( INDICATOR_INPUTS::Milliunits( INDICATOR_INPUTS::Decimal( expected ) ) == expected );
    assert( INDICATOR_INPUTS::Decimal( 1965 ) == wxS( "1" ) + decimal + wxS( "965" ) );
    assert( INDICATOR_INPUTS::Decimal( 4751 ) == wxS( "4" ) + decimal + wxS( "751" ) );
    assert( INDICATOR_INPUTS::Milliunits( wxS( "  +.002000e3 " ) ) == 2000 );
    assert( INDICATOR_INPUTS::Milliunits( wxS( "1965e-3" ) ) == 1965 );
    for( const auto* invalid : { "4.7499999999", "5.2500000001", "1.9649999999", "1.6070000001",
                                 "1.96499999999999999999999999999", "0.0001", "-2", "2 MA", "NaN",
                                 "1e", "1e9999999999999999", "1.9.65", "." } )
        assert( INDICATOR_INPUTS::Milliunits( wxString::FromUTF8( invalid ) ) == 0 );
    const auto tiny = wxS( "0" ) + decimal + wxS( "000001" );
    const MOVE left{ "J1 UUID", { 0, 10000000 }, { -1, 10000000 } };
    const auto summary = MoveSummary( wxS( "J1" ), left );
    assert( summary.Contains( wxS( "J1 left by " ) + tiny + wxS( " mm" ) ) );
    assert( summary.Contains( wxS( "From X 0   Y 10 mm" ) ) );
    assert( summary.Contains( wxS( "To X -" ) + tiny + wxS( "   Y 10 mm" ) ) );
    assert( Millimetres( 2147483647, 1e6 ) == wxS( "2147" ) + decimal + wxS( "483647" ) );
    const MOVE down{ "J2 UUID", { 14000000, 10000000 }, { 14000000, 11000000 } };
    assert( MoveSummary( wxS( "J2" ), down ).Contains( wxS( "J2 down by 1 mm" ) ) );
    const MOVE up{ "J2 UUID", down.to, down.from };
    assert( MoveSummary( wxS( "J2" ), up ).Contains( wxS( "J2 up by 1 mm" ) ) );
}
