// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <map>
#include <regex>
#include <optional>
#include <set>
#include <string>
#include <string_view>
#include <utility>
#include <variant>
#include <vector>

#if defined( __APPLE__ )
#include <CommonCrypto/CommonDigest.h>
#endif

namespace COPPERPATH_NATIVE
{
// User-visible launch status for this native process. This record grants no editor action.
inline std::pair<std::string, std::string> pendingSavedPcbRequest;

// The larger bound is for local, read-only net inspection.
inline constexpr size_t NET_READING_BYTES = 4 * 1024 * 1024;
// Only canonical, installation-relative library inputs get the stock library bound.
inline constexpr size_t STOCK_LIBRARY_BYTES = 32 * 1024 * 1024;
enum class HASH_INPUT { DOCUMENT, NET_READING, STOCK_LIBRARY };
inline std::string BoundedSha256( const std::string& aBytes, HASH_INPUT input )
{
#if defined( __APPLE__ )
    if( aBytes.size() > ( input == HASH_INPUT::STOCK_LIBRARY ? STOCK_LIBRARY_BYTES :
                          input == HASH_INPUT::NET_READING ? NET_READING_BYTES : 2 * 1024 * 1024 ) )
        return {};

    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256( aBytes.data(), static_cast<CC_LONG>( aBytes.size() ), hash );
    constexpr char hex[] = "0123456789abcdef";
    std::string result( 2 * sizeof( hash ), '0' );
    for( size_t i = 0; i < sizeof( hash ); ++i )
    {
        result[2 * i] = hex[hash[i] >> 4];
        result[2 * i + 1] = hex[hash[i] & 15];
    }
    return result;
#else
    (void) aBytes;
    (void) input;
    return {};
#endif
}

inline std::string Sha256Hex( const std::string& aBytes, bool aNetReading = false )
{
    return BoundedSha256( aBytes, aNetReading ? HASH_INPUT::NET_READING : HASH_INPUT::DOCUMENT );
}

inline bool DigestMatches( const std::string& aBytes, const std::string& aDigest )
{
    return aDigest.size() == 64 && Sha256Hex( aBytes ) == aDigest;
}

// Exact captured state from one editor. Files and live serialized state
// are independent because the editor can hold unsaved changes.
struct REVISION
{
    std::string document;
    std::string selection;
    std::string live;
    std::string saved;
    std::string request;

    bool operator==( const REVISION& aOther ) const
    {
        return document == aOther.document && selection == aOther.selection
               && live == aOther.live && saved == aOther.saved && request == aOther.request;
    }
};

inline constexpr char PCB_MARKING_REPAIR[] = "Preview marking position";

struct MOVE
{
    std::string selection;
    std::array<int, 2> from;
    std::array<int, 2> to;

    bool IsSmallTranslation() const
    {
        const std::int64_t dx = std::int64_t( to[0] ) - from[0];
        const std::int64_t dy = std::int64_t( to[1] ) - from[1];
        return ( dx == 0 ) != ( dy == 0 ) && dx >= -1000000 && dx <= 1000000
               && dy >= -1000000 && dy <= 1000000;
    }

