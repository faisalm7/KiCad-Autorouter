// SPDX-License-Identifier: GPL-3.0-or-later
// Run with KiCad's schematic objects and a private QA project.
#include <boost/test/unit_test.hpp>
#include <default_values.h>
#include <junction_helpers.h>
#include <pgm_base.h>
#include <project/net_settings.h>
#include <project/project_file.h>
#include <sch_junction.h>
#include <sch_line.h>
#include <sch_screen.h>
#include <sch_sheet.h>
#include <schematic.h>
#include <schematic_settings.h>
#include <settings/settings_manager.h>

BOOST_AUTO_TEST_CASE( MissingWireStylePreservesEndpointsOnOpening )
{
    auto& project = Pgm().GetSettingsManager().Prj();
    SCHEMATIC design( &project );
    design.CreateDefaultScreens();
    auto netClass = project.GetProjectFile().NetSettings()->GetDefaultNetclass();
    const auto previous = netClass->HasWireWidth() ? std::optional<int>( netClass->GetWireWidth() )
                                                    : std::nullopt;
    netClass->SetWireWidth( std::nullopt );
    design.Settings().m_JunctionSizeChoice = 3;
    auto screen = design.GetTopLevelSheets().front()->GetScreen();
    const int fallback = schIUScale.MilsToIU( DEFAULT_WIRE_WIDTH_MILS );
    auto wire = [&]( VECTOR2I a, VECTOR2I b ) {
        auto* line = new SCH_LINE( a, LAYER_WIRE );
        line->SetEndPoint( b );
        line->SetConnectivityDirty( false );
        screen->Append( line );
        BOOST_CHECK_EQUAL( line->GetStroke().GetWidth(), 0 );
        BOOST_CHECK_EQUAL( line->GetPenWidth(), fallback );
        return line;
    };
    const VECTOR2I p( 500000, 200000 );
    wire( { 100000, p.y }, p );
    wire( { p.x, 100000 }, p );
    BOOST_CHECK( !screen->IsJunction( p ) );
    auto* third = wire( p, { 900000, p.y } );
    BOOST_CHECK( screen->IsJunction( p ) );
    screen->Append( new SCH_JUNCTION( p ) );
    BOOST_CHECK( screen->IsExplicitJunctionAllowed( p ) );
    // Choice 3 is six times the wire width in KiCad 10.0.8. Compare the
    // omitted style with the explicit default as well as the absolute size.
    const int displayed = design.Settings().GetJunctionSize();
    BOOST_CHECK_EQUAL( displayed, 6 * fallback );
    BOOST_CHECK( !netClass->HasWireWidth() );
    netClass->SetWireWidth( fallback );
    BOOST_CHECK_EQUAL( design.Settings().GetJunctionSize(), displayed );
    netClass->SetWireWidth( std::nullopt );

    // A crossing without a terminal or dot must remain separate.
    wire( { 100000, 600000 }, { 900000, 600000 } );
    wire( { p.x, 400000 }, { p.x, 900000 } );
    BOOST_CHECK( !screen->IsJunction( { p.x, 600000 } ) );
    design.Settings().m_JunctionSizeChoice = 0;
    BOOST_CHECK_EQUAL( design.Settings().GetJunctionSize(), 1 );
    netClass->SetWireWidth( 2000 );
    BOOST_CHECK_EQUAL( third->GetPenWidth(), 2000 );
    third->SetLineWidth( 2700 );
    BOOST_CHECK_EQUAL( third->GetPenWidth(), 2700 );
    netClass->SetWireWidth( previous );
}
