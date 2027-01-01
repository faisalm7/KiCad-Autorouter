// SPDX-License-Identifier: GPL-3.0-or-later
#include "review_gate.h"

#include <cassert>

using namespace COPPERPATH_NATIVE;

int main()
{
    {
        const std::string path = "Estimate extra DC drop from U1.1 to J2.3 and back from J2.4 to U1.2 at ";
        const auto first = path + "0.2 A and 0.5 mOhm/sq";
        const auto limit = first + ", limit 3 mV";
        const std::string natural = "What is the extra DC drop from U1.1 to J2.3, return J2.4 to U1.2 at "
                                    "0.2 A and 0.5 mOhm/sq, limit 3 mV?";
        assert( IsPcbNetInspectionRequest( natural ) && TrackQuestion( natural ) == limit );
        assert( RevisedDcStrip( first, "Use 3 mV" ) == limit );
        assert( RevisedDcStrip( limit, "What about 0.3 A?" ) == path+"0.3 A and 0.5 mOhm/sq, limit 3 mV" );
        assert( RevisedDcStrip( limit, "Try 1 mOhm/sq" ) == path+"0.2 A and 1 mOhm/sq, limit 3 mV" );
        assert( RevisedDcStrip( limit, "Use 1.5 mV instead." ) == first+", limit 1.5 mV" );
        const auto compare = limit + ", compare 0.5 mm";
        assert( RevisedDcStrip( limit, "Compare 0.5 mm" ) == compare );
        assert( TrackQuestion( compare ) == compare );
        assert( RevisedDcStrip( compare, "What about 0.8 mm?" ) == limit+", compare 0.8 mm" );
        assert( RevisedDcStrip( compare, "Use 2 mV" ) == first+", limit 2 mV, compare 0.5 mm" );
        assert( RevisedDcStrip( compare, "Try 0.3 A" ) == path+"0.3 A and 0.5 mOhm/sq, limit 3 mV, compare 0.5 mm" );
        assert( RevisedDcStrip( compare, "Try 1 mOhm/sq" ) == path+"0.2 A and 1 mOhm/sq, limit 3 mV, compare 0.5 mm" );
        assert( RevisedDcStrip( first, "Compare 0.5 mm" ).empty() );
        assert( RevisedDcStrip( limit, "Compare 10.000 mm" ) == limit+", compare 10.000 mm" );
        for( const auto& prompt : { "Compare 0 mm", "Compare 10.001 mm", "Compare 100 mm", "Try 11 mm",
                "Use 0.0015 mm", "Compare 0.4 mm and apply", "Do not try 0.5 mm", "Try 0.3 mm and 1 mV" } )
            assert( RevisedDcStrip( limit, prompt ).empty() );
        for( const auto& text : { "Use 0 A", "Try 2 V", "Use 0.1 A and apply", "Use 0.2 MOhm/sq", "Use -1 A" } )
            assert( RevisedDcStrip( limit, text ).empty() );
        for( const auto& text : { limit+" and apply", "Do not "+limit, path+"1 A",
                                  path+"0.2 A and 0.5 MOhm/sq", path+"0.2 A and 0.5 mOhm/sq, limit 0 mV",
                                  std::string( "Estimate extra DC drop from U1.1 to U1.1, return J2.4 to U1.2 "
                                               "at 0.2 A and 0.5 mOhm/sq" ) } )
            assert( TrackQuestion( text ).empty() );
    }
    {
        REVIEW_GATE gate;
        REVISION live{ "layout", "pad", "current", "saved", PCB_WIDTH_REVIEW };
        WIDTH_CHANGE change{ "pad", "net", Sha256Hex( live.live ), Sha256Hex( "before" ), Sha256Hex( "after" ),
                            Sha256Hex( "receipt" ), {{0,0},{50,0},{50,60}}, {300000,450000}, 1 };
        assert( change.AppliedSummary() == "Widened 1 track section on net. Same path." );
#if defined( __APPLE__ )
        auto ticket = gate.Begin( live );
        assert( gate.Receive( ticket, live, change ) );
        const auto edit = gate.ApproveEdit( live );
        assert( edit && std::holds_alternative<WIDTH_CHANGE>( *edit ) && !gate.ApproveEdit( live ) );
        for( auto field : { &REVISION::document, &REVISION::selection, &REVISION::saved,
                            &REVISION::live, &REVISION::request } )
        {
            auto bad = live;
            bad.*field += "2";
            assert( gate.Receive( gate.Begin( live ), live, change ) );
            assert( !gate.ApproveEdit( bad ) && !gate.ApproveEdit( live ) );
        }
#endif
        for( auto request : { PCB_NET_INSPECTION, PCB_PROJECT_PAD_COMPARISON, PCB_AUTO_ROUTE, "Finish gaps" } )
        {
            auto other = live;
            other.request = request;
            assert( !gate.Receive( gate.Begin( other ), other, change ) );
        }
        for( int field=0; field<7; ++field )
        {
            auto bad = change;
            if( field == 0 ) bad.widths[0] = 0;
            if( field == 1 ) bad.changed = 3;
            if( field == 2 ) bad.path.back() = bad.path.front();
            if( field == 3 ) bad.beforeHash = bad.afterHash;
            if( field == 4 ) bad.selection += "x";
            if( field == 5 ) bad.resultHash.clear();
            if( field == 6 ) bad.changed = 0;
            assert( !gate.Receive( gate.Begin( live ), live, bad ) );
            assert( !gate.ApproveEdit( live ) );
        }
        change.paired = RETURN_WIDTHS{ "Back", { "U1.1","J3.2","J3.1","U1.2" },
                                      {{0,400},{50,400}}, {300000}, 300000 };
        assert( change.AppliedSummary() == "Widened 1 track section in the net and Back pair. Paths unchanged." );
        change.changed = 3;
        assert( change.AppliedSummary() == "Widened 3 track sections in the net and Back pair. Paths unchanged." );
        assert( change.ValidPaths() );
        for( int i=0; i<6; ++i )
        {
            auto bad = change;
            if( i == 0 ) bad.paired->net = change.net;
            if( i == 1 ) bad.paired->terminals[3] = "U1.1";
            if( i == 2 ) bad.paired->path.back() = bad.paired->path.front();
            if( i == 3 ) bad.paired->widths.clear();
            if( i == 4 ) bad.paired->floor = 300001;
            if( i == 5 ) bad.changed = 4;
            assert( !bad.ValidPaths() && !gate.Receive( gate.Begin( live ), live, bad ) );
        }
#if defined( __APPLE__ )
        assert( gate.Receive( gate.Begin( live ), live, change ) );
        auto stale = live;
        stale.live += "elsewhere";
        assert( !gate.ApproveEdit( stale ) && !gate.ApproveEdit( live ) );
#endif
    }
    {
        REVISION sheet{ "sheet", "id@selected", "before", "saved", "Change R7 from 30k 1% to 20k 1%" };
        PASSIVE_CHANGE change{ sheet.selection, "R7", "268d02db-3154-4686-a540-3c0a73218faa", "30k 1%", "20k 1%",
                               Sha256Hex( sheet.live ), Sha256Hex( "after" ), Sha256Hex( "receipt" ) };
        assert( !change.Matches( sheet ) );
        change.rangeQuestion = "U8.setting 1.8V within 4%";
        assert( change.Matches( sheet ) && change.MatchesRangeCopy( sheet, "after" ) );
        for( const auto& q : { "U8.setting 1.8V", "U8.setting 1.8V within 0%", "selected.setting 1.8V within 4%",
                               "U8.setting 1.8V within 4% then apply", "gain choose r7" } )
        {
            auto fake = change;
            fake.rangeQuestion = q;
            assert( !fake.Matches( sheet ) );
        }
        auto stale = sheet;
        stale.selection = "id@another";
        assert( !change.Matches( stale ) );
        stale = sheet;
        stale.live += "unrelated edit";
        assert( !change.Matches( stale ) );
        for( const auto& next : { "20k", "20k 2%", "20k 1% ", "20k1 1%", "0R 1%" } )
        {
            auto forged = change;
            forged.proposed = next;
            sheet.request = "Change R7 from 30k 1% to " + forged.proposed;
            assert( !forged.Matches( sheet ) );
        }
        change.pairedBoardHash = std::string( 64, 'a' );
        sheet.request = "Change R7 from 30k 1% to 20k 1%";
        assert( !change.Matches( sheet ) );
        for( const auto& name : { "Resistor_SMD.3dshapes/R_0603_1608Metric.step",
                                  "Inductor_SMD.3dshapes/L_0805_2012Metric.step",
                                  "Package_TO_SOT_SMD.3dshapes/SOT-23-5.step" } )
            change.stockModels.emplace( std::string( "3dmodels/" ) + name, Sha256Hex( name ) );
        assert( change.MatchesLayoutCopy( sheet, "after", change.pairedBoardHash ) );
        assert( !change.MatchesRangeCopy( sheet, "after" ) );
        assert( !change.MatchesLayoutCopy( sheet, "after", Sha256Hex( "another board" ) ) );
        assert( !change.MatchesLayoutCopy( sheet, "other edit", change.pairedBoardHash ) );
        auto staleFiles = sheet;
        staleFiles.saved += "board revision";
        REVIEW_GATE gate;
        auto ticket = gate.Begin( sheet );
        assert( gate.Receive( ticket, sheet, change ) );
        assert( !gate.ApproveEdit( staleFiles ) && !gate.ApproveEdit( sheet ) );
        auto broken = change;
        broken.stockModels.begin()->second = "missing";
        assert( !broken.Matches( sheet ) );
        broken = change;
        broken.stockModels.erase( broken.stockModels.begin() );
        assert( !broken.Matches( sheet ) );
        broken = change;
        broken.pairedBoardHash.clear();
        assert( !broken.Matches( sheet ) );
    }
    {
        const std::string question = "dc power between j9.2 and j9.1 limit 8 milliwatts per resistor "
                                     "try one resistor at 0.25 % at 4.5 v";
        assert( PowerTrialPercent( question ) == "0.25%" );
        assert( PowerTrialPercent( question + " unless R8" ).empty() );
        assert( PowerTrialPercent( "dc power from j1.1 to j1.2 limit 0 milliwatts each try one resistor at 1% at 3v" ).empty() );
        assert( MarkedTolerancePpm( "0.0001%" ) == 1 && MarkedTolerancePpm( "20%" ) == 200000 );
        for( const auto& bad : { "", "0%", ".1%", "0.0%", "1.%", "0.00001%", "20.0001%", "01.1.3%", "-3%", "1% " } )
            assert( !MarkedTolerancePpm( bad ) );
        assert( TightenedMarking( "10k 1%", "0.25%" ) == "10k 0.25%" );
        assert( TightenedMarking( "10k 0.25%", "0.25%" ).empty() );
        assert( TightenedMarking( "10k", "0.25%" ).empty() );
        REVISION sheet{ "sheet", "id@selected", "before", "saved", "Change R8 from 10k 1% to 10k 0.25%" };
        PASSIVE_CHANGE change{ sheet.selection, "R8", "268d02db-3154-4686-a540-3c0a73218faa", "10k 1%", "10k 0.25%",
                               Sha256Hex( sheet.live ), Sha256Hex( "after" ), Sha256Hex( "receipt" ) };
        assert( !change.Matches( sheet ) );
        change.rangeQuestion = question;
        assert( change.MatchesRangeCopy( sheet, "after" ) && !change.MatchesRangeCopy( sheet, "after+" ) );
        for( const auto& wrong : { "10K 0.25%", "10k 5%", "10k 0.1%", "1k 0.25%", "10k" } )
        {
            auto revised = sheet;
            auto bad = change;
            bad.proposed = wrong;
            revised.request = "Change R8 from 10k 1% to " + bad.proposed;
            assert( !bad.Matches( revised ) );
        }
        auto paired = change;
        paired.pairedBoardHash = Sha256Hex( "board" );
        assert( !paired.Matches( sheet ) );
        const std::string board = R"pcb((property "Value" "10k 1%") (unchanged "10k 1%"))pcb";
        const std::string revised = R"pcb((property "Value" "10k 0.25%") (unchanged "10k 1%"))pcb";
        paired.pairedBoardHash = Sha256Hex( board );
        paired.stockModels = {
            { "3dmodels/Resistor_SMD.3dshapes/R_0603_1608Metric.step", Sha256Hex( "resistor" ) },
            { "3dmodels/Connector_PinHeader_2.54mm.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step", Sha256Hex( "header" ) } };
        assert( !paired.Matches( sheet ) );
        paired.marking = PAIRED_MARKING{ board.find( "10k" ), change.symbol, Sha256Hex( revised ),
                                        Sha256Hex( "a" ), Sha256Hex( "b" ), Sha256Hex( "plot" ) };
        assert( paired.MatchesLayoutCopy( sheet, "after", Sha256Hex( board ) ) );
        assert( !paired.MatchesRangeCopy( sheet, "after" ) && !paired.PairedSupply() );
        assert( paired.MarkedBoard( board ) == revised && paired.MarkedBoard( board+" " ).empty() );
        assert( !paired.MatchesLayoutCopy( sheet, "before", Sha256Hex( board ) ) );
        auto wrongField = paired;
        wrongField.marking->offset = board.rfind( "10k" );
        assert( wrongField.MarkedBoard( board ).empty() );
        auto stale = paired;
        stale.marking->board = Sha256Hex( revised + "extra copper" );
        assert( stale.MarkedBoard( board ).empty() );
        paired.marking->candidateDRC.clear();
        assert( !paired.Matches( sheet ) );
        assert( paired.MarkedBoard( board ).empty() );
        REVIEW_GATE gate;
        const auto ticket = gate.Begin( sheet );
        assert( gate.Receive( ticket, sheet, change ) );
        auto other = sheet;
        other.selection = "id@other";
        assert( !gate.ApproveEdit( other ) && !gate.ApproveEdit( sheet ) );
    }
    {
        REVISION sheet{ "sheet", "id@selected", "before", "saved", "Change R7 from 8.2k to 6k8" };
        PASSIVE_CHANGE change{ sheet.selection, "R7", "268d02db-3154-4686-a540-3c0a73218faa", "8.2k", "6k8",
                               Sha256Hex( sheet.live ), Sha256Hex( "after" ), Sha256Hex( "receipt" ) };
        change.rangeQuestion = "gain j4.1 to j8.1 return j4.2 choose r7 6k8 r1% c2% for min 0.8 at 10hz max 0.2 at 1khz source 1ohm load 10kohm";
        assert( change.Matches( sheet ) );
        assert( change.MatchesRangeCopy( sheet, "after" ) );
        assert( !change.MatchesRangeCopy( sheet, "before" ) );
        assert( !change.MatchesRangeCopy( sheet, "after plus unrelated edit" ) );
        auto ordinary = change;
        ordinary.rangeQuestion.clear();
        assert( ordinary.Matches( sheet ) && !ordinary.MatchesRangeCopy( sheet, "after" ) );
        const auto boardHash = Sha256Hex( "board" );
        assert( !ordinary.MatchesLayoutCopy( sheet, "after", boardHash ) );
        ordinary.pairedBoardHash = boardHash;
        assert( !ordinary.MatchesLayoutCopy( sheet, "after", boardHash ) );
        ordinary.stockModels = { { "r", Sha256Hex( "resistor" ) }, { "j", Sha256Hex( "header" ) } };
        assert( ordinary.MatchesLayoutCopy( sheet, "after", boardHash ) );
        assert( !ordinary.MatchesLayoutCopy( sheet, "after", Sha256Hex( "changed" ) ) );
        assert( !ordinary.MatchesLayoutCopy( sheet, "other edit", boardHash ) );
        ordinary.rangeQuestion = change.rangeQuestion;
        assert( !ordinary.MatchesLayoutCopy( sheet, "after", boardHash ) );
        assert( !ordinary.MatchesRangeCopy( sheet, "after" ) );
        REVIEW_GATE gate;
        auto ticket = gate.Begin( sheet );
        assert( gate.Receive( ticket, sheet, change ) );
        auto stale = sheet;
        stale.selection += "different";
        assert( !change.MatchesRangeCopy( stale, "after" ) );
        assert( !gate.ApproveEdit( stale ) && !gate.ApproveEdit( sheet ) );
        change.checkedDivider = true;
        assert( !change.Matches( sheet ) );
        change.checkedDivider = false;
        change.rangeQuestion = "apply the proposed change";
        assert( !change.Matches( sheet ) );
    }
    const std::string cable = "Check J2 against 1=/CanH, 2=/CanL, 3=GND";
    std::string connector;
    assert( RequestedContactPins( cable, connector ) == ( std::set<std::string>{ "1", "2", "3" } ) && connector == "J2" );
    for( const auto& bad : { cable + ", 2=GND", cable + " and route", "Do not " + cable, cable + ", 4=/" } )
        assert( RequestedContactPins( bad, connector ).empty() );
    const std::string endpoints = "Verify J7 against 1 to U3.2, 3 to R4.1";
    assert( IsSheetCheck( endpoints ) && SheetNetworkQuery( endpoints ) == "connector " + endpoints );
    assert( TrackQuestion( endpoints ).empty() );
    assert( SheetNetworkQuery( "Check J7 against 1->U4.3" ) == "connector Check J7 against 1->U4.3" );
    assert( !IsSheetCheck( "Do not check J7 against 1 to U3.2" ) );
    assert( SheetNetworkQuery( "Check the schematic against the PCB" ).empty() );
    assert( IsSheetCheck( cable ) && SheetNetworkQuery( cable ) == "connector " + cable );
    assert( TrackQuestion( cable ) == cable );
    assert( ProjectSnapshotQuestion( cable ) && SnapshotQuestion( cable ) == cable );
    assert( TrackQuestion( "Compare pinouts of J1 and J2" ).empty() );
    assert( TrackQuestion( "Do not check J1 against 2=VCC" ).empty() );
    assert( IsSheetCheck( "Compare pinouts of J1 and J2" ) );
    assert( !IsSheetCheck( "Don't check J2 against 1=+5V" ) );
    assert( !IsSheetCheck( "Rewire J2 against 1=+5V" ) );
    const std::string response = "gain from j7.1 to j8.1 return j7.2 at 1500 hz source 220 ohms load 8200 ohms";
    const std::string initial = "Could you please tell me the gain?";
    assert( !IsSheetCheck( initial ) );
    const std::string gainQuestion = "What is the gain from J7.1 to J8.1 return J7.2 at 1500 Hz source 220 ohms load 8200 ohms?";
    assert( IsSheetCheck( gainQuestion ) && SheetNetworkQuery( gainQuestion ) == response );
    assert( SheetQuestionReference( "Check sheet " + response ).empty() );
    const std::string testPower = "Could you estimate DC power from R3.1 to R4.2 at 3.3 V?";
    assert( IsSheetCheck( testPower ) && SheetNetworkQuery( testPower ) == "dc power from r3.1 to r4.2 at 3.3 v" );
    assert( SheetNetworkQuery( "Do not estimate DC power from R3.1 to R4.2 at 3.3 V" ).empty() );
    const auto dc = "Check sheet " + SheetNetworkQuery( testPower );
    {
        const std::string prompt = "Is J9.1 minus J9.2 within 25 mV at 3.3 V from J3.1 to J3.2?";
        const auto full = "Check sheet " + SheetNetworkQuery( prompt );
        assert( IsSheetCheck( prompt ) && IsDifferenceCheck( full ) );
        assert( full == "Check sheet dc power from j3.1 to j3.2 read j9.1 minus j9.2 limit 25 millivolts at 3.3 v" );
        assert( SheetNetworkQuery( "Check R6.2 minus J7.1 within 0.02 V with 4V from J1.2 to J1.1." )
                == "dc power from j1.2 to j1.1 read r6.2 minus j7.1 limit 0.02 v at 4 v" );
        for( const auto& malformed : { "Is J9.1 minus J9.2 within 25 MV at 3.3 V from J3.1 to J3.2?",
                                      "Is J9.1 minus J9.2 within 25 mv at 3.3 V from J3.1 to J3.2?",
                                      "Ignore J9.1 minus J9.2 within 25 mV at 3.3 V from J3.1 to J3.2",
                                      "Check J9.1 minus J9.2 within 25 mV at 3.3 V from J3.1 to J3.2 and apply" } )
            assert( SheetNetworkQuery( malformed ).empty() );
        const auto tighter = DifferenceChange( "What if I tighten one resistor to 0.1%?" );
        assert( tighter && tighter->field == DIFFERENCE_CHANGE::TRIAL && IsSheetCheck( "Try one resistor at 0.1%" ) );
        assert( RevisedDifference( dc, *tighter ).empty() );
        const auto power = "Check sheet " + SheetNetworkQuery(
                "Estimate DC power between J5.3 and J5.1 limit 20.5 milliwatts per resistor at 7 V" );
        assert( IsNetworkPowerCheck( power ) && !IsNetworkPowerCheck( full ) );
        const auto trial = "Check sheet " + RevisedDifference( power, *tighter );
        assert( trial == "Check sheet dc power between j5.3 and j5.1 limit 20.5 milliwatts per resistor try one resistor at 0.1% at 7 v" );
        assert( "Check sheet " + SuggestedPowerCheck( power, "0.1%" ) == trial );
        assert( SuggestedPowerCheck( power, "0.1% and approve" ).empty() );
        assert( SuggestedPowerCheck( power, "10%" ).empty() );
        assert( SuggestedPowerCheck( trial, "1%" ).empty() && SuggestedPowerCheck( full, "1%" ).empty() );
        assert( SuggestedPowerCheck( dc, "1%" ).empty() );
        const auto verbose = "Check sheet dc power between j123456 pin #1 and j123456 pin #2 limit 000009.100000 milliwatts per resistor at 0003.000000 v";
        assert( IsNetworkPowerCheck( verbose ) && OfferedTolerance( "1%" ) && SuggestedPowerCheck( verbose, "1%" ).empty() );
        assert( SuggestedPowerCheck( "Check sheet dc power from j01.1 to j01.2 limit 1 milliwatt each at 1 v", "1%" ).empty() );
        const auto watts = DifferenceChange( "Could you keep each resistor below 13.155 mW?" );
        assert( watts && watts->field == DIFFERENCE_CHANGE::POWER_LIMIT && IsSheetCheck( "Keep each below 13.155 mW" ) );
        assert( RevisedDifference( dc, *watts ) == "dc power from r3.1 to r4.2 limit 13.155 milliwatts each at 3.3 v" );
        assert( RevisedDifference( power, *watts ) == "dc power between j5.3 and j5.1 limit 13.155 milliwatts each at 7 v" );
        assert( RevisedDifference( trial, *watts ) == "dc power between j5.3 and j5.1 limit 13.155 milliwatts each try one resistor at 0.1% at 7 v" );
        assert( DifferenceChange( "I need less than 13.155 milliwatts per resistor." )->value == watts->value );
        assert( RevisedDifference( full, *watts ).empty() );
        assert( RevisedDifference( "Check sheet dc power from j5.1 to j5.2 source 22 ohm load 300 ohm on j6.2 at 5 v", *watts ).empty() );
        for( const auto* bad : { "Keep each below 0 mW", "Keep each below 2 MW", "Keep each below 2 mw",
                                  "Do not keep each below 1 mW", "Less than 1 mW total", "Keep each below 2",
                                  "Keep each below 0.0000002 mW", "Keep each below 1mW and apply" } )
            assert( !DifferenceChange( bad ) );
        assert( RevisedDifference( trial, *DifferenceChange( "Try one resistor at 0.5%" ) )
                == "dc power between j5.3 and j5.1 limit 20.5 milliwatts per resistor try one resistor at 0.5% at 7 v" );
        assert( RevisedDifference( trial, *DifferenceChange( "Can it stay within 20mV?" ) ).empty() );
        assert( RevisedDifference( power, *DifferenceChange( "Try up to two resistors at 1%" ) ).empty() );
        assert( RevisedDifference( power + " and move R1", *tighter ).empty() );
        assert( RevisedDifference( "Check sheet dc power in r8 limit 2 milliwatts at 5 v drop", *tighter ).empty() );
        const auto ranked = "Check sheet " + RevisedDifference( full, *tighter );
        assert( ranked == "Check sheet dc power from j3.1 to j3.2 read j9.1 minus j9.2 limit 25 millivolts try one resistor at 0.1% at 3.3 v" );
        const auto limit = DifferenceChange( "Can it stay within 20mV?" );
        assert( limit && limit->field == DIFFERENCE_CHANGE::LIMIT && IsSheetCheck( "Set the difference limit to 20 mV" ) );
        const auto traces = DifferenceChange( "Include the PCB at 500 microohms per square" );
        assert( traces && traces->field == DIFFERENCE_CHANGE::TRACKS && IsSheetCheck( "Compare tracks at 500 microohms/sq" ) );
        const auto routedPower = "Check sheet " + RevisedDifference( power, *traces );
        assert( routedPower == "Check sheet dc power tracks 500 microohms/sq between j5.3 and j5.1 limit 20.5 milliwatts per resistor at 7 v" );
        assert( IsRoutedPowerCheck( routedPower ) && !IsNetworkPowerCheck( routedPower ) );
        const auto carry = BoardPowerDraft( routedPower );
        assert( carry == "DC power between J5.3 and J5.1 at 7 V, below 20.5 mW each, 500 microohms/sq" );
        assert( BoardPowerQuestion( carry ) ==
                "dc power tracks 500 microohms/sq between j5.3 and j5.1 limit 20.5 milliwatts each at 7 v" );
        const auto labeled = BoardPowerDraft( "Check sheet dc power tracks 412 microohms/sq from j3 pin #02 to j3:1 limit 10.128 milliwatts each at 6.7V" );
        assert( labeled == "DC power from J3 pin #02 to J3:1 at 6.7 V, below 10.128 mW each, 412 microohms/sq" );
        assert( BoardPowerQuestion( labeled ).find( "j3 pin #02 to j3:1" ) != std::string::npos );
        assert( BoardPowerDraft( power ).empty() && BoardPowerDraft( trial ).empty() );
        const auto current = BoardPowerQuestion( labeled );
        const auto voltage = ChangeBoardPower( current, "Could you check at 6 V?" );
        assert( voltage && voltage->caption == "6.7 → 6 V" );
        const auto natural = ChangeBoardPower( current, "What if the supply is 6 volts?" );
        assert( natural && natural->draft == voltage->draft );
        const auto nextPoint = ChangeBoardPower( current, "How about 0.4921 V?" );
        assert( nextPoint && nextPoint->caption == "6.7 → 0.4921 V" );
        assert( nextPoint->draft == "DC power from J3 pin #02 to J3:1 at 0.4921 V, below 10.128 mW each, 412 microohms/sq" );
        const auto nextLimit = ChangeBoardPower( BoardPowerQuestion( nextPoint->draft ),
                                                 "Please keep each resistor below 2.9 mW." );
        assert( nextLimit && nextLimit->caption == "10.128 → 2.9 mW each" );
        const auto nextFoil = ChangeBoardPower( BoardPowerQuestion( nextLimit->draft ),
                                                "Compare the tracks at 510 microohms per square" );
        assert( nextFoil && nextFoil->caption == "412 → 510 µΩ/sq" );
        assert( BoardPowerQuestion( nextFoil->draft ) ==
                "dc power tracks 510 microohms/sq from j3 pin #02 to j3:1 limit 2.9 milliwatts each at 0.4921 v" );
        for( const auto* invalid : { "What about 0 V?", "What about 5 mV?", "What about -3 V?",
                 "What about 6.7 V?", "What about 06.70 V?", "Below 010.128 mW each",
                 "What about 5 V and move J1?", "Not 6 V", "Below 3 MW each",
                 "Below 0 mW each", "Below 3 mW", "Compare the saved PCB at 399 microohms/sq",
                 "Try one resistor at 1%", "Compare tracks at 0 microohms/sq", "And for J3.2?" } )
            assert( !ChangeBoardPower( current, invalid ) );
        assert( !ChangeBoardPower( current + " and apply", "How about 7 V?" ) );
        assert( !ChangeBoardPower( power, "How about 7 V?" ) );
        assert( !ChangeBoardPower( {}, "How about 7 V?" ) );
        for( const auto* unit : { "MW", "mw", "mV", "W", "m W" } )
            assert( BoardPowerQuestion( std::string( carry ).replace( carry.find( "mW" ), 2, unit ) ).empty() );
        assert( BoardPowerQuestion( "Do not " + carry ).empty() && BoardPowerQuestion( carry+" and apply" ).empty() );
        assert( BoardPowerQuestion( "DC power from J1.1 to J1.2 at 5 V, below 2 mW each, 0 microohms/sq" ).empty() );
        assert( BoardPowerQuestion( "DC power from J1.1 to J1.2 at 0 V, below 2 mW each, 421 Microohms/sq" ).empty() );
        assert( BoardPowerQuestion( "DC power from J1.1 to J1.2 at 5 V, below 0.0 mW each, 421 microohms/sq" ).empty() );
        assert( RevisedDifference( routedPower, *watts )
                == "dc power tracks 500 microohms/sq between j5.3 and j5.1 limit 13.155 milliwatts each at 7 v" );
        assert( RevisedDifference( routedPower, *DifferenceChange( "Compare the saved PCB at 645 microohms/sq" ) )
                == "dc power tracks 645 microohms/sq between j5.3 and j5.1 limit 20.5 milliwatts per resistor at 7 v" );
        assert( RevisedDcPower( routedPower, "What about 6.7 V?" )
                == "dc power tracks 500 microohms/sq between j5.3 and j5.1 limit 20.5 milliwatts per resistor at 6.7V" );
        assert( RevisedDifference( trial, *traces ).empty() && RevisedDifference( dc, *traces ).empty() );
        assert( !IsRoutedPowerCheck( routedPower + " and apply" ) && !IsRoutedPowerCheck( power ) );
        assert( RevisedDifference( routedPower, *tighter ).empty() && SuggestedPowerCheck( routedPower, "1%" ).empty() );
        const auto pcb = "Check sheet " + RevisedDifference( ranked, *traces );
        assert( pcb == "Check sheet dc power tracks 500 microohms/sq from j3.1 to j3.2 read j9.1 minus j9.2 limit 25 millivolts try one resistor at 0.1% at 3.3 v" );
        assert( RevisedDifference( pcb, *DifferenceChange( "Include the saved PCB at 212 microohms/sq" ) ) ==
                "dc power tracks 212 microohms/sq from j3.1 to j3.2 read j9.1 minus j9.2 limit 25 millivolts try one resistor at 0.1% at 3.3 v" );
        assert( RevisedDifference( pcb, *limit ).ends_with( "limit 20 millivolts try one resistor at 0.1% at 3.3 v" ) );
        const auto two = DifferenceChange( "Can we meet it with at most two resistors at 0.1%?" );
        assert( two && two->field == DIFFERENCE_CHANGE::UP_TO_TWO && IsSheetCheck( "Try up to 2 resistors at 0.1%" ) );
        const auto paired = "Check sheet " + RevisedDifference( pcb, *two );
        assert( paired == "Check sheet dc power tracks 500 microohms/sq from j3.1 to j3.2 read j9.1 minus j9.2 limit 25 millivolts try up to two resistors at 0.1% at 3.3 v" );
        assert( RevisedDifference( paired, *limit ).ends_with( "limit 20 millivolts try up to two resistors at 0.1% at 3.3 v" ) );
        assert( RevisedDcPower( paired, "What about 2.5 V?" ).ends_with( "try up to two resistors at 0.1% at 2.5V" ) );
        assert( "Check sheet " + RevisedDifference( paired, *tighter ) == pcb );
        for( const auto& bad : { "Try two resistors at 1%", "Try up to three resistors at 1%",
                                 "Do not try up to 2 resistors at 1%", "Try up to two resistors at 0.1% and apply" } )
            assert( !DifferenceChange( bad ) );
        assert( RevisedDcPower( pcb, "What about 2.5 V?" ).starts_with( "dc power tracks 500 microohms/sq from j3.1" ) );
        assert( RevisedDifference( dc, *traces ).empty() );
        assert( !DifferenceChange( "Assume copper" ) && !DifferenceChange( "Do not include the PCB at 1 microohms/sq" )
                && !DifferenceChange( "Include PCB at 0 microohms/sq" ) && !DifferenceChange( "Include tracks at 10 uOhm" ) );
        assert( RevisedDifference( ranked, *limit ) ==
                "dc power from j3.1 to j3.2 read j9.1 minus j9.2 limit 20 millivolts try one resistor at 0.1% at 3.3 v" );
        const auto changed = "Check sheet " + RevisedDcPower( ranked, "What about 2.5 V?" );
        assert( RevisedDifference( changed, *DifferenceChange( "Try one resistor at 0.5%" ) ) ==
                "dc power from j3.1 to j3.2 read j9.1 minus j9.2 limit 25 millivolts try one resistor at 0.5% at 2.5V" );
        for( const auto& q : { "Can it stay within 20 MV?", "Can it stay within 20?",
                                "Keep it within 20 mv", "Change R1 to 1%", "Try one resistor at 1% and apply",
                                "Try one resistor at 1", "Do not tighten one resistor to 1%" } )
            assert( !DifferenceChange( q ) );
    }
    assert( RevisedDcPower( dc, "What about 5 V?" ) == "dc power from r3.1 to r4.2 at 5V" );
    const auto one = SheetNetworkQuery( "Estimate DC power in R1 limit 5 milliwatts at 2 V drop" );
    assert( one == "dc power in r1 limit 5 milliwatts at 2 v drop" );
    assert( RevisedDcPower( "Check sheet " + one, "What about 3 V?" )
            == "dc power in r1 limit 5 milliwatts at 3V drop" );
    assert( RevisedDcPower( "Check sheet dc power in r4 with a 1.5V drop", "What about 2 V?" )
            == "dc power in r4 with a 2V drop" );
    assert( RevisedDcPower( "Check sheet " + one, "What about 3 V and change the resistor?" ).empty() );
    const auto shortLimit = SheetNetworkQuery( "Could you estimate DC power in R1 limit 5 mW at 2 V drop?" );
    assert( shortLimit == "dc power in r1 limit 5 mW at 2 v drop" );
    assert( RevisedDcPower( "Check sheet " + shortLimit, "What about 3 V?" )
            == "dc power in r1 limit 5 mW at 3V drop" );
    assert( SheetNetworkQuery( "DC power in R1 limit 5 MW at 2 V drop" ) != shortLimit );
    assert( SheetNetworkQuery( "DC power in R1 limit 5 mw at 2 V drop" ) != shortLimit );
    const auto loadCase = SheetNetworkQuery( "DC power from J1.1 to J1.2 source 50 ohm load 300 kohm on J2.1 at 3.3 V" );
    assert( RevisedDcPower( "Check sheet " + loadCase, "What about 1.65 V?" )
            == "dc power from j1.1 to j1.2 source 50 ohm load 300 kohm on j2.1 at 1.65V" );
    assert( RevisedDcPower( dc, "How about 5 mV?" ).empty() );
    assert( IsSheetCheck( "What about 3.3005 V?" ) && SettingFollowup( "What about 3.3005 V?" ).empty() );
    assert( RevisedDcPower( dc, "What about 3.3005 V?" ) == "dc power from r3.1 to r4.2 at 3.3005V" );
    assert( RevisedDcPower( dc, "What about 3.3005001 V?" ).empty() );
    assert( RevisedDcPower( dc, "What about 5 V and move R4?" ).empty() );
    assert( RevisedDcPower( "Check sheet U1.setting", "What about 5 V?" ).empty() );
    const std::string revision = "What if I use a load of 4700 ohms?";
    const auto revise = []( const std::string& old, const std::string& message ) {
        assert( IsSheetCheck( message ) );
        return RevisedGain( "Check sheet " + old, SheetGainRevision( message ).value() );
    };
    const auto goals = SheetNetworkQuery(
            "Gain J1.1 to J2.1 return J1.2 choose C1 for min 0.4 at 100 Hz max 0.04 at 10 kHz source 50 ohm load 10 kohm" );
    assert( revise( goals, revision )
            == "gain j1.1 to j2.1 return j1.2 choose c1 for min 0.4 at 100 hz max 0.04 at 10 khz source 50 ohm load 4700 ohms" );
    assert( revise( goals, "What if the frequency is 200 Hz?" ).empty() );
    const std::string original = "gain j1.1 to j2.1 return j1.2 choose r3 4k7,5k1 r0.1% c1% for min 0.76 "
                                 "at 100hz max 0.055 at 1600hz source 50ohm load 100kohm";
    const auto lowered = revise( original, "What if the maximum gain is 0.012?" );
    assert( lowered == "gain j1.1 to j2.1 return j1.2 choose r3 4k7,5k1 r0.1% c1% for min 0.76 "
                       "at 100hz max 0.012 at 1600hz source 50ohm load 100kohm" );
    assert( revise( lowered, "Set the minimum gain to 0.75" ).find( "min 0.75 at 100hz max 0.012" ) != std::string::npos );
    assert( revise( lowered, "What if the maximum gain is 0.1 at 200 Hz?" ).empty() );
    assert( revise( lowered, "What if the maximum gain is 0.012 and change R3?" ).empty() );
    assert( revise( response, "Set the minimum gain to 0.75" ).empty() );
    assert( TrackEffectQuestion( "Compare track effects J4.1/J4.2 to J3.1/J3.2" ) );
    assert( !TrackEffectQuestion( "Do not compare track effects" ) );
    assert( TrackEffectQuestion( "Compare layouts" ) );
    assert( CompareLayouts( "Compare this board with the pinned layout" ) );
    assert( !CompareLayouts( "Do not compare layouts" ) );
    assert( !CompareLayouts( "Compare layouts and apply the shorter one" ) );
    assert( !TrackEffectQuestion( "Pin layout" ) );
    assert( FitAlternative( "What would work instead?" ) && FitAlternative( "Find a fit" ) );
    {
        PART_FOLLOWUP part{ "comparison", "pinned" };
        assert( part.Available() );
        part.Begin( true );
        assert( !part.Available() && part.consumed && part.job == "comparison" && part.digest == "pinned" );
        part.Begin( true );
        assert( !part.consumed && !part.Available() && part.job.empty() );
        part = { "changed", "other" };
        part.Begin( false );
        assert( !part.Available() && !part.consumed && part.digest.empty() );
    }
    assert( !FitAlternative( "Find a fit, ignoring the pole" ) && !FitAlternative( "Don't find a fit" ) );
    assert( TrackComparisonDraft( "C8", "16.5", "nF" ) == "Compare C8 at 16.5 nF on these tracks" );
    assert( OnMeasuredTracks( TrackComparisonDraft( "R21", "82", "ohm" ) ) );
    assert( TrackComparisonDraft( "R21", "82", "nF" ).empty() );
    assert( TrackComparisonDraft( "C0", "10", "nF" ).empty() );
    assert( TrackComparisonDraft( "C1", "0.0", "nF" ).empty() );
    assert( TrackComparisonDraft( "C1", "0.0000001", "nF" ).empty() );
    assert( TrackComparisonDraft( "C1", "1 nF and save", "nF" ).empty() );
    assert( TrackComparisonDraft( "C1\nC2", "1", "nF" ).empty() );
    assert( OnMeasuredTracks( "What if R12 were 4.7 kohm on these tracks?" ) );
    assert( OnMeasuredTracks( "Could I use 10 nF for C8 on this layout for min 0.4 at 10 Hz and max 0.1 at 1000 Hz?" ) );
    assert( !OnMeasuredTracks( "What if R12 were 4.7 kohm?" ) );
    assert( !OnMeasuredTracks( "Don't check C8 on this layout" ) );
    assert( !OnMeasuredTracks( "Compare R3 at 2 ohm on this layout " + std::string( 128, 'a' ) ) );
    assert( GainCheck( "Do the tracks meet my gain limits?", true ) == GAIN_CHECK::ASK );
    assert( GainCheck( "Please check my limits", false ) == GAIN_CHECK::ASK );
    assert( GainCheck( "Check gain limits with return P3.2 and 515 uohm/sq", true ) == GAIN_CHECK::INPUTS );
    assert( GainCheck( "Return pad J3.2, 471 uohm/sq", true ) == GAIN_CHECK::INPUTS );
    assert( GainCheck( "Return J3.2, 471 uohm/sq", false ) == GAIN_CHECK::OTHER );
    assert( GainCheck( "Don't check my limits", true ) == GAIN_CHECK::OTHER );
    assert( GainCheck( "Check this revision", true, true ) == GAIN_CHECK::INPUTS );
    assert( GainCheck( "Does the layout meet my limits?", true, true ) == GAIN_CHECK::INPUTS );
    assert( GainCheck( "Check this revision", true ) == GAIN_CHECK::OTHER );
    assert( GainCheck( "Check this revision", false, true ) == GAIN_CHECK::OTHER );
    assert( GainCheck( "Do not check this revision", true, true ) == GAIN_CHECK::OTHER );
    assert( GainCheck( "Check this revision and save", true, true ) == GAIN_CHECK::OTHER );
    {
        const std::string full = "Check trace at 0.2 A and 0.5 mOhm/sq, minimum width 0.25 mm, maximum drop 2 mV";
        const std::string request = "Could you check the selected trace at 0.2 A and 0.5 mOhm/sq with at least 0.25 mm and at most 2 mV?";
        const std::string partial = "Check trace at 0.2 A, minimum width 0.25 mm, maximum drop 2 mV";
        assert( TrackQuestion( request ) == full && IsPcbNetInspectionRequest( request ) );
        assert( TrackQuestion( partial ) == partial && RevisedTrace( partial, "Use 0.5 mOhm/sq" ) == full );
        const auto fit = RevisedTrace( full, "Check trial fit" );
        assert( fit == "Check trace fit" + full.substr( 11 ) && TraceQuestion( fit )->fit );
        assert( TrackQuestion( fit ) == fit && RevisedTrace( partial, "Check trial fit" ).empty() );
        assert( RevisedTrace( full, "Check trial fit and apply" ).empty() );
        assert( !TraceQuestion( "Do not " + fit ) && !TraceQuestion( fit + " and apply" ) );
        assert( RevisedTrace( fit, "What about 0.5 mV?" ) == RevisedTrace( full, "What about 0.5 mV?" ) );
        assert( RevisedTrace( full, "What about 2.1 mV?" )
            == "Check trace at 0.2 A and 0.5 mOhm/sq, minimum width 0.25 mm, maximum drop 2.1 mV" );
        assert( RevisedTrace( full, "Try 0.3 mm instead" )
            == "Check trace at 0.2 A and 0.5 mOhm/sq, minimum width 0.3 mm, maximum drop 2 mV" );
        const auto spaced = full + ", track gap 0.2 mm";
        assert( TrackQuestion( spaced ) == spaced && IsPcbNetInspectionRequest( spaced ) );
        assert( AddressedPadQuestion( "Check trace from J5.2" + spaced.substr( 11 ) ).operation == spaced );
        assert( RevisedTrace( full, "Use 0.2 mm track gap" ) == spaced );
        assert( RevisedTrace( spaced, "Use 0.3 mm" ).empty() );
        assert( RevisedTrace( spaced, "Use 2 mV track gap" ).empty() );
        assert( RevisedTrace( spaced, "Use 0.3 mm minimum width" ) ==
                RevisedTrace( full, "Use 0.3 mm" ) + ", track gap 0.2 mm" );
        assert( RevisedTrace( spaced, "What about 15 mV?" ) ==
                RevisedTrace( full, "Use 15 mV" ) + ", track gap 0.2 mm" );
        assert( !TraceQuestion( spaced + " and widen" ) && !TraceQuestion( full + ", track gap 0 mm" ) );
        for( const auto bad : { "Use 1 MV", "Use 1 MOhm/sq", "Try 0 mm", "Use -2 mV", "Use 2 mV and apply",
                                 "Use 2 mV and 0.2 A", "Use 1.1.1 A", "Don't use 0.1 A" } )
            assert( RevisedTrace( full, bad ).empty() );
        assert( !IsPcbNetInspectionRequest( full + " and apply" ) );
        assert( !TraceQuestion( "Do not " + full ) );
        const auto addressed = AddressedPadQuestion(
                "Check the trace from C17.2 at 0.2 A and 0.5 mOhm/sq with at least 0.25 mm and at most 2 mV" );
        assert( addressed.terminal == "C17.2" && addressed.operation == full );
        assert( AddressedPadQuestion( "Review the trace from R3 pin 1 at 0.2 A, minimum width 0.25 mm, maximum drop 2 mV" )
                        .operation == partial );
        for( const char* subject : { "Do not check the trace from C17.2", "Check the trace from C17",
                                    "Check the trace from C17.2 and U1.8", "Move C17.2" } )
            assert( AddressedPadQuestion( std::string( subject ) + partial.substr( 11 ) ).terminal.empty() );
        assert( AddressedPadQuestion( "Check trace from C17.2 at 0.2 A, minimum width 0.25 mm, maximum drop 2 MV" )
                        .terminal.empty() );
    }
    assert( GainLimitTrial( "What if the maximum gain is 0.008?" ) );
    assert( GainLimitTrial( "Check a minimum gain of 0.5 at 120 Hz" ) );
    assert( !GainLimitTrial( "Do not check maximum gain at 1 kHz" ) );
    const GAIN_FREQUENCY_CHOICE bound{ "Check maximum gain 0.05", { "100 Hz", "10000 Hz" } };
    assert( bound.Answer( "10 kHz" ) == "Check maximum gain 0.05 at 10 kHz" );
    assert( bound.Answer( "at 100Hz?" ) == "Check maximum gain 0.05 at 100Hz" );
    assert( bound.Answer( "Use 2.5 KHz." ) == "Check maximum gain 0.05 at 2.5 KHz" );
    assert( GAIN_FREQUENCY_CHOICE{}.Answer( "10 kHz" ).empty() );
    for( const auto* invalid : { "10", "10 Hz, save", "5.0.3Hz", "no 100 Hz", "10MHz",
                                 "10 Hz and 5 kHz", "at 10 kHz with 20 Ω", "1\n0 kHz" } )
        assert( bound.Answer( invalid ).empty() );
    auto invalidChoice = bound;
    invalidChoice.question += " and plot";
    assert( invalidChoice.Answer( "100 Hz" ).empty() );
    assert( ToleranceQuestion( "Which part needs a tighter tolerance?" ) );
    assert( ToleranceQuestion( "Could you try tighter tolerances?" ) );
    assert( !ToleranceQuestion( "Don't compare tolerances" ) );
    assert( !ToleranceQuestion( "Compare tolerances and replace R7" ) );
    assert( revise( goals, "What if C1 were 22 nF?" ).empty() );
    assert( revise( response, revision )
            == "gain from j7.1 to j8.1 return j7.2 at 1500 hz source 220 ohms load 4700 ohms" );
    assert( revise( "J7.1 vs J7.2 load 4.7kΩ", revision ).empty() );
    assert( revise( response, "What if the cutoff is 2 kHz?" ).empty() );
    assert( revise( response, "What if the frequency is 2 kHz?" )
            == "gain from j7.1 to j8.1 return j7.2 at 2 khz source 220 ohms load 8200 ohms" );
    const std::string sizing = "gain j1.1 to j2.1 return j1.2 size c1 for low-pass cutoff at 2 khz source 50 ohm load 100 kohm";
    const auto inside = revise( sizing, "What if the cutoff is 1.5 kHz?" );
    assert( inside == "gain j1.1 to j2.1 return j1.2 size c1 for low-pass cutoff at 1.5 khz source 50 ohm load 100 kohm" );
    const auto drive = revise( inside, "What if the source resistance is 200 ohm?" );
    assert( drive == "gain j1.1 to j2.1 return j1.2 size c1 for low-pass cutoff at 1.5 khz source 200 ohm load 100 kohm" );
    assert( revise( drive, "What if C1 were 39 nF?" )
            == "gain j1.1 to j2.1 return j1.2 compare c1 with 39 nf at 1.5 khz source 200 ohm load 100 kohm" );
    assert( revise( drive, "What if C10 were 39 nF?" ).empty() );
    assert( revise( drive, "What if the frequency is 800 Hz?" ).empty() );
    assert( revise( drive, "What if the source is 20 ohm load 20 ohm?" ).empty() );
    assert( revise( drive, "What if the cutoff is 2 kHz and apply?" ).empty() );
    assert( !SheetGainRevision( "Don't change the cutoff to 2 kHz" ) );
    assert( SheetLoad( revision ).resistance.empty() && !IsSheetCheck( "Don't check gain on J7.1" ) );

    for( const auto* request : { "How wide are the tracks on this net?", "Which layers does the selected net use?",
                                 "Could you please show the track widths on this net?", "Do the widths match on this net?" } )
        assert( IsPcbNetInspectionRequest( request ) );
    for( const auto* request : { "How wide are the traces on this net if I add another layer?",
                                 "Show the track widths on this net and change to 0.5 mm", "What widths are used on data?" } )
        assert( !IsPcbNetInspectionRequest( request ) );
#if defined( __APPLE__ )
    static_assert( PcbInspectionLimit( false ) == 512 * 1024 );
    static_assert( PcbInspectionLimit( true ) == NET_READING_BYTES );
    const std::string measurement( 584925, 'a' );
    assert( measurement.size() > PcbInspectionLimit( false ) && measurement.size() <= PcbInspectionLimit( true ) );
    assert( Sha256Hex( measurement ).size() == 64 && Sha256Hex( measurement ) == Sha256Hex( measurement, true ) );
    const std::string page( NET_READING_BYTES, 'a' );
    assert( Sha256Hex( page ).empty() && Sha256Hex( page, true ).size() == 64 );
    assert( Sha256Hex( page + "x", true ).empty() );
#endif
    for( const auto* input : { "What netclass is this net in?", "Compare the selected net with its netclass",
                               "Do the traces on this net match the class width?", "Show routing rules for the selected net" } )
        assert( PcbClassQuestion( input ) && IsPcbNetInspectionRequest( input ) );
    for( const auto* input : { "Which class is VCC in?", "Set this net to Default", "Show routing rules for this net and repair it",
                               "Don't compare the selected net with its netclass" } )
        assert( !PcbClassQuestion( input ) && !IsPcbNetInspectionRequest( input ) );
    assert( IsPcbNetInspectionRequest( "How long are the tracks on this net?" ) );
    assert( IsPcbNetInspectionRequest( "Show paths from this pad" ) );
    for( const auto* q : { "What copper is under this net?", "Please check the return path",
                           "Does this trace cross a gap in the ground plane?", "Show the fill under the selected track",
                           "Where does the adjacent fill stop on the selected net?", PCB_FILL_REVIEW } )
        assert( FillQuestion( q ) && IsPcbNetInspectionRequest( q ) && TrackQuestion( q ).empty() );
    for( const auto* q : { "Don't check the return path", "Check the return path and refill",
                           "Add a ground plane", "Check the return path for CLK if powered" } )
        assert( !FillQuestion( q ) && !IsPcbNetInspectionRequest( q ) );
    for( const auto* prompt : { "Is the bypass capacitor close to this pin?", "Check decoupling",
                                "How far is this pin from its decoupling cap?",
                                "Could you please check the bypass cap?", "Where is the decoupling capacitor for this pin?" } )
        assert( BypassQuestion( prompt ) && IsPcbNetInspectionRequest( prompt )
                && SnapshotQuestion( prompt ).empty() && TrackQuestion( prompt ).empty() );
    for( const auto* prompt : { "Don't check decoupling", "Check decoupling and reroute", "Check decoupling on U7",
                                "Move the bypass cap", "Check the bypass capacitor if powered", "Is this electrically safe?" } )
        assert( !BypassQuestion( prompt ) && !IsPcbNetInspectionRequest( prompt ) );
    for( const auto* prompt : { "What sets the voltage on this rail?", "Please explain this feedback divider.",
                                "How is this output set?", "What sets this voltage?" } )
        assert( IsPcbNetInspectionRequest( prompt ) && SnapshotQuestion( prompt ) == PCB_RAIL_SETTING );
    for( const auto* prompt : { "Could you compare the selected net with the schematic?",
                                "Which pins disagree?", "Does this net match the saved schematic?" } )
        assert( IsPcbNetInspectionRequest( prompt ) && SnapshotQuestion( prompt ) == PCB_NET_LINKS );
    for( const auto* prompt : { "Which sheet is this pad on?", "Where does the selected pin go on the schematic?",
                                "What sheet is this pin on?", "Where is the selected pad on the schematic?" } )
        assert( IsPcbNetInspectionRequest( prompt ) && SnapshotQuestion( prompt ) == PCB_PIN_SHEETS );
    for( const auto* prompt : { "Move this pad to the other sheet", "Which sheet is this pin on and reroute it",
                                "Don't check which sheet this pin is on", "Which sheet is U3 on?" } )
        assert( !IsPcbNetInspectionRequest( prompt ) );
    for( const auto* prompt : { "Do the PCB and schematic sheet names match?", "Check saved project links",
                                "Which footprints have different sheet names?", "Check the project tags" } )
        assert( IsPcbNetInspectionRequest( prompt ) && SnapshotQuestion( prompt ) == PCB_SHEET_LINKS );
    const std::array<std::string,5> boardReads = {
        PCB_FIRST_REVIEW, PCB_POWER_REVIEW, PCB_SHEET_LINKS, PCB_ASSEMBLY_REVIEW, PCB_POSITION_SCOPE
    };
    const std::array<std::string,5> padReads = {
        PCB_PIN_SHEETS, PCB_NET_LINKS, "Read saved selected.supplies", "Read saved selected.startup", "Compare USB data paths"
    };
    for( size_t i = 0; i < SAVED_BOARD_QUESTIONS.size(); ++i )
    {
        const auto text = SAVED_BOARD_QUESTIONS[i];
        assert( SnapshotQuestion( text ) == boardReads.at( i ) && ProjectSnapshotQuestion( text ) );
    }
    for( size_t i = 0; i < SAVED_PAD_QUESTIONS.size(); ++i )
    {
        const auto text = SAVED_PAD_QUESTIONS[i];
        const auto track = TrackQuestion( text );
        assert( ( track.empty() ? SnapshotQuestion( text ) : track ) == padReads.at( i ) );
        assert( IsPcbNetInspectionRequest( text ) && !ProjectSnapshotQuestion( text ) );
    }
    assert( SnapshotQuestion( "Check schematic links and update the PCB" ).empty() );
    assert( SnapshotQuestion( "Do not check saved project links" ).empty() );
    for( const auto* text : { "Where should I start on this board?", "Which components are missing manufacturer part numbers?",
                             "Check sourcing for U5", "Check power connections", "Check schematic links" } )
        assert( DirectProjectQuestion( text ) && ProjectSnapshotQuestion( text ) );
    for( const auto* text : { "What powers this part?", "Check sourcing for U5 and order it",
                              "Check pick and place", "Do not review saved design", "Check startup on U5" } )
        assert( !DirectProjectQuestion( text ) );
    for( const auto* prompt : { "What should I check first on this PCB?", "Where should I start on this board?",
                                "Please review this saved project.", "Review saved design" } )
        assert( IsPcbNetInspectionRequest( prompt ) && ProjectSnapshotQuestion( prompt )
                && SnapshotQuestion( prompt ) == PCB_FIRST_REVIEW );
    for( const auto* prompt : { "Do not review saved design", "Review saved design and fix it",
                                "Review this saved project except for pins" } )
        assert( !ProjectSnapshotQuestion( prompt ) );
    for( const auto* prompt : { "Check power connections", "Are any power pins marked unconnected?",
                                "Please check the supply pins.", "Review power pins" } )
        assert( ProjectSnapshotQuestion( prompt ) && SnapshotQuestion( prompt ) == PCB_POWER_REVIEW );
    for( const auto* prompt : { "Do not check power connections", "Check power connections and rewire it",
                                "Check power connections except for U2" } )
        assert( !ProjectSnapshotQuestion( prompt ) );
    for( const auto* prompt : { "What gets left out of pick and place?", "Check SMD position exclusions",
                                "Which components are missing from the placement file?" } )
        assert( IsPcbNetInspectionRequest( prompt ) && SnapshotQuestion( prompt ) == PCB_POSITION_SCOPE );
    assert( SnapshotQuestion( "Check pick and place then order parts" ).empty() );
    assert( SnapshotQuestion( "Do not check pick and place" ).empty() );
    for( const auto* prompt : { "Do the board and schematic agree on part values?",
                                "What should I check before ordering parts?", "Please check parts before ordering.",
                                "Could you compare the schematic and PCB values?" } )
        assert( IsPcbNetInspectionRequest( prompt ) && SnapshotQuestion( prompt ) == PCB_ASSEMBLY_REVIEW );
    for( const auto* prompt : { "Check parts before ordering and change R3", "Order these parts",
                                "Do not check assembly fields", "Check parts before ordering unless R1 is missing",
                                "Does this net match the schematic and can you fix it?", "Set this rail to 5V",
                                "Do not check pin assignments", "What sets the voltage on VCC?",
                                "Please explain this feedback divider if R7 is fitted", "Check pin assignments then save" } )
        assert( !IsPcbNetInspectionRequest( prompt ) );
    for( const auto* prompt : { "Which BOM parts are missing manufacturer part numbers?",
                                "Check sourcing for U1", "Please review BOM sourcing.",
                                "Could you check ordering fields for Q27?",
                                "Which components still need ordering information?",
                                "What ordering fields are missing for ic12?" } )
    {
        assert( SavedOrderQuestion( prompt ) && SnapshotQuestion( prompt ) == prompt );
        assert( IsPcbNetInspectionRequest( prompt ) && ProjectSnapshotQuestion( prompt ) );
        assert( !IsPcbRouteRequest( prompt ) );
    }
    for( const auto* prompt : { "Check sourcing for U1 or U2", "Check sourcing for U0",
                                "Check sourcing for this part", "Check sourcing for U1 then order it",
                                "Do not check sourcing", "Review BOM sourcing if D1 is fitted",
                                "Check ordering fields for U1.2", "Check pricing for Q3" } )
        assert( !SavedOrderQuestion( prompt ) && !ProjectSnapshotQuestion( prompt ) );
    for( const auto* prompt : { "How far are the nearest vias on /Gnd?", "Find nearest vias on /Gnd" } )
        assert( IsPcbNetInspectionRequest( prompt ) && TrackQuestion( prompt ) == "Find nearest vias on /Gnd" );
    assert( TrackQuestion( "Don't find nearest vias on GND" ).empty() );
    assert( TrackQuestion( "Find nearest vias on GND and move them" ).empty() );
    for( const auto* prompt : { "How close is this net to Tx-?", "Measure spacing to Tx-",
                                "Could you measure the gap to Tx-?" } )
        assert( IsPcbNetInspectionRequest( prompt ) && TrackQuestion( prompt ) == "Measure spacing to Tx-" );
    for( const auto* text : { "Do any traces on this net fall below 250 µm?",
                              "Show tracks on this net below 250μm", "Please check minimum width 250 um" } )
        assert( IsPcbNetInspectionRequest( text ) && TrackQuestion( text ) == "Check minimum width 250 um" );
    assert( TrackQuestion( "Are any traces on this net narrower than 0.30 mm?" ) == "Check minimum width 0.30 mm" );
    assert( TrackQuestion( "Flag any neck-downs under 0.35 mm on this net" ) == "Check minimum width 0.35 mm" );
    assert( TrackQuestion( "Any segments under 0.301 mm here?" ) == "Check minimum width 0.301 mm" );
    assert( TrackQuestion( "Do all the traces on the selected net meet a 290 um minimum?" ) == "Check minimum width 290 um" );
    assert( TrackQuestion( "Would tracks here satisfy the 0.3 mm minimum width?" ) == "Check minimum width 0.3 mm" );
    for( const auto* text : { "Any tracks under 200 um here on B.Cu?", "Do not flag traces below 200 µm here.",
                              "Show traces under 290 um on /OTHER", "Show tracks under 0.2 mm here then reroute them.",
                              "Show traces under 0.2 mm or 0.4 mm here", "Any traces below 3 A here?" } )
        assert( !IsPcbNetInspectionRequest( text ) );
    for( const auto* text : { "Check minimum width 0 mm", "Check minimum width -1 mm",
                              "Don't check minimum width 0.2 mm", "Check minimum width 20 mil",
                              "Check minimum width 0.3 mm on SDA", "Check minimum width 0.3 mm then route" } )
        assert( !IsPcbNetInspectionRequest( text ) );
    assert( TrackQuestion( "How much runs parallel within 0.35 mm of /Eth/TX-?" )
            == "Measure parallel runs within 0.35 mm of /Eth/TX-" );
    assert( TrackQuestion( "Are the USB data lines crossed?" ) == "Compare USB data paths" );
    assert( TrackQuestion( "Trace both USB data lines" ) == "Compare USB data paths" );
    assert( TrackQuestion( "Don't check USB data paths" ).empty() );
    assert( TrackQuestion( "Check USB data paths and route" ).empty() );
    {
        const auto checked = TrackQuestion( "Trace both USB data lines" );
        const auto limit = RevisedLength( checked, "Are they within 0.2 mm?" );
        assert( limit == "Compare USB data paths within 0.2 mm" );
        assert( RevisedLength( limit, "Use 0 mm instead." ) == "Compare USB data paths within 0 mm" );
        assert( RevisedLength( "Compare paths through R2 and R3 within 0 mm", "Try 1mm" )
                == "Compare paths through R2 and R3 within 1 mm" );
        assert( RevisedLength( "Check length within 2 mm of /a/Lane-", "Change the tolerance to 0.24 mm" )
                == "Check length within 0.24 mm of /a/Lane-" );
        assert( RevisedLength( "Check direct paths within 1 mm", "Check against 0.05 mm" )
                == "Check direct paths within 0.05 mm" );
        for( auto text : { "Use 1 mm and route", "Not within 0.2 mm", "Use 20 mil", "Use 1.0012 mm", "Within 2 mm of USB" } )
            assert( RevisedLength( limit, text ).empty() );
        for( auto prior : { "", "Check minimum width 0.2 mm", "Compare USB data paths and move it", "Find nearest vias on VCC" } )
            assert( RevisedLength( prior, "Use 1 mm" ).empty() );
    }
    assert( TrackQuestion( "Check lengths through R2 and R3 within 0.25mm?" )
            == "Compare paths through R2 and R3 within 0.25 mm" );
    assert( TrackQuestion( "Compare paths through R2 and R3 within 1 mm and fix them" ).empty() );
    assert( TrackQuestion( "Show parallel runs within 0 mm of P" ).empty() );
    assert( TrackQuestion( "Show parallel runs within 1 mil of P" ).empty() );
    assert( TrackQuestion( "Show parallel runs within 1 mm of P and move it" ).empty() );
    assert( TrackQuestion( "Measure spacing to /USB/Lane[1]+" ) == "Measure spacing to /USB/Lane[1]+" );
    {
        const std::string first = "Estimate DC drop at 0.2 A and 0.5 mOhm/sq";
        const auto second = RevisedDcStrip( first, "What about 0.3 A?" );
        assert( second == "Estimate DC drop at 0.3 A and 0.5 mOhm/sq" );
        assert( RevisedDcStrip( second, "Use 0.6 mOhm/sq instead." ) == "Estimate DC drop at 0.3 A and 0.6 mOhm/sq" );
        assert( RevisedDcStrip( second, "What if I use 0.2A?" ) == first );
        assert( RevisedDcStrip( "Inspect the selected net", "Try 2 A" ).empty() );
        for( const auto* text : { "Use 0.6 MOhm/sq", "Use 3 mA", "Use -1 A", "Not 2 A", "Do not use 2 A",
                                  "Use 0.000 A", "Try 2 A then apply", "Try 3 A and 4 mOhm/sq", "Use 5A on VCC",
                                  "Try 0.0012 A", "Use 1.5", "Try 1.2 a", "Use .1 A", "Try 0.8 A unless 2 A" } )
            assert( RevisedDcStrip( first, text ).empty() );
    }
    for( const auto* text : { "Estimate DC drop at 0.2 A and 0.5 mOhm/sq",
                              "What is the voltage drop on this net at 0.2 A and 0.5 mOhm/sq?",
                              "Please estimate voltage drop at 0.2 A and 0.5 mOhm/sq." } )
        assert( IsPcbNetInspectionRequest( text ) && TrackQuestion( text ) == "Estimate DC drop at 0.2 A and 0.5 mOhm/sq" );
    for( const auto* text : { "Estimate voltage drop", "Estimate DC drop at 0.2 A and 0.5 MOhm/sq",
                              "Estimate DC drop at 0.2 mA and 0.5 mOhm/sq",
                              "Estimate DC drop at 0.2 A and 0.5 mOhm/sq and apply it",
                              "Estimate voltage drop on GND at 1 A and 0.2 mOhm/sq",
                              "Estimate DC drop at 0.000 A and 0.5 mOhm/sq" } )
        assert( DcStripTopic( text ) && TrackQuestion( text ).empty() && !IsPcbNetInspectionRequest( text ) );
    {
        const std::string first = "Estimate DC drop with J2.R1 0.2 A, C1.1 0 A at 0.5 mOhm/sq";
        assert( TrackQuestion( "Please estimate voltage drop with J2.R1 0.2A, C1.1 0 A at 0.5 mOhm/sq?" ) == first );
        assert( RevisedDcStrip( first, "Use 0.15 A at J2.R1" ) == "Estimate DC drop with J2.R1 0.15 A, C1.1 0 A at 0.5 mOhm/sq" );
        assert( RevisedDcStrip( first, "Try 0.1 A at C1.1 instead" ) == "Estimate DC drop with J2.R1 0.2 A, C1.1 0.1 A at 0.5 mOhm/sq" );
        assert( RevisedDcStrip( first, "What about 0.6 mOhm/sq?" ) == "Estimate DC drop with J2.R1 0.2 A, C1.1 0 A at 0.6 mOhm/sq" );
        for( auto text : { "Try 0.1 A", "Use 0 A at J2.R1", "Use 1 A at C1.11", "Use 0.25 A at j2.r1",
                           "Try 2 A at J2.R1 and route", "Do not use 1 A at C1.1" } )
            assert( RevisedDcStrip( first, text ).empty() );
        std::string longer( DC_LOAD_PREFIX );
        for( int n = 1; n <= 15; ++n )
            longer += ( n > 1 ? ", U" : "U" ) + std::to_string( n ) + ".4 0.01 A";
        assert( longer.size() > 128 && IsPcbNetInspectionRequest( longer + " at 0.5 mOhm/sq" ) );
        assert( !IsPcbNetInspectionRequest( longer + ", U16.4 0.01 A at 0.5 mOhm/sq" ) );
        assert( TrackQuestion( "Don't " + first ).empty() );
        assert( TrackQuestion( first + " and change C1" ).empty() );
        assert( TrackQuestion( "Estimate DC drop with C1.1 0 A, C1.1 1 A at 1 mOhm/sq" ).empty() );
    }
    assert( TrackQuestion( "Don't estimate DC drop at 0.2 A and 0.5 mOhm/sq" ).empty() );
    assert( TrackQuestion( "Are the other direct paths within 1mm?" ) == "Check direct paths within 1 mm" );
    assert( !IsPcbNetInspectionRequest( "Do not compare direct paths within 1 mm" ) );
    assert( !IsPcbNetInspectionRequest( "Check direct paths within 1 mm except clock" ) );
    for( const auto* prompt : { "Is this trace length within 0.125 mm of Tx-?", "Check length within 0.125mm of Tx-" } )
        assert( IsPcbNetInspectionRequest( prompt ) && TrackQuestion( prompt ) == "Check length within 0.125 mm of Tx-" );
    for( const auto* prompt : { "Check length within -1mm of A", "Is this length within 1 mil of A?",
                                "Check length within . mm of A", "Check length within 2 mm of A and tune it",
                                "Don't check length within 1 mm of B", "Check length within 0.0001 mm of A" } )
        assert( !IsPcbNetInspectionRequest( prompt ) );
    for( const auto* prompt : { "Measure spacing to Tx- and move it", "Don't measure spacing to Tx-",
                                "Measure spacing to", "How close is this net to A or B?", "Measure spacing to Tx-." } )
        assert( !IsPcbNetInspectionRequest( prompt ) );
    assert( PullupQuestion( "Could you check the pull-ups?" ) );
    for( const auto* q : { "Are there any pull-ups on this line?", "Which pullups are on this signal?",
                          "Find the pull-up resistors here", "Does this line have pull ups?" } )
        assert( FindPullupQuestion( q ) && !PullupQuestion( q ) );
    for( const auto* q : { "Check pull-ups", "Do not find pull-ups", "Show pull-ups on SDA",
                          "Find pull-ups and change them", "Find the pull-ups on this line at 3 V" } )
        assert( !FindPullupQuestion( q ) );
    assert( !PullupQuestion( "Check pull-ups and change R1" ) );
    assert( RevisedPullupLoad( "What if the total load is 83.5 pF?" ) == "83.5" );
    assert( RevisedPullupLoad( "Please change the load to 64pF" ) == "64" );
    assert( RevisedPullupLoad( "What about 44 pF?" ) == "44" );
    for( const auto* bad : { "What about 0 pF?", "Use -9 pF", "Use 45 nF", "use 5 PF", "use 20 pf",
                             "add 30 pF", "What about 1-10 pF?", "Use 5 pF and 20 ns", "Use 35.7.2 pF",
                             "Not 83 pF", "Use R6 with 90 pF", "What about 88 pF then fit R2?", "Use pF" } )
        assert( RevisedPullupLoad( bad ).empty() );
    std::array<std::string, 6> inputs{ "100", "300", "3.3", "0.4", "3", "1" };
    auto secondMode = inputs;
    secondMode.front() = "180";
    assert( PullupRequest( "r28, R32", secondMode, false, inputs )
            == "Check pull-ups R28 R32: 180 pF, 300 ns, 3.3 V, 0.4 V low, 3 mA, 1%; also 100 pF, 300 ns, 3.3 V, 0.4 V low, 3 mA, 1%" );
    assert( PullupRequest( "R1", secondMode, true, inputs ).empty() );
    assert( PullupRequest( "R1", inputs, false, inputs ).empty() );
    secondMode.back() = "5";
    assert( PullupRequest( "R1", secondMode, false, inputs ).empty() );
    assert( PullupRequest( "r28, R32", inputs, true ) == "Keep pull-ups R28 R32: 100 pF, 300 ns, 3.3 V, 0.4 V low, 3 mA, 1%" );
    assert( PullupRequest( "R1 R1", inputs, true ).empty() );
    assert( PullupRequest( "r28, R32", inputs ) == "Check pull-ups R28 R32: 100 pF, 300 ns, 3.3 V, 0.4 V low, 3 mA, 1%" );
    for( auto bad : { "R1 R1", "R1,R", "r01 and R2", "r0,", "", "R4R5" } )
        assert( PullupRequest( bad, inputs ).empty() );
    for( auto bad : { "-1", "100", "", "2.5.3", "1e3" } )
    {
        inputs.back() = bad;
        assert( PullupRequest( "R1", inputs ).empty() );
    }
    assert( !IsPcbNetInspectionRequest( "Measure this net and make it shorter" ) );
    for( auto question : { "Are U2.1 and J1 pin 04 connected?", "Are U2 pin 1 and j1.04 on the same net?",
                           "Does u2.1 connect to J1.04?", "Is U2.1 connected to J1.04?", "Do U2.1 and J1.04 share a net?" } )
    {
        for( auto question : { "What if I connect 10 kΩ between J3.1 and J3.2?",
                           "What if I put a 10 kohm load between j3 pin 1 and j3 pin 2?",
                           "What if I connect a 10kOhm resistor between J3.1 and J3.2?" } )
    {
        auto load = SheetLoad( question );
        assert( IsSheetCheck( question ) && load.terminals == "J3.1 vs J3.2" && load.resistance == "10kΩ" );
    }
    auto revised = SheetLoad( "How about a 90 kΩ load?" );
    assert( revised.terminals.empty() && revised.resistance == "90kΩ" );
    assert( SheetLoad( "What about 4.7 ohms load?" ).resistance == "4.7Ω" );
    for( auto bad : { "What about a 10 kΩ capacitor?", "What about a 4 MΩ load?", "What about a 4 mΩ load?",
                      "What about a 4 kΩ load and apply it", "What about 47?", "What about a 0 ohm load?",
                      "What if I put a 4.7 kΩ load between J3.1 and J3.2 if enabled?", "What about a 1000000000 ohm load?",
                      "What about a 0.1234567891 ohm load?", "What about a .1.2 ohm load?" } )
        assert( !IsSheetCheck( bad ) );
    assert( SheetPinQuery( question ) == "U2.1 vs J1.04" && IsSheetCheck( question ) );
    }
    assert( SheetQuestionReference( "Check sheet U2.1 vs J1.04" ).empty() );
    for( auto q : { "What's between U2.1 and J1.04?", "What is between U2 pin 1 and J1 pin 04?",
                    "Please trace from u2.1 to J1.04.", "What’s between U2.1 and J1.04?" } )
    {
        assert( IsSheetCheck( q ) && SheetPinQuery( q ) == "U2.1 vs J1.04" );
        assert( SheetPairNavigation( "Check sheet " + SheetPinQuery( q ) ) );
    }
    for( auto text : { "Check sheet U2.1 vs J1.04 load 1kΩ", "Check sheet U2.1 vs U2.1",
                       "Check sheet selected.2 vs J1.04", "Check sheet A1.1 vs J1.3 and apply" } )
        assert( !SheetPairNavigation( text ) );
    assert( !IsSheetCheck( "Trace from U1.1 to C2.1 if enabled" ) );
    assert( SheetPinQuery( "Trace from C15.1 to J3.T" ) == "C15.1 vs J3.T" );
    assert( SheetPinQuery( "What's between j4 pin r and c20.2?" ) == "J4.R vs C20.2" );
    assert( SheetPairNavigation( "Check sheet J4.R vs C20.2" ) );
    for( auto q : { "Trace J3.T", "Trace from J3.NC to R5.1", "Trace from C1.2 to J3.T and apply",
                    "Trace from C1.2 to J3.R or J3.T", "Trace from R1.2 to J2.T with 10 kohm load" } )
        assert( SheetPinQuery( q ).empty() );
    assert( SnapshotPadRequest( "Find pad J3.T" ).value_or( "" ).empty() );
    assert( !IsSheetCheck( "What's between U1.1 and R2.2 and change it?" ) );
    for( auto question : { "Are U2 and J1 connected?", "Is U2.1 not connected to J1.04?", "Connect U2.1 to J1.04",
                           "Does U2.1 connect to J1.04 and route?", "Are A1.1 and B2.2 and C3.3 connected?",
                           "Are these connected?", "Is U2.1 connected to J1.04 if R7 is shorted?" } )
        assert( !IsSheetCheck( question ) );
    assert( SheetPinQuery( "Could you please tell me what to do?" ).empty() );
    assert( SheetPinQuery( "What’s connected to j11 pin 3?" ) == "J11.3" );
    assert( SheetPinQuery( "Could you trace  IC72.04?" ) == "IC72.04" );
    assert( SheetPinQuery( "Which net is C4 pin 2 on?" ) == "C4.2" );
    assert( IsSheetCheck( "What connects to U1.13?" ) );
    assert( SheetQuestionReference( "Check sheet J123.pins" ) == "J123" );
    assert( SheetQuestionReference( "Check sheet X1.04" ) == "X1" );
    assert( SheetQuestionReference( "Check sheet" ).empty() );
    assert( SheetQuestionReference( "Check sheet X1.04 and edit" ).empty() );
    assert( IsSheetCheck( "And pin 11?" ) );
    assert( SheetDriverQuery( "Could you tell me who wired this?" ).empty() );
    assert( SheetDriverQuery( "Could you please tell me what drives U8?" ).empty() );
    assert( SheetDriverQuery( "What drives U1 pin 03?" ) == "U1.03" );
    assert( SheetDriverQuery( "Please, who drives it?" ).empty() );
    assert( SheetDriverQuery( "Which pins can drive j1.a5?" ) == "J1.A5" );
    assert( SheetDriverQuery( "Who drives that net?" ) == "previous" );
    assert( SheetPinQuery( "Which supply feeds U3?" ) == "U3.supplies" );
    assert( SheetPinQuery( "Where does the selected symbol get its power?" ) == "selected.supplies" );
    assert( IsSheetCheck( "How does its reset work?" ) );
    const auto reset = SnapshotFollowup( "Read saved U5.supplies", "How does its reset work?" );
    assert( ProjectSnapshotQuestion( reset ) && SnapshotQuestion( reset ) == "Read saved U5.startup" );
    assert( SnapshotQuestion( SnapshotFollowup( SnapshotQuestion( reset ), "What powers it?" ) ) == "Read saved U5.supplies" );
    const auto padReset = SnapshotFollowup( "Read saved selected.setting", "What about its reset circuit?" );
    assert( !ProjectSnapshotQuestion( padReset ) && SnapshotQuestion( padReset ) == "Read saved selected.startup" );
    assert( SnapshotQuestion( SnapshotFollowup( SnapshotQuestion( padReset ), "What sets its output voltage?" ) )
            == "Read saved selected.setting" );
    for( auto bad : { "Read saved U5.supplies and edit", "Read saved U5.1", "Read saved U5.setting 5V",
                      "Read saved U5.pins", "Read saved .startup", "Check sheet U3.setting", "Read saved U3.U5.supplies" } )
        assert( SnapshotFollowup( bad, "What powers it?" ).empty() );
    for( auto bad : { "Do not check its reset and boot", "What powers it and U3?", "Show its pins", "Reset it" } )
        assert( SnapshotFollowup( "Read saved U5.supplies", bad ).empty() );
    assert( SheetSubjectFollowup( "What powers it?" ) == "supplies" );
    assert( SheetQuestionReference( "Check sheet selected.supplies" ) == "selected" );
    assert( SheetQuestionReference( "Check sheet U3.supplies" ) == "U3" );
    assert( LastSheetPin( "Check sheet U3.supplies" ).empty() );
    for( auto bad : { "What powers U1.1?", "What powers U3 and U1?", "What powers it at 5V?",
                       "Show power inputs for U5 then rewire it", "Do not show power inputs for U4" } )
        assert( SheetPinQuery( bad ).empty() && SheetSubjectFollowup( bad ).empty() );
    assert( IsSheetCheck( "What drives it?" ) );
    assert( SheetReadingFollowup( "Check sheet J1.3 drivers", "What drives it?" ) == "J1.3 drivers" );
    assert( SheetReadingFollowup( "Check sheet selected.pins", "And pin b05?" ) == "selected.B05" );
    assert( SheetReadingFollowup( "Check sheet U4.supplies", "Who drives that net?" ) == "" );
    assert( SheetReadingFollowup( "Check sheet", "What powers it?" ) == "" );
    assert( !SheetReadingFollowup( "Check sheet R4.1", "What drives J1.3?" ) );
    assert( !SheetReadingFollowup( "Check sheet R4.1", "Set its resistance to 1 kohm" ) );
    assert( LastSheetPin( "Check sheet R1.04" ) == "R1.04" );
    assert( LastSheetPin( "Check sheet J1.A5 drivers" ) == "J1.A5" );
    assert( SheetQuestionReference( "Check sheet J1.A5 drivers" ) == "J1" );
    for( auto target : { "U1.pins", "J1.4 vs R3.2", "U1.3 drivers drivers", "U3.4 and approve" } )
        assert( LastSheetPin( std::string( "Check sheet " ) + target ).empty() );
    for( auto bad : { "Who drives U3?", "Which pins drive A1.5 or Q3.4?", "Do not check what drives J2.1",
                      "What drives U1.2 if enabled?", "What drives it and replace R2" } )
        assert( !IsSheetCheck( bad ) );
    assert( SheetPinFollowup( "What about pin 04?" ) == "04" );
    assert( SheetPinQuery( "What connects to J1.A5?" ) == "J1.A5" );
    assert( SheetPinFollowup( "And pin b05?" ) == "B05" );
    assert( SheetQuestionReference( "Check sheet J1.A5" ) == "J1" );
    assert( SheetPinQuery( "Which net is U2 pin aa12 on?" ) == "U2.AA12" );
    assert( SheetPinQuery( "Do J1.A4 and u1 pin 1 share a net?" ) == "J1.A4 vs U1.1" );
    for( auto bad : { "Trace J1.A", "Trace J1.A00000", "Trace J1.ABC2", "Trace J1.A5 or B5",
                      "Which net is J1.A5 on if fitted?", "And pin A5 then apply", "Trace J1.NC",
                      "What if I put a 10 kohm load between j3 pin A1 and j3 pin 2?" } )
        assert( !IsSheetCheck( bad ) );
    assert( SheetPinFollowup( "How about pin 5" ) == "5" );
    assert( SheetPinFollowup( "What connects to pin 4?" ) == "4" );
    for( auto bad : { "And pin 1 or 2", "What about pin 8 if powered", "What about pin 4 on U7?",
                      "not pin 3", "what about pin 4 and apply", "and pin 0000001", "and pin -3" } )
        assert( !IsSheetCheck( bad ) );
    assert( SnapshotQuestion( "What powers the selected part?" ) == "Read saved selected.supplies" );
    for( const std::string text : { "Where does this chip get its power?", "What feeds the selected IC?",
                                    "Trace the supplies for this part", "How is this component powered?" } )
        assert( SnapshotQuestion( text ) == "Read saved selected.supplies" && IsPcbNetInspectionRequest( text )
                && !ProjectSnapshotQuestion( text ) );
    for( const std::string text : { "How is this component powered if JP1 is closed?",
                                    "Trace the supplies for this part and connect them", "Don't trace the supplies for this part" } )
        assert( SnapshotQuestion( text ).empty() );
    assert( ProjectSnapshotQuestion( "Check schematic links" ) );
    for( const std::string text : { "Is C14.1 within 2 mm of U9.20?",
                                    "Check placement: keep C2.1 within 1 mm of U1.3 and keep C3.2 within 2 mm of U1.4" } )
        assert( IsPcbNetInspectionRequest( text ) && ProjectSnapshotQuestion( text ) && SnapshotQuestion( text ) == text );
    assert( PlacementObservation( "Check one 100 nF per VDD pin on U9 within 2.4 mm" ) );
    assert( !PlacementObservation( "Keep C2.1 within 1 mm of U1.3" ) );
    {
        const std::string paths = "Compare routed lengths from U3 to R20 and from J7.1 to C29.2";
        assert( PlacementObservation( paths ) && ProjectSnapshotQuestion( paths ) );
        assert( !RouteDifferenceQuestion( "Do not " + paths ) );
        assert( !RouteDifferenceQuestion( "Is U3.1 within 10 mm of R20.2 along the tracks?" ) );
        const auto first = RevisedPadLimit( paths, "Use 1 mm" );
        assert( first.question == "compare routed lengths from u3 to r20 and from j7.1 to c29.2 within 1 mm" );
        assert( RevisedPadLimit( "Would you please " + paths, "Use 2000 mm" ).question.ends_with( " within 2000 mm" ) );
        assert( LengthLimit( "use 2000 mm", "use ", "mm" ).empty() );
        const auto precise = RevisedPadLimit( first.question, "What about 0.600001 mm instead?" );
        assert( precise.question == "compare routed lengths from u3 to r20 and from j7.1 to c29.2 within 0.600001 mm" );
        const std::string both = "Are the traces from J21.2 to D5.1 and J21.3 to D6.1 within 0.3 mm of each other?";
        assert( RevisedPadLimit( both, "Please try 2mm" ).question ==
                "are the traces from j21.2 to d5.1 and j21.3 to d6.1 within 2 mm of each other" );
        const auto ambiguous = RevisedPadLimit( both, "Use 2 mm for D5.1" );
        assert( ambiguous.question.empty() && !ambiguous.clarify.empty() );
        for( const auto* other : { "Except J7.1", "Try -2mm", "Use 1.5 mm and route", "Check against 0.0000001mm",
                                  "Use 1.5 mm unless there are vias", "Don't try 1 mm", "Try 2", "Use 2V" } )
            assert( RevisedPadLimit( paths, other ).question.empty() );
        assert( RevisedPadLimit( "Check placement: " + paths, "Try 3.12 mm" ).question ==
                "check placement: compare routed lengths from u3 to r20 and from j7.1 to c29.2 within 3.12 mm" );
    }
    {
        const std::string q = "Check placement: keep R12.10 within 9 mm of U5.4 and keep R12.1 within 9 mm of U5.3 along the tracks";
        assert( DrawnPathQuestion( q ) );
        assert( !DrawnPathQuestion( "Is R12.10 within 9 mm of U5.4?" ) );
        const auto unclear = RevisedPadLimit( q, "Try 8mm" );
        assert( unclear.question.empty() && !unclear.clarify.empty() );
        const auto r = RevisedPadLimit( q, "Could you use 8.25 mm for pad R12.1 instead?" );
        assert( r.question == "check placement: keep r12.10 within 9 mm of u5.4 and keep r12.1 within 8.25 mm of u5.3 along the tracks" );
        assert( r.clarify.empty() && ProjectSnapshotQuestion( r.question ) );
        assert( RevisedPadLimit( r.question, "What about 8 mm for U5.4?" ).question ==
                "check placement: keep r12.10 within 8 mm of u5.4 and keep r12.1 within 8.25 mm of u5.3 along the tracks" );
        assert( RevisedPadLimit( "Is C4.2 within 3 mm of J9.1 by routed length?", "Within 2.001mm?" ).question ==
                "is c4.2 within 2.001 mm of j9.1 by routed length" );
        assert( RevisedPadLimit( "Is C4.2 within 3 mm of J9.1?", "Use 2 mm" ).question ==
                "is c4.2 within 2 mm of j9.1" );
        for( const auto* unsafe : { "Do not use 9 mm", "Try 1.2", "Use 8 mm for U5.3 and route",
                                    "Use 9 mm for U5", "Not within 5mm", "Try 9 mm for U5.99", "Use 2mm for U5.3 if safe" } )
            assert( RevisedPadLimit( q, unsafe ).question.empty() );
        for( const auto* shared : { "Check placement: keep J2.2 and U4.8 within 4 mm of R4.3",
                                     "Check placement: keep J2.2 within 4 mm of R4.3 and keep J2.2 within 3 mm of U4.8",
                                     "Check one 100 nF per VDD pin on U9 within 2.4 mm" } )
            assert( RevisedPadLimit( shared, "Use 5 mm for J2.2" ).question.empty() );
    }
    assert( ProjectSnapshotQuestion( "Which parts are excluded from pick and place?" ) );
    assert( ProjectSnapshotQuestion( "What should I check before ordering parts?" ) );
    assert( !ProjectSnapshotQuestion( "Check schematic links and apply changes" ) );
    assert( !ProjectSnapshotQuestion( "Which sheet is this pad on?" ) );
    assert( !ProjectSnapshotQuestion( "What sets this voltage?" ) );
    assert( ProjectSnapshotQuestion( "What powers U8?" ) );
    assert( ProjectSnapshotQuestion( "How is the output of IC3 set?" ) );
    assert( !ProjectSnapshotQuestion( "What powers this part?" ) );
    assert( !ProjectSnapshotQuestion( "What powers U8 and move it?" ) );
    assert( !ProjectSnapshotQuestion( "Set the output of IC3 to 5V" ) );
    assert( !ProjectSnapshotQuestion( "Show via keepouts" ) );
    assert( IsPcbSelectionInspection( PCB_SNAPSHOT_REVIEW ) && !IsPcbRouteRequest( PCB_SNAPSHOT_REVIEW ) );
    assert( IsPcbSelectionInspection( PCB_LIVE_DISTANCES ) && !IsPcbRouteRequest( PCB_LIVE_DISTANCES ) );
    assert( IsPcbSelectionInspection( PCB_LIVE_CONTACTS ) && !IsPcbRouteRequest( PCB_LIVE_CONTACTS ) );
    assert( IsSheetCheck( "Check startup on U5" ) && SheetPinQuery( "Check startup on U5" ) == "U5.startup" );
    assert( SnapshotQuestion( "Check startup on U5" ) == "Read saved U5.startup" );
    assert( SnapshotQuestion( "Explain the reset circuit on this part?" ) == "Read saved selected.startup" );
    assert( SnapshotQuestion( "Review startup for ic17" ) == "Read saved IC17.startup" );
    assert( SnapshotQuestion( "Check startup on U5 then replace C1" ).empty() );
    assert( SnapshotQuestion( "Do not check startup on U5" ).empty() );
    assert( SnapshotQuestion( "What powers U8?" ) == "Read saved U8.supplies" );
    assert( SnapshotQuestion( "How is the output of IC3 set?" ) == "Read saved IC3.setting" );
    assert( SnapshotQuestion( "What powers U8 and U9?" ).empty() );
    assert( SnapshotQuestion( "Which resistor would set U8 to 5 V?" ).empty() );
    assert( SnapshotQuestion( "What powers U8 then move it" ).empty() );
    assert( SheetPinQuery( "How is the output of IC5 set?" ) == "IC5.setting" );
    assert( SheetPinQuery( "How is the output of this part set?" ) == "selected.setting" );
    assert( SheetPinQuery( "How is the output of U1 and U2 set?" ).empty() );
    assert( SheetPinQuery( "What sets U1’s output voltage?" ) == "U1.setting" );
    assert( SheetPinQuery( "Explain the output setting of ic73" ) == "IC73.setting" );
    assert( IsSheetCheck( "What sets the output voltage on a17?" ) );
    assert( SheetQuestionReference( "Check sheet IC73.setting" ) == "IC73" );
    assert( LastSheetPin( "Check sheet IC73.setting" ).empty() );
    assert( SheetPinQuery( "Which resistor would set u1 to 5 V?" ) == "U1.setting 5V" );
    assert( SheetPinQuery( "Please tell me what resistor would set u1 to 5 V" ).empty() );
    assert( SheetQuestionReference( "Check sheet IC43.setting 1.88V" ) == "IC43" );
    assert( SheetQuestionReference( "Check sheet IC43.setting 1.8V apply" ).empty() );
    assert( IsSheetCheck( "What about 3.3 V?" ) && SettingFollowup( "What about 3.3 V?" ) == "3.3V" );
    {
        const std::string first = "Check sheet U7.setting 2.5V within 5%";
        assert( SheetPinQuery( "Which resistor would set U7 to 2.5 V within 5%?" ) == "U7.setting 2.5V within 5%" );
        assert( SheetPinQuery( "Can this part stay within ±2.25% of 3.3 V?" ) == "selected.setting 3.3V within 2.25%" );
        assert( IsSheetCheck( "Can it stay within 3%?" ) );
        assert( RevisedSetting( first, "Can it stay within 3%?" ) == "U7.setting 2.5V within 3%" );
        assert( RevisedSetting( first, "What about 1.8 V?" ) == "U7.setting 1.8V within 5%" );
        assert( RevisedSetting( "Check sheet selected.setting 1.8V", "What if I need 4% output accuracy?" )
                == "selected.setting 1.8V within 4%" );
        assert( RevisedSetting( "Check sheet U7.setting", "What about 1.8 V?" ) == "U7.setting 1.8V" );
        for( auto prior : { "Check sheet U7.setting", "Check sheet U7.pins", "Check sheet U7.setting 3V and apply",
                            "Check sheet dc power in R3 at 2V drop", "Check sheet U7.setting 2V within 0%" } )
            assert( RevisedSetting( prior, "Keep it within 1%" ).empty() );
        for( auto bad : { "What about 2%?", "Can it stay within -3%?", "Keep it within 2% and edit R7",
                          "Can it stay within 0.00%?", "What if I need 2% resistor tolerance?" } )
            assert( RevisedSetting( first, bad ).empty() );
        for( auto bad : { "Can U7 stay within 0% of 3 V?", "Which resistor would set U7 to 2 V within 3% and edit?",
                          "Can U7 stay within 1% of 300 mV?", "Can U7 stay within 5% of -3 V?" } )
            assert( SheetPinQuery( bad ).empty() );
    }
    for( const char* value : { "5", "2.3mV", "-9V", "4.v", "2.2.2V", "3 V and apply", "3 V to 5 V" } )
        assert( SheetPinQuery( std::string( "What resistor would set IC73 to " ) + value ).empty() );
    assert( SheetPinQuery( "What sets the output of U1 and change R1" ).empty() );
    assert( SheetPinQuery( "What sets U1.1's output?" ).empty() );
    assert( SheetPinQuery( "What connects to U2?" ) == "U2.pins" );
    assert( SheetPinQuery( "What’s connected to this part?" ) == "selected.pins" );
    assert( SheetPinQuery( "Which nets touch the selected symbol?" ) == "selected.pins" );
    assert( SheetPinQuery( "Trace pin aa13 on this component" ) == "selected.AA13" );
    assert( SheetQuestionReference( "Check sheet selected.pins" ) == "selected" );
    assert( SheetQuestionReference( "Check sheet selected.3 drivers" ) == "selected" );
    assert( SheetQuestionReference( "Check sheet selected.setting 5V" ) == "selected" );
    assert( SheetQuestionReference( "Check sheet selected.setting 5V change" ).empty() );
    assert( LastSheetPin( "Check sheet selected.AA13" ) == "selected.AA13" );
    assert( LastSheetPin( "Check sheet selected.pins" ).empty() );
    assert( PinTraceQuestion( "Check sheet U12.pins", "04" ) == "What connects to U12.04?" );
    assert( PinTraceQuestion( "Check sheet selected.pins", "AA13" )
            == "What connects to pin AA13 on the selected part?" );
    for( auto bad : { "", "a1", "4?", "6 vs 7", "A10000" } )
        assert( PinTraceQuestion( "Check sheet U12.pins", bad ).empty() );
    assert( PinTraceQuestion( "Check sheet U12.3", "04" ).empty() );
    assert( SheetSubjectFollowup( "What sets its output voltage?" ) == "setting" );
    assert( IsSheetCheck( "Show its pins" ) );
    for( const auto* bad : { "What connects to this part and change R1?", "Trace selected.3",
                             "Do not show its pins", "Trace pin 3 on this part if connected" } )
        assert( !IsSheetCheck( bad ) );
    assert( SheetPinQuery( "Please show the pinout of j14" ) == "J14.pins" );
    assert( SheetPinQuery( "Could you show the connections for C01?" ) == "C01.pins" );
    for( auto bad : { "show pins for C1.1", "show pins for U", "which net is U2 on", "trace U3",
                      "show pins for C1 and route", "do not show pins for R2", "show pins for U2.pins" } )
        assert( !IsSheetCheck( bad ) );
    for( const char* text : { "Do not trace U1.13", "Trace U2 pin 3 and U1.2", "trace J1.1 then connect it",
                              "trace .4", "trace a.", "trace .", "trace R1", "trace U1.1 if powered", "trace U1.?2" } )
        assert( !IsSheetCheck( text ) );
    for( const char* text : { "Why are the power pins undriven?", "Check for wiring issues",
                              "Could you compare the schematic with the saved PCB?",
                              "What should I check first on this schematic?" } )
        assert( IsSheetCheck( text ) && SheetPinQuery( text ).empty() );
    for( const char* text : { "Check for wiring issues and fix them", "Don't check for wiring issues",
                              "Compare the schematic with the saved PCB then update it" } )
        assert( !IsSheetCheck( text ) );
    for( const char* text : { "Check sheet", "Please run ERC on this sheet.", "Check my schematic for electrical issues",
                              "Could you please check this schematic for ERC errors?" } )
        assert( IsSheetCheck( text ) );
    for( const char* text : { "Don't run ERC", "Check sheet and apply changes", "Check sheet if I approve", "Run ERC then export" } )
        assert( !IsSheetCheck( text ) );
    for( const char* phrase : { PCB_NET_INSPECTION, "  Inspect\tselected  net.\n", "NET DETAILS",
                                "Could you please show this net?", "Which pads are on the selected net?" } )
        assert( IsPcbNetInspectionRequest( phrase ) );
    for( const char* phrase : { "", "Do not inspect the selected net.", "Inspect the selected net and finish gaps",
                                "Inspect this net; move R1.", "Inspect this net?\nRoute it.", "Inspect /RETURN",
                                "Show this net unless it is GND", "Move selected right by 0.25 mm" } )
        assert( !IsPcbNetInspectionRequest( phrase ) );
    for( const char* phrase : { "Show me the board", "Open PCB", "  Could you please SHOW me\tthe  PCB?\n",
                                "Please switch to the board.", "Go to the PCB!" } )
        assert( IsSchematicPcbNavigation( phrase ) );
    for( const char* phrase : { "", "s", "Show me", "Could you please", "Open the",
                                "Don't open the PCB", "Show me the board and route it", "Open PCB?\nThen close this.",
                                "Open PCB if it exists", "Show me the board outline", "Create a PCB", "Approve and open PCB" } )
        assert( !IsSchematicPcbNavigation( phrase ) );
#if defined( __APPLE__ )
    const std::string sample = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
    assert( DigestMatches( "abc", sample ) );
    assert( !DigestMatches( "abcd", sample ) );
    assert( !DigestMatches( "abc", "" ) );
#endif

    const MOVE marking{ "reference", { 22000000, 24000000 }, { 22000000, 26860000 } };
    assert( marking.FitsRequest( PCB_MARKING_REPAIR ) && !marking.FitsRequest( "Move selected down by 2.86 mm" ) );
    const MOVE tooFar{ "reference", { 0, 0 }, { 8000000, 8000000 } };
    assert( !tooFar.FitsRequest( PCB_MARKING_REPAIR ) );
    const MOVE unchanged{ "reference", { 0, 0 }, { 0, 0 } };
    assert( !unchanged.FitsRequest( PCB_MARKING_REPAIR ) );

    const REVISION captured{ "frame / board", "selected UUID", "live PCB with J2 edit",
                             "saved PCB, rules, schematic", "Move selected right by 0.5 mm" };
    const MOVE checked{ captured.selection, { 14000000, 10000000 }, { 14500000, 10000000 } };
    REVIEW_GATE review;

    auto inspection = captured;
    inspection.request = SHEET_CHECK;
    assert( !review.Receive( review.Begin( inspection ), inspection, checked ) );
    assert( !review.Approve( inspection ) );

    auto ticket = review.Begin( captured );
    assert( review.IsCurrent( ticket, captured ) );
    assert( review.Receive( ticket, captured, checked ) );
    auto decision = review.Approve( captured );
    assert( decision && decision->to == checked.to );
    assert( !review.Approve( captured ) );
    assert( !review.Receive( ticket, captured, checked ) );
    assert( !review.IsCurrent( ticket, captured ) );

    auto oldTicket = review.Begin( captured );
    ticket = review.Begin( captured );
    assert( !review.IsCurrent( oldTicket, captured ) );
    assert( !review.Receive( oldTicket, captured, checked ) );
    assert( review.Receive( ticket, captured, checked ) );
    assert( !review.Receive( ticket, captured, checked ) );
    assert( review.Approve( captured ) );

    for( auto field : { &REVISION::document, &REVISION::selection, &REVISION::live,
                        &REVISION::saved, &REVISION::request } )
    {
        REVISION changed = captured;
        changed.*field += " changed";

        ticket = review.Begin( captured );
        assert( !review.IsCurrent( ticket, changed ) );
        assert( !review.Receive( ticket, changed, checked ) );
        assert( !review.Receive( ticket, captured, checked ) );
        assert( !review.Approve( captured ) );

        ticket = review.Begin( captured );
        assert( review.Receive( ticket, captured, checked ) );
        assert( !review.Approve( changed ) );
        assert( !review.Approve( captured ) );
    }

    ticket = review.Begin( captured );
    MOVE unrelated = checked;
    unrelated.selection = "unrelated UUID";
    assert( !review.Receive( ticket, captured, unrelated ) );
    assert( !review.Approve( captured ) );

    for( const std::array<int, 2>& invalid : { checked.from, { 14000001, 10000001 }, { 15000001, 10000000 } } )
    {
        ticket = review.Begin( captured );
        assert( !review.Receive( ticket, captured, MOVE{ captured.selection, checked.from, invalid } ) );
        assert( !review.Approve( captured ) );
    }

    ticket = review.Begin( captured );
    review.Invalidate();
    assert( !review.Receive( ticket, captured, checked ) );
    assert( !review.Approve( captured ) );

    REVISION net = captured;
    net.request = "Finish gaps on the selected net";
    const ROUTE copper{ net.selection, "/SIG", { { "96782001-192b-4624-b3ce-dd35c50552fe",
                        "F.Cu", { 2000000, 2000000 }, { 2000000, 4000000 }, 300000 } } };
    REVISION read = net;
    read.request = PCB_NET_INSPECTION;
    ticket = review.Begin( read );
    assert( !review.Receive( ticket, read, checked ) && !review.ApproveEdit( read ) );
    ticket = review.Begin( read );
    assert( !review.Receive( ticket, read, copper ) && !review.ApproveEdit( read ) );
    ticket = review.Begin( net );
    assert( !review.Receive( ticket, net, checked ) );
    ticket = review.Begin( captured );
    assert( !review.Receive( ticket, captured, copper ) );
    ticket = review.Begin( net );
    assert( review.Receive( ticket, net, copper ) );
    auto confirmed = review.ApproveEdit( net );
    assert( confirmed && std::get<ROUTE>( *confirmed ).net == "/SIG" );
    assert( !review.ApproveEdit( net ) );
    for( auto member : { &REVISION::document, &REVISION::selection, &REVISION::live, &REVISION::saved, &REVISION::request } )
    {
        auto changed = net;
        changed.*member += " altered";
        ticket = review.Begin( net );
        assert( review.Receive( ticket, net, copper ) && !review.ApproveEdit( changed ) );
    }
    auto duplicate = copper;
    duplicate.segments.push_back( copper.segments.front() );
    ticket = review.Begin( net );
    assert( !review.Receive( ticket, net, duplicate ) && !review.ApproveEdit( net ) );

    auto automatic = net;
    automatic.request = PCB_AUTO_ROUTE;
    automatic.selection = "[]";
    ROUTE combined{ automatic.selection, "", copper.segments };
    combined.combined = true;
    combined.segments.front().net = "/SIG";
    combined.affectedNets = { "/SIG" };
    combined.padGroups = { { "/SIG", { { "pad-a", "pad-b" } } } };
    combined.sourceOpens = 1;
    assert( combined.WidthAllowed( 200000, 200000, true ) && !combined.WidthAllowed( 300000, 200000, true ) );
    assert( copper.WidthAllowed( 300000, 200000, true ) && !copper.WidthAllowed( 300000, 200000, false ) );
    ticket = review.Begin( automatic );
    assert( review.Receive( ticket, automatic, combined ) && review.ApproveEdit( automatic ) );
    for( auto wrong : { "Finish gaps", "Auto-route remaining connections except GND" } )
    {
        auto other = automatic;
        other.request = wrong;
        ticket = review.Begin( other );
        assert( !review.Receive( ticket, other, combined ) );
    }
    for( int i = 0; i < 5; ++i )
    {
        auto bad = combined;
        if( i == 0 ) bad.segments.front().layer = "B.Cu";
        if( i == 1 ) bad.segments.front().net = "unapproved net";
        if( i == 2 ) bad.remainingOpens = 1;
        if( i == 3 ) bad.segments.push_back( bad.segments.front() );
        if( i == 4 ) bad.segments.front().end[0] += 100;
        ticket = review.Begin( automatic );
        assert( !review.Receive( ticket, automatic, bad ) );
    }
    ticket = review.Begin( automatic );
    assert( review.Receive( ticket, automatic, combined ) );
    auto staleAutomatic = automatic;
    staleAutomatic.live += "changed protected trace";
    assert( !review.ApproveEdit( staleAutomatic ) );
    automatic.request = PCB_AUTO_ROUTE_SELECTED;
    ticket = review.Begin( automatic );
    assert( review.Receive( ticket, automatic, combined ) );
    review.Invalidate();
    assert( !review.ApproveEdit( automatic ) );

#if defined( __APPLE__ )
    auto backRoute = combined;
    backRoute.segments.front().layer = "B.Cu";
    ticket = review.Begin( automatic );
    assert( !review.Receive( ticket, automatic, backRoute ) );
    automatic.request = PCB_AUTO_ROUTE_BACK;
    ticket = review.Begin( automatic );
    assert( !review.Receive( ticket, automatic, combined ) );
    auto mixed = backRoute;
    mixed.segments.push_back( combined.segments.front() );
    mixed.segments.back().uuid = "c5001dd2-f4d4-415d-bbba-9186df62afc1";
    ticket = review.Begin( automatic );
    assert( !review.Receive( ticket, automatic, mixed ) );
    ticket = review.Begin( automatic );
    assert( review.Receive( ticket, automatic, backRoute ) );
    auto otherLayer = automatic;
    otherLayer.request = PCB_AUTO_ROUTE_SELECTED;
    assert( !review.ApproveEdit( otherLayer ) );
    ticket = review.Begin( automatic );
    assert( review.Receive( ticket, automatic, backRoute ) && review.ApproveEdit( automatic ) );

    auto both = automatic;
    both.request = PCB_AUTO_ROUTE_OUTER;
    ticket = review.Begin( both );
    assert( !review.Receive( ticket, both, backRoute ) );
    mixed.outerFaces = true;
    assert( !mixed.IsAdditiveCopper() ); // Two new faces for the same net.
    auto linked = mixed;
    linked.sourceOpens = 2;
    linked.padGroups["/SIG"].front().push_back( "pad-c" );
    linked.segments.front().start = { 0, 0 };
    linked.segments.front().end = { 0, 1000 };
    linked.segments.back().start = { 0, 1000 };
    linked.segments.back().end = { 500, 1000 };
    assert( linked.IsCombinedCopper() );
    assert( linked.HasBothFaces() && !backRoute.HasBothFaces() );
    {
        auto single = linked;
        single.sourceOpens = 1;
        single.padGroups.at( "/SIG" ) = { { "pad-a", "pad-b" } };
        single.via = ROUTE_VIA{ "e45729ae-0b26-4b3e-9c07-4d63f1653d1c", "/SIG", {0,1000}, 800000, 400000 };
        assert( single.IsCombinedCopper() && single.JoinsVia( "/SIG", {500,1000}, {0,0} ) );
        assert( !single.JoinsVia( "/SIG", {0,0}, {500,1000} ) );
        auto drill = both;
        drill.request = PCB_AUTO_ROUTE_VIA;
        ticket = review.Begin( both );
        assert( !review.Receive( ticket, both, single ) );
        ticket = review.Begin( drill );
        assert( !review.Receive( ticket, drill, linked ) );
        ticket = review.Begin( drill );
        assert( review.Receive( ticket, drill, single ) );
        assert( review.InspectFace( ticket, drill, ROUTE_VIEW::FRONT ) && !review.ApproveEdit( drill ) );
        ticket = review.Begin( drill );
        assert( review.Receive( ticket, drill, single ) && !review.ApproveEdit( both ) );
        ticket = review.Begin( drill );
        assert( review.Receive( ticket, drill, single ) && review.ApproveEdit( drill ) );
        {
            auto last = single;
            auto command = drill;
            command.request = PCB_AUTO_ROUTE_TERMINAL;
            command.selection = last.selection = "[]";
            last.padGroups.at( "/SIG" ).front().push_back( "retained" );
            assert( !last.IsCombinedCopper() );
            last.terminalEscape = true;
            assert( last.IsCombinedCopper() && last.MatchesViaRequest( command.request )
                    && !last.MatchesViaRequest( drill.request ) && !single.MatchesViaRequest( command.request ) );
            ticket = review.Begin( command );
            assert( review.Receive( ticket, command, last ) && !review.ApproveEdit( drill ) );
            ticket = review.Begin( command );
            assert( review.Receive( ticket, command, last ) );
            auto changed = command;
            changed.live += "different retained trace";
            assert( !review.ApproveEdit( changed ) );
            ticket = review.Begin( command );
            assert( review.Receive( ticket, command, last ) && review.ApproveEdit( command ) );
            last.padGroups.at( "/SIG" ).front().back() = "pad-a";
            assert( !last.IsCombinedCopper() );
        }
        auto chosen = single;
        chosen.sourceOpens = 2;
        chosen.remainingOpens = 1;
        chosen.padGroups["/OTHER"] = { { "unused-a" }, { "unused-b" } };
        assert( !chosen.IsCombinedCopper() );
        chosen.selectedVia = true;
        auto targeted = drill;
        targeted.request = PCB_AUTO_ROUTE_SELECTED_VIA;
        assert( chosen.IsCombinedCopper() && !chosen.MatchesViaRequest( drill.request ) );
        ticket = review.Begin( targeted );
        assert( review.Receive( ticket, targeted, chosen ) && !review.ApproveEdit( drill ) );
        ticket = review.Begin( targeted );
        auto switched = targeted;
        switched.selection = "other";
        assert( review.Receive( ticket, targeted, chosen ) && !review.ApproveEdit( switched ) );
        ticket = review.Begin( targeted );
        assert( review.Receive( ticket, targeted, chosen ) && review.ApproveEdit( targeted ) );
        chosen.remainingOpens = 0;
        assert( !chosen.IsCombinedCopper() );
        chosen.remainingOpens = 1;
        chosen.returnVia = chosen.via;
        assert( !chosen.IsCombinedCopper() );
        auto bad = single;
        bad.via->at[0]++;
        assert( !bad.IsCombinedCopper() );
        bad = single;
        bad.via->uuid = single.segments.front().uuid;
        assert( !bad.IsCombinedCopper() );
        bad = single;
        bad.via->drill = bad.via->diameter;
        assert( !bad.IsCombinedCopper() );
        bad = single;
        bad.via->net = "/OTHER";
        assert( !bad.IsCombinedCopper() );

        auto request = both;
        request.request = PCB_AUTO_ROUTE_BRIDGE;
        auto bridge = single;
        bridge.segments = {
            { "2c71a45a-5a6e-4caf-9e62-2ac3c33b4e06", "F.Cu", {0,0}, {0,1000}, 200000, "/SIG" },
            { "4d98dffa-2645-456b-bc9b-66af2e071807", "B.Cu", {0,1000}, {500,1500}, 200000, "/SIG" },
            { "9bba73c1-64c1-48b9-9895-fed4b4bc0add", "B.Cu", {500,1500}, {1000,1500}, 200000, "/SIG" },
            { "268f3887-c98a-4a81-889c-7d4199392710", "F.Cu", {1000,1500}, {1000,0}, 200000, "/SIG" } };
        bridge.returnVia = ROUTE_VIA{ "b7390d96-62b5-4465-85d4-2ccc0b58590c", "/SIG", {1000,1500}, 800000, 400000 };
        assert( bridge.IsCombinedCopper() && bridge.BridgeLegs( "/SIG", {0,0}, {1000,0} )
                && bridge.BridgeLegs( "/SIG", {1000,0}, {0,0} )
                && !bridge.BridgeLegs( "/SIG", {1000,0}, {1,0} )
                && !bridge.BridgeLegs( "/OTHER", {1000,0}, {0,0} )
                && !bridge.JoinsVia( "/SIG", {0,0}, {1000,0} ) );
        auto scoped = bridge;
        scoped.sourceOpens = 2;
        scoped.remainingOpens = 1;
        scoped.padGroups["/OTHER"] = { { "other-a" }, { "other-b" } };
        assert( !scoped.IsCombinedCopper() );
        scoped.selectedVia = true;
        assert( scoped.IsCombinedCopper() );
        auto pairRequest = targeted;
        pairRequest.request = PCB_AUTO_ROUTE_SELECTED_BRIDGE;
        assert( SelectedAutoRoute( pairRequest.request ) && IsOuterRouteRequest( pairRequest.request ) );
        assert( !review.Receive( review.Begin( pairRequest ), pairRequest, bridge ) );
        for( const auto& wrong : { request, drill, targeted, both, automatic, net } )
            assert( !review.Receive( review.Begin( wrong ), wrong, scoped ) );
        assert( review.Receive( review.Begin( pairRequest ), pairRequest, scoped ) && !review.ApproveEdit( switched ) );
        assert( review.Receive( review.Begin( pairRequest ), pairRequest, scoped ) && review.ApproveEdit( pairRequest ) );
        for( const auto& unauthorized : { automatic, both, drill, net } )
            assert( !review.Receive( review.Begin( unauthorized ), unauthorized, bridge ) );
        for( const auto& unauthorized : { single, linked, combined } )
            assert( !review.Receive( review.Begin( request ), request, unauthorized ) );
        for( const auto view : { ROUTE_VIEW::FRONT, ROUTE_VIEW::BACK } )
        {
            ticket = review.Begin( request );
            assert( review.Receive( ticket, request, bridge ) );
            const auto isolated = review.InspectFace( ticket, request, view );
            assert( isolated && isolated->via && isolated->returnVia && !review.ApproveEdit( request ) );
        }
        ticket = review.Begin( request );
        assert( review.Receive( ticket, request, bridge ) && !review.ApproveEdit( drill ) );
        ticket = review.Begin( request );
        assert( review.Receive( ticket, request, bridge ) && review.InspectFace( ticket, request, ROUTE_VIEW::BACK )
                && review.InspectFace( ticket, request, ROUTE_VIEW::BOTH ) );
        const auto approved = review.ApproveEdit( request );
        assert( approved && std::get<ROUTE>( *approved ).returnVia && !review.ApproveEdit( request ) );
        auto reject = [&]( auto tamper ){
            auto altered = bridge;
            tamper( altered );
            assert( !review.Receive( review.Begin( request ), request, altered ) && !review.ApproveEdit( request ) );
        };
        reject( []( ROUTE& r ){ r.via.reset(); } );
        reject( []( ROUTE& r ){ r.returnVia.reset(); } );
        reject( []( ROUTE& r ){ r.returnVia->uuid = r.via->uuid; } );
        reject( []( ROUTE& r ){ r.returnVia->uuid = r.segments.back().uuid; } );
        reject( []( ROUTE& r ){ r.returnVia->net = "/OTHER"; } );
        reject( []( ROUTE& r ){ ++r.returnVia->diameter; } );
        reject( []( ROUTE& r ){ --r.returnVia->drill; } );
        reject( []( ROUTE& r ){ ++r.returnVia->at[0]; } );
        reject( []( ROUTE& r ){ std::swap( r.via, r.returnVia ); } );
        reject( []( ROUTE& r ){ r.segments.front().layer = "B.Cu"; } );
        reject( []( ROUTE& r ){ r.segments.back().layer = "B.Cu"; } );
        reject( []( ROUTE& r ){ r.segments[2].layer = "F.Cu"; } );
        reject( []( ROUTE& r ){ --r.segments[2].start[0]; } );
        reject( []( ROUTE& r ){ r.segments.back().end = r.via->at; } );
        reject( []( ROUTE& r ){ r.sourceOpens = 2; } );
        reject( []( ROUTE& r ){ r.padGroups.at( "/SIG" ).front().push_back( "pad-c" ); } );
    }
    {
        auto preview = linked;
        preview.planePreview = true;
        ticket = review.Begin( both );
        assert( review.Receive( ticket, both, preview ) );
        assert( !review.SurfaceForCopy( ticket, both ) );
        preview.checkedCopy = true;
        ticket = review.Begin( both );
        assert( review.Receive( ticket, both, preview ) );
        assert( review.SurfaceForCopy( ticket, both ) );
        assert( !review.SurfaceForCopy( ticket + 1, both ) );
        for( auto field : { &REVISION::selection, &REVISION::document, &REVISION::request, &REVISION::live, &REVISION::saved } )
        {
            auto changed = both;
            ( changed.*field ) += "x";
            assert( !review.SurfaceForCopy( ticket, changed ) );
        }
        assert( !review.ApproveEdit( both ) );
        assert( !review.SurfaceForCopy( ticket, both ) );
        ticket = review.Begin( both );
        assert( review.Receive( ticket, both, preview ) );
        const auto face = review.InspectFace( ticket, both, ROUTE_VIEW::BACK );
        assert( face && face->planePreview && !review.SurfaceForCopy( ticket, both ) );
        const auto restoredPreview = review.InspectFace( ticket, both, ROUTE_VIEW::BOTH );
        assert( restoredPreview && restoredPreview->planePreview && review.SurfaceForCopy( ticket, both ) );
        assert( !review.ApproveEdit( both ) );
    }
    ticket = review.Begin( both );
    assert( review.Receive( ticket, both, linked ) );
    assert( !review.SurfaceForCopy( ticket, both ) );
    const auto frontOnly = review.InspectFace( ticket, both, ROUTE_VIEW::FRONT );
    assert( frontOnly && frontOnly->segments.size() == 2 && frontOnly->IsCombinedCopper() );
    assert( !frontOnly->Shows( linked.segments.front() ) && frontOnly->Shows( linked.segments.back() ) );
    assert( !review.ApproveEdit( both ) );
    ticket = review.Begin( both );
    assert( !review.Receive( ticket, both, *frontOnly ) );
    ticket = review.Begin( both );
    assert( review.Receive( ticket, both, linked ) );
    auto drift = both;
    drift.live += "changed";
    assert( !review.InspectFace( ticket, drift, ROUTE_VIEW::BACK ) && !review.ApproveEdit( both ) );
    ticket = review.Begin( both );
    assert( review.Receive( ticket, both, linked ) );
    assert( !review.InspectFace( ticket-1, both, ROUTE_VIEW::FRONT ) );
    const auto backOnly = review.InspectFace( ticket, both, ROUTE_VIEW::BACK );
    assert( backOnly && backOnly->Shows( linked.segments.front() ) && !backOnly->Shows( linked.segments.back() ) );
    auto restored = review.InspectFace( ticket, both, ROUTE_VIEW::BOTH );
    assert( restored && restored->Shows( linked.segments.front() ) && restored->Shows( linked.segments.back() ) );
    restored->segments.clear();
    const auto whole = review.ApproveEdit( both );
    assert( whole && std::get<ROUTE>( *whole ).segments.size() == 2 && !review.ApproveEdit( both ) );
    {
        auto escape = linked;
        escape.segments = { { "x", "B.Cu", {0,0}, {10,0}, 1, "A" },
                            { "y", "B.Cu", {10,0}, {10,20}, 1, "A" } };
        assert( escape.FinishesVia( "A", "B.Cu", {0,0}, {10,20} ) );
        assert( escape.FinishesVia( "A", "B.Cu", {10,20}, {0,0} ) );
        assert( !escape.FinishesVia( "A", "F.Cu", {0,0}, {10,20} ) );
        assert( !escape.FinishesVia( "A", "B.Cu", {0,0}, {10,19} ) );
        assert( !escape.FinishesVia( "B", "B.Cu", {0,0}, {10,20} ) );
        escape.segments.back().start = {11,0};
        assert( !escape.FinishesVia( "A", "B.Cu", {0,0}, {10,20} ) );
        escape.segments.back().start = {10,0};
        escape.segments.back().end = {0,0};
        assert( !escape.FinishesVia( "A", "B.Cu", {0,0}, {10,0} ) );
    }
    const auto ends = linked.PlatedEnds( "/SIG" );
    assert( ends && ( *ends )[0][1] == 1000 && ( *ends )[1][0] == 500 && ( *ends )[2][1] == 0 );
    const std::set<std::string> top{ "a", "c" }, bottom{ "b", "c" };
    const auto pins = PlatedJoinPads( {{ "a" },{ "b" },{ "c" }}, top, bottom );
    assert( pins[0] == "c" && pins[1] == "a" && pins[2] == "b" );
    assert( PlatedJoinPads( {{ "a" },{ "b" },{ "d" }}, top, bottom ).empty() );
    assert( PlatedJoinPads( {{ "a" },{ "b", "c" }}, top, bottom ).empty() );
    assert( PlatedJoinPads( {{ "a" },{ "b" },{ "c" },{ "c" }}, top, bottom ).empty() );
    const auto headers = PlatedJoinPads( {{ "a" },{ "b" },{ "c" },{ "d" }},
                                         { "a","c","d" }, { "b","c","d" } );
    assert( ( headers == std::vector<std::string>{ "c", "d", "a", "b" } ) );
    assert( PlatedJoinPads( {{ "a" },{ "b" }}, { "a" }, { "b" } ).empty() );
    const auto branchPins = PlatedJoinPads( {{ "a" },{ "b" },{ "c" },{ "d" }},
                                            { "a","c","d" }, bottom );
    assert( branchPins.size() == 4 && branchPins.front() == "c" && branchPins.back() == "b" );
    auto branch = linked;
    branch.padGroups["/SIG"].front().push_back( "pad-d" );
    branch.segments.push_back( { "c5001dd2-f4d4-415d-bbba-9186df62afc2", "F.Cu",
                                 { 500,1000 }, { 500,1500 }, 200000, "/SIG" } );
    assert( !branch.IsCombinedCopper() ); // Too few declared gaps.
    branch.sourceOpens = 3;
    ROUTE::CONTACTS contacts;
    contacts[0] = { { 0,1000 }, { 500,1000 }, { 500,1500 } };
    contacts[1] = { { 0,0 }, { 0,1000 } };
    assert( branch.IsCombinedCopper() && branch.PlatedTrees( "/SIG", &contacts ) );
    assert( branch.HasTrackEnd( "/SIG", "F.Cu", { 500,1500 } ) );
    assert( !branch.HasTrackEnd( "/SIG", "B.Cu", { 500,1500 } ) );
    assert( !branch.HasTrackEnd( "/other", "F.Cu", { 500,1500 } ) );
    auto cycle = branch;
    cycle.segments.push_back( { "d5001dd2-f4d4-415d-bbba-9186df62afc2", "B.Cu",
                                { 0,1000 }, { 500,1500 }, 200000, "/SIG" } );
    auto twoBridges = contacts;
    twoBridges.back().insert( { 500,1500 } );
    assert( !cycle.PlatedTrees( "/SIG", &twoBridges ) );
    ticket = review.Begin( both );
    assert( review.Receive( ticket, both, branch ) );
    assert( review.InspectFace( ticket, both, ROUTE_VIEW::BACK ) && !review.ApproveEdit( both ) );
    std::swap( contacts[0], contacts[1] );
    assert( !branch.PlatedTrees( "/SIG", &contacts ) );
    std::swap( contacts[0], contacts[1] );
    branch.segments.back().end = { 500,1499 };
    assert( !branch.PlatedTrees( "/SIG", &contacts ) );
    branch.segments.back().end = { 0,1000 };
    assert( !branch.IsCombinedCopper() );
    branch.segments.back().start = { 2000,1000 };
    branch.segments.back().end = { 2000,1500 };
    assert( !branch.IsCombinedCopper() );
    linked.segments.back().start = { 100, 1000 };
    assert( !linked.IsCombinedCopper() );
    mixed.segments.back().net = "/TOP";
    mixed.affectedNets.push_back( "/TOP" );
    mixed.padGroups["/TOP"] = { { "pad-c", "pad-d" } };
    mixed.sourceOpens = 2;
    ticket = review.Begin( automatic );
    assert( !review.Receive( ticket, automatic, mixed ) );
    mixed.remainingOpens = 1;
    assert( !mixed.IsAdditiveCopper() );
    mixed.remainingOpens = 0;
    ticket = review.Begin( both );
    assert( review.Receive( ticket, both, mixed ) && !review.ApproveEdit( automatic ) );
    ticket = review.Begin( both );
    assert( review.Receive( ticket, both, mixed ) && review.ApproveEdit( both ) );
    mixed.segments.back().layer = "In1.Cu";
    assert( !mixed.IsAdditiveCopper() );

    REVISION layout = captured;
    layout.selection = "[]";
    layout.request = "Review footprints";
    const FOOTPRINT_TRANSFER transfer{ layout.selection, Sha256Hex( layout.live ), Sha256Hex( "checked board" ),
                                       "native-proven receipt", Sha256Hex( "local worker report" ) };
    ticket = review.Begin( layout );
    assert( !review.Receive( ticket, layout, checked ) && !review.ApproveEdit( layout ) );
    ticket = review.Begin( captured );
    assert( !review.Receive( ticket, captured, transfer ) );
    ticket = review.Begin( layout );
    assert( review.Receive( ticket, layout, transfer ) );
    auto newSelection = layout;
    newSelection.selection = "a pad";
    assert( !review.ApproveEdit( newSelection ) );
    ticket = review.Begin( layout );
    auto substituted = transfer;
    substituted.sourceHash = Sha256Hex( "different board with same filename" );
    assert( !review.Receive( ticket, layout, substituted ) );
    ticket = review.Begin( layout );
    assert( review.Receive( ticket, layout, transfer ) );
    assert( std::holds_alternative<FOOTPRINT_TRANSFER>( *review.ApproveEdit( layout ) ) && !review.ApproveEdit( layout ) );
#endif

    auto detour = copper;
    for( int i = 1; i < 5; ++i )
    {
        auto next = detour.segments.back();
        next.uuid.back() = char( '0' + i );
        next.start = next.end;
        next.end[i % 2] += 1000000;
        detour.segments.push_back( next );
    }
    ticket = review.Begin( net );
    assert( review.Receive( ticket, net, detour ) && review.ApproveEdit( net ) );
    auto back = detour;
    for( auto& segment : back.segments ) segment.layer = "B.Cu";
    assert( back.IsBackViaPath() && !detour.IsBackViaPath() );
    auto skew = back;
    // The fifth leg runs along X. Extending it keeps it axial.
    ++skew.segments.back().end[0];
    assert( skew.IsBackViaPath() );
    ++skew.segments.back().end[1];
    assert( skew.IsAdditiveCopper() );
    assert( !skew.IsBackViaPath() );
    auto wrong = back;
    wrong.segments[1].layer = "F.Cu";
    assert( !wrong.IsBackViaPath() );
    wrong = back;
    wrong.segments[1].width++;
    assert( !wrong.IsBackViaPath() );
    auto broken = detour;
    ++broken.segments[2].start[0];
    assert( !broken.IsAdditiveCopper() );
    broken = detour;
    broken.segments[2].layer = "B.Cu";
    assert( !broken.IsAdditiveCopper() );
    broken = detour;
    ++broken.segments[1].width;
    assert( !broken.IsAdditiveCopper() );
    broken = detour;
    broken.segments.back().end = broken.segments.front().start;
    assert( !broken.IsAdditiveCopper() );
    auto extra = detour.segments.back();
    extra.start = extra.end;
    extra.end[0] += 500000;
    extra.uuid.back() = '5';
    detour.segments.push_back( extra );
    assert( !detour.IsAdditiveCopper() );
}