    bool FitsRequest( const std::string& request ) const
    {
        if( request != PCB_MARKING_REPAIR ) return IsSmallTranslation();
        const std::int64_t dx = std::int64_t( to[0] ) - from[0], dy = std::int64_t( to[1] ) - from[1];
        constexpr std::int64_t limit = 10000000;
        return ( dx || dy ) && dx >= -limit && dx <= limit && dy >= -limit && dy <= limit
               && dx * dx + dy * dy <= limit * limit;
    }
};

inline constexpr char PCB_SNAPSHOT_REVIEW[] = "Review the saved project snapshot";
inline constexpr char PCB_LIVE_DISTANCES[] = "Measure named pads on the open board";
inline constexpr char PCB_LIVE_CONTACTS[] = "Compare named pads on the open board";
inline constexpr char PCB_NET_INSPECTION[] = "Inspect the selected net";
// Only the native preview control can request a fresh capture for this edit.
// A net inspection or the worker's width calculation cannot serve as approval.
inline constexpr char PCB_WIDTH_REVIEW[] = "Review checked widths on the selected path";
inline constexpr char PCB_PAD_COMPARISON[] = "Compare the selected pad with the saved schematic";
inline constexpr char PCB_PROJECT_PAD_COMPARISON[] = "Compare the selected pad with its linked project symbol";
inline constexpr char PCB_FABRICATION[] = "Review fabrication files";
inline constexpr char SHEET_CHECK[] = "Check sheet";
inline constexpr char PCB_AUTO_ROUTE[] = "Auto-route remaining connections";
inline constexpr char PCB_AUTO_ROUTE_SELECTED[] = "Auto-route selected net";

// Session mode, not question wording, determines the capture boundary.
// A detached reader can measure named pads without a saved snapshot request.
inline constexpr size_t PcbInspectionLimit( bool reader )
{
    return reader ? NET_READING_BYTES : 512 * 1024;
}

inline bool IsPcbSelectionInspection( const std::string& request )
{
    return request == PCB_NET_INSPECTION || request == PCB_PROJECT_PAD_COMPARISON || request == PCB_WIDTH_REVIEW
           || request == PCB_SNAPSHOT_REVIEW || request == PCB_LIVE_DISTANCES || request == PCB_LIVE_CONTACTS;
}

inline std::string PcbCommandName( std::string aRequest )
{
    for( char& c : aRequest )
        if( c >= 'A' && c <= 'Z' )
            c += 'a' - 'A';
    if( !aRequest.empty() && aRequest.back() == '.' )
        aRequest.pop_back();
    return aRequest;
}

inline constexpr char PCB_AUTO_ROUTE_OUTER[] = "Auto-route remaining connections on both faces";
inline constexpr char PCB_AUTO_ROUTE_SELECTED_VIA[] = "Connect selected net with one through via";
inline constexpr char PCB_AUTO_ROUTE_VIA[] = "Connect opposite faces with one through via";
inline constexpr char PCB_AUTO_ROUTE_TERMINAL[] = "Finish the last plated connection with one through via";
inline constexpr char PCB_AUTO_ROUTE_SELECTED_BRIDGE[] = "Bridge selected front pads with two through vias";
inline constexpr char PCB_AUTO_ROUTE_BRIDGE[] = "Bridge two front pads with two through vias";

inline bool IsBridgeRequest( const std::string& request )
{
    return request == PCB_AUTO_ROUTE_BRIDGE || request == PCB_AUTO_ROUTE_SELECTED_BRIDGE;
}

inline bool IsSelectedDrill( const std::string& request )
{
    return request == PCB_AUTO_ROUTE_SELECTED_VIA || request == PCB_AUTO_ROUTE_SELECTED_BRIDGE;
}

inline bool IsOuterRouteRequest( const std::string& request )
{
    return request == PCB_AUTO_ROUTE_OUTER || request == PCB_AUTO_ROUTE_VIA || request == PCB_AUTO_ROUTE_TERMINAL
           || IsSelectedDrill( request ) || IsBridgeRequest( request );
}

inline constexpr char PCB_AUTO_ROUTE_BACK[] = "Auto-route selected net on B.Cu";

inline bool SelectedAutoRoute( const std::string& request )
{
    return request == PCB_AUTO_ROUTE_SELECTED || request == PCB_AUTO_ROUTE_BACK || IsSelectedDrill( request );
}

inline bool IsPcbAutoRouteRequest( const std::string& request )
{
    return request == PCB_AUTO_ROUTE || IsOuterRouteRequest( request ) || SelectedAutoRoute( request );
}

inline bool IsPcbRouteRequest( const std::string& request )
{
    const auto name = PcbCommandName( request );
    return IsPcbAutoRouteRequest( request ) || name == "finish gaps" || name == "finish gaps on selected net"
           || name == "finish gaps on the selected net";
}

inline std::string LocalRequestPhrase( const std::string& request )
{
    std::string words;
    for( char c : request )
    {
        if( c == ' ' || c == '\t' || c == '\n' || c == '\r' )
        {
            if( !words.empty() && words.back() != ' ' ) words.push_back( ' ' );
        }
        else
            words.push_back( c >= 'A' && c <= 'Z' ? char( c + 'a' - 'A' ) : c );
    }
    if( !words.empty() && words.back() == ' ' ) words.pop_back();
    if( !words.empty() && ( words.back() == '.' || words.back() == '?' || words.back() == '!' ) )
        words.pop_back();
    if( words.starts_with( "can you " ) ) words.erase( 0, 8 );
    else if( words.starts_with( "could you " ) ) words.erase( 0, 10 );
    if( words.starts_with( "please " ) ) words.erase( 0, 7 );
    return words;
}

// Only literal numbers and short letter + digit designators from a local
// connectivity question. Keep leading zeros. No free-form function aliases.
inline std::string SheetPinNumber( std::string_view pin )
{
    if( pin.empty() || pin.size() > 6 ) return {};
    const auto letters = pin.find_first_not_of( "abcdefghijklmnopqrstuvwxyz" );
    if( letters > 2 || ( letters && pin.size() - letters > 4 )
        || pin.find_first_not_of( "0123456789", letters ) != pin.npos )
        return {};
    std::string result( pin );
    for( size_t i = 0; i < letters; ++i ) result[i] = char( result[i] - 'a' + 'A' );
    return result;
}

// Canonicalise only a complete, read-only question. A pin is not an edit target.
inline std::string SheetTerminal( std::string_view target, bool allowPackage, bool packageOnly,
                                  bool pairContact = false )
{
    const auto letters = target.find_first_not_of( "abcdefghijklmnopqrstuvwxyz" );
    if( letters < 1 || letters > 6 ) return {};
    const auto separator = target.find_first_not_of( "0123456789", letters );
    const auto end = separator == target.npos ? target.size() : separator;
    if( end <= letters || end > letters + 6 ) return {};
    std::string ref( target.substr( 0, end ) );
    for( size_t i = 0; i < letters; ++i ) ref[i] = char( ref[i] - 'a' + 'A' );
    if( separator == target.npos )
    {
        if( !allowPackage ) return {};
        return ref + ".pins";
    }
    if( packageOnly ) return {};
    auto pin = target.substr( end );
    if( pin.starts_with( " pin " ) ) pin.remove_prefix( 5 );
    else if( pin.starts_with( "." ) ) pin.remove_prefix( 1 );
    else return {};
    // T/R/S and similar connector markings only identify a drawing comparison.
    if( pairContact && pin.size() == 1 && pin.front() >= 'a' && pin.front() <= 'z' )
        return ref + "." + char( pin.front() - 'a' + 'A' );
    auto number = SheetPinNumber( pin );
    return number.empty() ? std::string() : ref + "." + number;
}

// No target inference. Recognized but incomplete commands keep the draft.
inline std::optional<std::string> SnapshotPadRequest( const std::string& request )
{
    const auto words = LocalRequestPhrase( request );
    for( std::string_view prefix : { "find pad ", "show pad ", "find " } )
        if( words.starts_with( prefix ) )
            return SheetTerminal( std::string_view( words ).substr( prefix.size() ), false, false );
    return std::nullopt;
}

// Whole decimal volts only, with an explicit unit. No sign, ranges, edits or compound tasks.
inline std::string SettingVoltage( std::string_view text, bool dcPower = false )
{
    if( !text.ends_with( "v" ) ) return {};
    text.remove_suffix( 1 );
    if( text.ends_with( " " ) ) text.remove_suffix( 1 );
    const auto whole = text.substr( 0, text.find( '.' ) );
    if( whole.empty() || whole.size() > ( dcPower ? 4u : 3u ) || whole.find_first_not_of( "0123456789" ) != text.npos ) return {};
    if( whole.size() < text.size() )
    {
        const auto fraction = text.substr( whole.size() + 1 );
        if( fraction.empty() || fraction.size() > ( dcPower ? 6u : 3u ) || fraction.find_first_not_of( "0123456789" ) != text.npos )
            return {};
    }
    return std::string( text ) + "V";
}

inline std::string SettingFollowup( const std::string& request, bool dcPower = false )
{
    const auto words = LocalRequestPhrase( request );
    for( std::string_view start : { "what about ", "how about ", "and for " } )
        if( words.starts_with( start ) ) return SettingVoltage( words.substr( start.size() ), dcPower );
    return {};
}

// An output band is a requirement, never a replacement for a resistor marking.
// A bare percentage could mean component tolerance. Require an explicit cue.
inline std::string OutputAccuracy( std::string_view text )
{
    if( text.starts_with( "±" ) ) text.remove_prefix( std::string_view( "±" ).size() );
    if( text.starts_with( " " ) ) text.remove_prefix( 1 );
    if( text.empty() || text.size() > 6 || !text.ends_with( '%' ) ) return {};
    const std::string percent( text );
    static const std::regex form( R"(([1-9][0-9]?|0)([.][0-9]{1,2})?%)" );
    if( !std::regex_match( percent, form ) || percent.find_first_of( "123456789" ) == std::string::npos )
        return {};
    return percent;
}

inline std::string SettingTarget( std::string_view text )
{
    const auto at = text.find( " within " );
    if( at == text.npos ) return SettingVoltage( text );
    const auto volts = SettingVoltage( text.substr( 0, at ) );
    const auto limit = OutputAccuracy( text.substr( at + 8 ) );
    return volts.empty() || limit.empty() ? std::string() : volts + " within " + limit;
}

inline std::string AccuracyFollowup( const std::string& request )
{
    const auto words = LocalRequestPhrase( request );
    std::string_view text( words );
    for( std::string_view start : { "can it stay within ", "what about within ", "keep it within " } )
        if( text.starts_with( start ) ) return OutputAccuracy( text.substr( start.size() ) );
    if( text.starts_with( "what if i need " ) && text.ends_with( " output accuracy" ) )
    {
        text.remove_prefix( std::string_view( "what if i need " ).size() );
        if( text.size() > std::string_view( " output accuracy" ).size() )
            return OutputAccuracy( text.substr( 0, text.size() - std::string_view( " output accuracy" ).size() ) );
    }
    return {};
}

// "selected" is a read-only subject. Never accept it as a reference in a
// comparison, edit, or load calculation. Resolve it from the captured sheet.
inline bool SelectedSheetSubject( std::string_view name )
{
    return name == "this part" || name == "this component" || name == "this symbol"
        || name == "the selected part" || name == "the selected symbol" || name == "the selected component";
}

inline std::string SheetSubjectFollowup( const std::string& request )
{
    const auto words = LocalRequestPhrase( request );
    if( words == "how does its reset work" || words == "check its reset and boot"
        || words == "what about its reset circuit" || words == "explain its reset circuit" ) return "startup";
    if( words == "show its pins" || words == "show its connections" ) return "pins";
    if( words == "what powers it" || words == "where does it get its power"
        || words == "what supplies it" || words == "show its power inputs" ) return "supplies";
    if( words == "what sets its output voltage" || words == "what sets its output" ) return "setting";
    return {};
}

inline std::string SheetPinQuery( const std::string& request )
{
    if( request.size() > 128 ) return {};
    const std::string words = LocalRequestPhrase( request );
    for( std::string_view start : { "check startup on ", "check reset and boot on ",
                                     "explain the reset circuit on ", "review startup for " } )
    {
        if( !words.starts_with( start ) ) continue;
        const auto name = std::string_view( words ).substr( start.size() );
        if( SelectedSheetSubject( name ) ) return "selected.startup";
        const auto part = SheetTerminal( name, true, true );
        return part.empty() ? std::string() : part.substr( 0, part.size() - 5 ) + ".startup";
    }
    for( std::string_view prefix : { "what powers ", "what supplies ", "which supply feeds ",
                                     "show power inputs for ", "where does " } )
    {
        std::string_view name( words );
        if( !name.starts_with( prefix ) ) continue;
        name.remove_prefix( prefix.size() );
        if( prefix == "where does " )
        {
            constexpr std::string_view suffix = " get its power";
            if( !name.ends_with( suffix ) ) return {};
            name.remove_suffix( suffix.size() );
        }
        if( SelectedSheetSubject( name ) ) return "selected.supplies";
        const auto part = SheetTerminal( name, true, true );
        if( !part.empty() ) return part.substr( 0, part.size() - 5 ) + ".supplies";
        return {};
    }
    if( words.starts_with( "can " ) && words.find( " stay within " ) != words.npos )
    {
        constexpr std::string_view clause = " stay within ";
        const auto at = words.find( clause, 4 );
        if( at == words.npos ) return {};
        const auto of = words.find( " of ", at + clause.size() );
        if( of == words.npos ) return {};
        const auto name = words.substr( 4, at - 4 );
        const auto part = SelectedSheetSubject( name ) ? "selected.pins" : SheetTerminal( name, true, true );
        const auto band = OutputAccuracy( words.substr( at + clause.size(), of - at - clause.size() ) );
        const auto volts = SettingVoltage( words.substr( of + 4 ) );
        if( part.empty() || band.empty() || volts.empty() ) return {};
        return part.substr( 0, part.size() - 5 ) + ".setting " + volts + " within " + band;
    }
    for( std::string_view prefix : { "which resistor would set ", "what resistor would set ",
                                     "what resistance would set " } )
    {
        if( !words.starts_with( prefix ) ) continue;
        auto split = words.find( " to ", prefix.size() );
        if( split == words.npos ) return {};
        auto name = words.substr( prefix.size(), split - prefix.size() );
        auto part = SelectedSheetSubject( name ) ? "selected.pins" : SheetTerminal( name, true, true );
        const auto volts = SettingTarget( words.substr( split + 4 ) );
        if( part.empty() || volts.empty() ) return {};
        return part.substr( 0, part.size() - 5 ) + ".setting " + volts;
    }
    // Keep a voltage-setting question separate from a measurement or edit.
    if( words.starts_with( "how is the output of " ) && words.ends_with( " set" ) )
    {
        auto name = std::string_view( words ).substr( std::string_view( "how is the output of " ).size() );
        if( name.size() <= 4 ) return {};
        name.remove_suffix( 4 );
        if( SelectedSheetSubject( name ) ) return "selected.setting";
        const auto part = SheetTerminal( name, true, true );
        if( !part.empty() ) return part.substr( 0, part.size() - 5 ) + ".setting";
        return {};
    }
    for( std::string_view prefix : { "what sets the output voltage of ", "what sets the output of ",
                                     "what sets the output voltage on ", "what sets the voltage at ",
                                     "what sets ", "explain the output setting of " } )
    {
        std::string_view name( words );
        if( !name.starts_with( prefix ) ) continue;
        name.remove_prefix( prefix.size() );
        if( prefix == "what sets " )
        {
            bool found = false;
            for( std::string_view ending : { "'s output voltage", "’s output voltage", "'s output", "’s output" } )
                if( name.ends_with( ending ) )
                {
                    name.remove_suffix( ending.size() );
                    found = true;
                    break;
                }
            if( !found ) return {};
        }
        if( SelectedSheetSubject( name ) ) return "selected.setting";
        auto part = SheetTerminal( name, true, true );
        if( !part.empty() ) return part.substr( 0, part.size() - 5 ) + ".setting";
        return {};
    }
    auto compare = [&]( std::string_view prefix, std::string_view between,
                        std::string_view suffix ) -> std::string
    {
        std::string_view pair( words );
        if( !pair.starts_with( prefix ) || !pair.ends_with( suffix )
            || pair.size() <= prefix.size() + suffix.size() ) return {};
        pair.remove_prefix( prefix.size() );
        pair.remove_suffix( suffix.size() );
        const auto split = pair.find( between );
        if( split == pair.npos ) return {};
        const auto first = SheetTerminal( pair.substr( 0, split ), false, false, true );
        const auto second = SheetTerminal( pair.substr( split + between.size() ), false, false, true );
        if( first.empty() || second.empty() ) return {};
        return first + " vs " + second;
    };
    if( words.starts_with( "are " ) )
    {
        auto result = compare( "are ", " and ", " connected" );
        return result.empty() ? compare( "are ", " and ", " on the same net" ) : result;
    }
    if( words.starts_with( "is " ) ) return compare( "is ", " connected to ", "" );
    if( words.starts_with( "what is between " ) ) return compare( "what is between ", " and ", "" );
    if( words.starts_with( "what's between " ) ) return compare( "what's between ", " and ", "" );
    if( words.starts_with( "what’s between " ) ) return compare( "what’s between ", " and ", "" );
    if( words.starts_with( "trace from " ) ) return compare( "trace from ", " to ", "" );
    if( words.starts_with( "does " ) ) return compare( "does ", " connect to ", "" );
    if( words.starts_with( "do " ) ) return compare( "do ", " and ", " share a net" );
    std::string_view target;
    bool packageOnly = false;
    for( std::string_view prefix : { "show the pinout of ", "show pins for ", "show the connections for ",
                                     "what connects to ", "what is connected to ", "what's connected to ",
                                     "what’s connected to ", "show connections for ", "which nets touch ",
                                     "tell me about ", "trace ", "which net is " } )
    {
        if( !words.starts_with( prefix ) ) continue;
        target = std::string_view( words ).substr( prefix.size() );
        packageOnly = prefix == "show the pinout of " || prefix == "show pins for ";
        if( prefix == "which net is " )
        {
            if( !target.ends_with( " on" ) ) return {};
            target.remove_suffix( 3 );
        }
        break;
    }
    const bool allowPackage = !words.starts_with( "trace " ) && !words.starts_with( "which net is " );
    if( allowPackage && SelectedSheetSubject( target ) ) return "selected.pins";
    if( !packageOnly && target.starts_with( "pin " ) )
    {
        const auto on = target.find( " on " );
        if( on != target.npos && SelectedSheetSubject( target.substr( on + 4 ) ) )
        {
            const auto pin = SheetPinNumber( target.substr( 4, on - 4 ) );
            if( !pin.empty() ) return "selected." + pin;
        }
    }
    return SheetTerminal( target, allowPackage, packageOnly );
}

// Only a single explicit pin can be the subject of a question about drivers.
// The previous answer itself never supplies the net name or terminal list.
inline std::string SheetDriverQuery( const std::string& request )
{
    if( request.size() > 128 ) return {};
    const auto words = LocalRequestPhrase( request );
    for( std::string_view prefix : { "what drives ", "who drives ", "which pins drive ",
                                     "what can drive ", "which pins can drive " } )
    {
        if( !words.starts_with( prefix ) ) continue;
        const auto target = std::string_view( words ).substr( prefix.size() );
        if( target == "that net" || target == "this net" || target == "it" || target == "that line" )
            return "previous";
        return SheetTerminal( target, false, false );
    }
    return {};
}

inline std::string LastSheetPin( const std::string& checked )
{
    const std::string prefix = std::string( SHEET_CHECK ) + " ";
    if( !checked.starts_with( prefix ) ) return {};
    auto target = checked.substr( prefix.size() );
    if( target.ends_with( " drivers" ) ) target.resize( target.size() - 8 );
    if( target.starts_with( "selected." ) )
    {
        const auto pin = target.substr( 9 );
        return !pin.empty() && SheetPinNumber( LocalRequestPhrase( pin ) ) == pin ? target : std::string();
    }
    return SheetPinQuery( "trace " + target ) == target ? target : std::string();
}

// A pin pair can authorize navigation, never an inferred subject for a later turn.
inline bool SheetPairNavigation( const std::string& checked )
{
    const std::string prefix = std::string( SHEET_CHECK ) + " ";
    if( !checked.starts_with( prefix ) ) return false;
    const auto target = checked.substr( prefix.size() );
    const auto split = target.find( " vs " );
    if( split == target.npos ) return false;
    const auto a = target.substr( 0, split ), b = target.substr( split + 4 );
    return a != b && SheetPinQuery( "is " + a + " connected to " + b ) == target;
}

inline std::string SheetQuestionReference( const std::string& checked )
{
    if( checked.ends_with( " drivers" ) )
    {
        const auto pin = LastSheetPin( checked );
        return pin.substr( 0, pin.find( '.' ) );
    }
    const std::string prefix = std::string( SHEET_CHECK ) + " ";
    if( !checked.starts_with( prefix ) ) return {};
    const auto target = checked.substr( prefix.size() );
    const auto dot = target.find( '.' );
    if( dot == std::string::npos ) return {};
    const auto ref = target.substr( 0, dot );
    if( target.ends_with( ".startup" ) )
        return target == "selected.startup" || SheetPinQuery( "check startup on " + ref ) == target ? ref : std::string();
    if( target.ends_with( ".supplies" ) )
        return target == "selected.supplies" || SheetPinQuery( "what powers " + ref ) == target ? ref : std::string();
    if( ref == "selected" )
    {
        if( target == "selected.pins" || target == "selected.setting" || !LastSheetPin( checked ).empty() )
            return ref;
        if( target.substr( dot ).starts_with( ".setting " ) )
            return SheetPinQuery( "which resistor would set this part to " + target.substr( dot + 9 ) ) == target
                    ? ref : std::string();
        return {};
    }
    if( target.substr( dot ).starts_with( ".setting " ) )
        return SheetPinQuery( "which resistor would set " + ref + " to " + target.substr( dot + 9 ) ) == target
                ? ref : std::string();
    if( target.ends_with( ".setting" ) )
        return SheetPinQuery( "what sets the output of " + ref ) == target ? ref : std::string();
    const auto query = target.ends_with( ".pins" ) ? "show pins for " + ref : "trace " + target;
    return SheetPinQuery( query ) == target ? ref : std::string();
}

// Revise one field in the last checked question. Never parse values out of
// answer prose. The caller must also revalidate the editor and selection.
inline std::string RevisedSetting( const std::string& checked, const std::string& request )
{
    const auto ref = SheetQuestionReference( checked );
    const auto prefix = std::string( SHEET_CHECK ) + " " + ref + ".setting";
    if( ref.empty() || ( checked != prefix && !checked.starts_with( prefix + " " ) ) ) return {};
    const auto target = checked == prefix ? std::string() : checked.substr( prefix.size() + 1 );
    const auto split = target.find( " within " );
    const auto percent = AccuracyFollowup( request );
    if( !percent.empty() && !target.empty() )
        return ref + ".setting " + target.substr( 0, split ) + " within " + percent;
    const auto voltage = SettingFollowup( request );
    if( voltage.empty() ) return {};
    return ref + ".setting " + voltage + ( split == target.npos ? "" : target.substr( split ) );
}

// Retrying a stopped check must still make sense when the earlier
// answer is no longer current. Only emit a complete read-only question.
inline std::string PinTraceQuestion( const std::string& checked, const std::string& number )
{
    const auto part = SheetQuestionReference( checked );
    if( part.empty() || !checked.ends_with( ".pins" ) || number.empty() || number.size() > 6 ) return {};
    const auto question = part == "selected" ? "What connects to pin " + number + " on the selected part?"
                                              : "What connects to " + part + "." + number + "?";
    return SheetPinQuery( question ) == part + "." + number ? question : std::string();
}

// A follow-up names only a pin. Its subject must come from a current, verified
// read in the same editor. It cannot inherit the result or any edit approval.
inline std::string SheetPinFollowup( const std::string& request )
{
    if( request.size() > 128 ) return {};
    const auto words = LocalRequestPhrase( request );
    for( std::string_view prefix : { "what about pin ", "how about pin ", "and pin ", "what connects to pin " } )
    {
        if( !words.starts_with( prefix ) ) continue;
        return SheetPinNumber( std::string_view( words ).substr( prefix.size() ) );
    }
    return {};
}

// No match means a standalone question. A matched but unresolved follow-up
// must ask for the missing subject instead of dispatching a general check.
inline std::optional<std::string> SheetReadingFollowup( const std::string& checked, const std::string& request )
{
    if( SheetDriverQuery( request ) == "previous" )
    {
        const auto pin = LastSheetPin( checked );
        return pin.empty() ? std::string{} : pin + " drivers";
    }
    const auto number = SheetPinFollowup( request );
    const auto subject = SheetSubjectFollowup( request );
    if( number.empty() && subject.empty() ) return std::nullopt;
    const auto ref = SheetQuestionReference( checked );
    return ref.empty() ? std::string{} : ref + "." + ( number.empty() ? subject : number );
}

// Unit text is lowercased by LocalRequestPhrase. Never accept m/M here.
struct SHEET_LOAD
{
    std::string terminals;
    std::string resistance;
};

inline SHEET_LOAD SheetLoad( const std::string& request )
{
    if( request.size() > 128 ) return {};
    const auto words = LocalRequestPhrase( request );
    std::string_view phrase( words );
    bool revision = false;
    if( phrase.starts_with( "what if i connect " ) ) phrase.remove_prefix( 18 );
    else if( phrase.starts_with( "what if i put " ) ) phrase.remove_prefix( 14 );
    else if( phrase.starts_with( "what about " ) || phrase.starts_with( "how about " ) )
    {
        phrase.remove_prefix( phrase.starts_with( "what" ) ? 11 : 10 );
        revision = true;
    }
    else return {};
    if( phrase.starts_with( "a " ) ) phrase.remove_prefix( 2 );
    const auto split = phrase.find( " between " );
    if( revision != ( split == phrase.npos ) ) return {};
    auto value = phrase.substr( 0, split );
    if( value.ends_with( " load" ) ) value.remove_suffix( 5 );
    else if( revision ) return {};
    else if( value.ends_with( " resistor" ) ) value.remove_suffix( 9 );
    const auto unit = value.find_first_not_of( "0123456789." );
    if( unit == value.npos || unit == 0 ) return {};
    auto suffix = value.substr( unit );
    if( suffix.starts_with( " " ) ) suffix.remove_prefix( 1 );
    bool kilo = suffix.starts_with( "k" );
    if( kilo ) suffix.remove_prefix( 1 );
    if( suffix != "ohm" && suffix != "ohms" && suffix != "Ω" ) return {};
    const auto digits = value.substr( 0, unit );
    const auto dot = digits.find( '.' );
    if( digits.find_first_not_of( "0." ) == digits.npos || digits.substr( 0, dot ).size() > 9 ) return {};
    if( dot != digits.npos && ( !dot || dot + 1 == digits.size() || digits.size() - dot > 10
                                   || digits.find( '.', dot + 1 ) != digits.npos ) )
        return {};
    const auto amount = std::string( digits ) + ( kilo ? "k" : "" ) + "Ω";
    if( revision ) return { {}, amount };
    const auto pins = phrase.substr( split + 9 );
    const auto join = pins.find( " and " );
    if( join == pins.npos ) return {};
    const auto first = SheetTerminal( pins.substr( 0, join ), false, false );
    const auto second = SheetTerminal( pins.substr( join + 5 ), false, false );
    if( first.empty() || second.empty() ) return {};
    // The load calculator remains limited to numeric terminals.
    if( first.find_first_not_of( "0123456789", first.find( '.' ) + 1 ) != first.npos
        || second.find_first_not_of( "0123456789", second.find( '.' ) + 1 ) != second.npos )
        return {};
    return { first + " vs " + second, amount };
}

// Route explicit pin assignments to the local checker in either editor.
// The worker validates the complete list before answering.
inline bool ContactQuestion( const std::string& request, std::string* target = nullptr, std::string* list = nullptr )
{
    if( request.size() > 128 ) return false;
    static const std::regex assignment(
            "(?:check|verify|compare) (?:the )?(?:pinout (?:of |for )?)?([a-z]{1,6}[0-9]{1,6}) "
            "(?:against|for) ((?:pin )?[0-9]+ *[=:].+)", std::regex::icase );
    std::smatch match;
    if( !std::regex_match( request, match, assignment ) ) return false;
    if( target ) *target = match[1].str();
    if( list ) *list = match[2].str();
    return true;
}

// A pin list can only locate contacts it actually names. Keep net labels
// case sensitive in the worker and never accept a partial or repeated entry.
inline std::set<std::string> RequestedContactPins( const std::string& question, std::string& reference )
{
    std::string list;
    if( !ContactQuestion( question, &reference, &list ) ) return {};
    if( list.ends_with( "?" ) ) list.pop_back();
    static const std::regex item( " *(?:pin )?([1-9][0-9]{0,3}) *[=:] *([a-z0-9_+./-]{1,64}) *", std::regex::icase );
    std::set<std::string> pins;
    size_t start = 0;
    for( ;; )
    {
        auto end = list.find( ',', start );
        const auto part = list.substr( start, end-start );
        std::smatch match;
        if( !std::regex_match( part, match, item ) || !pins.insert( match[1].str() ).second
            || match[2].str().find_first_not_of( "_+./-" ) == std::string::npos ) return {};
        if( end == std::string::npos ) return pins;
        start = end+1;
    }
}

// Translate only a literal milli prefix before case folding. A bare number,
// MV and mv must never acquire the millivolt interpretation.
inline std::string DifferenceWords( const std::string& request )
{
    if( request.size() > 128 ) return {};
    static const std::regex milli( R"(([0-9]) ?mV\b)" );
    return LocalRequestPhrase( std::regex_replace( request, milli, "$1 millivolts" ) );
}

inline bool IsDifferenceCheck( const std::string& checked )
{
    return checked.starts_with( "Check sheet dc power " )
           && ( checked.find( " read " ) != std::string::npos || checked.find( " sense " ) != std::string::npos );
}

inline bool IsNetworkPowerCheck( const std::string& checked )
{
    return ( checked.starts_with( "Check sheet dc power from " )
             || checked.starts_with( "Check sheet dc power between " ) ) && !IsDifferenceCheck( checked );
}

// A revision replaces one explicitly named field of the last checked
// question. Recompute from the editor capture, never from reply text.
struct DIFFERENCE_CHANGE
{
    enum FIELD { TRIAL, LIMIT, TRACKS, UP_TO_TWO, POWER_LIMIT } field;
    std::string value;
};

inline std::optional<DIFFERENCE_CHANGE> DifferenceChange( const std::string& request )
{
    if( request.size() > 128 ) return std::nullopt;
    // Translate only the literal SI spelling before lowercasing.
    static const std::regex mw( R"(([0-9]) ?mW\b)" );
    const auto words = DifferenceWords( std::regex_replace( request, mw, "$1 milliwatts" ) );
    static const std::regex power(
            R"((?:keep each (?:resistor )?below |set (?:the )?per-resistor (?:power )?limit to )([0-9]{1,6}(?:[.][0-9]{1,6})?) milliwatts?)" );
    static const std::regex each(
            R"((?:i need |keep it )?(?:below |less than )([0-9]{1,6}(?:[.][0-9]{1,6})?) milliwatts? (?:each|per resistor))" );
    static const std::regex trial(
            R"((?:try one resistor at |(?:what if i )?tighten one resistor to )([0-9]{1,2}(?:[.][0-9]{1,4})?) ?%)" );
    static const std::regex pair(
            R"((?:try up to |can (?:we|i) meet (?:it|the limit) with (?:at most |up to ))(?:two|2) resistors at ([0-9]{1,2}(?:[.][0-9]{1,4})?) ?%)" );
    static const std::regex limit(
            R"((?:set (?:the )?difference limit to |(?:can it stay |keep it )within )([0-9]{1,4}(?:[.][0-9]{1,6})?) ?(millivolts?|v))" );
    static const std::regex tracks(
            R"((?:include|compare)(?: the)? (?:saved pcb|pcb|tracks) at ([1-9][0-9]{0,5}) microohms(?: per square|/sq))" );
    std::smatch match;
    if( ( std::regex_match( words, match, power ) || std::regex_match( words, match, each ) )
        && match.str( 1 ).find_first_of( "123456789" ) != words.npos )
        return DIFFERENCE_CHANGE{ DIFFERENCE_CHANGE::POWER_LIMIT, match.str( 1 ) };
    if( std::regex_match( words, match, tracks ) )
        return DIFFERENCE_CHANGE{ DIFFERENCE_CHANGE::TRACKS, match.str( 1 ) };
    if( std::regex_match( words, match, trial ) ) return DIFFERENCE_CHANGE{ DIFFERENCE_CHANGE::TRIAL, match.str( 1 ) + "%" };
    if( std::regex_match( words, match, pair ) ) return DIFFERENCE_CHANGE{ DIFFERENCE_CHANGE::UP_TO_TWO, match.str( 1 ) + "%" };
    if( std::regex_match( words, match, limit ) )
        return DIFFERENCE_CHANGE{ DIFFERENCE_CHANGE::LIMIT, match.str( 1 ) + " " + match.str( 2 ) };
    return std::nullopt;
}

// Canonical two-terminal request. Capture the geometry assumption separately
// so a change of limit or voltage cannot silently drop the saved PCB.
inline bool NetworkPowerTerms( const std::string& checked, std::smatch& terms )
{
    static const std::string pin = "[a-z]{1,6}[1-9][0-9]{0,5}(?:[.:]| pin #?)[0-9]{1,6}";
    static const std::regex network(
            "Check sheet dc power (tracks [1-9][0-9]{0,5} microohms/sq )?"
            "(from " + pin + " to " + pin + "|between " + pin + " and " + pin + ")"
            R"(( limit [0-9]{1,6}(?:[.][0-9]{1,6})? milliwatts? (?:each|per resistor))?)"
            R"(( try one resistor at [0-9]{1,2}(?:[.][0-9]{1,4})? ?%)?)"
            R"(( at [0-9]{1,4}(?:[.][0-9]{1,6})? ?[vV]))" );
    return std::regex_match( checked, terms, network )
           && ( !terms[1].matched || ( terms[3].matched && !terms[4].matched ) );
}

inline bool IsRoutedPowerCheck( const std::string& checked )
{
    std::smatch terms;
    return checked.starts_with( "Check sheet dc power tracks " ) && NetworkPowerTerms( checked, terms );
}

// The handoff carries an ordinary editable question only. Reconstruct
// the same typed local inspection from hand-written and transferred text.
inline std::string BoardPowerQuestion( const std::string& request )
{
    if( request.size() > 128 ) return {};
    const auto words = LocalRequestPhrase( request );
    static const std::regex form(
            R"(dc power ((?:from|between) [a-z0-9.:# ]+) at ([0-9.]+) ?v, (?:limit|below) ([0-9.]+) (mw|milliwatts) each, ([0-9]+) microohms(?:/sq| per square))" );
    std::smatch term;
    if( !std::regex_match( words, term, form )
        || term.str( 2 ).find_first_of( "123456789" ) == std::string::npos
        || term.str( 3 ).find_first_of( "123456789" ) == std::string::npos
        || ( term.str( 4 ) == "mw" && request.find( " mW " ) == std::string::npos ) ) return {};
    const auto question = "dc power tracks " + term.str( 5 ) + " microohms/sq " + term.str( 1 )
                        + " limit " + term.str( 3 ) + " milliwatts each at " + term.str( 2 ) + " v";
    return question.size() <= 128 && IsRoutedPowerCheck( "Check sheet " + question ) ? question : std::string{};
}

inline std::string BoardPowerDraft( const std::string& checked )
{
    std::smatch terms;
    if( !NetworkPowerTerms( checked, terms ) || !terms[1].matched ) return {};
    const auto rho = terms.str( 1 ), limit = terms.str( 3 ), volts = terms.str( 5 );
    auto pins = terms.str( 2 );
    // Capitalise designators only. Pin numbers and their leading zeros
    // must survive unchanged, including the explicit "pin #" notation.
    for( size_t i = 0; i < pins.size(); )
    {
        const size_t start = i;
        while( i < pins.size() && pins[i] >= 'a' && pins[i] <= 'z' ) ++i;
        if( i < pins.size() && pins[i] >= '0' && pins[i] <= '9' )
            for( size_t j = start; j < i; ++j ) pins[j] = char( pins[j] - 'a' + 'A' );
        ++i;
    }
    const auto draft = "DC power " + pins + " at " + volts.substr( 4, volts.find_first_of( " vV", 4 ) - 4 )
                     + " V, below " + limit.substr( 7, limit.find( ' ', 7 ) - 7 ) + " mW each, "
                     + rho.substr( 7, rho.find( ' ', 7 ) - 7 ) + " microohms/sq";
    return BoardPowerQuestion( draft ).empty() ? std::string{} : draft;
}

inline std::string RevisedDifference( const std::string& checked, const DIFFERENCE_CHANGE& revision )
{
    if( revision.field == DIFFERENCE_CHANGE::POWER_LIMIT
        || ( revision.field == DIFFERENCE_CHANGE::TRACKS && !IsDifferenceCheck( checked ) ) )
    {
        std::smatch match;
        if( !NetworkPowerTerms( checked, match ) ) return {};
        const bool tracks = revision.field == DIFFERENCE_CHANGE::TRACKS;
        if( tracks && ( !match[3].matched || match[4].matched ) ) return {};
        auto revised = "dc power " + ( tracks ? "tracks " + revision.value + " microohms/sq " : match.str( 1 ) )
                       + match.str( 2 ) + ( tracks ? match.str( 3 ) : " limit " + revision.value + " milliwatts each" )
                       + match.str( 4 ) + match.str( 5 );
        return revised.size() <= 128 ? LocalRequestPhrase( revised ) : std::string{};
    }
    if( IsNetworkPowerCheck( checked ) && revision.field == DIFFERENCE_CHANGE::TRIAL )
    {
        static const std::regex end(
                R"( limit [0-9]{1,6}(?:[.][0-9]{1,6})? milliwatts? (?:each|per resistor)( try one resistor at [0-9]{1,2}(?:[.][0-9]{1,4})? ?%)?( at [0-9]{1,4}(?:[.][0-9]{1,6})? ?[Vv])$)" );
        std::smatch parts;
        if( !std::regex_search( checked, parts, end ) ) return {};
        const auto start = std::string_view( SHEET_CHECK ).size() + 1;
        const auto stop = parts[1].matched ? parts.position( 1 ) : parts.position( 2 );
        return checked.substr( start, stop - start ) + " try one resistor at " + revision.value + parts.str( 2 );
    }
    if( !IsDifferenceCheck( checked ) ) return {};
    static const std::regex end(
            R"( (?:limit|within) ([0-9]{1,4}(?:[.][0-9]{1,6})? ?(?:millivolts?|v))( try (?:one(?: resistor)?|up to two resistors) at [0-9]{1,2}(?:[.][0-9]{1,4})? ?%)?( at [0-9]{1,4}(?:[.][0-9]{1,6})? ?[Vv])$)" );
    std::smatch parts;
    if( !std::regex_search( checked, parts, end ) ) return {};
    if( revision.field == DIFFERENCE_CHANGE::TRACKS )
    {
        static const std::regex prefix( "^Check sheet dc power (?:tracks [1-9][0-9]{0,5} microohms/sq )?" );
        const auto command = "dc power tracks " + revision.value + " microohms/sq ";
        return std::regex_replace( checked, prefix, command, std::regex_constants::format_first_only );
    }
    const bool pairs = revision.field == DIFFERENCE_CHANGE::UP_TO_TWO;
    const bool trial = pairs || revision.field == DIFFERENCE_CHANGE::TRIAL;
    const auto offset = std::string_view( SHEET_CHECK ).size() + 1;
    return checked.substr( offset, parts.position() - offset ) + " limit "
         + ( trial ? parts.str( 1 ) : revision.value )
         + ( pairs ? " try up to two resistors at " + revision.value
                   : trial ? " try one resistor at " + revision.value : parts.str( 2 ) ) + parts.str( 3 );
}

inline std::string SheetNetworkQuery( const std::string& request )
{
    if( request.size() > 128 ) return {};
    auto text = LocalRequestPhrase( request );
    if( text.find( " minus " ) != text.npos )
    {
        text = DifferenceWords( request );
        static const std::string pin = R"(([a-z]{1,6}[0-9]{1,6}[.][0-9]{1,6}))";
        static const std::regex difference(
                "(?:is|check) " + pin + " minus " + pin
                + R"( within ([0-9]{1,4}(?:[.][0-9]{1,6})?) ?(millivolts?|v) (?:at|with) ([0-9]{1,4}(?:[.][0-9]{1,6})?) ?v from )"
                + pin + " to " + pin );
        std::smatch m;
        if( std::regex_match( text, m, difference ) )
            return "dc power from " + m.str( 6 ) + " to " + m.str( 7 ) + " read " + m.str( 1 )
                   + " minus " + m.str( 2 ) + " limit " + m.str( 3 ) + " " + m.str( 4 ) + " at " + m.str( 5 ) + " v";
    }
    // Preserve literal case and punctuation of net names. The worker validates
    // each assignment using the same parser as the saved-project review.
    if( text.starts_with( "check " ) || text.starts_with( "verify " ) || text.starts_with( "compare " ) )
    {
        static const std::regex cable(
                "compare (?:the )?pinouts (?:of )?"
                "[a-z]{1,6}[0-9]{1,6} (?:and|with|vs) [a-z]{1,6}[0-9]{1,6}[?]?", std::regex::icase );
        static const std::regex terminals(
                "(?:check|verify|compare) (?:the )?(?:pinout (?:of |for )?)?[a-z]{1,6}[0-9]{1,6} "
                "(?:against|for) (?:pin )?[0-9]+(?: +to +| *->).+", std::regex::icase );
        if( ContactQuestion( request ) || std::regex_match( request, cable )
            || std::regex_match( request, terminals ) ) return "connector " + request;
    }
    if( text.starts_with( "what is the gain " ) ) text.erase( 0, 12 );
    for( std::string_view prefix : { "estimate ", "calculate " } )
        if( text.starts_with( prefix ) && text.substr( prefix.size() ).starts_with( "dc power " ) )
            text.erase( 0, prefix.size() );
    // Retain the literal SI prefix in the one limit field. All other forms
    // of "mw" remain ambiguous and are refused by the shared parser.
    if( text.starts_with( "dc power in " ) && request.find( "mW" ) != std::string::npos )
    {
        const auto unit = text.find( "mw " );
        if( unit != std::string::npos ) text[unit + 1] = 'W';
    }
    return text.starts_with( "gain " ) || text.starts_with( "dc power " ) ? text : std::string();
}

inline std::string RevisedDcPower( const std::string& checked, const std::string& request )
{
    if( !checked.starts_with( "Check sheet dc power " ) ) return {};
    const auto voltage = SettingFollowup( request, true );
    if( checked.starts_with( "Check sheet dc power in " ) )
    {
        if( voltage.empty() || !checked.ends_with( " drop" ) ) return {};
        static const std::regex drop( "( at | with (?:a )?)[0-9]{1,4}(?:[.][0-9]{1,6})? ?[Vv] drop$" );
        std::smatch match;
        if( !std::regex_search( checked, match, drop ) ) return {};
        const auto begin = std::string( SHEET_CHECK ).size() + 1;
        return checked.substr( begin, match.position() - begin ) + match.str( 1 ) + voltage + " drop";
    }
    const auto at = checked.rfind( " at " );
    if( voltage.empty() || at == std::string::npos ) return {};
    const auto start = std::string( SHEET_CHECK ).size() + 1;
    return checked.substr( start, at + 4 - start ) + voltage;
}

// Carry only one checked set of assumptions. No summary text, command or
// model output can fill in a pin, a unit, or an omitted operating point.
struct BOARD_POWER_CHANGE
{
    std::string draft;
    std::string caption;
};

inline std::optional<BOARD_POWER_CHANGE> ChangeBoardPower( const std::string& previous,
                                                           const std::string& request )
{
    if( previous.empty() || previous.size() > 128 || request.size() > 128 ) return {};
    const auto checked = "Check sheet " + previous;
    std::smatch before;
    if( !NetworkPowerTerms( checked, before ) || !before[1].matched
        || BoardPowerQuestion( BoardPowerDraft( checked ) ) != previous ) return {};

    auto words = LocalRequestPhrase( request );
    for( const std::string_view lead : { "check at ", "what if the supply is ", "what about at " } )
        if( words.starts_with( lead ) ) words = "what about " + words.substr( lead.size() );
    if( words.ends_with( " volts" ) ) words.replace( words.size() - 6, 6, " v" );
    auto revised = RevisedDcPower( checked, words );
    unsigned field = 5;
    if( revised.empty() )
    {
        const auto change = DifferenceChange( request );
        if( !change ) return {};
        if( change->field == DIFFERENCE_CHANGE::POWER_LIMIT )
            field = 3;
        else if( change->field == DIFFERENCE_CHANGE::TRACKS
                 && words.find( "saved" ) == std::string::npos )
            field = 1;
        else
            return {};
        revised = RevisedDifference( checked, *change );
    }

    const auto draft = BoardPowerDraft( "Check sheet " + revised );
    const auto next = BoardPowerQuestion( draft );
    if( next.empty() || draft.size() > 128 || next == previous ) return {};
    const auto follow = "Check sheet " + next;
    std::smatch after;
    if( !NetworkPowerTerms( follow, after ) ) return {};
    for( unsigned i = 1; i < before.size(); ++i )
        if( i != field && before.str( i ) != after.str( i ) ) return {};

    const auto value = [field]( const auto& terms ) {
        const auto start = field == 5 ? 4 : 7;
        const auto token = terms.str( field );
        auto decimal = token.substr( start, token.find( ' ', start ) - start );
        const auto nonzero = decimal.find_first_not_of( '0' );
        if( nonzero != decimal.npos && nonzero )
            decimal.erase( 0, nonzero - ( decimal[nonzero] == '.' ? 1 : 0 ) );
        if( decimal.find( '.' ) != decimal.npos )
        {
            while( decimal.ends_with( '0' ) ) decimal.pop_back();
            if( decimal.ends_with( '.' ) ) decimal.pop_back();
        }
        return decimal;
    };
    if( value( before ) == value( after ) ) return {};
    const auto units = field == 5 ? " V" : field == 1 ? " µΩ/sq" : " mW each";
    return BOARD_POWER_CHANGE{ draft, value( before ) + " → " + value( after ) + units };
}

enum class GAIN_FIELD { LOAD, SOURCE, CUTOFF, FREQUENCY, PART, MINIMUM, MAXIMUM };
struct GAIN_REVISION
{
    GAIN_FIELD field;
    std::string value;
    std::string reference;
};

inline std::optional<GAIN_REVISION> SheetGainRevision( const std::string& request )
{
    if( request.size() > 128 ) return {};
    const auto text = LocalRequestPhrase( request );
    using LEAD = std::pair<std::string_view, GAIN_FIELD>;
    for( const auto& [lead, field] : {
            LEAD{ "what if the load is ", GAIN_FIELD::LOAD },
            LEAD{ "what if i use a load of ", GAIN_FIELD::LOAD },
            LEAD{ "what if the source is ", GAIN_FIELD::SOURCE },
            LEAD{ "what if the source resistance is ", GAIN_FIELD::SOURCE },
            LEAD{ "what if the maximum gain is ", GAIN_FIELD::MAXIMUM },
            LEAD{ "what if the minimum gain is ", GAIN_FIELD::MINIMUM },
            LEAD{ "set the maximum gain to ", GAIN_FIELD::MAXIMUM },
            LEAD{ "set the minimum gain to ", GAIN_FIELD::MINIMUM },
            LEAD{ "what if the cutoff is ", GAIN_FIELD::CUTOFF },
            LEAD{ "what if the frequency is ", GAIN_FIELD::FREQUENCY } } )
        if( text.starts_with( lead ) ) return GAIN_REVISION{ field, text.substr( lead.size() ), {} };

    // Compare a specific part only when the last question actually sized it.
    if( text.starts_with( "what if " ) && ( text[8] == 'c' || text[8] == 'l' ) )
    {
        const auto end = text.find_first_not_of( "0123456789", 9 );
        if( end > 9 && end <= 15 && text.compare( end, 6, " were " ) == 0 )
            return GAIN_REVISION{ GAIN_FIELD::PART, text.substr( end + 6 ), text.substr( 8, end - 8 ) };
    }
    return {};
}

inline std::string RevisedGain( const std::string& checked, const GAIN_REVISION& revision )
{
    if( !checked.starts_with( "Check sheet gain " ) || revision.value.empty() ) return {};
    auto question = checked.substr( std::string( SHEET_CHECK ).size() + 1 );
    const auto load = question.rfind( " load " );
    const auto source = question.rfind( " source " );
    const auto at = question.rfind( " at " );
    if( !( at < source && source < load && load < question.size() ) ) return {};

    // Replace one quantity only. The worker must still parse the complete
    // question, check the units and recompute on the same document.
    const auto& value = revision.value;
    if( revision.field == GAIN_FIELD::MINIMUM || revision.field == GAIN_FIELD::MAXIMUM )
    {
        // One bound only. Never reinterpret a changed limit as a frequency
        // change or a request to install one of the suggested values.
        static const std::regex scalar( "[0-9]{1,10}([.][0-9]{1,6})?" );
        static const std::regex limits( " for (?:min|at least) ([0-9.]+)(?: v/v)? at [0-9.]+ ?k?hz "
                                       "(?:and )?(?:max|at most) ([0-9.]+)(?: v/v)? at [0-9.]+ ?k?hz$" );
        const auto left = question.substr( 0, source );
        std::smatch match;
        if( left.find( " choose " ) == left.npos || !std::regex_match( value, scalar )
            || !std::regex_search( left, match, limits ) ) return {};
        const int field = revision.field == GAIN_FIELD::MINIMUM ? 1 : 2;
        question.replace( match.position( field ), match.length( field ), value );
        return question.size() <= 128 ? question : std::string();
    }
    const auto unit = value.find_first_not_of( "0123456789." );
    if( !unit || unit == value.npos || value.find( ' ', unit + 1 ) != value.npos ) return {};
    const auto size = question.find( " size " );
    const auto estimate = question.find( " estimate " );
    const bool sizing = std::min( size, estimate ) < at;
    switch( revision.field )
    {
    case GAIN_FIELD::MINIMUM:
    case GAIN_FIELD::MAXIMUM: return {}; // Handled above, never a quantity with a unit.
    case GAIN_FIELD::LOAD: question.replace( load + 6, question.npos, value ); break;
    case GAIN_FIELD::SOURCE: question.replace( source + 8, load - source - 8, value ); break;
    case GAIN_FIELD::CUTOFF:
    case GAIN_FIELD::FREQUENCY:
        // A gain choice has two independent test frequencies. Never
        // reinterpret "the frequency" as permission to replace the last.
        if( question.find( " choose " ) != std::string::npos
            || sizing != ( revision.field == GAIN_FIELD::CUTOFF ) ) return {};
        question.replace( at + 4, source - at - 4, value );
        break;
    case GAIN_FIELD::PART:
    {
        if( !sizing || revision.reference.empty() ) return {};
        const auto start = std::min( size, estimate );
        const auto ref = start + ( start == size ? 6 : 10 );
        if( !question.substr( ref ).starts_with( revision.reference + " for " ) ) return {};
        question.replace( start, at - start, " compare " + revision.reference + " with " + value );
        break;
    }
    }
    return question.size() <= 128 ? question : std::string();
}

inline bool CompareLayouts( const std::string& request )
{
    const auto words = LocalRequestPhrase( request );
    return words == "compare layouts" || words == "compare with pinned layout"
           || words == "compare this board with the pinned layout";
}

inline bool TrackEffectQuestion( const std::string& request )
{
    const auto words = LocalRequestPhrase( request );
    return CompareLayouts( request ) || words == "compare track effects" || words.starts_with( "compare track effects " );
}

// Dispatch only to the read-only comparison. The worker resolves the exact
// quantity, part, operating points and limits from the pinned measurement.
// Consuming an offer must not change the parent of a displayed result.
// The same job and digest are needed when rechecking its canvas locations.
struct PART_FOLLOWUP
{
    std::string job, digest;
    bool consumed = false;

    bool Available() const { return !consumed && !job.empty() && !digest.empty(); }
    void Begin( bool usingOffer )
    {
        if( usingOffer && Available() )
            consumed = true;
        else
            *this = {};
    }
};

inline bool FitAlternative( const std::string& request )
{
    const auto words = LocalRequestPhrase( request );
    return words == "find a fit" || words == "find a value that fits"
           || words == "what would work instead" || words == "what fits instead"
           || words == "which value meets both limits";
}

// A solver can fill a local comparison draft, never a free-form command.
inline std::string TrackComparisonDraft( const std::string& ref, const std::string& number,
                                         const std::string& unit )
{
    if( ref.size() < 2 || ref.size() > 7 || number.empty() || number.size() > 16
        || !( ( ref.front() == 'R' && unit == "ohm" ) || ( ref.front() == 'C' && unit == "nF" ) )
        || !std::regex_match( ref, std::regex( "[RC][1-9][0-9]{0,5}" ) )
        || !std::regex_match( number, std::regex( "[0-9]{1,9}([.][0-9]{1,6})?" ) )
        || number.find_first_of( "123456789" ) == std::string::npos )
        return {};
    return "Compare " + ref + " at " + number + " " + unit + " on these tracks";
}

inline bool OnMeasuredTracks( const std::string& request )
{
    if( request.size() > 128 ) return false;
    const auto words = LocalRequestPhrase( request );
    if( words.find( " on these tracks" ) == std::string::npos
        && words.find( " on this layout" ) == std::string::npos ) return false;
    for( const auto* start : { "compare ", "what if ", "what about ", "how about ", "check ", "would ",
                               "could ", "should ", "can ", "try ", "will ", "does " } )
        if( words.starts_with( start ) ) return true;
    return false;
}

// A read-only continuation needs both of these facts from the operator.
// An unmatched or compound answer still goes through the strict engineering parser.
enum class GAIN_CHECK { OTHER, ASK, INPUTS };

inline bool GainLimitTrial( const std::string& request )
{
    if( request.size() > 128 ) return false;
    const auto words = LocalRequestPhrase( request );
    for( const auto prefix : { "what if ", "what about ", "check " } )
        if( words.starts_with( prefix ) && ( words.find( "maximum gain " ) != std::string::npos
                                             || words.find( "minimum gain " ) != std::string::npos ) )
            return true;
    return false;
}

// The checked worker returns a single unbound slot. Never replay a transcript
// or interpret a numeric reply outside that question. The worker still checks
// units, the chosen frequency and the original measurement independently.
struct GAIN_FREQUENCY_CHOICE
{
    std::string question;
    std::array<std::string, 2> options;

    static std::string Frequency( const std::string& text )
    {
        if( text.size() > 36 ) return {};
        static const std::regex reply(
                "[ \\t]*(?:(?:at|use) +)?([0-9]{1,10}(?:[.][0-9]{1,6})? *k?hz)[?.]?[ \\t]*",
                std::regex::icase );
        std::smatch match;
        return std::regex_match( text, match, reply ) ? match[1].str() : std::string();
    }

    std::string Answer( const std::string& text ) const
    {
        if( question.empty() || question.size() > 48 ) return {};
        static const std::regex limit( "Check (minimum|maximum) gain [0-9]{1,10}([.][0-9]{1,6})?" );
        const auto hz = Frequency( text );
        if( hz.empty() || !std::regex_match( question, limit ) ) return {};
        return question + " at " + hz;
    }
};

inline bool ToleranceQuestion( const std::string& request )
{
    if( request.size() > 128 ) return false;
    const auto words = LocalRequestPhrase( request );
    return words == "compare tolerances" || words == "try tighter tolerances"
           || words == "which tolerance should i tighten" || words == "which tolerance would help"
           || words == "would a tighter tolerance help" || words == "which part needs a tighter tolerance";
}

inline GAIN_CHECK GainCheck( const std::string& request, bool haveBasis, bool haveSamples = false )
{
    if( request.size() > 128 ) return GAIN_CHECK::OTHER;
    const auto words = LocalRequestPhrase( request );
    if( haveBasis && haveSamples && ( words == "check this revision" || words == "check my limits"
        || words == "check the limits" || words == "do the tracks meet my gain limits"
        || words == "does the layout meet my limits" ) )
        return GAIN_CHECK::INPUTS;
    if( words == "do the tracks meet my gain limits" || words == "does the layout meet my limits"
        || words == "check the routed gain" || words == "compare with schematic limits" )
        return GAIN_CHECK::ASK;
    for( const auto prefix : { "check ", "compare " } )
    {
        if( !words.starts_with( prefix ) ) continue;
        const auto rest = words.substr( std::string_view( prefix ).size() );
        for( const auto noun : { "limits", "my limits", "the limits", "gain limits", "my gain limits",
                                  "the gain limits", "schematic limits", "schematic gain limits" } )
        {
            if( rest == noun ) return GAIN_CHECK::ASK;
            if( rest.starts_with( std::string( noun ) + " " ) ) return GAIN_CHECK::INPUTS;
        }
    }
    if( haveBasis && ( words.starts_with( "return " ) || words.starts_with( "use return " ) )
        && words.find( '.' ) != std::string::npos )
        return GAIN_CHECK::INPUTS;
    return GAIN_CHECK::OTHER;
}

inline bool IsSheetCheck( const std::string& request )
{
    if( request.size() > 128 ) return false;
    if( !SheetNetworkQuery( request ).empty() || SheetGainRevision( request ) || DifferenceChange( request ) ) return true;
    if( !SettingFollowup( request, true ).empty() || !AccuracyFollowup( request ).empty()
        || !SheetDriverQuery( request ).empty() ) return true;
    if( !SheetSubjectFollowup( request ).empty() ) return true;
    if( !SheetLoad( request ).resistance.empty() ) return true;
    if( !SheetPinQuery( request ).empty() || !SheetPinFollowup( request ).empty() ) return true;
    const auto phrase = LocalRequestPhrase( request );
    if( phrase == "what should i check first on this schematic" || phrase == "why is power not driven"
        || phrase == "why are the power pins undriven" || phrase == "check for wiring issues"
        || phrase == "compare the schematic with the saved pcb" || phrase == "check the schematic against the pcb" )
        return true;
    for( std::string_view command : { "run erc", "run the erc", "check erc", "check electrical rules",
                                      "run electrical rules", "run the electrical rules checker" } )
    {
        if( phrase == command ) return true;
        if( phrase.starts_with( command ) )
        {
            const auto where = phrase.substr( command.size() );
            if( where == " on this sheet" || where == " on the sheet" || where == " on this schematic" )
                return true;
        }
    }
    if( !phrase.starts_with( "check " ) ) return false;
    std::string_view target( phrase );
    target.remove_prefix( 6 );
    for( std::string_view prefix : { "my ", "this ", "the " } )
        if( target.starts_with( prefix ) )
        {
            target.remove_prefix( prefix.size() );
            break;
        }
    for( std::string_view noun : { "sheet", "schematic" } )
        if( target.starts_with( noun ) )
        {
            const auto scope = target.substr( noun.size() );
            return scope.empty() || scope == " for errors" || scope == " for electrical issues"
                   || scope == " for electrical errors" || scope == " for erc errors";
        }
    return false;
}

inline bool PullupQuestion( const std::string& request )
{
    if( request.size() > 128 ) return false;
    const auto phrase = LocalRequestPhrase( request );
    return phrase == "check pull-ups" || phrase == "check pullups" || phrase == "check pull ups"
           || phrase == "check the pull-ups" || phrase == "check the pullups";
}

// A topology question is a local net read. No chosen part, rail role or
// electrical limit can be inferred from the wording or the signal name.
inline bool FindPullupQuestion( const std::string& request )
{
    if( request.size() > 128 ) return false;
    auto phrase = LocalRequestPhrase( request );
    for( const auto& end : { " on this line", " on this net", " on this signal", " here" } )
        if( phrase.ends_with( end ) )
        {
            phrase.resize( phrase.size() - std::string_view( end ).size() );
            break;
        }
    if( phrase.starts_with( "which " ) && phrase.ends_with( " are" ) )
        phrase.resize( phrase.size() - 4 );
    for( std::string_view noun : { "pull-ups", "pullups", "pull ups", "pull-up resistors", "pullup resistors" } )
        if( phrase.ends_with( noun ) )
        {
            phrase.resize( phrase.size() - noun.size() );
            return phrase == "find " || phrase == "find the " || phrase == "show " || phrase == "show the "
                   || phrase == "are there " || phrase == "are there any " || phrase == "which "
                   || phrase == "what are the " || phrase == "does this signal have "
                   || phrase == "does this line have ";
        }
    return false;
}

inline bool PullupDecimal( std::string_view v, bool percent )
{
    return !v.empty() && v.size() <= 10 && v.find_first_not_of( "0123456789." ) == v.npos
           && v.back() != '.' && std::count( v.begin(), v.end(), '.' ) <= 1
           && ( percent || v.find_first_not_of( "0." ) != v.npos );
}

// A single absolute load can prefill the existing review. A delta,
// a range or a second condition cannot silently replace a requirement.
inline std::string RevisedPullupLoad( const std::string& request )
{
    if( request.size() > 128 ) return {};
    // Check the SI prefix before case folding. PF and pF are not interchangeable.
    const auto last = request.find_last_not_of( " \t\r\n?!." );
    if( last == request.npos || last < 3 || request.substr( last - 1, 2 ) != "pF" ) return {};
    const auto words = LocalRequestPhrase( request );
    if( !words.ends_with( "pf" ) ) return {};
    for( std::string_view prefix : { "what if the total load is ", "what if the load is ",
                                     "what if the capacitance is ", "what about ", "use ",
                                     "change the total load to ", "change the load to " } )
    {
        if( !words.starts_with( prefix ) ) continue;
        auto value = std::string_view( words ).substr( prefix.size() );
        value.remove_suffix( 2 );
        if( value.ends_with( " " ) ) value.remove_suffix( 1 );
        return PullupDecimal( value, false ) ? std::string( value ) : std::string{};
    }
    return {};
}

// No free text goes to the worker. The form describes one hypothetical load on this selection.
inline std::string PullupReferences( const std::string& references )
{
    if( references.empty() || references.size() > 80 ) return {};
    std::set<std::string> seen;
    std::string result;
    for( size_t i = 0; i < references.size(); )
    {
        if( references[i] != 'r' && references[i] != 'R' ) return {};
        const size_t start = ++i;
        while( i < references.size() && references[i] >= '0' && references[i] <= '9' ) ++i;
        if( i == start || i - start > 8 ) return {};
        const auto ref = "R" + references.substr( start, i - start );
        if( !seen.insert( ref ).second || seen.size() > 8 ) return {};
        if( !result.empty() ) result += " ";
        result += ref;
        if( i == references.size() ) break;
        if( references[i] == ',' ) ++i;
        else if( references[i] != ' ' ) return {};
        while( i < references.size() && references[i] == ' ' ) ++i;
        if( i == references.size() ) return {};
    }
    return result;
}

inline std::string PullupRequest( const std::string& references, const std::array<std::string, 6>& fields,
                                  bool fittedOnly = false,
                                  const std::optional<std::array<std::string, 6>>& other = {} )
{
    auto group = PullupReferences( references );
    if( group.empty() ) return {};
    std::string result = ( fittedOnly ? "Keep pull-ups " : "Check pull-ups " ) + group;
    constexpr std::array<const char*, 6> units{ " pF", " ns", " V", " V low", " mA", "%" };
    for( size_t i = 0; i < fields.size(); ++i )
    {
        auto v = fields[i];
        if( !PullupDecimal( v, i == 5 ) ) return {};
        if( i == 5 && std::strtoul( v.c_str(), nullptr, 10 ) >= 100 ) return {};
        result += ( i ? ", " : ": " ) + v + units[i];
    }
    if( other )
    {
        if( fittedOnly || fields == *other || fields.back() != other->back() ) return {};
        const auto prior = PullupRequest( group, *other );
        if( prior.empty() ) return {};
        result += "; also " + prior.substr( prior.find( ": " ) + 2 );
    }
    return result.size() <= 192 ? result : std::string{};
}

// Focus a read on the selected object. Never send an arbitrary clause to the snapshot worker.
inline constexpr char PCB_RAIL_SETTING[] = "Explain the selected voltage setting";
inline constexpr char PCB_NET_LINKS[] = "Check selected net assignments";
inline constexpr char PCB_PIN_SHEETS[] = "Locate selected pad in saved sheets";

inline constexpr char PCB_FIRST_REVIEW[] = "Review saved design";
inline constexpr char PCB_POWER_REVIEW[] = "Check power connections";
inline constexpr char PCB_SHEET_LINKS[] = "Check saved project links";
inline constexpr char PCB_POSITION_SCOPE[] = "Check SMD position exclusions";
inline constexpr char PCB_ASSEMBLY_REVIEW[] = "Compare saved assembly fields";

// Dispatch only to the local reader. The worker must still parse the
// entire request and independently match both endpoints of each path.
inline bool RouteDifferenceQuestion( const std::string& request )
{
    if( request.size() > 128 ) return false;
    auto words = LocalRequestPhrase( request );
    constexpr std::string_view check = "check placement: ";
    if( words.starts_with( check ) ) words.erase( 0, check.size() );
    const auto first = words.find( " to " );
    if( first == words.npos || words.find( " to ", first + 4 ) == words.npos ) return false;
    static const std::regex topic(
            R"(^(?:would you (?:please )?)?(?:compare (?:the )?(?:routed|track|trace) lengths |are (?:the )?(?:routes|traces|track lengths) ))" );
    return std::regex_search( words, topic );
}

// The read-only worker resolves every requested pair and maximum against
// the same board capture before it can report a distance.
inline bool PlacementObservation( const std::string& request )
{
    if( request.size() > 128 ) return false;
    if( RouteDifferenceQuestion( request ) ) return true;
    const auto phrase = LocalRequestPhrase( request );
    if( phrase.starts_with( "check placement: " )
        || ( phrase.starts_with( "check one " ) && phrase.find( " per " ) != phrase.npos ) ) return true;
    static const std::regex distance( "is (?:pad )?[a-z]{1,12}[0-9]{1,9}[.][0-9]{1,9} within .+" );
    return std::regex_match( phrase, distance );
}

inline bool DrawnPathQuestion( const std::string& message )
{
    if( !PlacementObservation( message ) ) return false;
    const auto phrase = LocalRequestPhrase( message );
    return phrase.ends_with( " by routed length" ) || phrase.find( " along " ) != phrase.npos;
}

// A saved-project question needs no pad. Send the original words for an
// independent whole-request match by the same worker as the ordinary PCB.
inline bool SavedOrderQuestion( const std::string& request )
{
    if( request.empty() || request.size() > 128 ) return false;
    const auto phrase = LocalRequestPhrase( request );
    if( !phrase.starts_with( "check " ) && !phrase.starts_with( "review " )
        && !phrase.starts_with( "which " ) && !phrase.starts_with( "what ordering " ) ) return false;
    static const std::regex whole(
            "(check|review) (bom )?(ordering fields|sourcing)"
            "|which (bom )?(parts|components) (still )?(need (ordering|sourcing) (details|information)"
            "|are missing (manufacturer part numbers|mpns|ordering information))"
            "|(check (ordering fields|sourcing)|what ordering fields are missing) for [a-z]{1,12}[1-9][0-9]{0,7}" );
    return std::regex_match( phrase, whole );
}

inline std::string SnapshotQuestion( const std::string& request )
{
    if( request.size() > 128 ) return {};
    if( ContactQuestion( request ) || PlacementObservation( request ) || SavedOrderQuestion( request ) )
        return request;
    const auto phrase = LocalRequestPhrase( request );
    if( phrase == "where does this chip get its power" || phrase == "what feeds the selected ic"
        || phrase == "trace the supplies for this part" || phrase == "how is this component powered" )
        return "Read saved selected.supplies";
    auto subject = SheetPinQuery( request );
    if( subject.ends_with( ".supplies" ) || subject.ends_with( ".setting" ) || subject.ends_with( ".startup" ) )
        return "Read saved " + subject;
    if( phrase == "review saved design" || phrase == "review this saved project"
        || phrase == "where should i start on this board" || phrase == "what should i check first on this board"
        || phrase == "what should i check first on this pcb" )
        return PCB_FIRST_REVIEW;
    if( phrase == "check power connections" || phrase == "review power pins"
        || phrase == "are any power pins marked unconnected" || phrase == "check the supply pins" )
        return PCB_POWER_REVIEW;
    if( phrase == "check saved project links" || phrase == "check schematic links"
        || phrase == "which footprints have different sheet names"
        || phrase == "do the pcb and schematic sheet names match"
        || phrase == "check the project tags" || phrase == "check pcb sheet links" )
        return PCB_SHEET_LINKS;
    if( phrase == "check smd position exclusions" || phrase == "which parts are excluded from pick and place"
        || phrase == "which parts are omitted from the position file"
        || phrase == "which components are missing from the placement file"
        || phrase == "what gets left out of pick and place" || phrase == "check pick and place"
        || phrase == "what goes into the smd position file" )
        return PCB_POSITION_SCOPE;
    if( phrase == "check parts before ordering" || phrase == "what should i check before ordering parts"
        || phrase == "do the board and schematic agree on part values"
        || phrase == "do the pcb and schematic values match"
        || phrase == "compare the schematic and pcb values"
        || phrase == "compare saved assembly fields" || phrase == "check assembly fields" )
        return PCB_ASSEMBLY_REVIEW;
    for( std::string_view subject : { "this rail", "the selected rail", "this output", "this net" } )
    {
        const std::string target( subject );
        if( phrase == "what sets the voltage on " + target || phrase == "what sets the voltage of " + target
            || phrase == "explain the voltage on " + target || phrase == "how is " + target + " set" )
            return PCB_RAIL_SETTING;
    }
    if( phrase == "what sets this voltage" || phrase == "what sets this output voltage"
        || phrase == "explain this feedback divider" || phrase == "show the voltage setting" )
        return PCB_RAIL_SETTING;
    for( std::string_view subject : { "this net", "the selected net", "this connection" } )
    {
        const std::string target( subject );
        for( std::string_view source : { "the schematic", "the saved schematic" } )
            if( phrase == "does " + target + " match " + std::string( source )
                || phrase == "compare " + target + " with " + std::string( source ) )
                return PCB_NET_LINKS;
    }
    if( phrase == "check pin assignments" || phrase == "which pins disagree" )
        return PCB_NET_LINKS;
    for( std::string_view subject : { "this pad", "this pin", "the selected pin", "the selected pad" } )
    {
        const std::string target( subject );
        if( phrase == "which sheet is " + target + " on" || phrase == "what sheet is " + target + " on"
            || phrase == "where is " + target + " on the schematic"
            || phrase == "where does " + target + " go on the schematic"
            || phrase == "which schematic sheet is " + target + " on" )
            return PCB_PIN_SHEETS;
    }
    return {};
}

// Only the question words use case folding. A net name is a literal board identifier.
inline std::string LengthLimit( const std::string& phrase, std::string_view prefix, std::string_view suffix,
                                bool routeDifference = false )
{
    if( !phrase.starts_with( prefix ) || !phrase.ends_with( suffix )
        || phrase.size() <= prefix.size() + suffix.size() ) return {};
    auto limit = phrase.substr( prefix.size(), phrase.size() - prefix.size() - suffix.size() );
    if( limit.back() == ' ' ) limit.pop_back();
    const auto dot = limit.find( '.' );
    const auto whole = limit.substr( 0, dot );
    // Match the four whole and six fractional digits accepted in a full
    // comparison. The worker enforces the 0 to 2000 mm range independently.
    if( whole.empty() || whole.size() > ( routeDifference ? 4u : 3u ) || ( whole.size() > 1 && whole[0] == '0' )
        || whole.find_first_not_of( "0123456789" ) != whole.npos )
        return {};
    if( dot != limit.npos && ( limit.size() == dot + 1 || limit.size() > dot + ( routeDifference ? 7 : 4 )
        || limit.find_first_not_of( "0123456789", dot + 1 ) != limit.npos ) )
        return {};
    return limit;
}

// Only rewrite a number in an already checked, explicitly named pair. The
// worker still resolves the entire question on a fresh, identity-matched PCB.
// No model reply, rendered finding or value read from a file is a command.
struct PAD_LIMIT_REVISION
{
    std::string question;
    std::string clarify;
};

inline PAD_LIMIT_REVISION RevisedPadLimit( const std::string& previous, const std::string& request )
{
    if( request.size() > 96 || !PlacementObservation( previous ) ) return {};
    auto text = LocalRequestPhrase( previous );
    const bool difference = RouteDifferenceQuestion( previous );
    if( !difference && !text.starts_with( "is " ) && !text.starts_with( "check placement: " ) ) return {};
    auto reply = LocalRequestPhrase( request );
    if( reply.ends_with( " instead" ) ) reply.resize( reply.size() - 8 );
    std::string pad;
    if( auto at = reply.find( " for " ); at != reply.npos )
    {
        pad = reply.substr( at + 5 );
        if( pad.starts_with( "pad " ) ) pad.erase( 0, 4 );
        static const std::regex endpoint( R"([a-z]{1,12}[0-9]{1,9}\.[0-9]{1,9})" );
        if( !std::regex_match( pad, endpoint ) ) return {};
        reply.resize( at );
    }
    std::string limit;
    for( std::string_view prefix : { "use ", "try ", "what about ", "check against ", "within " } )
    {
        limit = LengthLimit( reply, prefix, "mm", difference );
        if( !limit.empty() ) break;
    }
    if( limit.empty() ) return {};

    if( difference )
    {
        if( !pad.empty() )
            return { {}, "This limit compares both routes. Give one maximum difference in mm." };
        const auto start = text.find( " within " );
        if( start == text.npos )
            text += " within " + limit + " mm";
        else
        {
            const auto number = start + 8;
            const auto end = text.find_first_not_of( "0123456789.", number );
            if( end == number || end == text.npos ) return {};
            // Preserve every other word, including any trailing condition.
            text.replace( number, end - number, limit );
        }
        if( !RouteDifferenceQuestion( text ) )
            return { {}, "Repeat the two routes and your new difference limit in one message." };
        return { text, {} };
    }

    // The full reader also handles shared limits. Never change a shared
    // number, even when one of the listed endpoints is unique.
    static const std::regex pair(
        R"((?:is|keep|place|position) (?:pad )?([a-z]+[0-9]+\.[0-9]+) within ([0-9.]+) *mm of (?:pad )?([a-z]+[0-9]+\.[0-9]+))" );
    const std::string repeat = "Give the complete check with a separate limit for each pair of pads.";
    const size_t stop = text.find( " along " );
    const auto clauses = text.substr( 0, stop == text.npos ? text.find( " by routed length" ) : stop );
    constexpr std::string_view check = "check placement: ";
    size_t begin = clauses.starts_with( check ) ? check.size() : 0;
    size_t position = 0, length = 0, matches = 0;
    while( begin < clauses.size() )
    {
        const auto end = clauses.find( " and ", begin );
        const auto clause = clauses.substr( begin, end - begin );
        std::smatch parts;
        if( !std::regex_match( clause, parts, pair ) ) return { {}, repeat };
        if( pad.empty() || parts[1] == pad || parts[3] == pad )
        {
            ++matches;
            position = begin + static_cast<size_t>( parts.position( 2 ) );
            length = static_cast<size_t>( parts.length( 2 ) );
        }
        if( end == clauses.npos ) break;
        begin = end + 5;
    }
    if( matches != 1 )
        return { {}, "Which pair? Add “for” and a pad that appears in just one pair. The other limits stay unchanged." };
    text.replace( position, length, limit );
    if( !PlacementObservation( text ) ) return { {}, repeat };
    return { text, {} };
}

inline constexpr std::string_view DC_EXTRA_PREFIX = "Estimate extra DC drop from ";

inline bool ExtraDropTopic( const std::string& request )
{
    const auto words = LocalRequestPhrase( request );
    return words.starts_with( "estimate extra dc drop" ) || words.starts_with( "what is the extra dc drop" );
}

inline bool DcStripTopic( const std::string& request )
{
    if( ExtraDropTopic( request ) ) return true;
    const auto text = LocalRequestPhrase( request );
    for( std::string_view lead : { "estimate dc drop", "estimate voltage drop", "estimate dc voltage drop",
                                   "what is the dc drop", "what is the voltage drop" } )
        if( text == lead || ( text.starts_with( lead ) && text[lead.size()] == ' ' ) ) return true;
    return false;
}

inline constexpr std::string_view DC_LOAD_PREFIX = "Estimate DC drop with ";

// Each field has one unit and one role in this inspection. Keep values
// case-sensitive. A missing sheet resistance is a question, never a default.
struct TRACE_LIMITS
{
    std::string amps, sheet, width, drop, gap;
    bool fit = false;

    std::string Question() const
    {
        return ( fit ? "Check trace fit at " : "Check trace at " ) + amps + " A" + ( sheet.empty() ? "" : " and " + sheet + " mOhm/sq" )
                + ", minimum width " + width + " mm, maximum drop " + drop + " mV"
                + ( gap.empty() ? "" : ", track gap " + gap + " mm" );
    }
};

inline bool TraceTopic( const std::string& lead )
{
    const auto words = LocalRequestPhrase( lead );
    return words == "check trace" || words == "check this trace" || words == "check this net"
           || words == "check the selected trace" || words == "review this trace"
           || words == "check this path" || words == "check width and drop";
}

inline std::optional<TRACE_LIMITS> TraceQuestion( const std::string& request )
{
    const auto split = request.find( " at " );
    const bool fit = request.starts_with( "Check trace fit at " );
    if( request.size() > 128 || split == request.npos || ( !fit && !TraceTopic( request.substr( 0, split ) ) ) )
        return {};
    static const std::regex spec(
        "([0-9.]{1,7}) ?A(?: and ([0-9.]{1,7}) ?mOhm/sq)?(?:, | with )"
        "(?:minimum width |width at least |at least )([0-9.]{1,7}) ?mm(?:, | and )"
        "(?:maximum drop |drop at most |at most )([0-9.]{1,7}) ?mV"
        "(?:(?:, | and )(?:minimum )?track gap (?:of )?([0-9.]{1,7}) ?mm)?[?.]?" );
    std::smatch fields;
    const auto tail = request.substr( split + 4 );
    if( !std::regex_match( tail, fields, spec ) ) return {};
    for( int i : { 1, 2, 3, 4, 5 } )
        if( fields[i].matched && LengthLimit( fields[i].str(), "", "" ).find_first_of( "123456789" ) == std::string::npos )
            return {};
    return TRACE_LIMITS{ fields[1], fields[2], fields[3], fields[4], fields[5], fit };
}

inline std::string RevisedTrace( const std::string& previous, const std::string& request )
{
    auto plan = TraceQuestion( previous );
    if( !plan || previous != plan->Question() || request.size() > 96 ) return {};
    // A geometry comparison needs a deliberate request for this revision.
    // Subsequent changes to the assumptions return to the quick estimate.
    plan->fit = false;
    if( request == "Check trial fit" && !plan->sheet.empty() )
    {
        plan->fit = true;
        return TraceQuestion( plan->Question() ) ? plan->Question() : std::string{};
    }
    static const std::regex revise(
        "(?:Use |use |What about |what about |Try |try |And at |and at )([0-9.]{1,7}) ?"
        "(A|mOhm/sq|mm|mV)(?: (track gap|minimum width))?(?: instead)?[?.]?" );
    std::smatch fields;
    if( !std::regex_match( request, fields, revise ) ) return {};
    if( fields[3].matched && fields[2] != "mm" ) return {};
    if( fields[2] == "mm" && !fields[3].matched && !plan->gap.empty() ) return {};
    if( fields[3] == "track gap" ) plan->gap = fields[1];
    else if( fields[2] == "A" ) plan->amps = fields[1];
    else if( fields[2] == "mOhm/sq" ) plan->sheet = fields[1];
    else if( fields[2] == "mm" ) plan->width = fields[1];
    else plan->drop = fields[1];
    return TraceQuestion( plan->Question() ) ? plan->Question() : std::string{};
}

inline std::string ExtraDropQuestion( const std::string& request,
                                      std::array<std::string,4>* endpoints = nullptr )
{
    if( request.size() > 256 ) return {};
    const auto from = request.find( " from " );
    const auto lead = LocalRequestPhrase( request.substr( 0, from ) );
    if( from == request.npos || ( lead != "estimate extra dc drop" && lead != "what is the extra dc drop" ) )
        return {};
    // Four explicit contacts. Do not infer a return, current direction or units from a net name.
    static const std::regex form(
        "([A-Z0-9.]{3,19}) to ([A-Z0-9.]{3,19})(?: and back from |, return )"
        "([A-Z0-9.]{3,19}) to ([A-Z0-9.]{3,19}) at ([0-9.]{1,7}) ?A and ([0-9.]{1,7}) ?mOhm/sq"
        "(?:, limit ([0-9.]{1,7}) ?mV(?:, compare ([0-9.]{1,7}) ?mm)?)?[?.]?" );
    const auto rest = request.substr( from+6 );
    std::smatch fields;
    if( !std::regex_match( rest, fields, form ) ) return {};
    std::set<std::string> pads;
    for( int i : {1,2,3,4} )
    {
        const auto pad = fields[i].str();
        if( SheetTerminal( LocalRequestPhrase( pad ), false, false ) != pad || !pads.insert( pad ).second )
            return {};
    }
    for( int i : {5,6,7,8} )
        if( fields[i].matched && LengthLimit( fields[i].str(), "", "" ).find_first_of( "123456789" ) == std::string::npos )
            return {};
    if( fields[8].matched )
    {
        const auto width = fields[8].str();
        const auto whole = width.substr( 0, width.find( '.' ) );
        if( whole.size() > 1 && ( whole != "10" || width.find_first_not_of( ".0", 2 ) != width.npos ) )
            return {};
    }
    if( endpoints )
        *endpoints = { fields[1].str(), fields[2].str(), fields[3].str(), fields[4].str() };
    return std::string( DC_EXTRA_PREFIX ) + fields[1].str() + " to " + fields[2].str()
           + " and back from " + fields[3].str() + " to " + fields[4].str()
           + " at " + fields[5].str() + " A and " + fields[6].str() + " mOhm/sq"
           + ( fields[7].matched ? ", limit " + fields[7].str() + " mV" : "" )
           + ( fields[8].matched ? ", compare " + fields[8].str() + " mm" : "" );
}

inline std::string DcStripQuestion( const std::string& request )
{
    if( request.size() > 640 || !DcStripTopic( request ) ) return {};
    if( ExtraDropTopic( request ) ) return ExtraDropQuestion( request );
    // Parse numbers with original case intact. Never turn megohms into milliohms.
    const auto split = request.find( " at " );
    if( split == request.npos ) return {};
    auto tail = request.substr( split + 4 );
    if( tail.ends_with( '?' ) || tail.ends_with( '.' ) ) tail.pop_back();
    // The selected pad is the source. Never infer that an omitted pad draws zero.
    const auto with = request.find( " with " );
    if( with < split )
    {
        if( with + 6 >= split ) return {};
        const auto topic = LocalRequestPhrase( request.substr( 0, with ) );
        if( topic != "estimate dc drop" && topic != "estimate voltage drop" && topic != "estimate dc voltage drop" )
            return {};
        const auto sheet = LengthLimit( tail, "", "mOhm/sq" );
        if( sheet.find_first_not_of( "0." ) == sheet.npos ) return {};
        auto loads = request.substr( with + 6, split - with - 6 );
        std::string list;
        std::set<std::string> pads;
        bool positive = false;
        for( ;; )
        {
            const auto comma = loads.find( ", " );
            const auto row = loads.substr( 0, comma );
            const auto space = row.find( ' ' );
            if( space == row.npos ) return {};
            const auto pad = row.substr( 0, space );
            const auto amps = LengthLimit( row.substr( space + 1 ), "", "A" );
            if( pad.empty() || SheetTerminal( LocalRequestPhrase( pad ), false, false ) != pad
                || amps.empty() || !pads.insert( pad ).second || pads.size() > 15 ) return {};
            if( amps.find_first_not_of( "0." ) != amps.npos ) positive = true;
            if( !list.empty() ) list += ", ";
            list += pad + " " + amps + " A";
            if( comma == loads.npos ) break;
            loads.erase( 0, comma + 2 );
        }
        if( pads.size() < 2 || !positive ) return {};
        return std::string( DC_LOAD_PREFIX ) + list + " at " + sheet + " mOhm/sq";
    }
    if( request.size() > 128 ) return {};
    const auto join = tail.find( " A and " );
    if( join == tail.npos ) return {};
    const auto lead = LocalRequestPhrase( request.substr( 0, split ) );
    if( lead != "estimate dc drop" && lead != "estimate voltage drop" && lead != "estimate dc voltage drop"
        && lead != "what is the dc drop on this net" && lead != "what is the voltage drop on this net" ) return {};
    const auto amps = LengthLimit( tail.substr( 0, join + 2 ), "", "A" );
    const auto sheet = LengthLimit( tail.substr( join + 7 ), "", "mOhm/sq" );
    if( amps.find_first_not_of( "0." ) == amps.npos || sheet.find_first_not_of( "0." ) == sheet.npos )
        return {};
    return "Estimate DC drop at " + amps + " A and " + sheet + " mOhm/sq";
}

inline std::string DcRevisionValue( const std::string& request, bool loop = false )
{
    if( request.size() > 96 ) return {};
    auto value = request;
    if( value.ends_with( '?' ) || value.ends_with( '.' ) ) value.pop_back();
    if( value.ends_with( " instead" ) ) value.resize( value.size() - 8 );
    const auto number = value.find_first_of( "0123456789" );
    if( !number || number == value.npos || value[number-1] != ' ' ) return {};
    const auto lead = LocalRequestPhrase( value.substr( 0, number ) );
    if( lead != "what about" && lead != "what if i use" && lead != "use" && lead != "try" && lead != "and at"
        && !( loop && lead == "compare" && value.ends_with( "mm" ) ) )
        return {};
    return value.substr( number );
}

// Interpret just one new input. The unit is case-sensitive and the original
// request is validated again before carrying the other inputs into a fresh read.
inline std::string RevisedDcStrip( const std::string& previous, const std::string& request )
{
    const auto value = DcRevisionValue( request, previous.starts_with( DC_EXTRA_PREFIX ) );
    if( value.empty() ) return {};
    const auto prior = DcStripQuestion( previous );
    const auto sheet = LengthLimit( value, "", "mOhm/sq" );
    if( prior.starts_with( DC_EXTRA_PREFIX ) )
    {
        if( previous != prior ) return {};
        const auto amps = LengthLimit( value, "", "A" );
        const auto limit = LengthLimit( value, "", "mV" );
        const auto width = LengthLimit( value, "", "mm" );
        const auto edge = prior.find( ", limit " );
        const auto trial = prior.find( ", compare " );
        if( !width.empty() && edge != prior.npos )
            return ExtraDropQuestion( prior.substr( 0, trial ) + ", compare " + width + " mm" );
        if( !limit.empty() ) return ExtraDropQuestion( prior.substr( 0, edge ) + ", limit " + limit + " mV"
                                                      + ( trial == prior.npos ? std::string{} : prior.substr( trial ) ) );
        if( !amps.empty() ) return ExtraDropQuestion( prior.substr( 0, prior.find( " at " )+4 ) + amps
                                                     + prior.substr( prior.find( " A and " ) ) );
        if( !sheet.empty() ) return ExtraDropQuestion( prior.substr( 0, prior.find( " A and " )+7 ) + sheet
                                                      + prior.substr( prior.find( " mOhm/sq" ) ) );
        return {};
    }
    if( prior.starts_with( DC_LOAD_PREFIX ) )
    {
        if( !sheet.empty() )
            return DcStripQuestion( prior.substr( 0, prior.rfind( " at " ) + 4 ) + sheet + " mOhm/sq" );
        const auto at = value.find( " at " );
        if( at == value.npos ) return {};
        const auto load = LengthLimit( value.substr( 0, at ), "", "A" );
        const auto pad = value.substr( at + 4 );
        if( load.empty() || pad.empty() || SheetTerminal( LocalRequestPhrase( pad ), false, false ) != pad ) return {};
        const auto start = prior.find( " " + pad + " " );
        if( start == prior.npos ) return {};
        const auto amps = start + pad.size() + 2;
        return DcStripQuestion( prior.substr( 0, amps ) + load + prior.substr( prior.find( " A", amps ) ) );
    }
    const auto amps = LengthLimit( value, "", "A" );
    if( amps.empty() && sheet.empty() ) return {};
    const auto join = prior.find( " A and " );
    if( join == prior.npos ) return {};
    return DcStripQuestion( amps.empty() ? prior.substr( 0, join + 7 ) + sheet + " mOhm/sq"
                                         : "Estimate DC drop at " + amps + prior.substr( join ) );
}

inline std::string MinimumWidthQuestion( const std::string& prompt )
{
    auto comparison = []( std::string_view tail ) -> std::string {
        for( std::string_view unit : { "mm", "um", "µm", "μm" } )
        {
            if( !tail.ends_with( unit ) ) continue;
            const auto limit = LengthLimit( std::string( tail ), "", unit );
            if( limit.find_first_of( "123456789" ) != limit.npos )
                return "Check minimum width " + limit + ( unit == "mm" ? " mm" : " um" );
        }
        return {};
    };
    for( std::string_view prefix : { "check minimum width ", "check minimum track width ",
                                     "do any traces on this net fall below ", "show tracks on this net below " } )
        if( prompt.starts_with( prefix ) )
            return comparison( std::string_view( prompt ).substr( prefix.size() ) );

    if( prompt.find_first_of( "0123456789" ) == prompt.npos ) return {};
    // Match complete read-only questions, including in the saved snapshot.
    // The ordinary local worker still parses the canonical value and unit.
    static const std::string traces = "(?:traces|tracks|segments|neck[- ]?downs)";
    static const std::string target = "(?:on (?:this|the selected) net|here)";
    static const std::string below = "(?:under|below|narrower than)";
    static const std::string value = "([0-9.]+ ?(?:mm|um|µm|μm))";
    static const std::array<std::regex, 3> questions = {
        std::regex( "(?:(?:flag|find|show)(?: me)? )?(?:any |all )?" + traces + " " + below + " " + value + " " + target ),
        std::regex( "(?:do|would) (?:all )?(?:the )?" + traces + " " + target
                    + " (?:meet|satisfy) (?:a |the )?" + value + " minimum(?: width)?" ),
        std::regex( "are (?:there )?any " + traces + " " + target + " " + below + " " + value )
    };
    std::smatch match;
    for( const auto& question : questions )
        if( std::regex_match( prompt, match, question ) ) return comparison( match[1].str() );
    return {};
}

inline std::string TrackQuestion( const std::string& request )
{
    if( ContactQuestion( request ) ) return request;
    if( auto check = TraceQuestion( request ) ) return check->Question();
    if( DcStripTopic( request ) ) return DcStripQuestion( request );
    if( request.size() > 128 ) return {};
    const auto prompt = LocalRequestPhrase( request );
    if( prompt == "check usb data paths" || prompt == "compare usb data paths"
        || prompt == "trace both usb data lines" || prompt == "are the usb data lines crossed" )
        return "Compare USB data paths";
    for( std::string_view start : { "check usb data paths within ", "compare usb data paths within " } )
    {
        const auto limit = LengthLimit( prompt, start, "mm" );
        if( !limit.empty() ) return "Compare USB data paths within " + limit + " mm";
    }
    if( auto width = MinimumWidthQuestion( prompt ); !width.empty() ) return width;
    if( prompt.starts_with( "compare " ) || prompt.starts_with( "check " ) )
    {
        static const std::regex series( "(?:compare|check) (?:paths|lengths) through r([0-9]{1,8}) and r([0-9]{1,8}) within ([0-9.]+ ?mm)" );
        std::smatch parts;
        if( std::regex_match( prompt, parts, series ) )
        {
            const auto limit = LengthLimit( parts[3].str(), "", "mm" );
            if( !limit.empty() )
                return "Compare paths through R" + parts[1].str() + " and R" + parts[2].str()
                        + " within " + limit + " mm";
        }
    }
    for( std::string_view prefix : { "check direct paths within ", "compare direct paths within ",
                                     "are the other direct paths within " } )
    {
        const auto limit = LengthLimit( prompt, prefix, "mm" );
        if( !limit.empty() ) return "Check direct paths within " + limit + " mm";
    }
    const auto last = request.find_last_not_of( " \t\r\n" );
    if( last == request.npos ) return {};
    auto end = last + 1;
    if( request[last] == '?' ) --end;
    const auto split = request.find_last_of( " \t", end - 1 );
    if( split == request.npos || split + 1 >= end ) return {};
    const auto phrase = LocalRequestPhrase( request.substr( 0, split ) );
    const auto name = request.substr( split + 1, end - split - 1 );
    if( name.size() > 80 || name.back() == '.' || name.find_first_of( "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz" ) == name.npos
        || name.find_first_not_of( "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz._+-/[]()" ) != name.npos )
        return {};
    if( phrase == "find nearest vias on" || phrase == "find the nearest vias on"
        || phrase == "how far are the nearest vias on" )
        return "Find nearest vias on " + name;
    if( phrase == "measure spacing to" || phrase == "measure the gap to"
        || phrase == "how close is this net to" || phrase == "how close are these tracks to" )
        return "Measure spacing to " + name;
    for( std::string_view prefix : { "measure parallel runs within ", "show parallel runs within ",
                                     "how much runs parallel within " } )
    {
        const auto limit = LengthLimit( phrase, prefix, "mm of" );
        if( limit.find_first_of( "123456789" ) != limit.npos )
            return "Measure parallel runs within " + limit + " mm of " + name;
    }
    for( std::string_view prefix : { "check length within ", "is this length within ",
                                     "is this trace length within ", "is this net's length within " } )
    {
        const auto limit = LengthLimit( phrase, prefix, "mm of" );
        if( !limit.empty() ) return "Check length within " + limit + " mm of " + name;
    }
    return {};
}

// Only reuse the canonical local question from a checked read. Retain the exact
// resistor references or net spelling. Never parse a tool answer as an instruction.
inline bool IsLengthRead( const std::string& previous )
{
    return ( previous.starts_with( "Compare USB data paths" ) || previous.starts_with( "Compare paths through " )
             || previous.starts_with( "Check direct paths within " ) || previous.starts_with( "Check length within " ) )
           && TrackQuestion( previous ) == previous;
}

inline std::string RevisedLength( const std::string& previous, const std::string& request )
{
    if( request.size() > 96 || !IsLengthRead( previous ) ) return {};
    auto prompt = LocalRequestPhrase( request );
    if( prompt.ends_with( " instead" ) ) prompt.resize( prompt.size() - 8 );
    for( std::string_view prefix : { "are they within ", "within ", "use ", "what about ", "try ",
                                     "check against ", "change the tolerance to " } )
    {
        const auto limit = LengthLimit( prompt, prefix, "mm" );
        if( limit.empty() ) continue;
        const auto of = previous.find( " mm of " );
        const auto revised = previous.substr( 0, previous.find( " within " ) ) + " within " + limit + " mm"
                             + ( of == previous.npos ? std::string{} : previous.substr( of + 3 ) );
        return TrackQuestion( revised );
    }
    return {};
}

inline constexpr char PCB_FILL_REVIEW[] = "Inspect adjacent zone fill";
inline constexpr char PCB_VIA_EXCLUSIONS[] = "Inspect via exclusions";

inline constexpr char PCB_BYPASS_REVIEW[] = "Check selected supply bypass";

// Only a complete local question can select a pad. Never redirect an
// addressed reading to the current selection or give it edit authority.
struct PAD_QUESTION
{
    std::string terminal;
    std::string operation;
};

inline PAD_QUESTION AddressedPadQuestion( const std::string& request )
{
    if( request.size() > 128 ) return {};
    // Keep the original units. Normalise only the part of the sentence
    // that identifies the pad. The same limit parser handles a clicked pad.
    const auto at = request.find( " at " );
    if( at != request.npos )
    {
        const auto lead = LocalRequestPhrase( request.substr( 0, at ) );
        for( std::string_view prefix : { "check trace from ", "check the trace from ", "check the path from ",
                                         "check width and drop from ", "review the trace from " } )
        {
            if( !lead.starts_with( prefix ) ) continue;
            auto terminal = SheetTerminal( std::string_view( lead ).substr( prefix.size() ), false, false );
            const auto check = TraceQuestion( "Check trace" + request.substr( at ) );
            if( !terminal.empty() && check ) return { std::move( terminal ), check->Question() };
            return {};
        }
    }
    const auto words = LocalRequestPhrase( request );
    struct FORM { std::string_view prefix, suffix; const char* operation; };
    constexpr FORM forms[] = {
        { "where does ", " go on the schematic", PCB_PIN_SHEETS },
        { "where does ", " go", PCB_PIN_SHEETS }, { "which sheet is ", " on", PCB_PIN_SHEETS },
        { "what connects to ", "", PCB_PIN_SHEETS }, { "trace pad ", "", PCB_PIN_SHEETS },
        { "check decoupling on ", "", PCB_BYPASS_REVIEW }, { "check decoupling for ", "", PCB_BYPASS_REVIEW },
        { "check the bypass capacitor for ", "", PCB_BYPASS_REVIEW },
        { "how far is the bypass cap from ", "", PCB_BYPASS_REVIEW },
        { "what copper is under the net at ", "", PCB_FILL_REVIEW },
        { "where are vias blocked on the net at ", "", PCB_VIA_EXCLUSIONS },
        { "check the return path for ", "", PCB_FILL_REVIEW },
        { "show the fill under the net at ", "", PCB_FILL_REVIEW }
    };
    for( auto [prefix, suffix, operation] : forms )
    {
        if( !words.starts_with( prefix ) || !words.ends_with( suffix ) || words.size() <= prefix.size()+suffix.size() )
            continue;
        auto terminal = SheetTerminal( std::string_view( words ).substr( prefix.size(),
                                       words.size()-prefix.size()-suffix.size() ), false, false );
        if( !terminal.empty() ) return { std::move( terminal ), operation };
    }
    return {};
}

inline bool ViaAreaQuestion( const std::string& request )
{
    if( request.size() > 128 ) return false;
    const auto text = LocalRequestPhrase( request );
    return text == "inspect via exclusions" || text == "where are vias blocked on this net"
        || text == "where are vias forbidden on the selected net" || text == "show via keepouts"
        || text == "check via keepouts on this net" || text == "where can't i put a via on this net";
}

inline bool FillQuestion( const std::string& request )
{
    if( request.size() > 128 ) return false;
    const auto words = LocalRequestPhrase( request );
    if( words == "inspect adjacent zone fill" || words == "check the return path"
        || words == "check return path" || words == "show gaps in the plane" ) return true;
    for( const char* target : { "this net", "this trace", "the selected net", "the selected track" } )
    {
        const std::string subject( target );
        if( words == "what copper is under " + subject || words == "what is under " + subject
            || words == "check the return path for " + subject || words == "show the fill under " + subject
            || words == "where does the adjacent fill stop on " + subject
            || words == "does " + subject + " cross a gap in the ground plane"
            || words == "does " + subject + " cross a plane split" ) return true;
    }
    return false;
}

inline bool BypassQuestion( const std::string& request )
{
    if( request.size() > 128 ) return false;
    const auto phrase = LocalRequestPhrase( request );
    if( phrase == "check decoupling" || phrase == "check the decoupling on this pin"
        || phrase == "check decoupling on this supply" || phrase == "check selected supply bypass" )
        return true;
    for( std::string_view type : { "bypass", "decoupling" } )
    {
        for( std::string_view device : { "capacitor", "cap" } )
        {
            const auto component = std::string( type ) + " " + std::string( device );
            if( phrase == "check the " + component || phrase == "how far is the " + component
                || phrase == "where is the " + component + " for this pin"
                || phrase == "is the " + component + " close to this pin"
                || phrase == "how far is this pin from its " + component
                || phrase == "how far is the " + component + " from this pin" )
                return true;
        }
    }
    return false;
}

inline bool PcbClassQuestion( const std::string& request )
{
    if( request.size() > 128 ) return false;
    const auto text = LocalRequestPhrase( request );
    for( const std::string target : { "this net", "the selected net" } )
        if( text == "what netclass is " + target + " in" || text == "which class is " + target + " in"
            || text == "show routing rules for " + target || text == "what is the class width for " + target
            || text == "do the traces on " + target + " match the class width"
            || text == "compare " + target + " with its netclass" )
            return true;
    return false;
}

// The worker confirms a subject only after a successful read. A selected
// pad remains selection-bound even when we now know its reference.
inline std::string SnapshotSubject( const std::string& message )
{
    constexpr std::string_view prefix = "Read saved ";
    if( message.size() > 128 || !message.starts_with( prefix ) ) return {};
    const auto tail = message.substr( prefix.size() );
    const auto ref = SheetQuestionReference( "Check sheet " + tail );
    if( !ref.empty() && ( tail == ref + ".supplies" || tail == ref + ".setting" || tail == ref + ".startup" ) )
        return ref;
    return {};
}

inline std::string SnapshotFollowup( const std::string& message, const std::string& request )
{
    if( request.size() > 128 ) return {};
    const auto ref = SnapshotSubject( message );
    if( ref.empty() ) return {};
    const auto name = ref == "selected" ? std::string( "this part" ) : ref;
    const auto operation = SheetSubjectFollowup( request );
    if( operation == "startup" ) return "Check startup on " + name;
    if( operation == "setting" ) return "How is the output of " + name + " set";
    if( operation == "supplies" ) return "What powers " + name;
    return {};
}

// These reads have no selection, mutation or model dependency. The other
// snapshot tools still require the detached project opened by the picker.
inline bool DirectProjectQuestion( const std::string& request )
{
    const auto question = SnapshotQuestion( request );
    return question == PCB_FIRST_REVIEW || question == PCB_ASSEMBLY_REVIEW
           || question == PCB_POWER_REVIEW || question == PCB_SHEET_LINKS
           || SavedOrderQuestion( question );
}

inline bool ProjectSnapshotQuestion( const std::string& request )
{
    const auto question = SnapshotQuestion( request );
    return ContactQuestion( question ) || PlacementObservation( question ) || SavedOrderQuestion( question )
           || question == PCB_FIRST_REVIEW || question == PCB_POWER_REVIEW || question == PCB_SHEET_LINKS
           || question == PCB_POSITION_SCOPE || question == PCB_ASSEMBLY_REVIEW
           || ( question.starts_with( "Read saved " ) && !question.starts_with( "Read saved selected." ) );
}

// Local questions, using the same parser as the composer. Labels are also
// the submitted conversation text. Do not include drafts or file contents.
inline constexpr std::array<const char*, 5> SAVED_BOARD_QUESTIONS{
    "Where should I start on this board?", "Check power connections", "Check schematic links",
    "Check parts before ordering", "Check pick and place"
};
inline constexpr std::array<const char*, 5> SAVED_PAD_QUESTIONS{
    "Which sheet is this pad on?", "Compare this net with the schematic",
    "What powers this part?", "Check startup on this part", "Check USB data paths"
};

inline bool IsPcbNetInspectionRequest( const std::string& request )
{
    if( request.size() > 128 ) return !DcStripQuestion( request ).empty();
    const auto phrase = LocalRequestPhrase( request );
    if( PcbClassQuestion( request ) || FillQuestion( request ) || ViaAreaQuestion( request )
        || BypassQuestion( request ) || !SnapshotQuestion( request ).empty() || !TrackQuestion( request ).empty() ) return true;
    // Match the whole request. Additional clauses, named nets and edits need their own review.
    for( std::string_view subject : { "this net", "the selected net" } )
    {
        const std::string target( subject );
        if( phrase == "what widths are used on " + target || phrase == "which layers does " + target + " use"
            || phrase == "how wide are the tracks on " + target || phrase == "how wide are the traces on " + target
            || phrase == "show the track widths on " + target || phrase == "do the widths match on " + target )
            return true;
    }
    for( std::string_view fixed : { "net details", "selected net details", "show net details",
                                    "show selected net details", "show details for the selected net", "show details for this net",
                                    "what is on the selected net", "what is on this net", "what's on this net",
                                    "which pads are on the selected net", "which pads are on this net",
                                    "how long is this net", "how long are the tracks on this net",
                                    "show paths from this pad", "measure this net" } )
        if( phrase == fixed ) return true;
    for( std::string_view verb : { "inspect ", "describe ", "show " } )
        if( phrase.starts_with( verb ) )
        {
            const auto target = phrase.substr( verb.size() );
            return target == "selected net" || target == "the selected net" || target == "this net";
        }
    return false;
}

enum class PAD_COMPARISON_REQUEST { OTHER, COMPARE, SEPARATE };

// Explicit local inspection only. Recognize the prefix even on a malformed
// address so a compound instruction cannot leak into a different operation.
inline std::optional<std::string> AddressedComparison( const std::string& request )
{
    const auto phrase = LocalRequestPhrase( request );
    constexpr std::string_view prefix = "compare pad ";
    if( phrase == "compare pad" ) return std::string{};
    if( !phrase.starts_with( prefix ) ) return std::nullopt;
    return SheetTerminal( std::string_view( phrase ).substr( prefix.size() ), false, false );
}

inline std::string PadComparisonDraft( const std::string& draft, const std::string& reference,
                                      const std::string& number = "1" )
{
    const auto address = reference + "." + number;
    const auto message = "Compare pad " + address;
    return draft.empty() && AddressedComparison( message ) == address ? message : draft;
}

inline PAD_COMPARISON_REQUEST PadComparisonRequest( const std::string& request )
{
    if( request.size() > 2048 ) return PAD_COMPARISON_REQUEST::OTHER;
    if( const auto pad = AddressedComparison( request ) )
        return pad->empty() ? PAD_COMPARISON_REQUEST::SEPARATE : PAD_COMPARISON_REQUEST::COMPARE;
    const auto phrase = LocalRequestPhrase( request );
    for( std::string_view question : { "compare the selected pad with the saved schematic",
                                      "compare the selected pad with the schematic",
                                      "compare this pad with the saved schematic", "compare this pad with the schematic",
                                      "which schematic pin belongs to this pad", "which schematic pin belongs to the selected pad" } )
    {
        if( phrase == question ) return PAD_COMPARISON_REQUEST::COMPARE;
        if( phrase.find( question ) != phrase.npos ) return PAD_COMPARISON_REQUEST::SEPARATE;
    }
    return PAD_COMPARISON_REQUEST::OTHER;
}

inline bool IsSchematicPcbNavigation( const std::string& request )
{
    if( request.size() > 128 ) return false;
    const auto phrase = LocalRequestPhrase( request );
    for( std::string_view action : { "show me the board", "show me the pcb", "show the board", "show the pcb",
                                     "open the board", "open the pcb", "open pcb", "switch to the pcb",
                                     "switch to the board", "go to the pcb", "go to the board" } )
        if( phrase == action ) return true;
    return false;
}

inline bool IsFootprintTransferRequest( const std::string& request )
{
    return PcbCommandName( request ) == "review footprints";
}

struct REPORTED_PAD
{
    std::string id, reference, number;
};

struct REPORTED_PAD_PAIR
{
    std::string net;
    std::array<REPORTED_PAD, 2> pads;
    std::array<int, 4> bounds;
};

struct ROUTE_SEGMENT
{
    std::string uuid, layer;
    std::array<int, 2> start, end;
    int width;
    std::string net{};
};

using PAD_GROUPS = std::map<std::string, std::vector<std::vector<std::string>>>;

// Existing plated pins followed by surface pads, front then back.
// Each must be a distinct isolated island in the editor's original capture.
inline std::vector<std::string> PlatedJoinPads( const std::vector<std::vector<std::string>>& groups,
                                                const std::set<std::string>& front,
                                                const std::set<std::string>& back )
{
    std::set<std::string> seen;
    std::vector<std::string> result, top, bottom;
    for( const auto& part : groups )
    {
        if( part.size() != 1 || part[0].empty() || !seen.insert( part[0] ).second ) return {};
        const auto& id = part[0];
        const bool f = front.contains( id ), b = back.contains( id );
        if( !f && !b ) return {};
        if( f && b ) result.push_back( id );
        else ( f ? top : bottom ).push_back( id );
    }
    if( result.empty() || top.empty() || bottom.empty() ) return {};
    result.insert( result.end(), top.begin(), top.end() );
    result.insert( result.end(), bottom.begin(), bottom.end() );
    return result;
}

struct ROUTE_VIA
{
    std::string uuid, net;
    std::array<int,2> at;
    int diameter, drill;
};

enum class ROUTE_VIEW { BOTH, FRONT, BACK };

struct ROUTE
{
    static constexpr std::size_t MAX_SEGMENTS = 5;
    static constexpr std::size_t MAX_COMBINED_SEGMENTS = 96;
    std::string selection, net;
    std::vector<ROUTE_SEGMENT> segments;
    bool combined = false;
    int sourceOpens = 0, remainingOpens = 0;
    std::vector<std::string> affectedNets{};
    PAD_GROUPS padGroups{};
    bool outerFaces = false;
    ROUTE_VIEW preview = ROUTE_VIEW::BOTH;
    std::optional<ROUTE_VIA> via{};
    std::optional<ROUTE_VIA> returnVia{};

    bool selectedVia = false;
    bool planePreview = false;  // Set by the editor capture, never by the worker or a model.
    bool checkedCopy = false;   // Requires the pinned source + candidate refill evidence.
    bool terminalEscape = false; // One new hole from a retained pair to a plated pad.

    bool MatchesViaRequest( const std::string& command ) const
    {
        const bool bridge = IsBridgeRequest( command );
        return selectedVia == IsSelectedDrill( command )
               && terminalEscape == ( command == PCB_AUTO_ROUTE_TERMINAL )
               && via.has_value() == ( command == PCB_AUTO_ROUTE_VIA || bridge || selectedVia || terminalEscape )
               && returnVia.has_value() == bridge;
    }

    bool HasBothFaces() const
    {
        if( !outerFaces || !combined ) return false;
        bool front = false, back = false;
        for( const auto& track : segments )
        {
            front |= track.layer == "F.Cu";
            back |= track.layer == "B.Cu";
        }
        return front && back;
    }

    bool Shows( const ROUTE_SEGMENT& track ) const
    {
        return preview == ROUTE_VIEW::BOTH || ( preview == ROUTE_VIEW::FRONT && track.layer == "F.Cu" )
                || ( preview == ROUTE_VIEW::BACK && track.layer == "B.Cu" );
    }

    bool WidthAllowed( int width, int effectiveDefault, bool inherit ) const
    {
        return effectiveDefault > 0 && ( width == effectiveDefault || ( !combined && inherit && width > effectiveDefault ) );
    }

    using POINT_IU = std::array<int, 2>;

    // The protected trace already supplies the other half of this connection.
    bool FinishesVia( const std::string& name, const std::string& side,
                      POINT_IU via, POINT_IU pad ) const
    {
        if( !combined || !outerFaces || via == pad ) return false;
        std::vector<POINT_IU> path;
        for( const auto& s : segments )
        {
            if( s.net != name ) continue;
            if( s.layer != side ) return false;
            if( path.empty() ) path.push_back( s.start );
            if( path.back() != s.start || std::find( path.begin(), path.end(), s.end ) != path.end() )
                return false;
            path.push_back( s.end );
        }
        return !path.empty() && ( ( path.front() == via && path.back() == pad )
                               || ( path.front() == pad && path.back() == via ) );
    }

    // Require two ordered, simple chains with a single common endpoint.
    // The native board check independently binds all three ends to real lands.
    std::optional<std::array<POINT_IU,3>> PlatedEnds( const std::string& name ) const
    {
        std::array<std::vector<POINT_IU>,2> chains;
        for( const auto& s : segments )
        {
            if( s.net != name ) continue;
            auto& path = chains[s.layer == "F.Cu" ? 0 : 1];
            if( path.empty() ) path.push_back( s.start );
            if( path.back() != s.start || std::find( path.begin(), path.end(), s.end ) != path.end() )
                return {};
            path.push_back( s.end );
        }
        const auto& [a,b] = chains;
        if( a.empty() || b.empty() ) return {};
        for( auto pin : { a.front(), a.back() } )
        {
            if( pin != b.front() && pin != b.back() ) continue;
            const auto front = pin == a.front() ? a.back() : a.front();
            const auto back = pin == b.front() ? b.back() : b.front();
            if( front != back ) return std::array<POINT_IU,3>{ pin, front, back };
        }
        return {};
    }

    bool JoinsVia( const std::string& name, POINT_IU front, POINT_IU back ) const
    {
        if( !combined || !outerFaces || !via || returnVia || via->net != name ) return false;
        const auto ends = PlatedEnds( name );
        return ends && ( *ends )[0] == via->at && ( *ends )[1] == front && ( *ends )[2] == back;
    }

    // Traverse in proposal order. The two front pads may be supplied in
    // either order, but each layer change must occur at its declared drill.
    bool BridgeLegs( const std::string& name, POINT_IU a, POINT_IU b ) const
    {
        if( !combined || !outerFaces || !via || !returnVia || via->net != name || returnVia->net != name
            || segments.size() < 3 || segments.size() > MAX_COMBINED_SEGMENTS || a == b
            || segments.front().layer != "F.Cu" ) return false;
        auto point = segments.front().start;
        if( point != a && point != b ) return false;
        const auto target = point == a ? b : a;
        std::set<POINT_IU> front{ point }, back;
        int changes = 0;
        for( const auto& s : segments )
        {
            if( s.net != name || s.start != point || ( s.layer != "F.Cu" && s.layer != "B.Cu" ) ) return false;
            const bool onBack = s.layer == "B.Cu";
            auto& visited = onBack ? back : front;
            if( onBack != ( changes == 1 ) )
            {
                if( changes == 2 || point != ( changes == 0 ? via : returnVia )->at
                    || !visited.insert( point ).second ) return false;
                ++changes;
            }
            if( !visited.insert( s.end ).second ) return false;
            point = s.end;
        }
        return changes == 2 && point == target;
    }

    using CONTACTS = std::array<std::set<POINT_IU>, 2>;

    // A through-hole terminal can be reached on just one face. The other
    // face is still an obstacle. Only count explicit ends of proposed tracks.
    bool HasTrackEnd( const std::string& name, const std::string& layer, const POINT_IU& center ) const
    {
        return std::any_of( segments.begin(), segments.end(), [&]( const auto& s ){
            return s.net == name && s.layer == layer && ( s.start == center || s.end == center );
        } );
    }

    // Multi-load connections require a connected acyclic graph on each face.
    // Only the board can tell us which vertices are actual pad centres.
    bool PlatedTrees( const std::string& name, const CONTACTS* lands = nullptr ) const
    {
        std::array<std::map<POINT_IU, std::vector<POINT_IU>>, 2> graphs;
        for( const auto& s : segments )
        {
            if( s.net != name ) continue;
            if( s.layer != "F.Cu" && s.layer != "B.Cu" ) return false;
            auto& graph = graphs[s.layer == "F.Cu" ? 0 : 1];
            graph[s.start].push_back( s.end );
            graph[s.end].push_back( s.start );
        }
        for( size_t i = 0; i < graphs.size(); ++i )
        {
            const auto& graph = graphs[i];
            if( graph.size() < 2 ) return false;
            std::set<POINT_IU> reached;
            std::vector<POINT_IU> todo{ graph.begin()->first };
            size_t degree = 0;
            while( !todo.empty() )
            {
                const auto pt = todo.back();
                todo.pop_back();
                if( !reached.insert( pt ).second ) continue;
                const auto& adjacent = graph.at( pt );
                if( lands && adjacent.size() == 1 && !lands->at( i ).contains( pt ) ) return false;
                degree += adjacent.size();
                todo.insert( todo.end(), adjacent.begin(), adjacent.end() );
            }
            if( reached.size() != graph.size() || degree != 2 * ( graph.size() - 1 ) ) return false;
            if( lands )
                for( const auto& pad : lands->at( i ) )
                    if( !reached.contains( pad ) ) return false;
        }
        // Coincident projections alone never authorize a join. When actual
        // lands are supplied, exactly one pad must be present on both faces.
        if( lands )
            return std::count_if( lands->front().begin(), lands->front().end(),
                    [&]( const auto& p ){ return lands->back().contains( p ); } ) == 1;
        return std::any_of( graphs.front().begin(), graphs.front().end(),
                [&]( const auto& entry ){ return graphs.back().contains( entry.first ); } );
    }

    bool IsCombinedCopper() const
    {
        if( !combined || selection.empty() || !net.empty() || segments.empty()
            || segments.size() > MAX_COMBINED_SEGMENTS || affectedNets.empty() || padGroups.empty()
            || remainingOpens < 0 || sourceOpens <= remainingOpens
            || !std::is_sorted( affectedNets.begin(), affectedNets.end() )
            || std::adjacent_find( affectedNets.begin(), affectedNets.end() ) != affectedNets.end() )
            return false;
        if( selectedVia && ( !via || !outerFaces || sourceOpens - remainingOpens != 1 ) ) return false;
        if( terminalEscape && ( !via || returnVia || selectedVia || planePreview || selection != "[]" ) )
            return false;
        if( outerFaces && !selectedVia && remainingOpens != 0 ) return false;
        std::map<std::string, std::set<std::string>> faces;
        std::set<std::string> ids, routed;
        for( const auto& s : segments )
        {
            const auto dx = std::abs( std::int64_t( s.end[0] ) - s.start[0] );
            const auto dy = std::abs( std::int64_t( s.end[1] ) - s.start[1] );
            if( s.net.empty() || !padGroups.contains( s.net ) || s.uuid.size() != 36
                || !ids.insert( s.uuid ).second || ( s.layer != "F.Cu" && s.layer != "B.Cu" )
                || ( !outerFaces && s.layer != segments.front().layer ) || s.width <= 0
                || s.start == s.end || ( dx && dy && dx != dy ) )
                return false;
            faces[s.net].insert( s.layer );
            routed.insert( s.net );
        }
        if( returnVia && ( !via || via->diameter != returnVia->diameter || via->drill != returnVia->drill ) )
            return false;
        const auto validHole = [&]( const ROUTE_VIA& hole ){
            return hole.uuid.size() == 36 && ids.insert( hole.uuid ).second && routed.contains( hole.net )
                   && hole.drill > 0 && hole.diameter > hole.drill;
        };
        if( via && ( !outerFaces || ( !selectedVia && sourceOpens != 1 ) || routed.size() != 1 || !HasBothFaces()
                     || !validHole( *via ) || ( returnVia && !validHole( *returnVia ) ) ) ) return false;
        int gaps = static_cast<int>( routed.size() );
        for( const auto& [name, sides] : faces )
        {
            if( sides.size() == 1 ) continue;
            const auto& finalGroups = padGroups.at( name );
            if( !outerFaces || finalGroups.size() != 1 ) return false;
            const auto& pins = finalGroups.front();
            if( via )
            {
                if( pins.size() != ( terminalEscape ? 3u : 2u )
                    || std::any_of( pins.begin(), pins.end(), []( const auto& id ){ return id.empty(); } )
                    || std::set<std::string>( pins.begin(), pins.end() ).size() != pins.size() ) return false;
                if( returnVia )
                {
                    if( !BridgeLegs( name, segments.front().start, segments.back().end ) ) return false;
                }
                else
                {
                    const auto ends = PlatedEnds( name );
                    if( !ends || ( *ends )[0] != via->at ) return false;
                }
                continue;
            }
            if( pins.size() < 3 || pins.size() > MAX_COMBINED_SEGMENTS + 1
                || std::set<std::string>( pins.begin(), pins.end() ).size() != pins.size()
                || ( pins.size() == 3 ? !PlatedEnds( name ) : !PlatedTrees( name ) ) ) return false;
            gaps += static_cast<int>( pins.size() ) - 2;
        }
        if( sourceOpens < gaps ) return false;
        return std::equal( routed.begin(), routed.end(), affectedNets.begin(), affectedNets.end() );
    }

    bool IsAdditiveCopper() const
    {
        if( combined )
            return IsCombinedCopper();
        if( via || returnVia || outerFaces || selection.empty() || net.empty() || segments.empty() || segments.size() > MAX_SEGMENTS )
            return false;
        std::set<std::string> ids;
        std::set<std::array<int, 2>> vertices{ segments.front().start };
        auto previous = segments.front().start;
        for( const auto& s : segments )
        {
            if( s.uuid.size() != 36 || s.uuid == selection || !ids.insert( s.uuid ).second
                || ( s.layer != "F.Cu" && s.layer != "B.Cu" ) || s.layer != segments.front().layer
                || s.width <= 0 || s.width != segments.front().width || s.start != previous
                || !vertices.insert( s.end ).second )
                return false;
            previous = s.end;
        }
        return true;
    }

    bool IsBackViaPath() const
    {
        if( combined || !IsAdditiveCopper() || segments.front().layer != "B.Cu" )
            return false;
        int lastX = 0, lastY = 0;
        for( const auto& s : segments )
        {
            const auto dx = std::int64_t( s.end[0] ) - s.start[0];
            const auto dy = std::int64_t( s.end[1] ) - s.start[1];
            if( dx && dy && std::abs( dx ) != std::abs( dy ) ) return false;
            const int x = ( dx > 0 ) - ( dx < 0 ), y = ( dy > 0 ) - ( dy < 0 );
            if( x * lastX + y * lastY < 0 ) return false;
            lastX = x;
            lastY = y;
        }
        return true;
    }
};

inline bool IsIndicatorRequest( const std::string& request )
{
    return request.rfind( "Indicator ", 0 ) == 0;
}

// This literal local operation never comes from a model or a prior reading.
// Do not run its case-sensitive markings through LocalRequestPhrase.
inline bool IsCapacitorChange( const std::string& text )
{
    for( std::string_view lead : { "Change C", "change C", "Set C", "set C" } )
        if( text.starts_with( lead ) && text.size() > lead.size()
            && text[lead.size()] >= '1' && text[lead.size()] <= '9' ) return true;
    return false;
}

inline bool IsPassiveChange( const std::string& text )
{
    return IsCapacitorChange( text ) || text.starts_with( "Change R" ) || text.starts_with( "change R" )
        || text.starts_with( "Set R" ) || text.starts_with( "set R" );
}

// The staged 10.0.8 host calls this name to choose the capture path.
// All selection and edit checks below use the actual part family.
inline constexpr char INSPECT_CAPACITOR[] = "Inspect selected capacitor context";
inline bool IsResistorChange( const std::string& text )
{
    return text == INSPECT_CAPACITOR || IsPassiveChange( text );
}

// Exact 10^-5 pF units. Eight integer digits at most, scale <= 10^11.
inline std::uint64_t CapacitorUnits( std::string_view value )
{
    if( value.ends_with( "F" ) ) value.remove_suffix( 1 );
    if( value.empty() ) return 0;
    const char unit = value.back();
    if( unit != 'p' && unit != 'n' && unit != 'u' ) return 0;
    value.remove_suffix( 1 );
    const auto decimal = value.find( '.' );
    const size_t whole = decimal == value.npos ? value.size() : decimal;
    const size_t places = decimal == value.npos ? 0 : value.size() - whole - 1;
    if( whole < 1 || whole > 8 || places > 5 || ( decimal != value.npos && !places ) ) return 0;
    std::uint64_t amount = 0;
    for( size_t i = 0; i < value.size(); ++i )
    {
        if( i == decimal ) continue;
        if( value[i] < '0' || value[i] > '9' ) return 0;
        amount = amount * 10 + ( value[i] - '0' );
    }
    for( size_t i = places; i < 5; ++i ) amount *= 10;
    return amount * ( unit == 'u' ? 1000000 : unit == 'n' ? 1000 : 1 );
}

// Recognize the subject before considering a hosted request. Only the
// explicit local grammar below can turn it into a reviewable draft.
inline bool ShortPassiveTopic( const std::string& text, const std::string& family, char prefix )
{
    if( text.size() > 128 || text.find( " from " ) != text.npos ) return false;
    const auto phrase = LocalRequestPhrase( text );
    for( std::string_view verb : { "set ", "change " } )
    {
        if( !phrase.starts_with( verb ) ) continue;
        const auto rest = phrase.substr( verb.size() );
        return rest.starts_with( "this " + family + " " ) || rest.starts_with( "the selected " + family + " " )
               || ( rest.size() >= 2 && rest[0] == prefix && rest[1] >= '0' && rest[1] <= '9' );
    }
    return false;
}

inline bool ShortCapacitorTopic( const std::string& text ) { return ShortPassiveTopic( text, "capacitor", 'c' ); }
inline bool ShortResistorTopic( const std::string& text ) { return ShortPassiveTopic( text, "resistor", 'r' ); }

inline std::string PassiveDraftMark( const std::string& text, const std::string& reference,
                                     const std::string& family )
{
    const auto split = text.find( " to " );
    if( split == text.npos ) return {};
    const auto lead = text.substr( 0, split );
    for( const std::string verb : { "Set ", "set ", "Change ", "change ", "Please set ", "Please change ",
                                    "please set ", "please change " } )
    {
        if( lead != verb + reference && lead != verb + "this " + family && lead != verb + "the selected " + family )
            continue;
        auto value = text.substr( split + 4 );
        if( value.ends_with( '.' ) ) value.pop_back();
        return value;
    }
    return {};
}

inline std::string BindCapacitorDraft( const std::string& text, const std::string& reference,
                                       const std::string& previous )
{
    if( !ShortCapacitorTopic( text ) || reference.size() < 2 || reference.size() > 7
        || reference.front() != 'C' || reference[1] == '0'
        || reference.find_first_not_of( "0123456789", 1 ) != reference.npos
        || !CapacitorUnits( previous ) ) return {};
    auto value = PassiveDraftMark( text, reference, "capacitor" );
    if( value.empty() ) return {};
    const auto unit = value.find_first_not_of( "0123456789." );
    if( unit == value.npos || !unit ) return {};
    if( value[unit] == ' ' && value.find_first_of( "pnu", unit + 1 ) == unit + 1 )
        value.erase( unit, 1 );
    const auto amount = CapacitorUnits( value );
    if( !amount || amount == CapacitorUnits( previous ) ) return {};
    // Keep the exact SI prefix. Omit only the optional F to fit the field.
    if( value.size() > previous.size() && value.ends_with( 'F' ) ) value.pop_back();
    if( value.size() > previous.size() ) return {};
    return "Change " + reference + " from " + previous + " to " + value;
}

inline bool ResistorMarking( const std::string& value )
{
    const auto unit = value.find_first_of( "RkKM" );
    const auto first = value.find_first_not_of( "0123456789" );
    if( unit == value.npos || !first || first > 6 || value.find_first_of( "123456789" ) == value.npos )
        return false;
    if( first == unit )
        return value.size() - unit <= 5 && value.find_first_not_of( "0123456789", unit + 1 ) == value.npos;
    return value[first] == '.' && unit > first + 1 && unit - first <= 5 && unit + 1 == value.size()
        && value.find_first_not_of( "0123456789", first + 1 ) == unit;
}

// A whole-ohm source field can form a draft. Only the checked loaded-divider
// workflow can return it for approval. New values always need explicit units.
inline bool WholeOhmSource( const std::string& text )
{
    return !text.empty() && text.size() <= 6 && text.front() != '0'
        && text.find_first_not_of( "0123456789" ) == text.npos;
}

// Bind a concise local draft only to the currently selected stock part.
// The long form still checks the literal "from" value the user supplied.
inline std::string BindResistorDraft( const std::string& text, const std::string& reference,
                                      const std::string& previous )
{
    if( !ShortResistorTopic( text ) || reference.size()<2 || reference.size()>7 || reference.front()!='R'
        || reference[1]=='0' || reference.find_first_not_of( "0123456789", 1 ) != reference.npos
        || !( ResistorMarking( previous ) || WholeOhmSource( previous ) ) ) return {};
    auto value = PassiveDraftMark( text, reference, "resistor" );
    if( value.empty() ) return {};
    // Preserve the prefix exactly. No lowercasing, rounding or bare values.
    if( !ResistorMarking( value ) )
    {
        bool explicitOhm = false;
        for( std::string_view suffix : { "Ω", "ohms", "ohm", "Ohms", "Ohm" } )
        {
            if( !value.ends_with( suffix ) ) continue;
            value.resize( value.size()-suffix.size() );
            if( value.ends_with( ' ' ) ) value.pop_back();
            explicitOhm = true;
            break;
        }
        if( value.empty() ) return {};
        char prefix = 'R';
        if( value.back()=='k' || value.back()=='K' || value.back()=='M' )
        {
            prefix = value.back();
            value.pop_back();
            if( value.ends_with( ' ' ) ) value.pop_back();
        }
        else if( !explicitOhm ) return {};
        value += prefix;
    }
    if( !ResistorMarking( value ) ) return {};
    // An engineering marker makes the decimal explicit within a shorter label.
    if( const auto dot = value.find( '.' ); dot!=value.npos && value.size()>previous.size() )
    {
        value[dot] = value.back();
        value.pop_back();
    }
    // An explicit whole-ohm request can be spelled in kΩ without rounding.
    // Never interpret a bare replacement, body code or small-signal prefix.
    if( value.size() > previous.size() && value.ends_with( "R" ) && value.size() >= 5
        && WholeOhmSource( value.substr( 0, value.size()-1 ) ) )
    {
        value.pop_back();
        value.insert( value.size() - 3, 1, 'k' );
        while( value.back() == '0' ) value.pop_back();
    }
    if( value.size()>previous.size() || value==previous ) return {};
    return "Change " + reference + " from " + previous + " to " + value;
}

// Only a fully resolved, round-trippable output requirement may carry a
// literal tolerance into a value preview. Never accept a shorthand
// follow-up or an ordinary "Change R..." instruction as this proof.
inline bool SupplyBandQuestion( const std::string& question )
{
    const auto split = question.find( ".setting " );
    if( split == std::string::npos || split < 2 || split > 12 || question.size() > 64
        || question.find( " within " ) == std::string::npos ) return false;
    const auto ref = question.substr( 0, split );
    if( ref == "selected" ) return false;
    return SheetPinQuery( "Which resistor would set " + ref + " to " + question.substr( split + 9 ) ) == question;
}

inline bool TrialResistorMarking( const std::string& marking, bool supply )
{
    if( !supply ) return ResistorMarking( marking );
    return marking.ends_with( " 1%" ) && ResistorMarking( marking.substr( 0, marking.size()-3 ) );
}

// Tolerance in parts per million. Accept only the literal percentage in a
// verified, one-resistor comparison. Never derive a change from its summary.
inline int MarkedTolerancePpm( const std::string& percent )
{
    if( percent.size() < 2 || percent.size() > 8 || percent.back() != '%' ) return 0;
    const auto dot = percent.find( '.' );
    const auto whole = dot == percent.npos ? percent.size()-1 : dot;
    if( !whole || whole > 2 ) return 0;
    const size_t digits = dot == percent.npos ? 0 : percent.size()-dot-2;
    if( dot != percent.npos && ( !digits || digits > 4 ) ) return 0;
    int value = 0;
    for( size_t i=0; i+1<percent.size(); ++i )
    {
        if( i == dot ) continue;
        if( percent[i] < '0' || percent[i] > '9' ) return 0;
        value = value*10 + ( percent[i]-'0' );
    }
    for( size_t i=digits; i<4; ++i ) value *= 10;
    return value <= 200000 ? value : 0;
}

inline std::string PowerTrialPercent( const std::string& question )
{
    if( question.size() > 128 || !question.starts_with( "dc power " ) ) return {};
    static const std::string pin = "[a-z]{1,6}[1-9][0-9]{0,5}(?:[.:]| pin #?)[0-9]{1,6}";
    static const std::regex trial( "dc power (?:from " + pin + " to " + pin + "|between " + pin + " and " + pin +
            ") limit ([0-9]{1,6}(?:[.][0-9]{1,6})?) milliwatts? (?:each|per resistor) try one resistor at "
            "([0-9]{1,2}(?:[.][0-9]{1,4})?) ?% at ([0-9]{1,4}(?:[.][0-9]{1,6})?) ?v" );
    std::smatch m;
    if( !std::regex_match( question, m, trial )
        || m.str( 1 ).find_first_of( "123456789" ) == question.npos
        || m.str( 3 ).find_first_of( "123456789" ) == question.npos ) return {};
    const auto percent = m.str( 2 ) + "%";
    return MarkedTolerancePpm( percent ) ? percent : std::string();
}

inline bool OfferedTolerance( const std::string& label )
{
    static const std::set<std::string> menu{ "5%", "2%", "1%", "0.5%", "0.25%", "0.1%" };
    return menu.contains( label );
}

inline std::string SuggestedPowerCheck( const std::string& checked, const std::string& label )
{
    // The only possible handoff is another read. Keep every pin, limit and
    // drive from the submitted question. An explicit trial always wins.
    if( !OfferedTolerance( label ) || !IsNetworkPowerCheck( checked )
        || checked.find( " try " ) != std::string::npos ) return {};
    const auto next = SheetNetworkQuery( RevisedDifference( checked, { DIFFERENCE_CHANGE::TRIAL, label } ) );
    return PowerTrialPercent( next ) == label ? next : std::string{};
}

inline std::string TightenedMarking( const std::string& previous, const std::string& percent )
{
    const auto split = previous.find( ' ' );
    const int trial = MarkedTolerancePpm( percent );
    if( !trial || split == previous.npos || !ResistorMarking( previous.substr( 0, split ) )
        || trial >= MarkedTolerancePpm( previous.substr( split+1 ) ) ) return {};
    return previous.substr( 0, split+1 ) + percent;
}

// A PCB marking can be published only as part of a separate project.
// This receipt cannot authorize an edit to an open PCB.
struct PAIRED_MARKING
{
    size_t offset;
    std::string field, board, sourceDRC, candidateDRC, plot;
    bool operator==( const PAIRED_MARKING& ) const = default;
};

struct PASSIVE_CHANGE
{
    std::string selection, reference, symbol, previous, proposed, sourceHash, candidateHash, resultHash;
    bool checkedDivider = false;
    std::string rangeQuestion{};
    std::string pairedBoardHash{};
    std::map<std::string, std::string> stockModels{};

    std::optional<PAIRED_MARKING> marking{};

    static bool digest( const std::string& pin )
    {
        return pin.size() == 64 && pin.find_first_not_of( "0123456789abcdef" ) == pin.npos;
    }

    bool PairedPower() const
    {
        return marking && !PowerTrialPercent( rangeQuestion ).empty() && digest( pairedBoardHash )
            && marking->offset && marking->offset < 512 * 1024 && marking->field.size() == 36
            && digest( marking->board ) && marking->board != pairedBoardHash
            && digest( marking->sourceDRC ) && digest( marking->candidateDRC ) && digest( marking->plot )
            && stockModels.size() == 2
            && stockModels.contains( "3dmodels/Resistor_SMD.3dshapes/R_0603_1608Metric.step" )
            && stockModels.contains( "3dmodels/Connector_PinHeader_2.54mm.3dshapes/PinHeader_1x02_P2.54mm_Vertical.step" )
            && std::all_of( stockModels.begin(), stockModels.end(), []( const auto& m ){ return digest( m.second ); } );
    }

    // Do not accept an arbitrary replacement file from a worker. Reconstruct
    // the one quoted field from the protected original, then check both pins.
    std::string MarkedBoard( const std::string& board ) const
    {
        static const std::string prefix = "(property \"Value\" \"";
        if( !PairedPower() || !DigestMatches( board, pairedBoardHash ) || proposed.empty()
            || TightenedMarking( previous, PowerTrialPercent( rangeQuestion ) ) != proposed
            || marking->offset < prefix.size() || marking->offset >= board.size()
            || board.compare( marking->offset - prefix.size(), prefix.size(), prefix ) != 0
            || board.compare( marking->offset, previous.size()+1, previous + "\"" ) != 0 )
            return {};
        auto out = board;
        out.replace( marking->offset, previous.size(), proposed );
        return out.size() <= 512 * 1024 && DigestMatches( out, marking->board ) ? out : std::string{};
    }

    bool PairedSupply() const
    {
        return !marking && SupplyBandQuestion( rangeQuestion ) && digest( pairedBoardHash )
            && stockModels.size() >= 3 && stockModels.size() <= 6
            && stockModels.contains( "3dmodels/Resistor_SMD.3dshapes/R_0603_1608Metric.step" )
            && stockModels.contains( "3dmodels/Inductor_SMD.3dshapes/L_0805_2012Metric.step" )
            && stockModels.contains( "3dmodels/Package_TO_SOT_SMD.3dshapes/SOT-23-5.step" )
            && std::all_of( stockModels.begin(), stockModels.end(), [&]( const auto& m ){
                    return m.first.starts_with( "3dmodels/" ) && m.first.ends_with( ".step" )
                           && m.first.find( ".." ) == m.first.npos && digest( m.second );
               } );
    }

    bool Matches( const REVISION& state ) const
    {
        const auto& text = state.request;
        const bool cap = IsCapacitorChange( text );
        const bool supply = SupplyBandQuestion( rangeQuestion );
        const auto percent = PowerTrialPercent( rangeQuestion );
        const bool power = !percent.empty();
        if( !rangeQuestion.empty() && ( cap || checkedDivider || rangeQuestion.size() > 128
            || ( !supply && !power && ( !rangeQuestion.starts_with( "gain " )
                              || rangeQuestion.find( " choose " ) == std::string::npos ) ) ) )
            return false;
        if( marking && !PairedPower() ) return false;
        if( power && ( !text.starts_with( "Change R" )
                       || ( ( !pairedBoardHash.empty() || !stockModels.empty() ) && !PairedPower() )
                       || proposed.empty() || TightenedMarking( previous, percent ) != proposed ) ) return false;
        if( supply && ( !text.starts_with( "Change R" )
                        || ( ( !pairedBoardHash.empty() || !stockModels.empty() ) && !PairedSupply() ) ) )
            return false;
        return IsPassiveChange( text ) && reference.size() >= 2 && reference.size() <= 7
            && reference.front() == ( cap ? 'C' : 'R' ) && reference[1] != '0'
            && reference.find_first_not_of( "0123456789", 1 ) == reference.npos
            && ( power || proposed.size() <= previous.size() )
            && ( power || ( cap ? CapacitorUnits( previous ) && CapacitorUnits( proposed )
                       && CapacitorUnits( previous ) != CapacitorUnits( proposed )
                     : ( TrialResistorMarking( previous, supply ) || ( checkedDivider && WholeOhmSource( previous ) ) )
                       && TrialResistorMarking( proposed, supply ) ) )
            && previous != proposed && symbol.size() == 36 && !selection.empty() && selection == state.selection
            && text.substr( text.find( ' ' ) + 1 ) == reference + " from " + previous + " to " + proposed
            && DigestMatches( state.live, sourceHash ) && candidateHash.size() == 64
            && candidateHash != sourceHash && resultHash.size() == 64;
    }

    // A checked first-board revision can be copied only from the exact
    // readback. Existing-board edits require their own synchronization path.
    bool MatchesRangeCopy( const REVISION& state, const std::string& after ) const
    {
        return !rangeQuestion.empty() && pairedBoardHash.empty() && stockModels.empty()
               && Matches( state ) && !after.empty()
               && DigestMatches( after, candidateHash );
    }

    bool MatchesLayoutCopy( const REVISION& state, const std::string& after,
                            const std::string& boardHash ) const
    {
        return boardHash.size() == 64 && pairedBoardHash == boardHash
               && ( PairedPower() || PairedSupply() || ( rangeQuestion.empty() && stockModels.size() >= 2 && stockModels.size() <= 3 ) )
               && Matches( state ) && !after.empty() && DigestMatches( after, candidateHash );
    }
};

struct INDICATOR
{
    std::string selection;
    int minMv, maxMv, maxUa, resistanceOhm;
    std::vector<std::string> refs, nets, itemIds;
    std::array<int, 4> inkBounds;

    bool IsCheckedCircuit() const
    {
        return !selection.empty() && minMv > 0 && maxMv >= minMv && maxUa > 0
               && ( resistanceOhm == 2700 || resistanceOhm == 3300 )
               && std::set<std::string>( refs.begin(), refs.end() ).size() == 3 && refs.size() == 3
               && std::set<std::string>( nets.begin(), nets.end() ).size() == 3 && nets.size() == 3
               && !itemIds.empty() && itemIds.size() <= 64
               && std::set<std::string>( itemIds.begin(), itemIds.end() ).size() == itemIds.size()
               && inkBounds[0] < inkBounds[2] && inkBounds[1] < inkBounds[3];
    }
};

// The PCB adapter proves this complete receipt against a native replay on
// preview and again on approval. No model response can construct an edit here.
struct FOOTPRINT_TRANSFER
{
    std::string selection, sourceHash, candidateHash, receipt, resultHash;
};

struct RETURN_WIDTHS
{
    std::string net;
    std::array<std::string,4> terminals;
    std::vector<std::array<int,2>> path;
    std::vector<int> widths;
    int floor;
};

struct WIDTH_CHANGE
{
    std::string selection, net, liveHash, beforeHash, afterHash, resultHash;
    std::vector<std::array<int,2>> path;
    std::vector<int> widths;
    size_t changed;
    std::optional<RETURN_WIDTHS> paired = std::nullopt;

    std::string AppliedSummary() const
    {
        const std::string count = "Widened " + std::to_string( changed ) + " track section"
                                  + ( changed == 1 ? "" : "s" );
        if( paired )
            return count + " in the " + net + " and " + paired->net + " pair. Paths unchanged.";

        return count + " on " + net + ". Same path.";
    }

    bool ValidPaths() const
    {
        auto valid = []( const auto& points, const auto& sizes ){
            return !sizes.empty() && sizes.size() <= 128 && points.size() == sizes.size()+1
                   && std::set<std::array<int,2>>( points.begin(), points.end() ).size() == points.size()
                   && std::all_of( sizes.begin(), sizes.end(), []( int w ){ return w > 0 && w <= 2000000000; } );
        };
        if( !changed || !valid( path, widths ) ) return false;
        if( !paired ) return changed <= widths.size();
        const auto& other = *paired;
        const auto total = widths.size() + other.widths.size();
        return total <= 128 && changed <= total && !other.net.empty() && net != other.net
               && valid( other.path, other.widths ) && other.floor > 0 && other.floor <= 10000000
               && other.floor % 1000 == 0
               && std::set<std::string>( other.terminals.begin(), other.terminals.end() ).size() == 4
               && std::none_of( other.terminals.begin(), other.terminals.end(), []( const auto& t ){ return t.empty(); } );
    }

    bool Matches( const REVISION& state ) const
    {
        return state.request == PCB_WIDTH_REVIEW && !selection.empty() && selection == state.selection
               && !net.empty() && !state.saved.empty() && !state.live.empty() && DigestMatches( state.live, liveHash )
               && resultHash.size() == 64 && beforeHash.size() == 64 && afterHash.size() == 64 && beforeHash != afterHash
               && ValidPaths();
    }
};

using EDIT = std::variant<MOVE, ROUTE, INDICATOR, FOOTPRINT_TRANSFER, PASSIVE_CHANGE, WIDTH_CHANGE>;

// All transitions run on the editor thread. A detached worker has only its
// ticket and can return findings. The UI supplies the current revision again
// for every decision, including the exact event that will apply the edit.
class REVIEW_GATE
{
public:
    using TICKET = std::uint64_t;

    TICKET Begin( REVISION aCaptured )
    {
        Invalidate();
        m_capture = std::move( aCaptured );
        return m_ticket;
    }

    bool IsCurrent( TICKET aTicket, const REVISION& aNow ) const
    {
        return aTicket == m_ticket && m_capture && *m_capture == aNow;
    }

    bool Receive( TICKET aTicket, const REVISION& aNow, EDIT aChecked )
    {
        if( aTicket != m_ticket || !m_capture || m_checked )
            return false;

        const bool routeRequest = IsPcbRouteRequest( aNow.request );
        const auto* move = std::get_if<MOVE>( &aChecked );
        const auto* route = std::get_if<ROUTE>( &aChecked );
        const auto* circuit = std::get_if<INDICATOR>( &aChecked );
        const auto* transfer = std::get_if<FOOTPRINT_TRANSFER>( &aChecked );
        const auto* resistor = std::get_if<PASSIVE_CHANGE>( &aChecked );
        const auto* width = std::get_if<WIDTH_CHANGE>( &aChecked );
        const bool indicatorRequest = IsIndicatorRequest( aNow.request );
        const bool footprintRequest = IsFootprintTransferRequest( aNow.request );
        const bool eligible = ( width && width->Matches( aNow ) ) || ( resistor && resistor->Matches( aNow ) )
                              || ( move && !IsPassiveChange( aNow.request ) && !routeRequest && !indicatorRequest && !footprintRequest && aNow.request != PCB_FABRICATION
                                && !IsSheetCheck( aNow.request ) && !IsPcbSelectionInspection( aNow.request )
                                && PadComparisonRequest( aNow.request ) == PAD_COMPARISON_REQUEST::OTHER
                                && move->selection == aNow.selection && move->FitsRequest( aNow.request ) )
                              || ( route && routeRequest && route->preview == ROUTE_VIEW::BOTH
                                   && route->combined == IsPcbAutoRouteRequest( aNow.request )
                                   && route->selection == aNow.selection && route->IsAdditiveCopper()
                                   && route->outerFaces == IsOuterRouteRequest( aNow.request )
                                   && route->MatchesViaRequest( aNow.request )
                                   && ( !route->planePreview || aNow.request == PCB_AUTO_ROUTE_OUTER )
                                   && ( !route->combined || route->outerFaces || route->segments.front().layer
                                           == ( aNow.request == PCB_AUTO_ROUTE_BACK ? "B.Cu" : "F.Cu" ) ) )
                              || ( circuit && indicatorRequest && circuit->selection == aNow.selection
                                   && circuit->IsCheckedCircuit() )
                              || ( transfer && footprintRequest && transfer->selection == aNow.selection
                                   && DigestMatches( aNow.live, transfer->sourceHash ) && transfer->candidateHash.size() == 64
                                   && transfer->resultHash.size() == 64 && !transfer->receipt.empty()
                                   && transfer->receipt.size() <= 64 * 1024 );
        if( !IsCurrent( aTicket, aNow ) || !eligible )
        {
            Invalidate();
            return false;
        }

        m_checked = std::move( aChecked );
        return true;
    }

    // Only the overlay changes. The full, checked route stays together for
    // contact replay on every redraw and for the single native transaction.
    std::optional<ROUTE> InspectFace( TICKET ticket, const REVISION& now, ROUTE_VIEW view )
    {
        if( ticket != m_ticket ) return {};
        auto* route = m_checked ? std::get_if<ROUTE>( &*m_checked ) : nullptr;
        if( !IsCurrent( ticket, now ) || !route || !route->HasBothFaces() )
        {
            Invalidate();
            return {};
        }
        route->preview = view;
        return *route;
    }

    // The separate output may only use the complete route visible on this
    // editor revision. This does not supply an EDIT to the live transaction.
    std::optional<ROUTE> SurfaceForCopy( TICKET ticket, const REVISION& now ) const
    {
        const auto* route = m_checked ? std::get_if<ROUTE>( &*m_checked ) : nullptr;
        if( !IsCurrent( ticket, now ) || now.request != PCB_AUTO_ROUTE_OUTER || !route
            || !route->planePreview || !route->checkedCopy || !route->outerFaces || route->via || route->returnVia
            || route->remainingOpens || route->preview != ROUTE_VIEW::BOTH || !route->IsCombinedCopper() )
            return {};
        return *route;
    }

    std::optional<EDIT> ApproveEdit( const REVISION& aNow )
    {
        std::optional<EDIT> result;

        const auto* route = m_checked ? std::get_if<ROUTE>( &*m_checked ) : nullptr;
        if( m_capture && *m_capture == aNow && m_checked && ( !route || ( !route->planePreview && route->preview == ROUTE_VIEW::BOTH ) ) )
            result = std::move( m_checked );

        Invalidate();
        return result;
    }

    std::optional<MOVE> Approve( const REVISION& aNow )
    {
        auto edit = ApproveEdit( aNow );
        if( edit && std::holds_alternative<MOVE>( *edit ) )
            return std::get<MOVE>( *edit );
        return {};
    }

    void Invalidate()
    {
        ++m_ticket;
        m_capture.reset();
        m_checked.reset();
    }

private:
    TICKET m_ticket = 0;
    std::optional<REVISION> m_capture;
    std::optional<EDIT> m_checked;
};
}
