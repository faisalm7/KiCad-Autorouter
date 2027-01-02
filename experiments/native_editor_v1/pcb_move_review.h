// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_review_gate.h"
#include "copperpath_conversation_view.h"
#include "copperpath_assistant_dialogs.h"
#include "copperpath_placement_form.h"
#include "copperpath_fabrication_viewer.h"
#include <wx/dirdlg.h>

#include <array>
#include <chrono>
#include <filesystem>
#include <functional>
#include <limits>
#include <map>
#include <regex>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include <kiid.h>
#include <nlohmann/json.hpp>
#include <wx/button.h>
#include <wx/collpane.h>
#include <wx/choice.h>
#include <wx/choicdlg.h>
#include <wx/combobox.h>
#include <wx/file.h>
#include <wx/filename.h>
#include <wx/msgdlg.h>
#include <wx/numformatter.h>
#include <wx/panel.h>
#include <wx/process.h>
#include <wx/sizer.h>
#include <wx/stattext.h>
#include <wx/statline.h>
#include <wx/stream.h>
#include <wx/textctrl.h>
#include <wx/tokenzr.h>
#include <wx/utils.h>

#ifdef __APPLE__
#include <sys/stat.h>
#endif

#ifdef __WXOSX_COCOA__
#include <CoreFoundation/CFString.h>
#include <objc/message.h>
#include <wx/app.h>
#endif

namespace COPPERPATH_NATIVE
{
struct PCB_PAD_SOURCE
{
    std::string footprintId, reference, number, symbolPath, value, footprint, electricalType, pinName;
    bool operator==( const PCB_PAD_SOURCE& ) const = default;
};

// Display only. Sampled again when a selected-net answer is shown. This
// information never becomes a requested width, a tool input or edit authority.
struct TRACK_CLASS_READING
{
    std::string name;
    int width, clearance, minimum;
    bool defaultOnly;
};

struct CHECKED_PCB;
enum class APPLY_RESULT;

struct PCB_CAPTURE
{
    REVISION revision;
    std::string reference;
    std::array<int, 2> from;
    std::string structuredRequest{};
    std::array<int, 2> proposedTo{};
    std::string refusal{};
    std::string proposedSheet{};
    std::string sourceNotices{};
    std::string selectedResistor{};
    bool selectedSheetSymbol = false;
    bool schematicInspectionOnly = false;
    std::optional<size_t> boardFootprints;
    std::string singleGapLayer{};
    std::string wholeRouteRefusal{};
    bool needsBackPad = false;
    bool needsFrontPad = false;
    bool hasOffFrontPad = false;
    std::optional<PCB_PAD_SOURCE> selectedPad{};
    bool offerOuter = false;
    bool offerVia = false;
    bool offerTerminalVia = false;
    bool offerBridge = false;
    bool fourLayerVia = false;
    bool offerSelectedVia = false;
    bool planePreview = false;
    std::optional<TRACK_CLASS_READING> trackClass{};
    std::string resistorMarking{};
    bool offerSelectedBridge = false;
    std::function<bool( const wxString&, const ROUTE&, const CHECKED_PCB&,
                        const std::function<bool()>& )> saveSurface{};
    std::optional<PASSIVE_CHANGE> appliedValue{};
    std::function<APPLY_RESULT( const PCB_CAPTURE&, const WIDTH_CHANGE&, const CHECKED_PCB&,
                                bool, const std::function<bool()>&, std::string& )> changeWidths{};

    std::filesystem::path pairedProofJob{};
    // Set only from the native transaction's checked post-Push capture.
    // Never read from a worker message or reused as approval.
    mutable std::string appliedRouteDigest{};

    bool CanCopySheet( const std::string& after ) const
    {
        if( schematicInspectionOnly || !refusal.empty() || after.empty() ) return false;
        if( IsIndicatorRequest( revision.request ) ) return proposedSheet == after;
        if( !appliedValue || appliedValue->reference != selectedResistor ) return false;
        if( appliedValue->MatchesRangeCopy( revision, after ) ) return true;
        const auto pins = nlohmann::json::parse( revision.saved, nullptr, false );
        if( !pins.is_object() ) return false;
        for( const auto& [name, hash] : pins.items() )
            if( name.ends_with( ".kicad_pcb" ) && hash.is_string() )
                return appliedValue->MatchesLayoutCopy( revision, after, hash.get<std::string>() );
        return false;
    }
};

// Carry exactly the current comparison into the check and the transaction.
// The editor request, selection and saved identities are freshly captured.
inline std::string ValueRequest( const PCB_CAPTURE& state, const std::string& question )
{
    if( question.empty() ) return state.structuredRequest;
    auto request = nlohmann::json::parse( state.structuredRequest );
    auto& context = request.at( "context" );
    if( context.at( "operation" ) != "schematic.resistor.value" || context.contains( "range_question" )
        || ( context.at( "saved_sha256" ).contains( context.at( "project" ).get<std::string>() + ".kicad_pcb" )
             && !SupplyBandQuestion( question ) && PowerTrialPercent( question ).empty() ) )
        throw std::runtime_error( "Compare the current schematic before starting its PCB." );
    context["range_question"] = question;
    return request.dump();
}

struct SELECTED_GAP_WITNESS
{
    std::array<std::string, 2> endpoints;
    int boardOpens, netOpens;
    bool throughVias = false;
    std::array<std::string, 2> reportedItems{};
};

// A view of an already checked proposal. It cannot add, omit, or move copper.
struct ROUTE_ACCENT
{
    std::string net;
    std::array<std::string, 2> pads;
    std::vector<std::string> segments;

    bool Connects( const ROUTE& route, std::array<int, 2> point, std::array<int, 2> end ) const
    {
        if( !route.combined || route.outerFaces || route.planePreview || route.via || route.returnVia
            || segments.empty() || segments.size() > route.segments.size() || net.empty()
            || pads[0].empty() || pads[1].empty() || pads[0] == pads[1] || point == end )
            return false;
        std::set<std::array<int, 2>> visited{ point };
        for( const auto& id : segments )
        {
            const auto it = std::find_if( route.segments.begin(), route.segments.end(),
                                          [&]( const auto& leg ){ return leg.uuid == id; } );
            if( it == route.segments.end() || it->net != net || it->layer != "F.Cu"
                || ( point != it->start && point != it->end ) )
                return false;
            point = point == it->start ? it->end : it->start;
            if( !visited.insert( point ).second ) return false;
        }
        return point == end;
    }
};

struct CHECKED_PCB
{
    std::string before;
    std::string after;
    std::string request{};
    std::optional<SELECTED_GAP_WITNESS> retainedContacts{};
    bool verifyValuePartition = false;
    std::string surfaceReceipt{};
    std::optional<ROUTE_ACCENT> accent{};
};

struct SCHEMATIC_PEER_PIN
{
    std::string sourceReference, sourcePin, reference, number, symbolUuid, pinUuid;
    bool sheetReading = false;
    bool operator==( const SCHEMATIC_PEER_PIN& ) const = default;
};

enum class APPLY_RESULT { REFUSED, VERIFIED, UNCERTAIN };
// Only adapter-owned, user-facing messages may cross this boundary.
struct CAPTURE_REFUSAL : std::runtime_error
{
    using std::runtime_error::runtime_error;
};
inline std::string RouteScopeNetName( const std::string& name )
{
    // Keep ordinary Unicode and ampersands. wxSingleChoiceDialog escapes native mnemonics itself.
    const wxString source = wxString::FromUTF8( name.data(), name.size() );
    wxString label;
    for( const wxUniChar character : source )
    {
        const unsigned long code = character.GetValue();
        const bool hidden = code < 32 || ( code >= 0x7f && code <= 0x9f ) || code == 0xad || code == 0x61c
                            || ( code >= 0x200b && code <= 0x200f ) || ( code >= 0x2028 && code <= 0x202e )
                            || ( code >= 0x2060 && code <= 0x206f ) || code == 0xfeff
                            || ( code >= 0xe0000 && code <= 0xe007f );
        if( hidden ) label += wxString::Format( code <= 0xffff ? wxS( "\\u%04lX" ) : wxS( "\\U%08lX" ), code );
        else if( code == '\\' ) label += wxS( "\\\\" );
        else label += character;
        if( label.size() > 40 )
        {
            const auto suffix = Sha256Hex( name ).substr( 0, 8 );
            label = label.Left( 27 ) + wxS( "… [" ) + wxString::FromUTF8( suffix ) + wxS( "]" );
            break;
        }
    }
    return label.ToStdString( wxConvUTF8 );
}

// Only the local form supplies values. Never parse assumptions from an answer or restored history.
struct PULLUP_INPUTS
{
    CONVERSATION_VIEW::ID turn;
    nlohmann::json selection;
    std::string references;
    std::array<std::string, 6> fields;
    bool answered = false;
    bool suggested = false;
    bool fittedOnly = false;
    std::optional<std::array<std::string, 6>> other = {};

    std::string Request() const { return PullupRequest( references, fields, fittedOnly, other ); }

    static bool CheckedRead( const nlohmann::json& dispatched, const nlohmann::json& captured,
                             const nlohmann::json& metrics )
    {
        const auto local = nlohmann::json{ { "request_count", 0 }, { "cost_nano_usd", 0 }, { "transport", "local" } };
        return dispatched == captured && dispatched.at( "phase" ) == "inspect" && metrics == local
               && dispatched.at( "identity" ).at( "operation" ) == "pcb.net.inspect";
    }

    bool Matches( CONVERSATION_VIEW::ID id, const nlohmann::json& current ) const
    {
        return id && id == turn && selection.is_object() && current == selection
               && selection.contains( "operation" ) && selection.at( "operation" ) == "pcb.net.inspect";
    }

    // Only names can come from a board observation. Ratings and conditions
    // must still be supplied in the ordinary editable form.
    static PULLUP_INPUTS Suggest( CONVERSATION_VIEW::ID id, const nlohmann::json& current,
                                  const std::string& refs )
    {
        PULLUP_INPUTS draft{ id, current, refs, {}, false, true };
        if( !draft.Matches( id, current ) || refs.empty() || PullupReferences( refs ) != refs )
            throw std::runtime_error( "Check the selected resistor assignments again." );
        return draft;
    }
};

// The shortcut opens the ordinary settings dialog. It cannot start a
// preview by itself, carry forward model authority or choose a scope.
inline bool OfferRoutingDialog( const nlohmann::json& step, const nlohmann::json& identity )
{
    if( !identity.contains( "board_work" ) || step.value( "status", "" ) != "answered"
        || !step.contains( "command" ) || !step.at( "command" ).is_null()
        || !step.contains( "parameters" ) || step.at( "parameters" ) != nlohmann::json::object()
        || !step.contains( "route_options" ) || step.at( "route_options" ) != true ) return false;
    const auto& work = identity.at( "board_work" );
    return work.is_object() && work.value( "footprint_mode", "" ) == "available"
           && work.contains( "open_pad_connections" ) && work.at( "open_pad_connections" ).is_number_integer()
           && work.at( "open_pad_connections" ) > 0;
}

// A split symbol can be checked for fabrication without a placement form.
// Only the output review may rely on the captured project alone. The caller
// must still compare the entire fresh editor identity and handoff on click.
inline bool HasReviewSource( CONVERSATION_VIEW::ACTION action, const nlohmann::json& identity,
                             const std::string& handoff )
{
    if( action != CONVERSATION_VIEW::REVIEW_OUTPUTS || !identity.contains( "board_work" )
        || identity.at( "board_work" ).value( "footprint_mode", "" ) != "unavailable" )
        return !handoff.empty();
    if( !handoff.empty() || !identity.contains( "saved_sha256" ) ) return false;
    const auto& saved = identity.at( "saved_sha256" );
    auto file = std::filesystem::path( identity.value( "document", "" ) ).filename();
    if( file.extension() != ".kicad_pcb" || identity.value( "revision_sha256", "" ).size() != 64 )
        return false;
    for( const auto* suffix : { ".kicad_pcb", ".kicad_sch", ".kicad_pro" } )
    {
        const auto name = file.replace_extension( suffix ).string();
        if( !saved.contains( name ) || !saved.at( name ).is_string()
            || saved.at( name ).get_ref<const std::string&>().size() != 64 ) return false;
    }
    return true;
}

// One navigation choice from a local, non-executing board status answer.
// It grants no permission to apply a proposal or write an output package.
inline std::optional<CONVERSATION_VIEW::ACTION> ReviewShortcut( const nlohmann::json& step,
                                                              const nlohmann::json& identity )
{
    if( !step.contains( "next_review" ) )
        return OfferRoutingDialog( step, identity ) ? std::optional{ CONVERSATION_VIEW::ROUTE_OPTIONS } : std::nullopt;
    if( step.contains( "route_options" ) || !identity.contains( "board_work" )
        || !step.contains( "status" ) || step.at( "status" ) != "answered"
        || !step.contains( "command" ) || !step.at( "command" ).is_null()
        || !step.contains( "parameters" ) || step.at( "parameters" ) != nlohmann::json::object() )
        return {};
    const auto& work = identity.at( "board_work" );
    if( !work.contains( "footprint_mode" ) || !work.contains( "open_pad_connections" ) ) return {};
    const auto& mode = work.at( "footprint_mode" );
    const auto& goal = step.at( "next_review" );
    const auto& count = work.at( "open_pad_connections" );
    if( goal == "outputs" && mode == "available" && count.is_number_integer() && count == 0 )
        return CONVERSATION_VIEW::REVIEW_OUTPUTS;
    if( goal == "package_outputs" && mode == "unavailable" && count.is_number_integer() && count == 0 )
        return CONVERSATION_VIEW::REVIEW_OUTPUTS;
    if( goal == "refill_outputs" && mode == "unavailable" && count.is_null() )
        return CONVERSATION_VIEW::REVIEW_OUTPUTS;
    if( goal == mode && ( mode == "prepare" || mode == "extend" ) )
        return CONVERSATION_VIEW::PLACE_OPTIONS;
    if( goal == mode && mode == "repair" ) return CONVERSATION_VIEW::REVIEW_LINKS;
    return {};
}

inline bool HasRoutingChoice( const std::string& request, const PCB_CAPTURE* choice )
{
    if( request != PCB_AUTO_ROUTE_BACK && !IsOuterRouteRequest( request ) )
        return true;
    return choice && choice->revision.request == request && choice->refusal.empty()
           && !choice->structuredRequest.empty() && ( request != PCB_AUTO_ROUTE_OUTER || choice->offerOuter )
           && ( request != PCB_AUTO_ROUTE_VIA || choice->offerVia )
           && ( request != PCB_AUTO_ROUTE_TERMINAL || choice->offerTerminalVia )
           && ( request != PCB_AUTO_ROUTE_SELECTED_VIA || choice->offerSelectedVia )
           && ( request != PCB_AUTO_ROUTE_BRIDGE || choice->offerBridge )
           && ( request != PCB_AUTO_ROUTE_SELECTED_BRIDGE || choice->offerSelectedBridge );
}

inline bool IsSingleGapCommand( const std::string& command )
{
    return IsPcbRouteRequest( command ) && !IsPcbAutoRouteRequest( command );
}

inline nlohmann::json MeasuredGapLimit( const nlohmann::json& params, const PCB_CAPTURE& fresh,
                                       const nlohmann::json& observation )
{
    auto digest = []( const nlohmann::json& value, size_t size ) {
        if( !value.is_string() ) return false;
        const auto& text = value.get_ref<const std::string&>();
        return text.size() == size && text.find_first_not_of( "0123456789abcdef" ) == std::string::npos;
    };
    if( !observation.is_object() || observation.size() != 2 || !digest( observation.at( "job" ), 32 )
        || !digest( observation.at( "sha256" ), 64 )
        || fresh.revision.request != "Finish gaps on the selected net" || fresh.reference.empty()
        || !params.is_object() || params.size() != 2 || params.at( "net" ) != fresh.reference
        || !params.at( "width_nm" ).is_number_integer() || params.at( "width_nm" ) <= 0
        || params.at( "width_nm" ) > 2000000000 )
        throw std::runtime_error( "Inspect the selected net again before matching its width." );
    return { { "width_nm", params.at( "width_nm" ) } };
}

inline bool SameRoutingScope( const PCB_CAPTURE& shown, const PCB_CAPTURE& chosen )
{
    const auto& a = shown.revision;
    const auto& b = chosen.revision;
    if( !IsPcbRouteRequest( a.request ) || !IsPcbRouteRequest( b.request ) || a.document != b.document
        || a.live != b.live || a.saved != b.saved )
        return false;
    if( a.request == b.request )
        return a.selection == b.selection && shown.structuredRequest == chosen.structuredRequest;
    if( IsBridgeRequest( a.request ) || IsBridgeRequest( b.request )
        || a.request == PCB_AUTO_ROUTE_TERMINAL || b.request == PCB_AUTO_ROUTE_TERMINAL
        || a.request == PCB_AUTO_ROUTE_SELECTED_VIA || b.request == PCB_AUTO_ROUTE_SELECTED_VIA ) return false;

    // A combined capture records the selected IDs as an array. Finish gaps pins a single UUID.
    const bool combined = IsPcbAutoRouteRequest( b.request );
    if( !IsPcbAutoRouteRequest( a.request )
        || a.selection != ( combined ? b.selection : nlohmann::json::array( { b.selection } ).dump() ) )
        return false;
    auto before = nlohmann::json::parse( shown.structuredRequest ).at( "context" );
    auto now = nlohmann::json::parse( chosen.structuredRequest ).at( "context" );
    if( combined )
    {
        for( const auto* key : { "scope", "nets" } )
        {
            before.erase( key );
            now.erase( key );
        }
        return before == now;
    }
    if( shown.singleGapLayer != now.at( "layer" ).get<std::string>()
        || ( a.request == PCB_AUTO_ROUTE_SELECTED && shown.reference != chosen.reference ) )
        return false;
    for( const auto* key : { "netclass", "width_iu", "min_width_iu", "clearance_iu", "min_clearance_iu",
                             "inherit_connected_width" } )
        if( before.at( key ) != now.at( key ) ) return false;
    return true;
}

struct ROUTE_SCOPE_SUMMARY
{
    size_t opens = 0;
    std::string text;

    explicit ROUTE_SCOPE_SUMMARY( const PAD_GROUPS& groups )
    {
        if( groups.empty() ) throw CAPTURE_REFUSAL( "KiCad could not verify any named pad groups on this board." );
        size_t openNets = 0;
        std::string rows;
        constexpr size_t limit = 5;
        for( const auto& [net, parts] : groups )
        {
            if( net.empty() || parts.empty() || std::any_of( parts.begin(), parts.end(),
                    []( const auto& pads ){ return pads.empty(); } ) )
                throw CAPTURE_REFUSAL( "KiCad could not verify this net’s pad groups." );
            if( parts.size() < 2 ) continue;
            const auto count = parts.size() - 1;
            opens += count;
            if( ++openNets <= limit )
                rows += "\n" + RouteScopeNetName( net ) + "   ·   " + std::to_string( count );
        }
        if( !opens )
            text = "KiCad connectivity found 0 open connections across " + std::to_string( groups.size() )
                   + ( groups.size() == 1 ? " named net." : " named nets." );
        else
        {
            text = "KiCad connectivity found " + std::to_string( opens )
                   + ( opens == 1 ? " open connection on " : " open connections on " )
                   + std::to_string( openNets ) + ( openNets == 1 ? " net." : " nets." ) + rows;
            if( openNets > limit )
                text += "\n" + std::to_string( openNets - limit )
                        + ( openNets - limit == 1 ? " more open net" : " more open nets" );
        }
    }
};

inline void CheckSelectedRouteCounts( const nlohmann::json& context, const nlohmann::json& plan, const ROUTE& route )
{
    if( context.at( "scope" ) != "selected_net" || route.affectedNets.size() != 1
        || context.at( "nets" ) != route.affectedNets )
        throw std::runtime_error( "the selected routing scope changed" );
    const auto& net = route.affectedNets.front();
    const auto& before = context.at( "pad_groups" ).at( net );
    const auto& after = route.padGroups.at( net );
    const auto& source = plan.at( "source_net_opens" ).at( net );
    const auto& remaining = plan.at( "remaining_net_opens" ).at( net );
    if( !before.is_array() || after.empty() || before.size() <= after.size()
        || !source.is_number_integer() || source != before.size() - 1
        || !remaining.is_number_integer() || remaining != after.size() - 1
        || plan.at( "scope_complete" ) != ( after.size() == 1 ) )
        throw std::runtime_error( "the reported selected-net gaps differ from the checked pad groups" );
}

struct ROUTE_RESULT_TEXT
{
    wxString heading, apply, applied;
};

inline CONVERSATION_VIEW::ACTION_MASK RouteReviewActions( const ROUTE& route )
{
    using UI = CONVERSATION_VIEW;
    if( route.preview == ROUTE_VIEW::FRONT ) return UI::ROUTE_BOTH | UI::ROUTE_BACK | UI::DISCARD;
    if( route.preview == ROUTE_VIEW::BACK ) return UI::ROUTE_BOTH | UI::ROUTE_FRONT | UI::DISCARD;
    if( route.planePreview )
        return UI::DISCARD | ( route.checkedCopy ? UI::SAVE_ROUTE_COPY : 0 ) | ( route.HasBothFaces() ? UI::ROUTE_FRONT | UI::ROUTE_BACK : 0 );
    return UI::APPLY | UI::DISCARD | UI::REVISE | ( route.HasBothFaces() ? UI::ROUTE_FRONT | UI::ROUTE_BACK : 0 );
}

inline ROUTE_RESULT_TEXT CombinedRouteText( const ROUTE& route, const std::string& request )
{
    if( route.planePreview )
        return { route.preview == ROUTE_VIEW::FRONT ? wxS( "Preview only · front copper" )
                 : route.preview == ROUTE_VIEW::BACK ? wxS( "Preview only · back copper" )
                 : route.checkedCopy ? wxS( "Reviewed route · new project only" )
                 : wxS( "Preview only · pours protected" ), {}, {} };
    if( route.preview != ROUTE_VIEW::BOTH )
        return { route.preview == ROUTE_VIEW::FRONT ? wxS( "Front proposal only · show both to apply" )
                                                     : wxS( "Back proposal only · show both to apply" ), {}, {} };
    const wxString boardOpens = wxString::Format( route.remainingOpens == 1
            ? wxS( "%d connection remains open on the board." ) : wxS( "%d connections remain open on the board." ),
            route.remainingOpens );
    if( SelectedAutoRoute( request ) )
    {
        const auto& net = route.affectedNets.at( 0 );
        const wxString name = wxString::FromUTF8( RouteScopeNetName( net ) );
        const auto remaining = static_cast<int>( route.padGroups.at( net ).size() ) - 1;
        if( request == PCB_AUTO_ROUTE_SELECTED_BRIDGE )
            return { wxS( "Preview · two new drilled vias on " ) + name,
                     wxS( "Apply tracks and 2 vias" ),
                     wxString::Format( wxS( "Bridged %s on the back. " ), name ) + boardOpens
                     + wxS( " Undo once to remove the tracks and both vias." ) };
        if( request == PCB_AUTO_ROUTE_SELECTED_VIA )
            return { wxS( "Preview · one new drilled via on " ) + name,
                     wxS( "Apply tracks and via" ),
                     wxString::Format( wxS( "Connected %s with one through via. " ), name ) + boardOpens
                     + wxS( " Undo once to remove this route." ) };
        if( remaining == 0 )
            return { wxS( "Preview · connect " ) + name, wxS( "Apply copper" ),
                     wxString::Format( wxS( "Connected %s. " ), name ) + boardOpens };
        return { wxS( "Partial routing preview" ), wxS( "Apply partial routing" ),
                 wxString::Format( remaining == 1 ? wxS( "Applied a partial route on %s. %d connection remains open on this net. " )
                                                  : wxS( "Applied a partial route on %s. %d connections remain open on this net. " ),
                                   name, remaining ) + boardOpens };
    }
    if( route.terminalEscape && request == PCB_AUTO_ROUTE_TERMINAL )
        return { wxS( "Preview · last gap with one drilled via" ), wxS( "Apply tracks and via" ),
                 wxS( "Closed the last gap. Undo once to remove the new tracks and via. The original path stays." ) };
    if( route.via && request == PCB_AUTO_ROUTE_VIA )
        return { wxS( "Preview · one new drilled via" ), wxS( "Apply tracks and via" ),
                 wxS( "Connected both faces. Undo once to remove the tracks and new via." ) };
    if( route.returnVia && request == PCB_AUTO_ROUTE_BRIDGE )
        return { wxS( "Preview · two new drilled vias" ), wxS( "Apply tracks and 2 vias" ),
                 wxS( "Bridged the front pads on B.Cu. Undo once to remove the tracks and both new vias." ) };
    if( route.outerFaces && !route.remainingOpens )
        return { wxS( "Preview · orange front, cyan back" ), wxS( "Apply all tracks" ),
                 wxS( "Closed all connections. Undo once to remove the entire route." ) };
    if( route.remainingOpens )
        return { wxS( "Partial routing preview" ), wxS( "Apply partial routing" ), wxS( "Applied a partial route. " ) + boardOpens };
    return { wxS( "Routing preview · all gaps closed" ), wxS( "Apply copper" ), wxS( "Closed all open connections on the board." ) };
}

inline constexpr int REVIEW_CLARIFY_EXIT = 65;  // The checker's EX_DATAERR.
inline constexpr int REVIEW_HELD_EXIT = 75;  // The checker's EX_TEMPFAIL.

inline wxString Millimetres( std::int64_t aUnits, double aUnitsPerMillimetre )
{
    return wxNumberFormatter::ToString( aUnits / aUnitsPerMillimetre, 6,
                                        wxNumberFormatter::Style_NoTrailingZeroes );
}

inline wxString TrackClassSummary( const PCB_CAPTURE& fresh, const nlohmann::json& data )
{
    if( data.at( "net" ) != fresh.reference || fresh.reference.empty() )
        throw CAPTURE_REFUSAL( "Select this net again to check its routing class." );
    if( !fresh.trackClass )
        return wxS( "I couldn’t match a routing class to this open project. Check Net Inspector in KiCad." );

    const auto& cls = *fresh.trackClass;
    auto mm = []( int v ){ return Millimetres( v, 1e6 ) + wxS( " mm" ); };
    auto text = wxS( "Class " ) + wxString::FromUTF8( RouteScopeNetName( cls.name ) )
            + wxS( " · target " ) + mm( cls.width ) + wxS( " · board minimum " ) + mm( cls.minimum )
            + wxS( " · class clearance " ) + mm( cls.clearance ) + wxS( "." );
    int total = 0, different = 0, below = 0;
    for( const auto& row : data.at( "widths" ) )
    {
        const int count = row.at( "count" ).get<int>();
        const int width = row.at( "width_nm" ).get<int>();
        if( count < 1 || count > 100000 - total || width < 1 )
            throw CAPTURE_REFUSAL( "Read the drawn widths again in KiCad." );
        total += count;
        if( width != cls.width ) different += count;
        if( width < cls.minimum ) below += count;
    }
    const int segments = data.at( "segments" ).get<int>();
    if( segments < 0 || segments > total || data.at( "arcs" ) != total - segments )
        throw CAPTURE_REFUSAL( "The width count changed. Inspect the selected net again." );
    if( below )
        text += wxString::Format( wxS( " Below the board minimum: %d. Check these in DRC." ), below );
    if( different )
        text += wxString::Format( wxS( " %d of %d strokes differ from the target. A difference alone does not violate a rule." ),
                                  different, total );
    else if( total )
        text += wxS( " All drawn widths match that target." );
    else
        text += wxS( " No drawn tracks to compare." );
    return text;
}

inline wxString BridgeLocations( const ROUTE& route )
{
    if( !route.via || !route.returnVia ) return {};
    auto xy = []( const ROUTE_VIA& hole ){
        return wxString::Format( wxS( "X %s   Y %s mm" ), Millimetres( hole.at[0], 1e6 ),
                                 Millimetres( hole.at[1], 1e6 ) );
    };
    return wxS( "\nF.Cu → B.Cu   " ) + xy( *route.via ) + wxS( "\nB.Cu → F.Cu   " ) + xy( *route.returnVia );
}

inline wxString MoveSummary( const wxString& aReference, const MOVE& aMove, double aUnitsPerMm = 1e6 )
{
    const auto dx = std::int64_t( aMove.to[0] ) - aMove.from[0];
    const auto dy = std::int64_t( aMove.to[1] ) - aMove.from[1];
    const wxString direction = dx ? ( dx > 0 ? wxS( "right" ) : wxS( "left" ) )
                                  : ( dy > 0 ? wxS( "down" ) : wxS( "up" ) );
    const auto distance = dx ? dx : dy;
    auto position = [aUnitsPerMm]( const std::array<int, 2>& p ){
        return wxString::Format( wxS( "X %s   Y %s" ), Millimetres( p[0], aUnitsPerMm ),
                                 Millimetres( p[1], aUnitsPerMm ) );
    };
    if( dx && dy )
        return wxString::Format( wxS( "Proposed move\n%s %s by %s mm and %s by %s mm\nFrom %s mm\nTo %s mm" ),
                                 aReference, direction, Millimetres( std::abs( dx ), aUnitsPerMm ),
                                 dy > 0 ? wxS( "down" ) : wxS( "up" ), Millimetres( std::abs( dy ), aUnitsPerMm ),
                                 position( aMove.from ), position( aMove.to ) );
    return wxString::Format( wxS( "Proposed move\n%s %s by %s mm\nFrom %s mm\nTo %s mm" ),
                             aReference, direction, Millimetres( distance < 0 ? -distance : distance, aUnitsPerMm ),
                             position( aMove.from ), position( aMove.to ) );
}

inline std::string ReadResult( const wxString& aName, wxFileOffset aLimit )
{
    wxFile file( aName );
    wxFileOffset count = file.IsOpened() ? file.Length() : 0;

    if( count <= 0 || count > aLimit )
        throw std::runtime_error( "missing or oversized result" );

    std::string data( static_cast<size_t>( count ), '\0' );

    if( file.Read( data.data(), data.size() ) != count )
        throw std::runtime_error( "incomplete result" );

    return data;
}

// The original window can close during startup. Only the supervisor confirms
// the handoff. A matching status reveals the ordinary controls, never an approval.
inline std::optional<bool> SavedCopyReady( const std::filesystem::path& session, const std::string& ids )
{
    namespace fs = std::filesystem;
    const auto child = session.filename().string();
    if( ids.size() != 64 || child.size() != 32 || ids.substr( 0, 32 ) == child
        || ids.find_first_not_of( "0123456789abcdef" ) != std::string::npos
        || child.find_first_not_of( "0123456789abcdef" ) != std::string::npos )
        return false;
    try
    {
        const auto parent = session.parent_path() / ids.substr( 0, 32 );
        PROJECT_COPY::FD dir( open( parent.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
        struct stat info{};
        if( dir.fd < 0 || fstat( dir.fd, &info ) || info.st_uid != getuid() || ( info.st_mode & 077 )
            || fs::symlink_status( session / "validation-channel" ).type() != fs::file_type::regular )
            return false;
        const char* name = "open-saved-copy-status.json";
        if( fstatat( dir.fd, name, &info, AT_SYMLINK_NOFOLLOW ) )
        {
            if( errno == ENOENT ) return std::nullopt;
            return false;
        }
        const auto reply = nlohmann::json::parse( PROJECT_COPY::Read( dir.fd, name, 2048 ) );
        return reply.size() == 3 && reply.at( "id" ) == ids.substr( 32 )
               && reply.at( "status" ) == "opened" && reply.at( "session" ) == child;
    }
    catch( const std::exception& ) { return false; }
}

// Recover a typed question or a complete, local read-only follow-up.
// Never recover a command to change the design, a selection or a result.
struct INSPECTION_DRAFT
{
    CONVERSATION_VIEW::ID turn = 0;
    wxString text;

    void Remember( const wxString& typed )
    {
        text.clear();
        if( turn && !typed.empty() && typed.utf8_str().length() <= 2048 && !WithheldMessageDraft( typed ) )
            text = typed;
    }

    bool Matches( CONVERSATION_VIEW::ID id ) const { return id && id == turn && !text.empty(); }

    bool CanRestore( CONVERSATION_VIEW::ID id, const wxString& draft ) const
    {
        return Matches( id ) && ( draft.empty() || draft == text );
    }

    // A capture command describes how to read the board, not what the user asked.
    // Retain only editable text. It grants no authority to dispatch or apply.
    static INSPECTION_DRAFT BoardQuestion( CONVERSATION_VIEW::ID id, const wxString& question )
    {
        INSPECTION_DRAFT draft{ id, {} };
        draft.Remember( question );
        return draft;
    }

    static INSPECTION_DRAFT ListingQuestion( CONVERSATION_VIEW::ID id, const wxString& question,
                                              const nlohmann::json& result )
    {
        const auto text = question.ToStdString( wxConvUTF8 );
        if( !result.contains( "listing_question" ) || !result.value( "listing_check", false )
            || result.value( "can_save", true ) || !result.at( "members" ).empty()
            || result.contains( "sheet_draft" ) || result.contains( "comparison_draft" )
            || result.contains( "device_review" ) || result.value( "track_effects", "" ) != "checked"
            || !OnMeasuredTracks( text ) || text.find( "; part " ) == text.npos
            || text.ends_with( "; device" ) )
            return {};
        const auto& option = result.at( "listing_question" );
        if( option != "A" && !( option == "B" && ( text.find( "; or " ) != text.npos
                                                    || text.find( "; vs " ) != text.npos ) ) )
            return {};
        return BoardQuestion( id, question );
    }

    static INSPECTION_DRAFT PowerCheck( CONVERSATION_VIEW::ID id, const std::string& question )
    {
        // Restore the standalone inspection, never the generated component edit.
        INSPECTION_DRAFT draft{ id, {} };
        if( id && !PowerTrialPercent( question ).empty() && SheetNetworkQuery( question ) == question )
            draft.Remember( wxString::FromUTF8( question ) );
        return draft;
    }
};

inline bool HasResourceHold( int code, const std::string& record )
{
    return code == REVIEW_HELD_EXIT && record.starts_with( "held " )
           && record.find_first_not_of( ' ', 5 ) != std::string::npos;
}

inline bool SupportedIndicatorSupply( const nlohmann::json& limits )
{
    if( !limits.contains( "min_mv" ) || !limits.contains( "max_mv" ) )
        return false;
    const auto& low = limits.at( "min_mv" );
    const auto& high = limits.at( "max_mv" );
    return low.is_number_integer() && high.is_number_integer() && low >= 4750 && low <= high && high <= 5250;
}

inline bool SupportedIndicatorCurrent( const nlohmann::json& limits )
{
    const auto ceiling = limits.find( "max_ua" );
    return ceiling != limits.end() && ceiling->is_number_integer() && *ceiling > 0 && *ceiling <= 100000;
}

inline INDICATOR_INPUTS CheckedIndicatorInputs( const nlohmann::json& limits )
{
    if( limits.size() != 3 || !SupportedIndicatorSupply( limits ) )
        throw std::runtime_error( "invalid indicator supply" );
    if( !SupportedIndicatorCurrent( limits ) )
        throw std::runtime_error( "invalid indicator current ceiling" );
    return { limits.at( "min_mv" ).get<int>(), limits.at( "max_mv" ).get<int>(), limits.at( "max_ua" ).get<int>() };
}

inline INDICATOR_INPUTS IndicatorProposalInputs( const nlohmann::json& decision )
{
    const auto& limits = decision.at( "requirements" );
    const auto& parameters = decision.at( "parameters" );
    const auto inputs = CheckedIndicatorInputs( limits );
    if( decision.at( "conversation" ).at( "requirements" ) != limits )
        throw std::runtime_error( "inconsistent indicator requirements" );
    for( const auto* field : { "min_mv", "max_mv", "max_ua" } )
    {
        const auto& value = limits.at( field );
        const auto& proposed = parameters.at( field );
        const auto& described = decision.at( "conversation" ).at( "requirements" ).at( field );
        if( !proposed.is_number_integer() || proposed != value || !described.is_number_integer() )
            throw std::runtime_error( "invalid indicator quantity" );
    }
    if( decision.at( "command" ) != inputs.Command().ToStdString() )
        throw std::runtime_error( "indicator command differs from its requirements" );
    return inputs;
}

// Rechecking a held engineering job can reuse its earlier interpretation only while
// both original requests and their captured data still match the worker's receipts.
inline bool RetainedIndicatorReply( const std::filesystem::path& held, const nlohmann::json& link,
                                    const std::string& command, const std::string& heldRequest )
{
    namespace fs = std::filesystem;
    try
    {
        if( !link.is_object() || link.size() != 2 )
            return false;
        const auto id = link.at( "job" ).get<std::string>();
        if( id.size() != 32 || id.find_first_not_of( "0123456789abcdef" ) != std::string::npos )
            return false;
        const auto original = held.parent_path() / id;
        const auto absent = []( const fs::path& path ){
            return fs::symlink_status( path ).type() == fs::file_type::not_found;
        };
        for( const auto& job : { original, held } )
        {
            if( fs::canonical( job ) != job || !fs::is_directory( job ) || !absent( job / "cancel" ) )
                return false;
        }
        if( held == original || !absent( held / "checked-result.json" ) )
            return false;
        const auto read = []( const fs::path& path, wxFileOffset limit ){
            if( !fs::is_regular_file( fs::symlink_status( path ) ) )
                throw std::runtime_error( "missing or replaced job file" );
            return ReadResult( wxString::FromUTF8( path.string() ), limit );
        };
        const auto bytes = read( original / "checked-result.json", 64 * 1024 );
        if( !DigestMatches( bytes, link.at( "sha256" ).get<std::string>() ) )
            return false;
        const auto result = nlohmann::json::parse( bytes );
        const auto& decision = result.at( "decision" );
        const auto request = nlohmann::json::parse( heldRequest );
        const auto snapshot = result.at( "snapshot_sha256" ).get<std::string>();
        return result.at( "schema" ) == "copperpath.native-assistant-result/1" && result.at( "phase" ) == "send"
               && decision.at( "operation" ) == "schematic.indicator.insert" && decision.at( "status" ) == "proposed"
               && decision.at( "requires_editor_approval" ) == true
               && IndicatorProposalInputs( decision ).Command().ToStdString() == command && request.at( "request" ) == command
               && read( held / "request.json", 32 * 1024 ) == heldRequest
               && DigestMatches( read( original / "request.json", 16 * 1024 ), result.at( "request_sha256" ).get<std::string>() )
               && request.at( "context" ).at( "revision_sha256" ) == snapshot
               && DigestMatches( read( original / "snapshot.kicad_sch", 512 * 1024 ), snapshot )
               && DigestMatches( read( held / "snapshot.kicad_sch", 512 * 1024 ), snapshot )
               && DigestMatches( read( held / "proposed.kicad_sch", 512 * 1024 ),
                                 request.at( "context" ).at( "candidate_sha256" ).get<std::string>() );
    }
    catch( const std::exception& ) { return false; }
}

struct FABRICATION_LOCATION
{
    std::array<int, 4> bounds{};
    wxString label, target;
    std::optional<REPORTED_PAD_PAIR> padPair;
    std::vector<std::array<int, 2>> path;
    std::vector<std::array<int, 2>> neighbour;
    std::vector<int> trialWidths;
    std::vector<int> returnWidths;
    bool showNeighbours = false;
    bool measuredSelection = false;
    bool pairedReturn = false;
    bool comparedPaths = false;
};

inline std::string ReportedPadName( const REPORTED_PAD& pad )
{
    return pad.reference + " pad " + pad.number;
}

inline bool CanonicalPcbId( const std::string& id )
{
    return id.size() == 36 && id != "00000000-0000-0000-0000-000000000000"
           && id[8] == '-' && id[13] == '-' && id[18] == '-' && id[23] == '-'
           && std::count( id.begin(), id.end(), '-' ) == 4 && id.find_first_not_of( "0123456789abcdef-" ) == id.npos;
}

// Navigation comes only from the local inspection receipt, never from prose.
struct SUPPLY_PAD
{
    std::string reference, number, uuid;
    bool operator==( const SUPPLY_PAD& ) const = default;
    wxString Label() const { return wxString::FromUTF8( reference + "." + number ); }
};

inline SUPPLY_PAD ComparisonTarget( const nlohmann::json& step )
{
    const auto& params = step.at( "parameters" );
    const auto& row = params.at( "compare_pad" );
    SUPPLY_PAD pad{ row.at( "reference" ).get<std::string>(), row.at( "number" ).get<std::string>(),
                    row.at( "uuid" ).get<std::string>() };
    if( step.size() != 4 || step.at( "status" ) != "answered" || !step.at( "command" ).is_null()
        || !step.at( "summary" ).is_string() || params.size() != 1 || row.size() != 3
        || !CanonicalPcbId( pad.uuid ) || PadComparisonDraft( {}, pad.reference, pad.number ).empty() )
        throw std::runtime_error( "invalid comparison target" );
    return pad;
}

inline bool SameBoardAtPad( const nlohmann::json& before, const nlohmann::json& selected,
                           const SUPPLY_PAD& pad )
{
    for( const auto* key : { "document", "instance", "revision_sha256", "saved_sha256" } )
        if( !before.contains( key ) || !selected.contains( key ) || before.at( key ) != selected.at( key ) )
            return false;
    return selected.at( "operation" ) == "pcb.net.inspect" && selected.at( "target" ) == pad.uuid;
}

// Share the schematic and saved-reader vocabulary. A current-board question
// gets its own read-only command, and never changes an editor selection here.
inline std::string LivePinQuestion( const std::string& request )
{
    if( request.empty() || request.size() > 128 ) return {};
    const auto pin = SheetDriverQuery( request );
    if( !pin.empty() && pin != "previous" ) return "Read PCB " + pin + " drivers";
    const auto reading = SnapshotQuestion( request );
    if( reading.starts_with( "Read saved " ) && reading.ends_with( ".supplies" ) )
        return "Read PCB " + reading.substr( 11 );
    const auto words = LocalRequestPhrase( request );
    for( const auto& [prefix, suffix] : {
            std::pair<std::string_view, std::string_view>{ "how is ", " powered" },
            { "how does ", " get power" }, { "how does ", " get its power" } } )
    {
        if( !words.starts_with( prefix ) || !words.ends_with( suffix )
            || words.size() <= prefix.size() + suffix.size() ) continue;
        const auto name = std::string_view( words ).substr( prefix.size(),
                words.size() - prefix.size() - suffix.size() );
        const auto target = SheetPinQuery( "what powers " + std::string( name ) );
        if( target.ends_with( ".supplies" ) ) return "Read PCB " + target;
    }
    return {};
}

// A blocked voltage calculation may provide two local inspection targets.
// Derive the addresses from the actual canonical question, never the explanation.
inline std::vector<SUPPLY_PAD> ZoneInspectionPads( const nlohmann::json& result,
                                                  const std::string& question,
                                                  const nlohmann::json& identity )
{
    const auto& review = result.at( "zone_review" );
    const auto& sites = review.at( "pads" );
    const auto metrics = nlohmann::json{ { "request_count", 0 }, { "cost_nano_usd", 0 }, { "transport", "local" } };
    const bool returning = review.at( "role" ) == "return";
    const auto& net = review.at( "net" ).get_ref<const std::string&>();
    if( question.empty() || ExtraDropQuestion( question ) != question || result.size() != 7
        || result.at( "schema" ) != "copperpath.native-assistant-result/1"
        || result.at( "phase" ) != "inspect" || result.at( "provider" ) != "local" || result.at( "metrics" ) != metrics
        || !result.contains( "request_sha256" ) || result.at( "snapshot_sha256" ) != identity.at( "revision_sha256" )
        || identity.at( "operation" ) != "pcb.net.inspect" || review.size() != 5
        || ( !returning && review.at( "role" ) != "feed" ) || review.at( "outcome" ) != "no_estimate"
        || net.empty() || ( returning == ( identity.at( "reference" ).get_ref<const std::string&>() == net ) )
        || !sites.is_array() || sites.size() != 2 || !review.at( "counts" ).is_string() )
        throw std::runtime_error( "invalid zone observation" );
    constexpr std::string_view separator = " and back from ";
    const auto split = question.find( separator );
    const auto from = returning ? split + separator.size() : std::string_view( DC_EXTRA_PREFIX ).size();
    const auto until = returning ? question.find( " at ", from ) : split;
    if( split == question.npos || until == question.npos || from >= until )
        throw std::runtime_error( "missing loop" );
    const auto pair = question.substr( from, until-from );
    std::vector<SUPPLY_PAD> pads;
    for( const auto& row : sites )
    {
        SUPPLY_PAD pad{ row.at( "reference" ).get<std::string>(), row.at( "number" ).get<std::string>(),
                        row.at( "uuid" ).get<std::string>() };
        if( row.size() != 5 || !CanonicalPcbId( pad.uuid ) || pad.reference.empty() || pad.number.empty()
            || pad.reference.find_first_not_of( "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" ) != pad.reference.npos
            || pad.number.find_first_not_of( "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" ) != pad.number.npos
            || ( ( !returning && pads.empty() ) != ( pad.uuid == identity.at( "target" ).get_ref<const std::string&>() ) )
            || !row.at( "summary" ).is_string() || !row.at( "details" ).is_array() )
            throw std::runtime_error( "invalid zone contact" );
        pads.push_back( pad );
    }
    if( pads[0].uuid == pads[1].uuid || pads[0].reference + "." + pads[0].number + " to "
            + pads[1].reference + "." + pads[1].number != pair )
        throw std::runtime_error( "unexpected contact in zone review" );
    return pads;
}

// A sheet-only preview can check the original PCB identity without permission to copy it.
inline void CheckSampleInputs( const nlohmann::json& data, const PASSIVE_CHANGE& change,
                               const std::filesystem::path& document, const nlohmann::json& saved )
{
    const auto stem = document.stem().string();
    const auto& basis = data.at( "basis" );
    if( data.size() != 3 || !data.at( "label" ).is_string() || data.at( "symbol" ) != change.symbol
        || basis.size() != 7 || basis.at( "reference" ) != change.reference || basis.at( "value" ) != change.previous
        || !basis.at( "trial_question" ).is_string() || !basis.at( "track_question" ).is_string()
        || !change.rangeQuestion.empty() || change.marking || !PASSIVE_CHANGE::digest( change.candidateHash )
        || !PASSIVE_CHANGE::digest( basis.at( "board" ).get<std::string>() )
        || ( !change.pairedBoardHash.empty() && basis.at( "board" ) != change.pairedBoardHash )
        || saved.at( stem + ".kicad_pcb" ) != basis.at( "board" )
        || saved.at( stem + ".kicad_pro" ) != basis.at( "project" )
        || saved.at( stem + ".kicad_sch" ) != basis.at( "sheet" ) )
        throw CAPTURE_REFUSAL( "These gain limits belong to a different part or design. Compare again on the source PCB." );
}

// Only called after CanCopySheet binds the edited request, selection and candidate readback.
inline nlohmann::json RevisedGainInputs( const nlohmann::json& data, const PASSIVE_CHANGE& change,
                                         const std::filesystem::path& document, const nlohmann::json& saved )
{
    CheckSampleInputs( data, change, document, saved );
    if( change.pairedBoardHash.empty() )
        throw CAPTURE_REFUSAL( "Only the sheet was checked. Compare again on the source PCB." );
    auto inputs = data.at( "basis" );
    inputs["value"] = change.proposed;
    inputs["sheet"] = change.candidateHash;
    return inputs;
}

inline std::vector<SUPPLY_PAD> SupplyPads( const nlohmann::json& result )
{
    const bool contacts = result.contains( "contact_pads" );
    if( result.contains( "bypass_pad" ) )
    {
        const auto& row = result.at( "bypass_pad" );
        const auto& decision = result.at( "decision" );
        const auto metrics = nlohmann::json{ { "request_count", 0 }, { "cost_nano_usd", 0 }, { "transport", "local" } };
        if( contacts || result.contains( "power_pads" ) || result.at( "phase" ) != "inspect"
            || result.at( "provider" ) != "local" || result.at( "metrics" ) != metrics
            || result.at( "read_subject" ) != "selected" || decision.at( "operation" ) != "pcb.net.inspect"
            || decision.at( "status" ) != "answered" || !decision.at( "command" ).is_null()
            || decision.at( "requires_editor_approval" ) != false || !row.is_object() || row.size() != 3 )
            throw std::runtime_error( "unexpected bypass pad" );
        SUPPLY_PAD pad{ row.at( "reference" ).get<std::string>(), row.at( "number" ).get<std::string>(),
                        row.at( "uuid" ).get<std::string>() };
        if( !CanonicalPcbId( pad.uuid ) || !std::regex_match( pad.reference, std::regex( "C[0-9]{1,6}" ) )
            || ( pad.number != "1" && pad.number != "2" ) )
            throw std::runtime_error( "ambiguous bypass pad" );
        return { pad };
    }
    if( !contacts && !result.contains( "power_pads" ) ) return {};
    const auto& rows = result.at( contacts ? "contact_pads" : "power_pads" );
    const auto& decision = result.at( "decision" );
    const auto& question = decision.at( "parameters" ).at( "question" );
    if( !rows.is_array() || rows.empty() || rows.size() > 8
        || result.at( "phase" ) != "inspect" || result.at( "provider" ) != "local"
        || ( decision.at( "operation" ) != "pcb.snapshot.inspect"
             && !( contacts && decision.at( "operation" ) == "pcb.contacts.compare" ) )
        || decision.at( "status" ) != "answered"
        || !decision.at( "command" ).is_null() || decision.at( "requires_editor_approval" ) != false
        || ( !contacts && question != PCB_FIRST_REVIEW && question != PCB_POWER_REVIEW ) )
        throw std::runtime_error( "unexpected pad list" );
    std::string requested;
    std::set<std::string> allowed;
    if( contacts )
    {
        allowed = RequestedContactPins( question.get<std::string>(), requested );
        if( result.contains( "power_pads" ) || allowed.empty() )
            throw std::runtime_error( "unexpected contact list" );
    }
    std::set<std::string> numbers, ids;
    std::vector<SUPPLY_PAD> pads;
    for( const auto& row : rows )
    {
        SUPPLY_PAD pad{ row.at( "reference" ).get<std::string>(), row.at( "number" ).get<std::string>(),
                        row.at( "uuid" ).get<std::string>() };
        if( row.size() != 3 || !CanonicalPcbId( pad.uuid )
            || !std::regex_match( pad.reference, std::regex( "[A-Z]{1,6}[0-9]{1,6}" ) )
            || !std::regex_match( pad.number, std::regex( "[1-9][0-9]{0,4}" ) )
            || ( contacts && ( !allowed.contains( pad.number ) ||
                                wxString::FromUTF8( requested ).CmpNoCase( wxString::FromUTF8( pad.reference ) ) ) )
            || ( !pads.empty() && pad.reference != pads.front().reference )
            || !numbers.insert( pad.number ).second || !ids.insert( pad.uuid ).second )
            throw std::runtime_error( "ambiguous supply pad" );
        pads.push_back( pad );
    }
    return pads;
}

inline std::vector<std::pair<std::string,std::string>> SheetTraceChoices(
        const nlohmann::json& review, const std::string& question )
{
    if( !review.contains( "pin_choices" ) ) return {};
    const auto& rows = review.at( "pin_choices" );
    if( !question.ends_with( ".pins" ) || SheetQuestionReference( question ).empty()
        || !rows.is_array() || rows.empty() || rows.size() > 96 )
        throw std::runtime_error( "unexpected pin list" );
    std::vector<std::pair<std::string,std::string>> options;
    std::set<std::string> seen;
    for( const auto& row : rows )
    {
        if( !row.is_array() || row.size() != 2 ) throw std::runtime_error( "bad pin row" );
        const auto number = row.at( 0 ).get<std::string>();
        const auto net = row.at( 1 ).get<std::string>();
        if( PinTraceQuestion( question, number ).empty()
            || !seen.insert( number ).second || net.empty() || net.size() > 320
            || net.find_first_of( "\r\n\t" ) != net.npos || net.find( '\0' ) != net.npos )
            throw std::runtime_error( "ambiguous pin list" );
        options.emplace_back( number, net );
    }
    return options;
}

inline std::vector<SCHEMATIC_PEER_PIN> SheetPinLocations( const nlohmann::json& review )
{
    if( !review.contains( "locations" ) ) return {};
    const auto& rows = review.at( "locations" );
    if( !rows.is_array() || rows.empty() || rows.size() > 8 )
        throw std::runtime_error( "invalid pin choices" );
    std::vector<SCHEMATIC_PEER_PIN> result;
    for( const auto& row : rows )
    {
        if( !row.is_object() || row.size() != 4 ) throw std::runtime_error( "invalid pin target" );
        SCHEMATIC_PEER_PIN pin{ {}, {}, row.at( "reference" ).get<std::string>(),
                                row.at( "number" ).get<std::string>(), row.at( "symbol_uuid" ).get<std::string>(),
                                row.at( "pin_uuid" ).get<std::string>(), true };
        if( !CanonicalPcbId( pin.symbolUuid ) || !CanonicalPcbId( pin.pinUuid ) || pin.symbolUuid == pin.pinUuid
            || pin.reference.empty() || pin.reference.size() > 32 || pin.number.empty() || pin.number.size() > 16
            || pin.reference.find_first_not_of( "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_+-" ) != pin.reference.npos
            || pin.number.find_first_not_of( "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_+-" ) != pin.number.npos )
            throw std::runtime_error( "ambiguous sheet terminal" );
        for( const auto& prev : result )
            if( prev.pinUuid == pin.pinUuid || prev.pinUuid == pin.symbolUuid || prev.symbolUuid == pin.pinUuid
                || ( prev.reference == pin.reference ) != ( prev.symbolUuid == pin.symbolUuid )
                || ( prev.reference == pin.reference && prev.number == pin.number ) )
                throw std::runtime_error( "repeated sheet terminal" );
        result.push_back( std::move( pin ) );
    }
    return result;
}

inline bool ValueTrialPins( const std::vector<SCHEMATIC_PEER_PIN>& pins, bool supply )
{
    // Other accessible terminals are context only, never additional edit targets.
    return ( pins.size() == 2 || ( supply && pins.size() > 2 && pins.size() <= 8 ) )
           && pins[0].reference == pins[1].reference && pins[0].symbolUuid == pins[1].symbolUuid
           && pins[0].pinUuid != pins[1].pinUuid && pins[0].number == "1" && pins[1].number == "2"
           && std::none_of( pins.begin()+2, pins.end(), [&]( const auto& pin ){
                    return pin.reference == pins[0].reference || pin.symbolUuid == pins[0].symbolUuid;
              } );
}

// The power worker offers pin 1 of each independently passing part. No
// priority is implied by their order. Bind the selection at comparison time.
inline std::string SelectedPowerTrial( const std::vector<SCHEMATIC_PEER_PIN>& pins,
                                       const std::string& selection )
{
    std::string chosen;
    if( pins.size() > 8 ) return {};
    for( const auto& pin : pins )
    {
        if( pin.number != "1" || pin.symbolUuid.empty() || !pin.reference.starts_with( 'R' ) ) return {};
        if( selection.ends_with( "@" + Sha256Hex( nlohmann::json::array( { pin.symbolUuid } ).dump() ) ) )
        {
            if( !chosen.empty() ) return {};
            chosen = pin.reference;
        }
    }
    return chosen;
}

// Only the question can follow a change of selection. This identity is
// deliberately unsuitable for preview or application, which require the
// complete selection and a new checked result for the selected symbol.
inline std::string PowerQuestionSource( const PCB_CAPTURE& sheet )
{
    const auto& src = sheet.revision;
    const auto root = src.selection.substr( 0, src.selection.find( '@' ) );
    if( !sheet.schematicInspectionOnly || !sheet.refusal.empty() || src.request != SHEET_CHECK
        || root.empty() || src.document.empty() || src.live.empty() || src.saved.empty() )
        throw std::runtime_error( "missing sheet for power check" );
    return Sha256Hex( nlohmann::json::array( { src.document, root, Sha256Hex( src.live ),
                                               src.saved, sheet.sourceNotices } ).dump() );
}

// Only a successful, explicit canvas location can change the subject.
// Keep the original check and the actual KiCad selection independent.
inline std::string CheckedTerminalQuestion( const std::string& reference, const std::string& number )
{
    const auto terminal = reference + "." + number;
    if( reference.empty() || number.empty() || reference.find( '.' ) != std::string::npos
        || SheetDriverQuery( "What drives " + terminal + "?" ) != terminal ) return {};
    return std::string( SHEET_CHECK ) + " " + terminal;
}

inline std::string ShownPinContext( const nlohmann::json& review,
                                    const std::vector<SCHEMATIC_PEER_PIN>& offered,
                                    const SCHEMATIC_PEER_PIN& shown )
{
    if( SheetPinLocations( review ) != offered
        || std::find( offered.begin(), offered.end(), shown ) == offered.end() )
        throw std::runtime_error( "the displayed pin changed" );
    return CheckedTerminalQuestion( shown.reference, shown.number );
}

struct POWER_SYMBOL_CHOICE
{
    std::string pinId;
    wxString label;
};

inline std::vector<POWER_SYMBOL_CHOICE> PowerSymbolChoices( const nlohmann::json& review )
{
    if( !review.contains( "power_inputs" ) ) return {};
    const auto check = []( bool ok ){
        if( !ok ) throw std::runtime_error( "The schematic power finding is incomplete. Choose Outputs again." );
    };
    const auto& power = review.at( "power_inputs" );
    check( review.at( "can_save" ) == false && review.at( "members" ).is_object() && review.at( "members" ).empty()
           && power.is_object() && power.size() == 2 );
    const auto& sha = power.at( "erc_sha256" ).get_ref<const std::string&>();
    check( sha.size() == 64 && sha.find_first_not_of( "0123456789abcdef" ) == sha.npos );
    const auto& pins = power.at( "pins" );
    check( pins.is_array() && !pins.empty() && pins.size() <= 2 );
    std::vector<POWER_SYMBOL_CHOICE> choices;
    for( const auto& pin : pins )
    {
        check( pin.is_object() && pin.size() == 5 );
        const auto& id = pin.at( "pin_uuid" ).get_ref<const std::string&>();
        const auto& symbol = pin.at( "symbol_uuid" ).get_ref<const std::string&>();
        const auto& ref = pin.at( "reference" ).get_ref<const std::string&>();
        const auto& number = pin.at( "number" ).get_ref<const std::string&>();
        const auto& value = pin.at( "value" ).get_ref<const std::string&>();
        const std::string nameChars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.+-";
        check( CanonicalPcbId( id ) && CanonicalPcbId( symbol ) && id != symbol
               && !ref.empty() && ref.size() <= 33 && ref.find_first_not_of( nameChars + "#" ) == ref.npos
               && !number.empty() && number.size() <= 16 && number.find_first_not_of( nameChars ) == number.npos
               && !value.empty() && value.size() <= 24 && value.find_first_not_of( nameChars + "/" ) == value.npos );
        const wxString label = wxString::FromUTF8( ref + " pin " + number + " · " + value );
        for( const auto& earlier : choices ) check( earlier.pinId != id && earlier.label != label );
        choices.push_back( { id, label } );
    }
    return choices;
}

inline constexpr char PCB_VALUE_REVIEW[] = "Review the selected PCB value against the saved schematic";

struct PCB_VALUE_CHANGE
{
    struct PIN
    {
        std::string number, id, net;
        bool operator==( const PIN& ) const = default;
    };
    std::string padId, footprintId, fieldId, reference, footprint, symbolPath, oldValue, newValue;
    std::string instance, sourceHash, saved;
    std::array<PIN, 2> pins;
    bool operator==( const PCB_VALUE_CHANGE& ) const = default;
};

inline bool StandardChipPackage( const std::string& footprint, bool capacitor )
{
    const std::string prefix = capacitor ? "Capacitor_SMD:C_" : "Resistor_SMD:R_";
    static const std::set<std::string> bodies{ "0402_1005Metric", "0603_1608Metric",
                                               "0805_2012Metric", "1206_3216Metric" };
    return footprint.starts_with( prefix ) && bodies.contains( footprint.substr( prefix.size() ) );
}

inline bool RequireValueLibraries( const std::string& footprint, const std::string& previous )
{
    return previous.ends_with( " 1%" ) ||
           ( footprint != "Resistor_SMD:R_0603_1608Metric" && footprint != "Capacitor_SMD:C_0603_1608Metric" );
}

inline void VerifyValueLibraries( const std::string& footprint, const nlohmann::json& pins,
                                  const std::function<void( const std::string&, const std::string& )>& read,
                                  const std::string& previous = {} )
{
    const bool paired = previous.ends_with( " 1%" );
    if( !StandardChipPackage( footprint, footprint.starts_with( "Capacitor_SMD:" ) )
        || !RequireValueLibraries( footprint, previous ) || !pins.is_object()
        || pins.size() < 4 || pins.size() > ( paired ? 258u : 4u ) )
        throw CAPTURE_REFUSAL( "Compare the selected chip with its library again." );
    const auto colon = footprint.find( ':' );
    const std::array<std::string, 4> names{
        "template/fp-lib-table", "template/sym-lib-table", "symbols/Device.kicad_sym",
        "footprints/" + footprint.substr( 0, colon ) + ".pretty/" + footprint.substr( colon + 1 ) + ".kicad_mod" };
    for( const auto& name : names )
        read( name, pins.at( name ).get<std::string>() );
    if( paired )
        for( const auto& [name, pin] : pins.items() )
        {
            if( std::find( names.begin(), names.end(), name ) != names.end() ) continue;
            if( !( ( name.starts_with( "symbols/" ) && name.ends_with( ".kicad_sym" ) )
                   || ( name.starts_with( "footprints/" ) && name.ends_with( ".kicad_mod" ) ) )
                || name.find( ".." ) != name.npos || name.find( '\0' ) != name.npos )
                throw CAPTURE_REFUSAL( "Recheck the original stock libraries for this board." );
            read( name, pin.get<std::string>() );
        }
}

struct PAD_COMPARISON_TEXT
{
    wxString heading, body, details;
    bool onlyValueDiffers = false;
    std::optional<PCB_VALUE_CHANGE> valueChange{};
};

inline PAD_COMPARISON_TEXT CheckedPadComparison( const PCB_CAPTURE& captured, const nlohmann::json& result )
{
    const auto check = []( bool valid ){
        if( !valid ) throw std::runtime_error( "The schematic reading cannot be matched to the selected PCB pad." );
    };
    const auto text = [&]( const nlohmann::json& field, size_t limit, bool empty = false, bool multiline = false ){
        const auto& raw = field.get_ref<const std::string&>();
        check( raw.size() <= limit && ( empty || !raw.empty() ) );
        const auto value = wxString::FromUTF8( raw.data(), raw.size() );
        check( value.ToStdString( wxConvUTF8 ) == raw );
        for( wxUniChar c : value )
        {
            const auto n = c.GetValue();
            check( ( n >= 32 || ( multiline && n == '\n' ) ) && !( n >= 0x7f && n <= 0x9f )
                   && !( n >= 0x2028 && n <= 0x202e ) && !( n >= 0x2066 && n <= 0x2069 ) );
        }
        return value;
    };
    const bool project = captured.revision.request == PCB_PROJECT_PAD_COMPARISON;
    check( captured.selectedPad.has_value() && IsPcbSelectionInspection( captured.revision.request )
           && result.is_object() );
    const auto& schema = result.at( "schema" );
    const bool sibling = project && schema == "copperpath.project-pad-schematic/2";
    const bool fieldReview = !project && schema == "copperpath.pad-schematic/2";
    const bool section = !project && schema == "copperpath.pad-schematic/3";
    check( project ? ( ( sibling && result.size() == 12 )
                       || ( schema == "copperpath.project-pad-schematic/1" && result.size() == 11 ) )
                   : ( section && result.size() == 16 ) || ( fieldReview && result.size() == 15 )
                     || ( schema == "copperpath.pad-schematic/1" && result.size() == 14 ) );
    const auto& pad = *captured.selectedPad;
    const auto& id = captured.revision.selection;
    const auto ref = text( result.at( "reference" ), 64 ), number = text( result.at( "number" ), 32 );
    const auto sheet = text( result.at( "sheet" ), 255 );
    const auto& path = result.at( "symbol_path" ).get_ref<const std::string&>();
    const auto saved = nlohmann::json::parse( captured.revision.saved );
    const auto delimiter = captured.revision.document.rfind( '@' );
    auto file = std::filesystem::path( captured.revision.document.substr( 0, delimiter ) );
    check( delimiter != std::string::npos && file.is_absolute() && file.extension() == ".kicad_pcb"
           && file.replace_extension( ".kicad_sch" ).filename().string() == result.at( "sheet" ).get_ref<const std::string&>()
           && saved.contains( result.at( "sheet" ).get<std::string>() )
           && CanonicalPcbId( id ) && CanonicalPcbId( pad.footprintId ) && id != pad.footprintId
           && path.size() == 37 && path[0] == '/' && CanonicalPcbId( path.substr( 1 ) )
           && path == pad.symbolPath && result.at( "reference" ) == pad.reference && result.at( "number" ) == pad.number
           && result.at( "pad_id" ) == id && result.at( "footprint_id" ) == pad.footprintId );
    const auto& pcb = result.at( "pcb" );
    const auto& sch = result.at( "schematic" );
    const nlohmann::json expected = { { "value", pad.value }, { "footprint", pad.footprint }, { "net", captured.reference },
                                       { "electrical_type", pad.electricalType }, { "pin_name", pad.pinName } };
    check( !captured.reference.empty() && pcb == expected && sch.is_object() && sch.size() == 5 );
    const auto readable = []( const wxString& s ){ return s.empty() ? wxString( wxS( "(unrecorded)" ) ) : s; };
    const auto shortText = [&]( const wxString& s ){ return s.size() > 48 ? s.Left( 47 ) + wxS( "…" ) : readable( s ); };
    PAD_COMPARISON_TEXT out{ ref + wxS( " pad " ) + number + wxS( " · saved schematic" ), {}, {} };
    for( const auto* side : { &pcb, &sch } )
    {
        const bool board = side == &pcb;
        const auto net = text( side->at( "net" ), 256, !board );
        const auto type = text( side->at( "electrical_type" ), 256, true );
        const auto value = text( side->at( "value" ), 256, true );
        const auto footprint = text( side->at( "footprint" ), 256, true );
        const auto name = text( side->at( "pin_name" ), 256, true );
        const wxString title = board ? wxS( "PCB" ) : wxS( "Saved schematic" );
        if( !board ) { out.body += '\n'; out.details += wxS( "\n\n" ); }
        out.body += title + wxS( " · net " ) + shortText( net ) + wxS( " · " ) + shortText( type );
        out.details += title + ( board ? wxString() : wxS( " · " ) + sheet )
                       + wxS( "\nNet · " ) + readable( net ) + wxS( "\nElectrical type · " ) + readable( type )
                       + wxS( "\nPin name · " ) + readable( name ) + wxS( "\nValue · " ) + readable( value )
                       + wxS( "\nFootprint · " ) + readable( footprint );
    }
    const auto boardValue = text( pcb.at( "value" ), 256, true );
    if( pcb.at( "value" ) != sch.at( "value" ) )
        out.body += wxS( "\nValue differs · PCB " ) + shortText( boardValue )
                    + wxS( " · schematic " ) + shortText( text( sch.at( "value" ), 256, true ) );
    else if( !boardValue.empty() )
        out.body += wxS( "\nValue " ) + shortText( boardValue ) + wxS( " in both." );
    if( pcb.at( "footprint" ) != sch.at( "footprint" ) ) out.body += wxS( "\nFootprint assignments differ." );
    if( pcb.at( "net" ) != sch.at( "net" ) ) out.body += wxS( "\nNet assignments differ." );
    if( pcb.at( "electrical_type" ) != sch.at( "electrical_type" ) ) out.body += wxS( "\nElectrical types differ." );
    if( pcb.at( "pin_name" ) != sch.at( "pin_name" ) ) out.body += wxS( "\nPin names differ." );
    out.onlyValueDiffers = !project && pcb.at( "value" ) != sch.at( "value" )
            && pcb.at( "net" ) == sch.at( "net" ) && pcb.at( "footprint" ) == sch.at( "footprint" )
            && pcb.at( "pin_name" ) == sch.at( "pin_name" ) && pcb.at( "electrical_type" ) == sch.at( "electrical_type" );
    if( fieldReview )
    {
        const auto& correction = result.at( "value_correction" );
        check( out.onlyValueDiffers && pad.electricalType == "passive" && !pad.footprint.empty()
               && correction.is_object() && correction.size() == 3 && pad.pinName.empty() );
        const bool capacitor = correction.at( "library_id" ) == "Device:C";
        check( capacitor || correction.at( "library_id" ) == "Device:R" );
        const auto field = correction.at( "field_id" ).get<std::string>();
        std::set<std::string> ids{ field, pad.footprintId, path.substr( 1 ) };
        check( CanonicalPcbId( field ) && ids.size() == 3 );
        static const std::regex marking( R"([0-9]{1,8}([RrKkM][0-9]{0,5}|\.[0-9]{1,5}[RrKkM]?)?)" );
        static const std::regex capacitance( R"([0-9]{1,8}(\.[0-9]{1,5})?[pnu]F?)" );
        static const std::regex resistorRef( R"(R[1-9][0-9]{0,5})" ), capacitorRef( R"(C[1-9][0-9]{0,5})" );
        check( std::regex_match( pad.reference, capacitor ? capacitorRef : resistorRef )
               && StandardChipPackage( pad.footprint, capacitor ) );
        const bool annotated = !capacitor && pad.value.ends_with( " 1%" );
        if( capacitor || RequireValueLibraries( pad.footprint, pad.value ) )
            check( result.at( "errors" ) == 0 && result.at( "warnings" ) == 0 && result.at( "exclusions" ) == 0 );
        const auto literal = [&]( const nlohmann::json& v ){
            const auto s = text( v, 32 ).ToStdString( wxConvUTF8 );
            if( annotated )
                check( TrialResistorMarking( s, true ) );
            else
                check( std::regex_match( s, capacitor ? capacitance : marking )
                       && ( !capacitor || s.find_first_of( "123456789" ) != std::string::npos ) );
            return s;
        };
        PCB_VALUE_CHANGE change{ id, pad.footprintId, field, pad.reference, pad.footprint, path,
            literal( pcb.at( "value" ) ), literal( sch.at( "value" ) ), captured.revision.document,
            Sha256Hex( captured.revision.live ), captured.revision.saved, {} };
        const auto& pins = correction.at( "pads" );
        check( pins.is_array() && pins.size() == 2 );
        bool selected = false;
        for( size_t i = 0; i < pins.size(); ++i )
        {
            const auto& pin = pins.at( i );
            check( pin.is_object() && pin.size() == 3 && pin.at( "number" ) == std::to_string( i + 1 ) );
            auto& checked = change.pins[i];
            checked = { pin.at( "number" ).get<std::string>(), pin.at( "id" ).get<std::string>(),
                        text( pin.at( "net" ), 256 ).ToStdString( wxConvUTF8 ) };
            check( CanonicalPcbId( checked.id ) && ids.insert( checked.id ).second );
            if( checked.id == id )
            {
                check( checked.number == pad.number && checked.net == captured.reference );
                selected = true;
            }
        }
        check( selected && change.pins[0].net != change.pins[1].net && change.newValue.size() <= change.oldValue.size() );
        out.valueChange = std::move( change );
        out.details += wxS( "\n\nReview PCB value checks only the Value field against the saved symbol and current board. Verify the actual part and its ratings before use." );
    }
    else if( out.onlyValueDiffers && pad.footprint.starts_with( "Capacitor_SMD:" ) )
        out.body += wxS( "\nRead only. Check the sheet limits, findings and part fields. Value review needs a standard unpolarized chip (0402, 0603, 0805 or 1206) with explicit units and a marking no longer than the original." );
    else if( out.onlyValueDiffers && pad.footprint.starts_with( "Resistor_SMD:" ) )
    {
        out.body += wxS( "\nRead only. Check the resistor’s order code, ratings and assembly notes on both sides before changing its value." );
        out.details += wxS( "\n\nCompare " ) + ref
                       + wxS( "’s Footprint Properties with the saved symbol. A value change alone cannot update a specified part. Resolve the difference in KiCad and compare again." );
    }
    else if( out.onlyValueDiffers )
        out.details += wxS( "\n\nCheck which value your design requires. To change the PCB, edit Value in " )
                       + ref + wxS( "’s Footprint Properties. Compare the pad again after editing." );

    out.details += wxS( "\n\nPad UUID · " ) + wxString::FromUTF8( id ) + wxS( "\nFootprint UUID · " )
            + wxString::FromUTF8( pad.footprintId )
            + ( sibling || section ? wxS( "\nPCB footprint’s linked symbol · " ) : wxS( "\nSymbol path · " ) ) + wxString::FromUTF8( path );
    if( section )
    {
        const auto& unit = result.at( "section" );
        const auto& target = result.at( "section_path" ).get_ref<const std::string&>();
        check( pcb == sch && unit.is_number_integer() && unit >= 1 && unit <= 3
               && target.size() == 37 && target[0] == '/' && CanonicalPcbId( target.substr( 1 ) )
               && target.substr( 1 ) != id && target.substr( 1 ) != pad.footprintId );
        out.heading = ref + wxS( " pad " ) + number + wxS( " · schematic section " )
                      + wxString::Format( wxS( "%c" ), 'A' + unit.get<int>() - 1 );
        if( target != path )
            out.body += wxS( "\nThe footprint links to another section. Open the schematic to see this pin." );
        out.details += wxS( "\nSection that owns this pin · " ) + wxString::FromUTF8( target );
    }
    if( project )
    {
        const auto& unit = result.at( "unit" );
        const auto& source = result.at( "source" );
        check( unit.is_number_integer() && unit >= 1 && unit <= ( sibling ? 26 : 64 ) && source.is_object() && source.size() == 3 );
        const auto lib = text( source.at( "library_id" ), 256 );
        const auto member = text( source.at( "member" ), 128 );
        const auto& name = source.at( "member" ).get_ref<const std::string&>();
        const auto& pin = source.at( "sha256" ).get_ref<const std::string&>();
        const std::filesystem::path relative( name );
        const int colon = lib.Find( ':' );
        check( colon > 0 && static_cast<size_t>( colon + 1 ) < lib.size() && lib.AfterFirst( ':' ).Find( ':' ) == wxNOT_FOUND
               && relative == relative.filename() && relative.extension() == ".kicad_sym"
               && saved.contains( "sym-lib-table" ) && saved.at( name ) == pin
               && pin.size() == 64 && pin.find_first_not_of( "0123456789abcdef" ) == pin.npos );
        out.heading = ref + wxS( " pad " ) + number + wxS( " · schematic unit " ) + wxString::Format( wxS( "%d" ), unit.get<int>() );
        if( sibling )
        {
            const auto& gate = result.at( "gate_path" ).get_ref<const std::string&>();
            check( gate.size() == 37 && gate[0] == '/' && gate != path );
            const auto gateId = gate.substr( 1 );
            check( CanonicalPcbId( gateId ) && gateId != id && gateId != pad.footprintId );
            out.body += wxS( "\nThis footprint links to a different unit of " ) + ref + wxS( ". The pin belongs to gate " )
                    + wxString::Format( wxS( "%c." ), 'A' + unit.get<int>() - 1 );
            out.details += wxS( "\nSchematic gate that owns this pin · " ) + wxString::FromUTF8( gate );
        }
        out.body += wxS( "\nElectrical rules were not run for this reading." );
        out.details += wxS( "\nProject symbol · " ) + lib + wxS( "\nSource library · " ) + member;
        return out;
    }

    const auto count = [&]( const char* key ){
        const auto& n = result.at( key );
        check( n.is_number_integer() && n <= 1000000u && n >= 0 );
        return n.get<int>();
    };
    const auto& disabled = result.at( "disabled_erc" );
    check( disabled.is_array() && disabled.size() <= 128 );
    wxString names;
    std::set<wxString> distinct;
    for( const auto& entry : disabled )
    {
        const auto name = text( entry, 128 );
        check( distinct.insert( name ).second );
        if( out.valueChange && RequireValueLibraries( out.valueChange->footprint, out.valueChange->oldValue ) )
            check( name != wxS( "lib_symbol_issues" ) && name != wxS( "lib_symbol_mismatch" ) );
        if( !names.empty() ) names += wxS( ", " );
        names += name;
    }
    out.details += wxString::Format( wxS( "\n\nSaved schematic ERC\nErrors %d, Warnings %d, Exclusions %d" ),
                                count( "errors" ), count( "warnings" ), count( "exclusions" ) )
            + wxS( "\nDisabled checks · " ) + ( names.empty() ? wxString( wxS( "none" ) ) : names )
            + wxS( "\n" ) + text( result.at( "erc_details" ), 64 * 1024, false, true );
    return out;
}

inline FABRICATION_LOCATION ReadFabricationLocation( const nlohmann::json& finding, bool ready )
{
    FABRICATION_LOCATION location;
    const auto& coordinates = finding.at( "bounds_nm" );
    if( !coordinates.is_array() || coordinates.size() != location.bounds.size() )
        throw std::runtime_error( "The reported position is unavailable." );
    for( size_t i = 0; i < location.bounds.size(); ++i )
    {
        const auto& value = coordinates.at( i );
        // Reject even UINT64_MAX before the JSON library's mixed signed/unsigned comparisons.
        if( !value.is_number_integer() || value > 900000000u || value < -900000000 )
            throw std::runtime_error( "The reported position is outside the supported canvas area." );
        location.bounds[i] = value.get<int>();
    }
    const auto& [left, top, right, bottom] = location.bounds;
    if( left > right || top > bottom )
        throw std::runtime_error( "The reported PCB bounds are inverted." );
    const auto label = finding.at( "label" ).get<std::string>();
    location.label = wxString::FromUTF8( label );
    if( ready )
    {
        if( finding.contains( "path_nm" ) )
        {
            const auto& path = finding.at( "path_nm" );
            const auto invalid = []{ throw std::runtime_error( "Check the return path again on the current board." ); };
            if( finding.size() != 3 || path.size() < 2 || path.size() > 257 || !path.is_array() ) invalid();
            std::array<int, 4> extent{ right, bottom, left, top };
            for( const auto& point : path )
            {
                if( !point.is_array() || point.size() != 2 ) invalid();
                std::array<int, 2> xy;
                for( size_t i : { 0u, 1u } )
                {
                    const auto& n = point.at( i );
                    if( !n.is_number_integer() || n > 900000000u || n < -900000000 ) invalid();
                    xy[i] = n.get<int>();
                    extent[i] = std::min( extent[i], xy[i] );
                    extent[i+2] = std::max( extent[i+2], xy[i] );
                }
                if( std::find( location.path.begin(), location.path.end(), xy ) != location.path.end() ) invalid();
                location.path.push_back( xy );
            }
            if( extent != location.bounds ) invalid();
        }
        return location;
    }

    if( !finding.is_object() || finding.size() != 3 || location.label.empty() || location.label.size() > 384
        || std::any_of( location.label.begin(), location.label.end(), []( wxUniChar c ){
                const auto n = c.GetValue();
                return ( n < 32 && n != '\n' ) || ( n >= 0x7f && n <= 0x9f );
            } ) )
        throw std::runtime_error( "The refused finding has no verified canvas label." );
    const auto identifier = []( const std::string& name, size_t limit ){
        return !name.empty() && name.size() <= limit
               && name.find_first_not_of( "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.+-" ) == name.npos;
    };
    if( finding.contains( "component" ) )
    {
        const auto& component = finding.at( "component" );
        const auto ref = component.at( "reference" ).get<std::string>();
        if( !component.is_object() || component.size() != 2 || !identifier( ref, 64 )
            || !CanonicalPcbId( component.at( "footprint" ).get<std::string>() ) )
            throw std::runtime_error( "The review could not identify a unique physical component on this board." );
        location.target = wxString::FromUTF8( ref ) + wxS( " on board" );
        return location;
    }

    const bool trackGap = finding.contains( "track_gap" );
    const auto& pair = finding.at( trackGap ? "track_gap" : "pad_pair" );
    const auto net = pair.at( "net" ).get<std::string>();
    if( !pair.is_object() || pair.size() != ( trackGap ? 3 : 2 ) || net.empty() || net.size() > 96
        || net.find_first_not_of( "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./+()~-" ) != net.npos
        || ( left == right && top == bottom ) )
        throw std::runtime_error( "The review could not identify this open connection." );
    const auto readPad = [&]( const nlohmann::json& pad ){
        REPORTED_PAD result{ pad.at( "uuid" ).get<std::string>(), pad.at( "reference" ).get<std::string>(),
                             pad.at( "number" ).get<std::string>() };
        const auto& [id, ref, number] = result;
        if( !pad.is_object() || pad.size() != 3 || !CanonicalPcbId( id ) || !identifier( ref, 64 )
            || ref.find_first_of( "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz" ) != 0
            || ref.back() < '0' || ref.back() > '9' || !identifier( number, 32 ) || number.find_first_of( "_.+-" ) == 0 )
            throw std::runtime_error( "The open connection has an unidentified PCB pad." );
        return result;
    };
    const auto shortNet = net.size() <= 18 ? net : net.substr( 0, 9 ) + "…" + net.substr( net.size() - 6 );
    location.target = wxString::FromUTF8( shortNet ) + wxS( " gap" );
    if( trackGap )
    {
        const auto pad = readPad( pair.at( "pad" ) );
        const auto& track = pair.at( "track" );
        const auto trackId = track.at( "uuid" ).get<std::string>();
        if( !track.is_object() || track.size() != 2 || track.at( "layer" ) != "F.Cu"
            || !CanonicalPcbId( trackId ) || trackId == pad.id
            || label != net + " · " + ReportedPadName( pad ) + " and F.Cu track" )
            throw std::runtime_error( "The reported track or pad does not match this view." );
        // The reported track anchor locates a copper object, not permission to use it as a route endpoint.
        return location;
    }
    const auto& pads = pair.at( "pads" );
    if( !pads.is_array() || pads.size() != 2 )
        throw std::runtime_error( "The review could not identify both pads." );
    REPORTED_PAD_PAIR reported{ net, { readPad( pads.at( 0 ) ), readPad( pads.at( 1 ) ) }, location.bounds };
    const auto first = ReportedPadName( reported.pads[0] ), second = ReportedPadName( reported.pads[1] );
    if( reported.pads[0].id == reported.pads[1].id || wxString::FromUTF8( first ).CmpNoCase( wxString::FromUTF8( second ) ) == 0
        || label != net + " · " + first + " ↔ " + second )
        throw std::runtime_error( "The open connection label differs from its two distinct PCB pads." );
    location.padPair = std::move( reported );
    return location;
}

// The two named lengths are a read-only measurement. They don't imply
// supply/return roles and must never inherit a width preview or Apply action.
inline FABRICATION_LOCATION ReadComparedPaths( const nlohmann::json& result, const std::string& question,
                                              const std::string& operation )
{
    const auto& answer = result.at( "decision" );
    const auto& paths = result.at( "compared_paths" );
    const auto local = nlohmann::json{ { "request_count", 0 }, { "cost_nano_usd", 0 }, { "transport", "local" } };
    if( !RouteDifferenceQuestion( question ) || result.size() != 8
        || ( operation != "pcb.placement.measure" && operation != "pcb.snapshot.inspect" )
        || result.at( "schema" ) != "copperpath.native-assistant-result/1"
        || result.at( "phase" ) != "inspect" || result.at( "provider" ) != "local" || result.at( "metrics" ) != local
        || answer.at( "operation" ) != operation || answer.at( "status" ) != "answered"
        || answer.at( "parameters" ).size() != 1 || answer.at( "parameters" ).at( "question" ) != question
        || !answer.at( "command" ).is_null() || answer.at( "requires_editor_approval" ) != false
        || !paths.is_array() || paths.size() != 2 || paths.at( 0 ).at( "label" ) != "First path"
        || paths.at( 1 ).at( "label" ) != "Second path" )
        throw std::runtime_error( "Check the two named routes again." );
    auto frame = ReadFabricationLocation( paths.at( 0 ), true );
    auto other = ReadFabricationLocation( paths.at( 1 ), true );
    if( frame.path.empty() || frame.path.size() > 65 || other.path.empty() || other.path.size() > 65 )
        throw std::runtime_error( "Cannot show both measured paths." );
    frame.comparedPaths = true;
    frame.measuredSelection = true;
    frame.neighbour = std::move( other.path );
    for( size_t i : { 0u, 1u } )
    {
        frame.bounds[i] = std::min( frame.bounds[i], other.bounds[i] );
        frame.bounds[i+2] = std::max( frame.bounds[i+2], other.bounds[i+2] );
    }
    return frame;
}

// This answer is navigation only. A gain trial, fabrication finding or
// output approval cannot be substituted for a power result.
inline void CheckPowerReading( const nlohmann::json& value, const std::string& expected )
{
    const auto& targets = value.at( "locations" );
    const auto& sheet = value.at( "sheet_review" );
    if( expected.empty() || value.size() != 13 || value.at( "resistor_power" ) != expected
        || value.at( "track_effects" ) != "checked" || value.at( "can_save" ) != false
        || value.at( "members" ) != nlohmann::json::object()
        || !targets.is_array() || targets.empty() || targets.size() > 8
        || sheet.size() != 1 || !sheet.contains( "board_drc_sha256" )
        || value.at( "summary" ).get_ref<const std::string&>().empty()
        || value.at( "details" ).get_ref<const std::string&>().empty() )
        throw std::runtime_error( "Check the resistor limits on this PCB again." );
    for( const auto& target : targets )
        if( !target.contains( "component" ) || ReadFabricationLocation( target, false ).target.empty() )
            throw std::runtime_error( "Review the limiting parts on this board again." );
}

// Only presentation uses these lines. Keep the measured limit, bounds
// and operating point together, separate from the independent file verdict.
inline wxString OutputPowerNote( const wxString& checked )
{
    // The worker inserts decision and rounding cautions before the
    // operating point. Never truncate them to a fixed number of lines.
    // Omit only the repeated ERC/DRC counts when their boundary is known.
    const wxString end = wxS( "\nOther contacts open. Check actual copper and thermal ratings.\n" );
    const auto pos = checked.find( end );
    const auto text = pos == wxString::npos ? checked : checked.Left( pos + end.size() - 1 );
    return text + wxS( "\nEstimate stays in this editor.\n\n" );
}

// Each worker receives an owned byte snapshot and a typed request. Only a
// current successful result can draw a proposal. The editor owns approval.
class PCB_MOVE_REVIEW : public wxPanel
{
public:
    using CAPTURE = std::function<std::optional<PCB_CAPTURE>( const std::string& )>;
    using PREVIEW = std::function<bool( const MOVE* )>;
    using APPLY = std::function<APPLY_RESULT( const MOVE&, const PCB_CAPTURE&, const CHECKED_PCB& )>;
    using ROUTE_APPLY = std::function<APPLY_RESULT( const ROUTE&, const PCB_CAPTURE&, const CHECKED_PCB& )>;
    using ROUTE_PREVIEW = std::function<bool( const ROUTE&, const CHECKED_PCB* )>;
    using CIRCUIT_APPLY = std::function<APPLY_RESULT( const EDIT&, const PCB_CAPTURE&, const CHECKED_PCB& )>;
    using CIRCUIT_PREVIEW = std::function<bool( const INDICATOR&, const CHECKED_PCB& )>;
    using CIRCUIT_SAVE = std::function<wxString( const PCB_CAPTURE&, const std::string&, const std::function<bool()>& )>;
    using FOCUS_PIN = std::function<bool( const SCHEMATIC_PEER_PIN& )>;
    using TRANSFER_APPLY = std::function<APPLY_RESULT( const PCB_CAPTURE&, const CHECKED_PCB&, const nlohmann::json&, std::string& )>;
    using TRANSFER_PREVIEW = std::function<bool( const PCB_CAPTURE&, const CHECKED_PCB&, const nlohmann::json& )>;
    using FOCUS_FINDING = std::function<bool( const FABRICATION_LOCATION& )>;
    using SELECT_FINDING_REFERENCE = std::function<bool( const std::string& fieldUuid, const std::string& parentUuid )>;
    using SCHEMATIC_PCB_GUIDANCE = std::function<wxString( bool requested )>;
    using FIND_GAP_START = std::function<std::optional<size_t>( const REPORTED_PAD_PAIR&, std::optional<size_t> )>;
    using PAD_PROPERTIES = std::function<bool( const std::string& padId, const std::string& footprintId, bool open )>;
    using FIND_PAD = std::function<wxString( const wxString&, const wxString&, const std::string&, const std::string& )>;
    using FOCUS_PAD = std::function<wxString( const wxString&, const wxString&, const std::string&,
                                             std::string&, const std::string& )>;
    using SHOW_PAD_VALUE = std::function<bool( const PCB_VALUE_CHANGE&, bool reveal, const std::function<bool()>& current )>;
    using PAD_VALUE = std::function<APPLY_RESULT( const PCB_VALUE_CHANGE&, const CHECKED_PCB*, bool, const std::function<bool()>& )>;

    static void ReadRouteVias( const PCB_CAPTURE& fresh, const nlohmann::json& context,
                               const nlohmann::json& action, const nlohmann::json& plan, ROUTE& route )
    {
        const auto& command = fresh.revision.request;
        const bool bridge = IsBridgeRequest( command );
        const bool selected = IsSelectedDrill( command );
        const bool terminal = command == PCB_AUTO_ROUTE_TERMINAL;
        const bool drill = bridge || command == PCB_AUTO_ROUTE_VIA || selected || terminal;
        for( const auto* record : { &context, &action, &plan } )
            if( record->contains( "terminal_escape" ) != terminal
                || ( terminal && record->at( "terminal_escape" ) != true ) )
                throw std::runtime_error( "The routing option changed. Review the last connection again." );
        if( terminal && context.at( "selection" ) != nlohmann::json::array() )
            throw std::runtime_error( "Clear the selection before finishing the last plated connection." );
        route.terminalEscape = terminal;
        const auto validCount = [&]( const auto& record ){
            return record.contains( "via_count" ) == bridge
                   && ( !bridge || ( record.at( "via_count" ).is_number_integer() && record.at( "via_count" ) == 2 ) );
        };
        if( drill != action.contains( "via" ) || drill != plan.contains( "via" )
            || bridge != action.contains( "return_via" ) || bridge != plan.contains( "return_via" )
            || !validCount( context ) || !validCount( action ) || ( plan.contains( "via_count" ) && !validCount( plan ) ) )
            throw std::runtime_error( "The proposed holes differ from the selected routing option." );
        if( !drill ) return;
        if( !HasRoutingChoice( command, &fresh ) || context.at( "scope" ) != ( selected ? "selected_net" : "all_missing" )
            || !context.at( "nets" ).is_array() || context.at( "nets" ).size() != ( selected ? 1u : 0u )
            || context.at( "allow_vias" ) != true )
            throw std::runtime_error( "The board no longer permits this via proposal." );
        const auto read = [&]( const char* key ){
            const auto& hole = plan.at( key );
            if( !hole.is_object() || hole.size() != 5 || action.at( key ).dump() != hole.dump()
                || !CanonicalPcbId( hole.at( "uuid" ).get<std::string>() )
                || !hole.at( "diameter" ).is_number_integer() || !hole.at( "drill" ).is_number_integer()
                || hole.at( "diameter" ) != context.at( "via_diameter_iu" )
                || hole.at( "drill" ) != context.at( "via_drill_iu" ) )
                throw std::runtime_error( "The through via dimensions changed. Choose Auto-route again." );
            return ROUTE_VIA{ hole.at( "uuid" ).get<std::string>(), hole.at( "net" ).get<std::string>(),
                              Position( hole.at( "at" ) ), hole.at( "diameter" ).get<int>(), hole.at( "drill" ).get<int>() };
        };
        route.via = read( "via" );
        if( selected )
        {
            if( fresh.reference.empty() || route.via->net != fresh.reference
                || context.at( "nets" ).at( 0 ) != fresh.reference || !context.at( "selection" ).is_array()
                || context.at( "selection" ).size() != 1 )
                throw std::runtime_error( "Select the same pad again before reviewing this drill." );
            const auto& groups = context.at( "pad_groups" ).at( fresh.reference );
            if( !groups.is_array() || groups.size() != 2
                || !groups.at( 0 ).is_array() || groups.at( 0 ).size() != 1
                || !groups.at( 1 ).is_array() || groups.at( 1 ).size() != 1
                || ( groups.at( 0 ) != context.at( "selection" ) && groups.at( 1 ) != context.at( "selection" ) ) )
                throw std::runtime_error( "The selected pad is no longer one of two isolated terminals." );
            route.selectedVia = true;
        }
        if( bridge )
        {
            route.returnVia = read( "return_via" );
            if( route.returnVia->net != route.via->net || route.returnVia->uuid == route.via->uuid
                || route.returnVia->at == route.via->at )
                throw std::runtime_error( "Both holes must be distinct and on the same net." );
        }
    }

    static void VerifySurfaceEvidence( const std::filesystem::path& job, const std::filesystem::path& runtime,
                                       const PCB_CAPTURE& capture,
                                       const CHECKED_PCB& checked )
    {
        using namespace PROJECT_COPY;
        const auto result = nlohmann::json::parse( ValueFile( job / "checked-result.json", checked.surfaceReceipt, 2 * 1024 * 1024 ) );
        const auto& ctx = result.at( "request" ).at( "context" );
        const auto& plan = result.at( "plan" );
        const auto& proof = plan.at( "surface_copy" );
        const auto& native = result.at( "native" );
        const auto name = fs::path( ctx.at( "document" ).get<std::string>() ).filename();
        auto saved = ctx.at( "saved_sha256" );
        Require( capture.planePreview && capture.revision.request == PCB_AUTO_ROUTE_OUTER
                 && result.at( "request" ).dump() == checked.request && result.at( "before" ) == checked.before
                 && result.at( "candidate" ) == checked.after && !checked.after.empty() && checked.after.size() <= LIMIT
                 && ctx.at( "instance" ) == capture.revision.document && saved.dump() == capture.revision.saved
                 && name.extension() == ".kicad_pcb" && saved.erase( name.string() ) == 1
                 && native.at( "project_files_sha256" ) == saved && !native.contains( "protected_artwork" )
                 && proof.at( "schema" ) == "copperpath.surface-copy/1" && !proof.contains( "hold" )
                 && plan.at( "complete" ) == true && plan.at( "remaining_opens" ) == 0 && plan.at( "schematic_erc" ).at( "error" ) == 0,
                 "The routed copy no longer matches the checked project." );
        const auto contents = runtime.parent_path().parent_path();
        Require( runtime == contents / "Resources/Copperpath" && fs::canonical( runtime ) == runtime,
                 "Review the route in the current installed PCB Editor." );
        const auto stock = contents / "Resources/Validation/KiCad.app/Contents/SharedSupport";
        const auto& tables = native.at( "shipped_tables_sha256" );
        const auto& libraries = native.at( "shipped_libraries_sha256" );
        Require( tables.size() == 2 && libraries.is_object() && !libraries.empty() && libraries.size() <= 256,
                 "The checked KiCad libraries changed." );
        for( const auto* table : { "fp-lib-table", "sym-lib-table" } )
            ValueFile( stock / "template" / table, tables.at( table ), 128 * 1024 );
        size_t remaining = 96 * 1024 * 1024;
        for( const auto& [file, pin] : libraries.items() )
        {
            Require( ( file.starts_with( "symbols/" ) || file.starts_with( "footprints/" ) )
                     && file.find( ".." ) == file.npos, "Unsupported stock library location." );
            remaining -= ValueFile( stock / file, pin, std::min( remaining, STOCK_LIBRARY_BYTES ),
                                    HASH_INPUT::STOCK_LIBRARY ).size();
        }
        ValueFile( job / "request.json", Sha256Hex( checked.request ), 32 * 1024 );
        ValueFile( job / "snapshot.kicad_pcb", Sha256Hex( capture.revision.live ), LIMIT );
        ValueFile( job / "schematic/source-erc.json", proof.at( "erc" ), 2 * 1024 * 1024 );
        ValueFile( job / "schematic/source-netlist.net", proof.at( "netlist" ), 2 * 1024 * 1024 );
        for( bool candidate : { false, true } )
        {
            const auto phase = candidate ? "candidate" : "source";
            const auto folder = job / "native" / phase;
            const auto& role = native.at( phase );
            const auto& refill = role.at( "refill" );
            const auto& findings = role.at( "normalized" );
            Require( role.at( "board_sha256" ) == Sha256Hex( candidate ? checked.after : checked.before )
                     && findings.at( "schematic_parity" ) == nlohmann::json::array()
                     && findings.at( "blocking" ) == 0 && ( !candidate || ( findings.at( "opens" ) == 0
                              && findings.at( "unconnected_items" ) == nlohmann::json::array() ) ),
                     "Review the remaining KiCad findings before copying." );
            ValueFile( folder / "inputs" / name, role.at( "board_sha256" ), LIMIT );
            for( const auto& [file, pin] : saved.items() )
            {
                Require( fs::path( file ).filename() == file && file != "." && file != "..",
                         "An unexpected project dependency prevents copying." );
                ValueFile( folder / "inputs" / file, pin, LIMIT );
                ValueFile( folder / "refill" / file, pin, LIMIT );
            }
            ValueFile( folder / "drc.log", role.at( "log_sha256" ), 2 * 1024 * 1024 );
            ValueFile( folder / "drc-process.json", role.at( "process_sha256" ), 2 * 1024 * 1024 );
            ValueFile( folder / "drc.json", role.at( "report_sha256" ), 2 * 1024 * 1024 );
            ValueFile( folder / "refill/check.log", refill.at( "log_sha256" ), 2 * 1024 * 1024 );
            ValueFile( folder / "refill/check.json", refill.at( "report_sha256" ), 2 * 1024 * 1024 );
            ValueFile( folder / "refill" / name, refill.at( "board_sha256" ), 2 * 1024 * 1024 );
        }
        Require( fs::symlink_status( job / "cancel" ).type() == fs::file_type::not_found,
                 "This route was cancelled." );
    }

    static std::optional<size_t> CheckedGapStart( const FABRICATION_LOCATION& location, const FIND_GAP_START& find,
                                                   std::optional<size_t> requested )
    {
        if( !location.padPair || !find || ( requested && *requested >= location.padPair->pads.size() ) )
            return {};
        try
        {
            const auto found = find( *location.padPair, requested );
            if( found && *found < location.padPair->pads.size() && ( !requested || found == requested ) )
                return found;
        }
        catch( const std::exception& ) {}
        return {};
    }

    PCB_MOVE_REVIEW( wxWindow& aParent, CAPTURE aCapture, PREVIEW aPreview, APPLY aApply,
                     const wxString& aFieldCommand = wxEmptyString,
                     std::function<void()> aSaveCopy = {}, ROUTE_APPLY aRouteApply = {},
                     ROUTE_PREVIEW aRoutePreview = {}, CIRCUIT_APPLY aCircuitApply = {},
                     CIRCUIT_PREVIEW aCircuitPreview = {}, CIRCUIT_SAVE aCircuitSave = {}, FOCUS_PIN aFocusPin = {},
                     TRANSFER_APPLY aTransferApply = {}, TRANSFER_PREVIEW aTransferPreview = {},
                     FOCUS_FINDING aFocusFinding = {}, bool aProjectFootprints = false,
                     SELECT_FINDING_REFERENCE aSelectFindingReference = {}, SCHEMATIC_PCB_GUIDANCE aSchematicPcbGuidance = {},
                     FIND_GAP_START aFindGapStart = {}, PAD_PROPERTIES aPadProperties = {}, bool aProjectSymbols = false,
                     PAD_VALUE aPadValue = {}, SHOW_PAD_VALUE aShowValue = {}, FOCUS_PAD aFindPad = {},
                     std::function<void()> aClearMeasuredPath = {}, std::function<bool()> aWidthShown = {} ) :
            wxPanel( &aParent ),
            m_capture( std::move( aCapture ) ),
            m_preview( std::move( aPreview ) ),
            m_apply( std::move( aApply ) ),
            m_routeApply( std::move( aRouteApply ) ),
            m_routePreview( std::move( aRoutePreview ) ),
            m_circuitApply( std::move( aCircuitApply ) ),
            m_circuitPreview( std::move( aCircuitPreview ) ),
            m_circuitSave( std::move( aCircuitSave ) ),
            m_focusPin( std::move( aFocusPin ) ),
            m_transferApply( std::move( aTransferApply ) ),
            m_transferPreview( std::move( aTransferPreview ) ),
            m_focusFinding( std::move( aFocusFinding ) ),
            m_clearMeasuredPath( std::move( aClearMeasuredPath ) ),
            m_widthShown( std::move( aWidthShown ) ),
            m_selectFindingReference( std::move( aSelectFindingReference ) ),
            m_schematicPcbGuidance( std::move( aSchematicPcbGuidance ) ),
            m_findGapStart( std::move( aFindGapStart ) ),
            m_padProperties( std::move( aPadProperties ) ),
            m_padValue( std::move( aPadValue ) ),
            m_showValue( std::move( aShowValue ) ),
            m_findPad( std::move( aFindPad ) ),
            m_fieldCommand( aFieldCommand ),
            m_projectFootprints( aProjectFootprints ),
            m_projectSymbols( aProjectFootprints && aProjectSymbols )
    {
        wxGetEnv( wxS( "COPPERPATH_NATIVE_PYTHON" ), &m_python );
        wxGetEnv( wxS( "COPPERPATH_NATIVE_RUNTIME" ), &m_runtime );
        wxGetEnv( wxS( "COPPERPATH_NATIVE_CHECKER" ), &m_checker );
        wxGetEnv( wxS( "COPPERPATH_NATIVE_SESSION" ), &m_session );
        wxGetEnv( wxS( "COPPERPATH_NATIVE_ASSISTANT_PROFILE" ), &m_provider );
        wxString operation;
        wxGetEnv( wxS( "COPPERPATH_NATIVE_OPERATION" ), &operation );
        m_pcbLabel = operation == wxS( "pcb.reference.translate" );
        m_netReader = m_pcbLabel && wxGetEnv( wxS( "COPPERPATH_NATIVE_NET_READER" ), nullptr );
        m_layoutOnly = m_netReader && wxGetEnv( wxS( "COPPERPATH_NATIVE_LAYOUT_ONLY" ), nullptr );
        m_enabled = wxFileName( m_python ).IsAbsolute() && wxFileExists( m_python )
                    && wxFileName( m_checker ).IsAbsolute() && wxFileExists( m_checker )
                    && ( IsSchematic() || ( wxFileName( m_runtime ).IsAbsolute() && wxDirExists( m_runtime ) ) )
                    && wxFileName( m_session ).IsAbsolute() && wxDirExists( m_session );
        m_save = std::move( aSaveCopy );
        auto* layout = new wxBoxSizer( wxVERTICAL );
        m_thread = new CONVERSATION_VIEW( this, [this]( auto id, auto action ){ OnAction( id, action ); } );
        layout->Add( m_thread, 1, wxEXPAND );
        layout->Add( new wxStaticLine( this ), 0, wxEXPAND );
        const int pad = FromDIP( 10 );

        auto* compose = new wxBoxSizer( wxVERTICAL );
        auto* messageLabel = new wxStaticText( this, wxID_ANY, wxS( "Message" ) );
        messageLabel->SetFont( messageLabel->GetFont().Smaller().Bold() );
        compose->Add( messageLabel, 0, wxBOTTOM, FromDIP( 3 ) );
        m_request = new wxTextCtrl( this, wxID_ANY, wxEmptyString, wxDefaultPosition,
                                    FromDIP( wxSize( -1, 48 ) ), wxTE_MULTILINE | wxTE_WORDWRAP );
        m_request->SetName( wxS( "Message to Copperpath" ) );
        m_request->SetHint( m_layoutOnly ? wxS( "Find pad U1.1" )
                           : m_netReader && wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr )
                           ? wxS( "Check schematic links" ) : m_netReader ? wxS( "How long is this net?" )
                           : m_projectFootprints ? wxS( "Review fabrication files" )
                           : m_pcbLabel ? wxS( "Ask about the board or describe a change…" )
                                       : wxS( "Describe a move…" ) );
        m_request->SetToolTip( wxS( "Enter adds a line. Command+Enter sends. F6 switches between the canvas, message and reply." ) );
#ifdef __WXOSX__
        m_request->OSXDisableAllSmartSubstitutions();
#endif
#ifdef __WXOSX_COCOA__
        // KiCad reconstructs menu accelerators as CHAR with no event object.
        // Cocoa otherwise runs bare board shortcuts (e.g. Fill Zones on 'b')
        // before its multiline editor receives the keystroke.
        m_request->Bind( wxEVT_CHAR, [this]( wxKeyEvent& event ){
            if( event.GetEventObject() || wxWindow::FindFocus() != m_request || !IsTypingAccelerator( event ) )
            {
                event.Skip();
                return;
            }
            const auto key = event.GetKeyCode();
            if( event.CmdDown() && ( key == 'z' || key == 'Z' ) )
            {
                if( event.ShiftDown() )
                {
                    if( m_request->CanRedo() ) m_request->Redo();
                }
                else
                {
                    if( m_request->CanUndo() ) m_request->Undo();
                }
            }
            else if( !event.CmdDown() && !event.AltDown() && !event.RawControlDown()
                     && key >= 32 && key < 127 )
                m_request->WriteText( wxString( wxUniChar( key ) ) );
            else
                event.Skip();
        } );
#endif
        compose->Add( m_request, 0, wxEXPAND );
        if( !m_netReader && !m_projectFootprints && ( m_provider == wxS( "hosted" ) || m_provider == wxS( "controlled" ) ) )
        {
            m_useAssistant = new wxCheckBox( this, wxID_ANY, m_provider == wxS( "controlled" )
                    ? wxS( "Interpret requests · offline test replies" ) : wxS( "Interpret open-ended requests with AI" ) );
            m_useAssistant->SetToolTip( wxS( "For this editor session. Exact controls and supported commands run locally. Review the data and cost before each model request." ) );
            compose->Add( m_useAssistant, 0, wxTOP, FromDIP( 4 ) );
            if( m_provider == wxS( "hosted" ) )
            {
                m_model = new wxChoice( this, wxID_ANY );
                for( const auto* id : { "gpt-6.1-sol", "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5" } )
                    m_model->Append( wxString::FromUTF8( id ) );
                m_model->SetStringSelection( wxS( "claude-haiku-5-5" ) );
                m_model->SetName( wxS( "Assistant model" ) );
                m_model->SetToolTip( wxS( "Choose once for this conversation. Review the provider, data and cost before each request." ) );
                compose->Add( m_model, 0, wxEXPAND | wxTOP, FromDIP( 3 ) );
                m_model->Hide();
                m_model->Bind( wxEVT_CHOICE, [this]( wxCommandEvent& ){
                    ForgetKey( m_privateKey );
                    Invalidate( wxS( "Assistant model changed. Review the request again." ), false );
                    UpdateComposer();
                } );
            }
            m_useAssistant->Bind( wxEVT_CHECKBOX, [this]( wxCommandEvent& ){
                if( !m_useAssistant->GetValue() || m_pid || !HasOrdinaryIndicatorReview() )
                {
                    m_checkedIndicatorTurn = 0;
                    if( m_indicatorQuestion ) m_indicatorQuestion->sheet.clear();
                    Invalidate( wxS( "Request mode changed. Review this message in the selected mode." ), false );
                }
                if( !m_useAssistant->GetValue() ) ForgetKey( m_privateKey );
                UpdateComposer();
            } );
        }
        auto* tools = new wxBoxSizer( wxHORIZONTAL );
        if( m_netReader && wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr ) )
        {
            m_inspect = new wxButton( this, wxID_ANY, wxS( "Inspect…" ), wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
            m_inspect->SetToolTip( wxS( "Local checks on the saved design. Select a pad for part questions. Your draft stays here." ) );
            tools->Add( m_inspect, 0, wxALIGN_CENTER_VERTICAL | wxRIGHT, FromDIP( 4 ) );
            m_inspect->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ ChooseInspection(); } );
        }
        m_options = new wxButton( this, wxID_ANY, wxS( "Move controls…" ), wxDefaultPosition,
                                  wxDefaultSize, wxBU_EXACTFIT );
        m_options->SetToolTip( wxS( "Choose a move using direction and distance" ) );
        tools->Add( m_options, 0, wxALIGN_CENTER_VERTICAL );
        if( IsSchematic() && m_circuitApply )
        {
            m_indicator = new wxButton( this, wxID_ANY, wxS( "Indicator…" ), wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
            m_indicator->SetToolTip( wxS( "Choose supply and current, then preview a DC indicator circuit" ) );
            tools->Add( m_indicator, 0, wxALIGN_CENTER_VERTICAL | wxLEFT, FromDIP( 4 ) );
            m_indicator->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ OpenIndicatorForm(); } );
        }
        if( m_pcbLabel && m_routeApply && !m_projectFootprints && !m_netReader )
        {
            m_finish = new wxButton( this, wxID_ANY, wxS( "Auto-route…" ), wxDefaultPosition,
                                     wxDefaultSize, wxBU_EXACTFIT );
            m_finish->SetToolTip( wxS( "Preview missing connections on the board or just the selected net. Existing tracks stay in place." ) );
            tools->Add( m_finish, 0, wxALIGN_CENTER_VERTICAL | wxLEFT, FromDIP( 4 ) );
            m_finish->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){
                ChooseRouteScope();
            } );
        }
        tools->AddStretchSpacer();
        m_send = new wxButton( this, wxID_ANY, wxS( "Send" ), wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
        m_send->SetFont( m_send->GetFont().Bold() );
        m_stop = new wxButton( this, wxID_ANY, wxS( "Stop" ), wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
        tools->Add( m_send, 0, wxALIGN_CENTER_VERTICAL );
        tools->Add( m_stop, 0, wxALIGN_CENTER_VERTICAL );
        compose->Add( tools, 0, wxEXPAND | wxTOP, FromDIP( 5 ) );

        m_moveControls = new wxPanel( this );
        auto* values = new wxBoxSizer( wxHORIZONTAL );
        wxArrayString directions, distances;
        if( IsSchematic() )
            directions.Add( wxS( "Right" ) );
        else
            for( const auto* name : { "Left", "Right", "Up", "Down" } )
                directions.Add( wxString::FromUTF8( name ) );
        for( const auto* n : { "0.10", "0.25", "0.50" } )
            distances.Add( wxString::FromUTF8( n ) );
        if( !IsSchematic() )
            distances.Add( wxS( "1.00" ) );
        auto* direction = new wxChoice( m_moveControls, wxID_ANY, wxDefaultPosition,
                                        FromDIP( wxSize( 76, -1 ) ), directions );
        direction->SetName( wxS( "Move direction" ) );
        direction->SetSelection( 0 );
        auto* distance = new wxComboBox( m_moveControls, wxID_ANY, wxS( "0.25" ), wxDefaultPosition,
                                         FromDIP( wxSize( 76, -1 ) ), distances );
        distance->SetName( wxS( "Distance in millimetres" ) );
        values->Add( direction, 0, wxALIGN_CENTER_VERTICAL | wxRIGHT, FromDIP( 6 ) );
        values->Add( distance, 0, wxALIGN_CENTER_VERTICAL | wxRIGHT, FromDIP( 5 ) );
        values->Add( new wxStaticText( m_moveControls, wxID_ANY, wxS( "mm" ) ), 0, wxALIGN_CENTER_VERTICAL );
        auto* previewMove = new wxButton( m_moveControls, wxID_ANY, wxS( "Preview move" ),
                                      wxDefaultPosition, wxDefaultSize, wxBU_EXACTFIT );
        previewMove->SetToolTip( wxS( "Check the move locally and show it on the canvas for review" ) );
        values->Add( previewMove, 0, wxALIGN_CENTER_VERTICAL | wxLEFT, FromDIP( 6 ) );
        m_moveControls->SetSizer( values );
        compose->Add( m_moveControls, 0, wxEXPAND | wxTOP, FromDIP( 5 ) );
        m_moveControls->Hide();

        previewMove->Bind( wxEVT_BUTTON, [this, direction, distance]( wxCommandEvent& ){
            if( !m_enabled || m_pid || !IsEnabled() || ( IsSchematic() && !m_movableSchematicReference ) ) return;
            const wxString value = distance->GetValue().Strip( wxString::both );
            double number;
            if( value.find_first_not_of( wxS( "0123456789." ) ) != wxString::npos || !value.ToCDouble( &number ) )
            {
                if( value.Contains( wxS( "sk-" ) ) ) distance->ChangeValue( {} );
                ShowEntryNotice( wxS( "Enter a distance in millimetres, such as 0.25, then preview the move." ) );
                distance->SetFocus();
                return;
            }
            const wxString subject = IsSchematic() ? wxS( "Move J1 Reference " ) : wxS( "Move selected " );
            Begin( subject + direction->GetStringSelection().Lower()
                   + wxS( " by " ) + value + wxS( " mm" ) );
        } );
        m_options->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){
            if( ( ( m_finish || m_netReader ) && m_hasRouteSelection ) || m_hasResistor )
            {
                StartAssistant( true );
                return;
            }
            if( IsSchematic() && !m_movableSchematicReference ) return;
            const bool open = !m_moveControls->IsShown();
            if( open && m_planVisible )
                Invalidate( wxS( "Choose the move settings and preview again." ), false );
            ShowMoveControls( open );
        } );

        wxString proofReadback;
        if( m_enabled && wxGetEnv( wxS( "COPPERPATH_NATIVE_PROOF_READBACK" ), &proofReadback )
            && proofReadback == wxS( "1" ) )
        {
            auto* readback = new wxButton( this, wxID_ANY, wxS( "Record trial state" ) );
            compose->Add( readback, 0, wxTOP, pad );
            readback->Bind( wxEVT_BUTTON, [this, readback]( wxCommandEvent& ){ RecordTrialState( *readback ); } );
        }

        m_notice = new wxStaticText( this, wxID_ANY, wxEmptyString );
        m_notice->SetName( wxS( "Editor guidance" ) );
        m_notice->Hide();
        layout->Add( m_notice, 0, wxLEFT | wxRIGHT | wxTOP, pad );
        layout->Add( compose, 0, wxEXPAND | wxALL, pad );
        SetSizer( layout );
        m_thread->SetIntroduction( wxS( "Move a reference label" ),
                m_enabled ? SelectionGuidance() : wxS( "Reopen a complete Copperpath installation to check a move." ) );
        wxString firstBoardGuidance;
        if( m_netReader && m_enabled )
            m_thread->SetIntroduction( m_layoutOnly ? wxS( "Explore the board file" )
                    : wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr )
                    ? wxS( "Explore the saved design" ) : wxS( "Trace a connection" ), SelectionGuidance() );
        else if( m_projectFootprints && m_enabled )
        {
            firstBoardGuidance = SelectionGuidance();
            m_thread->SetIntroduction( m_projectSymbols ? wxS( "Inspect this PCB" ) : wxS( "Review this board’s fabrication files" ), firstBoardGuidance );
        }
        else if( m_pcbLabel && ( m_routeApply || m_transferApply ) && m_enabled )
        {
            auto guidance = SelectionGuidance();
            const auto file = m_session + wxS( "/footprint-input.json" );
            if( m_transferApply && m_transferPreview && wxFileExists( file ) )
            {
                try
                {
                    const auto input = FootprintInput( ReadResult( file, 32 * 1024 ) );
                    if( input.at( "mode" ) == "extend" )
                    {
                        firstBoardGuidance = wxS( "The schematic lists new parts. Choose Auto-place to check them against your fixed layout." );
                        guidance = firstBoardGuidance;
                        m_request->SetHint( wxS( "Review footprints" ) );
                    }
                    else if( input.at( "mode" ) == "prepare" )
                    {
                        firstBoardGuidance = wxS( "Choose Auto-place to set the board outline and fixed anchors, then preview the layout." );
                        guidance = firstBoardGuidance;
                        m_request->SetHint( wxS( "Review footprints" ) );
                    }
                }
                catch( const std::exception& )
                {
                    guidance = wxS( "Reopen the saved project to read its schematic footprint assignments." );
                }
            }
            wxString ids;
            if( wxGetEnv( wxS( "COPPERPATH_NATIVE_VIEWING_SAVED_COPY" ), &ids ) )
            {
                m_openingCopy = ids.ToStdString( wxConvUTF8 );
                m_openingGuidance = guidance;
                m_enabled = false;
                m_savedCopyDeadline = std::chrono::steady_clock::now() + std::chrono::seconds( 48 );
                m_thread->SetIntroduction( wxS( "Checking this saved PCB…" ),
                        wxS( "Copperpath is matching the saved files to this editor. Your original design stays separate." ) );
                CheckSavedCopy();
            }
            else if( wxGetEnv( wxS( "COPPERPATH_NATIVE_GAIN_SHA256" ), &ids ) )
            {
                RestoreGainInputs();
                m_thread->SetIntroduction( wxS( "Recheck this revision" ),
                        wxS( "Matched this saved project on this Mac. " ) + m_openingGuidance );
            }
            else
                m_thread->SetIntroduction( wxS( "Work on the open board" ), guidance );
        }
        if( !m_pcbLabel && !IsSchematic() && m_enabled )
            m_thread->SetIntroduction( wxS( "Move a selected component" ), SelectionGuidance() );
        if( IsSchematic() && m_circuitApply && m_enabled )
        {
            m_thread->SetIntroduction( wxS( "Work on this schematic" ), SelectionGuidance() );
            m_request->SetHint( m_schematicPcbGuidance ? wxS( "Ask about a part, pin or the PCB…" )
                                                       : wxS( "Ask about the selection or describe a circuit…" ) );
        }
        m_request->Bind( wxEVT_TEXT, [this]( wxCommandEvent& ){
            if( m_enabled ) m_notice->Hide();
            // Editing the composer retires every preview, but typing an answer
            // must not itself erase the read-only question being answered.
            Invalidate( wxS( "The request changed. Send the edited message for a fresh check." ), false, true );
            UpdateComposer();
        } );
        m_request->Bind( wxEVT_CHAR_HOOK, [this]( wxKeyEvent& event ){
            if( ( event.GetKeyCode() == WXK_RETURN || event.GetKeyCode() == WXK_NUMPAD_ENTER )
                && event.CmdDown() )
                SendMessage();
            else
                event.Skip();
        } );
        m_send->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){ SendMessage(); } );
        m_stop->Bind( wxEVT_BUTTON, [this]( wxCommandEvent& ){
            if( m_pid && !m_retired )
                Retire( wxS( "Stopped" ), wxS( "The check stopped. Your design is unchanged." ), false );
        } );
        Bind( wxEVT_END_PROCESS, &PCB_MOVE_REVIEW::Finished, this );
        Bind( wxEVT_SIZE, [this]( wxSizeEvent& event ){
            // Run before the normal sizer pass. Resizing must never look like
            // editing a request or invalidate a checked preview.
            SizeDraft( m_request->GetValue() );
            event.Skip();
        } );
        wxString continuedDigest;
        if( m_pcbLabel && wxGetEnv( wxS( "COPPERPATH_NATIVE_DRAFT_SHA256" ), &continuedDigest ) )
        {
            try
            {
                const auto bytes = ReadResult( m_session + wxS( "/continued-context.json" ), 192 * 1024 );
                if( !DigestMatches( bytes, continuedDigest.ToStdString() ) )
                    throw std::runtime_error( "changed board conversation" );
                const auto context = nlohmann::json::parse( bytes );
                const auto draft = wxString::FromUTF8( context.at( "draft" ).get<std::string>() );
                const auto& limits = context.at( "requirements" );
                if( context.size() != 3 || draft.utf8_str().length() > 8192 || WithheldMessageDraft( draft ).has_value()
                    || !limits.is_object() || ( !limits.empty() && ( limits.size() != 3 || !SupportedIndicatorSupply( limits )
                         || !SupportedIndicatorCurrent( limits ) ) ) )
                    throw std::runtime_error( "invalid schematic handoff" );
                m_thread->RestoreHistory( context.at( "history" ) );
                m_request->ChangeValue( draft );
                m_request->SetInsertionPointEnd();
                // Restored conversation rows hide the introduction. Keep the first PCB action visible beside them.
                wxString notice = context.at( "history" ).empty() ? wxString() : firstBoardGuidance;
                if( limits.empty() && m_findPad && m_routeApply && !m_netReader && !m_projectFootprints
                    && SnapshotPadRequest( draft.ToStdString( wxConvUTF8 ) ) )
                    notice = wxS( "Send to locate the pad. Choose Compare pin to check its value against the saved schematic." );
                if( limits.empty() && m_findPad && m_routeApply && !m_netReader && !m_projectFootprints
                    && !AddressedComparison( draft.ToStdString( wxConvUTF8 ) ).value_or( "" ).empty() )
                    notice = wxS( "Send to locate the pad and compare with the saved schematic. This won’t change the PCB." );
                if( limits.empty() && !BoardPowerQuestion( draft.ToStdString( wxConvUTF8 ) ).empty() )
                    notice = wxS( "Review the power limits below. Send to check the open PCB against its saved schematic." );
                if( !IsSchematic() && !m_netReader && !m_projectFootprints && ContactQuestion( draft.ToStdString( wxConvUTF8 ) ) )
                    notice = wxS( "Send to compare your list with this PCB’s pad labels. No edits." );
                if( !limits.empty() )
                {
                    const auto inputs = CheckedIndicatorInputs( limits );
                    if( !notice.empty() ) notice += '\n';
                    notice += wxString::Format( wxS( "The saved indicator uses %s to %s V and a %s mA ceiling." ),
                            INDICATOR_INPUTS::Decimal( inputs.minimumMv ), INDICATOR_INPUTS::Decimal( inputs.maximumMv ),
                            INDICATOR_INPUTS::Decimal( inputs.maximumUa ) );
                }
                if( !notice.empty() ) ShowEntryNotice( notice );
            }
            catch( const std::exception& )
            {
                ShowEntryNotice( wxS( "The earlier conversation could not be restored. This PCB is open for a fresh review." ) );
            }
        }
        UpdateComposer();
    }

    ~PCB_MOVE_REVIEW() override { Stop(); }

    void SetCleanBoardSwitch( std::function<bool( bool )> check ) { m_cleanSwitch = std::move( check ); }

    bool HasPendingWork() const
    {
        return m_pid || m_planVisible;
    }

    // The last explicitly located pin, not any highlighted word or prior
    // suggestion. Both a conversational follow-up and a board draft require
    // the same intact evidence and current location.
    std::string CheckedShownPin()
    {
        const auto action = m_peerLocations.size() == 1 ? CONVERSATION_VIEW::LOCATE_PIN
                                                        : CONVERSATION_VIEW::CHOOSE_PIN;
        if( !m_shownSheetPin || m_peerReceipts.size() != 1 || m_lastSheet.is_null()
            || !m_electricalTurn || m_electricalTurn != m_turn || !m_thread->IsLatest( m_turn )
            || !m_thread->HasAction( m_turn, action ) || m_planVisible )
            throw std::runtime_error( "missing location" );
        const auto& [job, digest] = m_peerReceipts.front();
        const auto result = PinnedPadReceipt( job, digest, 2 * 1024 * 1024 );
        VerifyPadReports( job / "native", result );
        return ShownPinContext( result.at( "sheet_review" ), m_peerLocations, *m_shownSheetPin );
    }

    nlohmann::json HandoffContext( bool pairedEditor = false )
    {
        const wxString draft = m_request->GetValue();
        if( HasPendingWork() || draft.utf8_str().length() > 8192 || WithheldMessageDraft( draft ).has_value() )
            throw CAPTURE_REFUSAL( "Finish the current check and keep any private key out of the message before switching editors." );
        nlohmann::json limits = nlohmann::json::object();
        if( m_beforeApply && IsIndicatorRequest( m_beforeApply->revision.request ) && !m_afterApply.empty() )
        {
            const auto now = m_capture( "Inspect indicator context" );
            if( now && now->refusal.empty() && now->revision.document == m_beforeApply->revision.document
                && now->revision.saved == m_beforeApply->revision.saved && now->revision.live == m_afterApply )
            {
                const auto bound = nlohmann::json::parse( m_beforeApply->structuredRequest ).at( "context" ).at( "approved" );
                for( const char* key : { "min_mv", "max_mv", "max_ua" } ) limits[key] = bound.at( key );
                CheckedIndicatorInputs( limits );
            }
        }
        nlohmann::json context{ { "history", m_thread->History() }, { "draft", draft.ToStdString( wxConvUTF8 ) },
                                { "requirements", std::move( limits ) } };
        // A located pin and a user's own draft take precedence. Otherwise,
        // carry the question from verified inputs, never from the reply.
        if( pairedEditor && draft.empty() && context.at( "requirements" ).empty() && !m_shownSheetPin
            && m_electricalTurn && m_turn == m_electricalTurn && m_thread->IsLatest( m_turn )
            && IsRoutedPowerCheck( m_sheetQuestion ) && m_peerReceipts.size() == 1 )
        {
            try
            {
                const auto [job, hash] = m_peerReceipts.front();
                const auto proof = PinnedPadReceipt( job, hash, 2 * 1024 * 1024 );
                VerifyPadReports( job / "native", proof );
                const auto original = ReadResult( wxString::FromUTF8( ( job / "request.json" ).string() ), 16 * 1024 );
                const auto fresh = m_capture( SHEET_CHECK );
                if( !fresh || !fresh->refusal.empty() || !fresh->schematicInspectionOnly
                    || AssistantIdentity( fresh->revision, "schematic.electrical.inspect", "" ) != m_lastSheet
                    || !DigestMatches( original, proof.at( "request_sha256" ).get<std::string>() )
                    || nlohmann::json::parse( original ).at( "message" ) != m_sheetQuestion
                    || !DigestMatches( fresh->revision.live, proof.at( "snapshot_sha256" ).get<std::string>() )
                    || !proof.at( "sheet_review" ).contains( "board_drc_sha256" )
                    || !m_request->IsEmpty() || m_turn != m_electricalTurn )
                    throw std::runtime_error( "stale power limits" );
                context["draft"] = BoardPowerDraft( m_sheetQuestion );
            }
            catch( const std::exception& )
            {
                throw CAPTURE_REFUSAL( "The sheet or its power check changed. Check again before carrying the question to the PCB." );
            }
        }
        // The caller has checked a clean sheet and the matching saved PCB.
        // Carry only the editable address. No values, approval or action.
        if( pairedEditor && draft.empty() && context.at( "requirements" ).empty()
            && m_shownSheetPin && m_turn == m_electricalTurn && m_thread->IsLatest( m_turn ) )
        {
            try
            {
                const auto fresh = m_capture( SHEET_CHECK );
                if( fresh && fresh->refusal.empty() && fresh->schematicInspectionOnly
                    && ( !m_sheetQuestion.starts_with( "Check sheet selected." ) || fresh->selectedSheetSymbol )
                    && AssistantIdentity( fresh->revision, "schematic.electrical.inspect", "" ) == m_lastSheet
                    && !CheckedShownPin().empty() && m_request->GetValue().empty() )
                    context["draft"] = PadComparisonDraft( "", m_shownSheetPin->reference, m_shownSheetPin->number );
            }
            catch( const std::exception& )
            {
                throw CAPTURE_REFUSAL( "The pin reading changed. Check the sheet again before taking this pin to the PCB." );
            }
        }
        if( context.at( "history" ).size() > 64 || context.at( "history" ).dump().size() > 180 * 1024
            || context.dump().size() > 192 * 1024 )
            throw CAPTURE_REFUSAL( "The conversation exceeds the size this editor can carry to the PCB." );
        return context;
    }

    static bool WriteHandoff( const wxString& name, const nlohmann::json& record )
    {
        const auto bytes = record.dump();
        wxTempFile file;
        return bytes.size() <= 192 * 1024 && file.Open( name ) && file.Write( bytes.data(), bytes.size() ) && file.Commit();
    }

    void ChooseRouteScope()
    {
        if( !m_enabled || m_pid || !IsEnabled() || !m_routeApply ) return;
        try
        {
            const std::string single = "Finish gaps on the selected net";
            // A differential pair elsewhere can rule out a whole-board route while this net is eligible.
            auto before = m_capture( m_selectedVia ? single : m_hasRouteSelection ? PCB_AUTO_ROUTE_SELECTED : PCB_AUTO_ROUTE );
            auto usable = [&]{ return before && before->refusal.empty() && !before->structuredRequest.empty(); };
            const bool selectedCombined = !m_selectedVia && m_hasRouteSelection && usable();
            if( !m_selectedVia && !usable() && m_hasRouteSelection )
                before = m_capture( PCB_AUTO_ROUTE );
            const bool combined = !m_selectedVia && usable();
            std::string description;
            if( m_selectedVia )
            {
                if( !usable() )
                    throw CAPTURE_REFUSAL( before && !before->refusal.empty() ? before->refusal
                            : "Select a through via on the intended net and make B.Cu active." );
                description = "Check one back-layer path on " + RouteScopeNetName( before->reference )
                              + ". Both vias and all existing copper stay in place.";
            }
            else if( !combined )
            {
                description = before && !before->refusal.empty() ? before->refusal
                        : "Open a saved board with verified connectivity to choose its routing scope.";
                if( m_hasRouteSelection )
                    before = m_capture( single );
                if( !usable() )
                {
                    if( m_hasRouteSelection && before && !before->refusal.empty() && before->refusal != description )
                        description += "\nSelected gap · " + before->refusal;
                    throw CAPTURE_REFUSAL( description );
                }
                const auto context = nlohmann::json::parse( before->structuredRequest ).at( "context" );
                if( context.contains( "selected_classes" ) )
                    description = "Single gap · " + RouteScopeNetName( context.at( "netclass" ).get<std::string>() )
                                  + " class. The project rules and existing copper stay in place.";
                description += "\n\nCheck one gap on the selected net "
                               + RouteScopeNetName( before->reference ) + " using its active copper layer.";
            }

            wxArrayString names;
            std::vector<int> choices;
            std::optional<PCB_CAPTURE> backChoice, outerChoice, viaChoice;
            auto add = [&]( int scope, const wxString& label ){ choices.push_back( scope ); names.Add( label ); };
            bool offerSingle = m_hasRouteSelection && ( !combined || !before->singleGapLayer.empty() );
            if( combined )
            {
                const auto record = nlohmann::json::parse( before->structuredRequest );
                const auto groups = record.at( "context" ).at( "pad_groups" ).get<PAD_GROUPS>();
                const ROUTE_SCOPE_SUMMARY summary( groups );
                if( !summary.opens )
                {
                    ShowEntryNotice( wxString::FromUTF8( summary.text ) + wxS( " Choose Outputs… to review fabrication files." ), true );
                    return;
                }
                description = summary.text;
                if( before->wholeRouteRefusal.empty() )
                    add( 0, wxS( "Remaining connections on the board (F.Cu)" ) );
                else
                    description += "\n\n" + before->wholeRouteRefusal;
                if( before->offerOuter )
                {
                    outerChoice = m_capture( PCB_AUTO_ROUTE_OUTER );
                    if( outerChoice && outerChoice->refusal.empty() && outerChoice->offerOuter
                        && before->revision.document == outerChoice->revision.document
                        && before->revision.live == outerChoice->revision.live && before->revision.saved == outerChoice->revision.saved
                        && before->revision.selection == outerChoice->revision.selection )
                        add( 4, before->planePreview ? wxS( "Preview surface tracks · protect pours" )
                                                      : wxS( "Finish the board · front and back" ) );
                }
                if( before->offerVia || before->offerBridge || before->offerSelectedVia || before->offerSelectedBridge
                    || before->offerTerminalVia )
                {
                    const bool bridge = before->offerBridge;
                    const bool selected = before->offerSelectedVia || before->offerSelectedBridge;
                    const auto command = before->offerTerminalVia ? PCB_AUTO_ROUTE_TERMINAL :
                                         before->offerSelectedBridge ? PCB_AUTO_ROUTE_SELECTED_BRIDGE :
                                         selected ? PCB_AUTO_ROUTE_SELECTED_VIA :
                                         bridge ? PCB_AUTO_ROUTE_BRIDGE : PCB_AUTO_ROUTE_VIA;
                    viaChoice = m_capture( command );
                    if( viaChoice && HasRoutingChoice( command, &*viaChoice )
                        && ( !selected || ( selectedCombined && before->reference == viaChoice->reference ) )
                        && before->revision.document == viaChoice->revision.document
                        && before->revision.live == viaChoice->revision.live && before->revision.saved == viaChoice->revision.saved
                        && before->revision.selection == viaChoice->revision.selection )
                    {
                        const auto via = nlohmann::json::parse( viaChoice->structuredRequest ).at( "context" );
                        const auto drill = Millimetres( via.at( "via_drill_iu" ).get<int>(), 1e6 );
                        if( before->offerTerminalVia )
                            add( 9, wxS( "Last gap to a plated pad · one new via · " ) + drill + wxS( " mm drill" ) );
                        else if( before->offerSelectedBridge )
                        {
                            add( 8, wxS( "Bridge selected front pads on B.Cu · " )
                                    + wxString::FromUTF8( RouteScopeNetName( before->reference ) )
                                    + ( viaChoice->fourLayerVia ? wxS( " only · two vias through all four layers · " )
                                                              : wxS( " only · two through vias · " ) )
                                    + drill + wxS( " mm drills" ) );
                        }
                        else if( selected )
                        {
                            offerSingle = false;
                            add( 7, wxString::FromUTF8( RouteScopeNetName( before->reference ) )
                                    + ( viaChoice->fourLayerVia ? wxS( " only · one via through all four layers · " )
                                                              : wxS( " only · one new through via · " ) )
                                    + drill + wxS( " mm drill" ) );
                            description += "\nOther gaps will remain open.";
                        }
                        else if( bridge && viaChoice->fourLayerVia )
                            add( 6, wxS( "Bridge front pads on B.Cu · two vias through all four layers · " )
                                    + drill + wxS( " mm drills" ) );
                        else if( bridge )
                            add( 6, wxS( "Bridge front pads on B.Cu · two new vias · " ) + drill + wxS( " mm drills" ) );
                        else if( viaChoice->fourLayerVia )
                            add( 5, wxS( "One via through all four layers · " ) + drill + wxS( " mm drill · outer tracks" ) );
                        else
                            add( 5, wxS( "Front and back · one new via · " ) + drill + wxS( " mm drill" ) );
                    }
                    else
                        throw CAPTURE_REFUSAL( "The via settings or board changed. Choose Auto-route again." );
                }
                if( selectedCombined )
                {
                    const auto& parts = groups.at( before->reference );
                    const auto count = parts.size() - 1;
                    description += "\n\nSelected net " + RouteScopeNetName( before->reference )
                                   + "   ·   " + std::to_string( count ) + ( count == 1 ? " open connection" : " open connections" );
                    offerSingle = offerSingle && count != 0 && !before->hasOffFrontPad;
                    if( count && before->hasOffFrontPad && !before->needsBackPad )
                        description += "\nExisting copper reaches the back pads. You can finish on the front.";
                    if( count && !before->needsBackPad ) add( 1, wxS( "Selected net on the front (F.Cu)" ) );
                    if( count && before->needsBackPad && before->needsFrontPad && !before->offerVia && !before->offerSelectedVia )
                        description += before->offerOuter
                                ? "\nChoose Finish the board to use an existing plated pin or through via."
                                : "\nNo single face reaches every group. Review layer changes in KiCad.";
                    else if( count && !before->needsFrontPad && before->singleGapLayer == "B.Cu" )
                    {
                        backChoice = m_capture( PCB_AUTO_ROUTE_BACK );
                        if( backChoice && backChoice->refusal.empty() && !backChoice->structuredRequest.empty()
                            && before->revision.live == backChoice->revision.live && before->revision.saved == backChoice->revision.saved
                            && before->revision.selection == backChoice->revision.selection && before->reference == backChoice->reference )
                            add( 3, wxS( "Selected net on the back (B.Cu)" ) );
                        else if( backChoice && !backChoice->refusal.empty() )
                            description += "\n" + backChoice->refusal;
                        else
                            description += "\nCheck the selected pad and active layer again.";
                    }
                    else if( count && before->needsBackPad && !before->needsFrontPad )
                        description += "\nMake B.Cu visible and active, then select one pad on this net.";
                }
            }
            if( offerSingle )
                add( 2, m_selectedVia ? wxS( "Connect the two existing vias on B.Cu (up to 5 segments)" )
                                      : wxS( "One gap on the selected net, using the active copper layer" ) );
            if( choices.empty() )
            {
                ShowEntryNotice( wxString::FromUTF8( description ) + ( before->planePreview
                        ? wxS( "\nCheck layer visibility and review this connection manually in KiCad." )
                        : wxS( "\nSelect a pad or track on another open net." ) ), true );
                return;
            }
            if( viaChoice && ( before->offerBridge || before->offerSelectedBridge ) )
                description += "\n\nOnly the bridge adds two holes. Check the drill size against your fabrication limits.";
            else if( viaChoice ) description += "\n\nKeep existing copper. Check the new drill against your fabrication limits.";
            else if( combined ) description += "\n\nKeep existing copper. No new vias.";
            description += before->planePreview
                    ? "\nReview the path here. A complete checked route can be saved as a separate project."
                    : "\nReview the proposed copper before applying it.";
            wxSingleChoiceDialog dialog( this, wxString::FromUTF8( description ),
                                         wxS( "Auto-route" ), names );
            const auto previous = std::find( choices.begin(), choices.end(), m_routeChoice );
            // A previous drilling choice never opts in to drilling on a new request.
            const auto ordinary = std::find_if( choices.begin(), choices.end(), []( int id ){ return id < 5; } );
            const auto initial = previous == choices.end() || m_routeChoice >= 5 ? ordinary : previous;
            dialog.SetSelection( initial == choices.end() ? 0 : static_cast<int>( initial - choices.begin() ) );
            wxWeakRef<PCB_MOVE_REVIEW> alive( this );
            if( dialog.ShowModal() != wxID_OK || !alive || IsBeingDeleted() ) return;
            m_routeChoice = choices.at( dialog.GetSelection() );
            if( m_routeChoice >= 5 && m_routeChoice <= 9 )
            {
                if( !viaChoice ) throw CAPTURE_REFUSAL( "Choose Auto-route again to review the proposed holes." );
                Begin( wxString::FromUTF8( m_routeChoice == 9 ? PCB_AUTO_ROUTE_TERMINAL :
                                           m_routeChoice == 8 ? PCB_AUTO_ROUTE_SELECTED_BRIDGE :
                                           m_routeChoice == 7 ? PCB_AUTO_ROUTE_SELECTED_VIA :
                                           m_routeChoice == 6 ? PCB_AUTO_ROUTE_BRIDGE : PCB_AUTO_ROUTE_VIA ),
                       nullptr, {}, {}, &*viaChoice );
                return;
            }
            if( m_routeChoice == 4 && outerChoice )
            {
                Begin( wxString::FromUTF8( PCB_AUTO_ROUTE_OUTER ), nullptr, {}, {}, &*outerChoice );
                return;
            }
            if( m_routeChoice == 3 && backChoice )
            {
                Begin( wxString::FromUTF8( PCB_AUTO_ROUTE_BACK ), nullptr, {}, {}, &*backChoice );
                return;
            }
            const std::string command = m_routeChoice == 0 ? PCB_AUTO_ROUTE : m_routeChoice == 1 ? PCB_AUTO_ROUTE_SELECTED : single;
            Begin( wxString::FromUTF8( command ), nullptr, {}, {}, &*before );
        }
        catch( const CAPTURE_REFUSAL& e ) { ShowEntryNotice( wxString::FromUTF8( e.what() ) ); }
        catch( const std::exception& ) { ShowEntryNotice( wxS( "KiCad could not read this board. Finish the active editor command and try again." ) ); }
    }

    bool CanCheckBoard() const { return m_enabled && IsEnabled() && !m_pid && !IsSchematic(); }

    void ReviewFabrication()
    {
        if( CanCheckBoard() )
            Begin( wxString::FromUTF8( PCB_FABRICATION ) );
    }

    static wxString HeldFabricationHeading() { return wxS( "Last PCB check · export held" ); }

    void ReviewFootprints( bool fromMessage = false, bool currentTurn = false, const nlohmann::json& region = nullptr,
                           const nlohmann::json& distancesAsked = nlohmann::json::array(),
                           std::string expectedHandoff = {}, CONVERSATION_VIEW::ID continuedLayout = 0,
                           const nlohmann::json& setup = nlohmann::json::object() )
    {
        if( !m_enabled || !IsEnabled() || m_pid || !m_transferApply || !m_transferPreview ) return;
        try
        {
            const std::string command = "Review footprints";
            const auto before = m_capture( command );
            if( !before || !before->refusal.empty() )
                throw CAPTURE_REFUSAL( before ? before->refusal : "Reopen the PCB to review footprints." );
            if( continuedLayout && !CurrentLayoutInvitation( continuedLayout, *before ) )
                throw CAPTURE_REFUSAL( "This layout changed. Start a fresh Auto-place review." );
            const auto file = m_session + wxS( "/footprint-input.json" );
            const auto bytes = ReadResult( file, 32 * 1024 );
            if( !expectedHandoff.empty() && Sha256Hex( bytes ) != expectedHandoff )
                throw CAPTURE_REFUSAL( "The schematic handoff changed. Ask about this board again." );
            const auto input = FootprintInput( bytes );
            nlohmann::json mechanics = nullptr;
            if( !before->boardFootprints ) throw CAPTURE_REFUSAL( "KiCad could not read the current footprint count." );
            const bool extend = input.at( "mode" ) == "extend";
            if( extend && input.at( "kept" ).size() != *before->boardFootprints )
                throw CAPTURE_REFUSAL( "The footprint list changed. Save and reopen a project copy to check the new layout." );
            if( extend || ( input.at( "mode" ) == "prepare" && *before->boardFootprints == 0 ) )
            {
                wxWeakRef<PCB_MOVE_REVIEW> alive( this );
                const auto choice = PromptFootprintPlacement( *this, input.at( "pins" ), m_lastMechanics, region,
                                                              extend ? input : nlohmann::json( nullptr ), distancesAsked, setup );
                if( !alive || IsBeingDeleted() ) return;
                if( !choice )
                {
                    if( currentTurn )
                    {
                        m_thread->Reply( m_turn, wxS( "Placement review cancelled" ), wxS( "The PCB and previous settings are intact." ),
                                         {}, CONVERSATION_VIEW::REVISE );
                        RestoreDraft();
                    }
                    return;
                }
                mechanics = *choice;
            }
            else if( !region.is_null() || !distancesAsked.empty() || !setup.empty() )
                throw CAPTURE_REFUSAL( "Set placement limits only for new parts. Existing footprints stay fixed." );
            const auto now = m_capture( command );
            if( !now || !( now->revision == before->revision ) || !now->refusal.empty()
                || ( continuedLayout && !CurrentLayoutInvitation( continuedLayout, *now ) )
                || bytes != ReadResult( file, 32 * 1024 ) )
                throw CAPTURE_REFUSAL( "The PCB, selection or saved project changed while its placement requirements were open." );
            m_transferMechanics = std::move( mechanics );
            if( !m_transferMechanics.is_null() ) m_lastMechanics = m_transferMechanics;
            m_transferIndex = 0;
            if( currentTurn )
            {
                m_command = command;
                StartEngineering();
            }
            else Begin( fromMessage ? wxString() : wxString::FromUTF8( command ), nullptr, {}, command,
                        nullptr, continuedLayout != 0 );
        }
        catch( const PLACEMENT_FORM::LIMIT_ERROR& why ) { RefuseTurn( wxString::FromUTF8( why.what() ) ); }
        catch( const CAPTURE_REFUSAL& why )
        {
            if( currentTurn ) RefuseTurn( wxString::FromUTF8( why.what() ) );
            else ShowEntryNotice( wxString::FromUTF8( why.what() ) );
        }
        catch( const std::exception& )
        {
            const auto help = wxS( "Open this project from its saved schematic to prepare a footprint review." );
            if( currentTurn ) RefuseTurn( help );
            else ShowEntryNotice( help );
        }
    }

    void CheckSheet( const wxString& submitted = {} )
    {
        if( !IsSchematic() || !m_enabled || !IsEnabled() ) return;
        if( HasPendingWork() )
        {
            ShowEntryNotice( wxS( "Finish or cancel the current review, then choose Check sheet." ) );
            return;
        }
        StartAssistant( true, nullptr, submitted.empty() ? wxS( "Check sheet" ) : submitted,
                        false, {}, {}, submitted.empty() );
    }

    void SetContext( const wxString& project, const wxString& selected, const wxString& routeNet = {},
                     bool resistor = false, bool movableSchematicReference = false, bool selectedVia = false,
                     const wxString& padId = {} )
    {
        // The editor calls this when the document or the selected target changes.
        // Selecting the same pad again does not revive a previous measurement.
        if( m_layoutOnly && ( m_zoneDestination.empty() || padId != m_zoneDestination ) )
            RetireZoneReading();
        // A named route check captures the entire board without a selected
        // subject. Retire its shorthand separately on a selection change.
        ExpirePathComparison();
        if( m_localReadMessage.starts_with( DC_EXTRA_PREFIX ) ) m_localReadTurn = 0;
        if( m_inspect )
        {
            m_snapshotPad = padId.ToStdString( wxConvUTF8 );
            if( m_localReadMessage.starts_with( "Read saved selected." ) ) m_localReadTurn = 0;
        }
        m_refusalTurn = 0;
        RetireResistorReading();
        m_context = selected.IsEmpty() ? project : project + wxS( " · " ) + selected;
        const bool hasNet = !routeNet.empty();
        const bool changed = m_hasRouteSelection != hasNet || m_selectedVia != selectedVia || m_hasResistor != resistor
                             || m_movableSchematicReference != movableSchematicReference;
        m_hasRouteSelection = hasNet;
        m_selectedVia = selectedVia;
        m_hasResistor = resistor;
        m_movableSchematicReference = movableSchematicReference;
        if( m_hasRouteSelection && !m_selectedVia )
            m_context += wxS( " · " ) + routeNet;
        if( m_finish )
            m_finish->Enable( m_enabled && !m_pid );
        if( changed && ( m_finish || m_netReader || IsSchematic() ) )
        {
            m_moveControls->Hide();
            m_options->SetLabel( m_hasResistor ? wxS( "Resistor details" ) : m_hasRouteSelection ? wxS( "Net details" ) : wxS( "Move controls…" ) );
            m_options->SetToolTip( m_hasResistor ? wxS( "Read the selected resistor's value and pin connections from the open sheet" )
                                 : m_hasRouteSelection ? wxS( "Read pads, track widths and layers in the open PCB" )
                                                       : wxS( "Choose a move using direction and distance" ) );
            if( m_indicator && m_enabled )
                m_thread->SetIntroduction( wxS( "Work on this schematic" ), SelectionGuidance() );
            UpdateComposer();
        }
    }

    void FocusComposer() { m_request->SetFocus(); }

    bool CanCompareCurrentPad() const
    {
        return m_enabled && IsEnabled() && !IsSchematic() && ( !m_projectFootprints || m_projectSymbols ) && m_hasRouteSelection
               && !m_pid && !m_planVisible && !m_inPadProperties;
    }

    void CompareCurrentPad( const std::string& displayedPad )
    {
        if( CanCompareCurrentPad() && CanonicalPcbId( displayedPad ) )
            StartAssistant( true, nullptr, {}, true, displayedPad );
    }

    // A checked terminal can be the implicit subject only while the
    // comparison that located it is still readable and current.
    static bool SavedPadReferenceCurrent( const wxString& session, const nlohmann::json& focus )
    {
        namespace fs = std::filesystem;
        wxString value;
        if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_PAD_PARENT" ), &value ) ) return false;
        const auto parent = nlohmann::json::parse( value.ToStdString( wxConvUTF8 ) );
        const fs::path home( session.ToStdString( wxConvUTF8 ) );
        const auto id = parent.at( "session" ).get<std::string>();
        const auto key = parent.at( "job" ).get<std::string>();
        auto valid = []( const std::string& s ){ return s.size() == 32 && s.find_first_not_of( "0123456789abcdef" ) == s.npos; };
        if( !valid( id ) || !valid( key ) || home.filename() == id || home.parent_path().filename() != "sessions" )
            return false;
        const auto pcb = home.parent_path() / id;
        const auto job = pcb / "native-jobs" / key;
        if( fs::symlink_status( pcb / "closed.json" ).type() != fs::file_type::not_found
            || fs::symlink_status( job / "pad-retired" ).type() != fs::file_type::not_found ) return false;
        const auto result = PinnedPadReceipt( job, parent.at( "receipt" ).get<std::string>(), 64 * 1024 );
        VerifyPadReports( job / "native", result );
        PROJECT_COPY::FD dir( open( job.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
        const auto& pad = result.at( "pad_comparison" );
        return DigestMatches( PROJECT_COPY::Read( dir.fd, "request.json", 16 * 1024 ), result.at( "request_sha256" ).get<std::string>() )
               && DigestMatches( PROJECT_COPY::Read( dir.fd, "snapshot.kicad_pcb" ), result.at( "snapshot_sha256" ).get<std::string>() )
               && pad.at( "reference" ) == focus.at( "reference" ) && pad.at( "number" ) == focus.at( "pin" )
               && pad.at( "pcb" ) == pad.at( "schematic" );
    }

    void OpenedSavedSchematic( const wxString& reference, std::function<std::string()> readPin )
    {
        wxString pin;
        if( IsSchematic() && wxGetEnv( wxS( "COPPERPATH_NATIVE_DRAFT_SHA256" ), &pin ) )
        {
            try
            {
                const auto bytes = ReadResult( m_session + wxS( "/continued-context.json" ), 192 * 1024 );
                if( reference.empty() || !m_request->IsEmpty() || m_pid || m_planVisible
                    || !DigestMatches( bytes, pin.ToStdString() ) )
                    throw std::runtime_error( "No current value draft." );
                const auto data = nlohmann::json::parse( bytes );
                const auto message = data.at( "draft" ).get<std::string>();
                if( !IsPassiveChange( message ) || !data.at( "requirements" ).empty()
                    || !message.starts_with( "Change " + reference.ToStdString() + " from " ) )
                    throw std::runtime_error( "Check the draft against the selected part." );
                m_thread->RestoreHistory( data.at( "history" ), true );
                m_request->ChangeValue( wxString::FromUTF8( message ) );
                m_request->SetInsertionPointEnd();
                ShowEntryNotice( wxS( "Select the highlighted " ) + reference
                        + wxS( " body. Review the draft and send it for a fresh preview. Nothing has changed." ) );
                UpdateComposer();
            }
            catch( const std::exception& )
            {
                ShowEntryNotice( wxS( "Could not restore this target. Check the saved symbol and your message before continuing." ) );
            }
            return;
        }
        const auto turn = m_thread->Append( wxS( "Show component on saved schematic" ), m_context );
        wxString hint;
        // The parent PCB supplied a terminal, never an answer, a prompt
        // or editing authority. Bind it to this editor's own initial state.
        if( !reference.empty() && IsSchematic() && readPin )
        {
            try
            {
                const auto subject = readPin();
                if( !subject.empty() )
                {
                    const auto fresh = m_capture( SHEET_CHECK );
                    if( fresh && fresh->refusal.empty() && fresh->schematicInspectionOnly )
                    {
                        m_lastSheet = AssistantIdentity( fresh->revision, "schematic.electrical.inspect", "" );
                        m_sheetQuestion = subject;
                        m_openedPin = std::move( readPin );
                        m_electricalTurn = turn;
                        hint = wxS( "\nAsk “What drives it?” to check " ) + wxString::FromUTF8( LastSheetPin( subject ) )
                               + wxS( " on this sheet." );
                    }
                }
            }
            catch( const std::exception& ) {} // The named symbol is still useful without a follow-up.
        }
        m_thread->Reply( turn, reference.empty() ? wxS( "Component could not be located" )
                                                : reference + wxS( " on the saved schematic" ),
                         reference.empty() ? wxS( "Return to the PCB and check the selected pad against the current saved sheet." )
                              : wxString( wxS( "This is a separate working copy. Your PCB and unsaved changes remain open." ) ) + hint );
        m_turn = turn;
    }

    bool FocusReplyFromComposer()
    {
        return wxWindow::FindFocus() == m_request && m_thread->FocusActions();
    }

    void ClearBoardAdvice()
    {
        if( m_boardAction ) m_thread->RemoveAction( m_turn, *m_boardAction );
        m_boardAction.reset();
        m_trialPad.reset();
        m_alignmentPad.reset();
        m_boardAdvice = nullptr;
    }

    void RetireBoardReading()
    {
        if( !m_boardReading ) return;
        const auto id = m_boardReading;
        m_boardReading = 0;
        // Keep the original question editable, never the old navigation target.
        m_thread->SetActions( id, m_inspectionDraft.Matches( id ) && m_thread->HasAction( id, CONVERSATION_VIEW::REVISE )
                                      ? CONVERSATION_VIEW::REVISE : 0,
                              wxS( "Earlier check · PCB changed" ) );
    }

    void Invalidate( const wxString& reason = wxS( "The selection or view changed. Check the selection before previewing again." ),
                     bool restoreDraft = true, bool composing = false )
    {
        m_outputPower.reset();
        if( !composing )
        {
            m_powerReading.reset();
            m_powerComparison.reset();
        }
        if( composing ) RetireZoneReading();
        ClearBoardAdvice();
        if( !composing && m_traceReading )
        {
            m_thread->RemoveAction( m_traceReading->turn, CONVERSATION_VIEW::LOCATE_FINDING );
            m_thread->RemoveAction( m_traceReading->turn, CONVERSATION_VIEW::CHECK_WIDTH_FIT );
            if( m_clearMeasuredPath ) m_clearMeasuredPath();
            m_traceReading.reset();
        }
        if( !composing ) m_offerToleranceStudy = false;
        if( !composing && !m_frequencyChoice.question.empty() )
        {
            m_frequencyChoice = {};
            if( m_thread->IsLatest( m_limitTurn ) )
            {
                if( restoreDraft )
                    m_thread->Reply( m_limitTurn, wxS( "Frequency choice expired" ),
                            wxS( "The board or selection changed. Compare track effects again before checking a limit." ) );
                else
                    m_thread->SetActions( m_limitTurn, 0 );
            }
        }
        if( m_routeScopeNotice )
        {
            m_routeScopeNotice = false;
            m_notice->Hide();
            Layout();
        }
        if( m_formLimits )
        {
            m_formLimits.reset();
            m_thread->RemoveAction( m_turn, CONVERSATION_VIEW::REVIEW_LIMITS );
        }
        if( restoreDraft )
        {
            m_gainReading = nullptr;
            m_fitReading = {};
            RetirePadReading();
            RetireResistorReading();
            m_checkedIndicatorTurn = 0;
            m_assistantSheet.clear();
            if( m_indicatorQuestion ) m_indicatorQuestion->sheet.clear();
        }
        m_thread->RemoveAction( m_turn, CONVERSATION_VIEW::WORKING_COPY );
        if( !m_recheckSheet.empty() )
        {
            m_thread->RemoveAction( m_turn, CONVERSATION_VIEW::RECHECK_INDICATOR );
            m_thread->RemoveAction( m_turn, CONVERSATION_VIEW::RETRY_CIRCUIT );
            m_recheckSheet.clear();
        }
        if( !m_inspectSelection.is_null() )
        {
            m_thread->RemoveAction( m_turn, CONVERSATION_VIEW::READ_NET );
            m_inspectSelection = nullptr;
        }
        Retire( wxS( "Needs a fresh check" ), reason, restoreDraft );
    }

    void ExpirePathComparison()
    {
        if( m_localReadTurn && RouteDifferenceQuestion( m_localReadMessage ) )
            m_localReadSelection = nullptr;
    }

    void DocumentEdited()
    {
        RetireBoardReading();
        ExpirePathComparison();
        ClearPowerQuestion();
        RetireContactReading();
        RetireZoneReading();
        if( m_localReadMessage.starts_with( DC_EXTRA_PREFIX ) ) m_localReadTurn = 0;
        RetireResistorReading();
        m_checkedIndicatorTurn = 0;
        m_refusalTurn = 0;
        Invalidate( wxS( "The open design changed. Use Edit request to review it again." ) );
        QueueReadback();
    }

    void QueueReadback()
    {
        // OnModify can run within a native transaction. Read back on the next editor tick after it returns.
        m_readbackPending = m_beforeApply.has_value();
        if( m_readbackPending )
            m_thread->SetActions( m_appliedTurn, CONVERSATION_VIEW::VERIFY );
    }

    wxString TimeoutGuidance() const
    {
        return m_phase == "send" && m_provider == wxS( "hosted" )
                ? wxS( "The model did not reply in time and the request may have been billed. "
                       "Use the ordinary controls to continue without another model request." )
                : wxS( "The check ran out of time. Use Edit request for a fresh check." );
    }

    void RestoreGainInputs()
    {
        wxString pin;
        if( wxGetEnv( wxS( "COPPERPATH_NATIVE_GAIN_SHA256" ), &pin ) )
        {
            try
            {
                const auto bytes = ReadResult( m_session + wxS( "/reviewed-gain.json" ), 4096 );
                if( !DigestMatches( bytes, pin.ToStdString() ) ) throw std::runtime_error( "changed review" );
                const auto data = nlohmann::json::parse( bytes );
                const auto label = wxString::FromUTF8( data.at( "label" ).get<std::string>() );
                if( data.size() != 2 || !data.at( "basis" ).is_object() || label.size() > 384 )
                    throw std::runtime_error( "incomplete review" );
                m_gainBasis = data.at( "basis" );
                if( m_gainBasis->contains( "track_question" ) )
                {
                    m_openingGuidance = wxS( "\n\nFrom your earlier comparison\n" ) + label
                        + wxS( "\n\nSend “Check this revision” to see both ranges. Outputs checks both limits again before saving files. "
                               "No result has carried over." );
                    if( m_request->IsEmpty() )
                        m_request->ChangeValue( wxS( "Check this revision" ) );
                }
                else
                    m_openingGuidance = wxS( "\n\nFrom the reviewed schematic\n" ) + label
                        + wxS( "\n\nTo compare with this layout, give the load return pad and assumed sheet resistance. "
                               "Example only: “Return J2.2, 480 uohm/sq”.\n\nChoose Outputs… after checking the return. It rechecks both limits and the manufacturing files." );
            }
            catch( const std::exception& )
            {
                m_gainBasis.reset();
                m_openingGuidance = wxS( "The schematic limits could not be restored. Review them again on the schematic." );
            }
        }
    }

    void CheckSavedCopy()
    {
        const auto now = std::chrono::steady_clock::now();
        if( !m_openingCopy || now < m_nextSavedCopyCheck ) return;
        m_nextSavedCopyCheck = now + std::chrono::seconds( 1 );
        const auto ready = SavedCopyReady( m_session.ToStdString( wxConvUTF8 ), *m_openingCopy );
        if( !ready.has_value() && now < m_savedCopyDeadline ) return;
        m_openingCopy.reset();
        m_enabled = now < m_savedCopyDeadline && ready.value_or( false );
        if( m_enabled )
        {
            RestoreGainInputs();
            m_thread->SetIntroduction( wxS( "Continue in your saved copy" ),
                    wxS( "This PCB has its own Undo history. " ) + m_openingGuidance );
        }
        else
            m_thread->SetIntroduction( wxS( "This copy couldn’t be verified" ),
                    wxS( "Copperpath checks are off in this window. Save any changes separately before closing it. "
                         "Then choose the saved PCB in Copperpath to check it again." ) );
        UpdateComposer();
    }

    void CheckDeadline()
    {
        if( m_openingCopy ) CheckSavedCopy();
        if( m_padReading && !m_pid && !m_inPadProperties && !m_padReading->text.heading.empty() && IsShownOnScreen()
            && std::chrono::steady_clock::now() >= m_nextPadCheck )
        {
            // External edits to a saved companion do not fire the editor's OnModify.
            // Recheck only the displayed comparison, using the same bounded native capture.
            m_nextPadCheck = std::chrono::steady_clock::now() + std::chrono::seconds( 3 );
            try
            {
                if( !PadReadingCurrent() ) RetirePadReading();
            }
            catch( const std::exception& ) { RetirePadReading(); }
        }
        if( !pendingSavedPcbRequest.second.empty() && pendingSavedPcbRequest.first == m_session.ToStdString( wxConvUTF8 ) )
            ReadSavedPcbOpenStatus();
        if( m_padHandoffDeadline != std::chrono::steady_clock::time_point{} )
            ReadPadSheetStatus();
        if( !m_privateKey.empty() && std::chrono::steady_clock::now() >= m_keyExpires )
            ForgetKey( m_privateKey );
        if( m_readbackPending && !m_pid )
        {
            m_readbackPending = false;
            VerifyCurrentBoard();
        }
        if( !m_pid )
            return;
        auto now = std::chrono::steady_clock::now();
        if( !m_retired )
        {
            wxString stage;
            if( m_pcbLabel )
            {
                if( m_trackEffectTurn && m_trackEffectTurn == m_jobTurn
                    && wxFileExists( m_job + wxS( "/reviewed-files/Verification.json" ) ) )
                    stage = wxS( "Comparing ideal wiring with the checked tracks and return path." );
                else if( m_command == PCB_FABRICATION && wxFileExists( m_job + wxS( "/fabrication/bom.log" ) ) )
                    stage = wxS( "Reading the plotted layers, drilled holes and assembly parts list." );
                else if( m_command == PCB_FABRICATION && wxFileExists( m_job + wxS( "/fabrication/gerbers.log" ) ) )
                    stage = wxS( "Plotting the board layers and drill files." );
                else if( m_command == PCB_FABRICATION && wxDirExists( m_job + wxS( "/schematic" ) ) )
                    stage = wxS( "Checking the schematic connections and electrical findings." );
                else if( wxFileExists( m_job + wxS( "/native/protected-artwork/candidate/drc.log" ) ) )
                    stage = wxS( "KiCad is checking the proposed board with its stored lettering." );
                else if( wxFileExists( m_job + wxS( "/native/protected-artwork/source/drc.log" ) ) )
                    stage = wxS( "KiCad is checking the original silkscreen outlines." );
                else if( wxFileExists( m_job + wxS( "/native/candidate/drc.log" ) ) )
                    stage = wxS( "KiCad is checking the proposed board." );
                else if( wxFileExists( m_job + wxS( "/native/source/drc.log" ) ) )
                    stage = wxS( "KiCad is checking the current board." );
                else if( IsFootprintTransferRequest( m_command ) || IsPcbAutoRouteRequest( m_command ) )
                {
                    if( wxFileExists( m_job + wxS( "/footprints/library.log" ) ) )
                        stage = wxS( "Reading the reviewed footprint instances from KiCad’s libraries." );
                    else if( wxDirExists( m_job + wxS( "/schematic" ) ) )
                        stage = wxS( "KiCad is reading this schematic’s symbols, footprint assignments and pins." );
                }
            }
            else if( IsSchematic() )
            {
                if( wxFileExists( m_job + wxS( "/native/candidate-netlist.log" ) ) )
                    stage = wxS( "KiCad is checking the proposed schematic." );
                else if( wxFileExists( m_job + wxS( "/native/source-netlist.log" ) ) )
                    stage = wxS( "KiCad is checking the current schematic." );
            }
            if( !stage.IsEmpty() && stage != m_progress )
            {
                m_progress = stage;
                m_thread->Reply( m_jobTurn, wxS( "Checking" ), WithIntent( stage ), m_intentDetails );
            }
        }
        if( !m_retired && now >= m_deadline )
            Retire( wxS( "Check timed out" ), TimeoutGuidance(), true );
        else if( m_retired && now >= m_stopDeadline && !m_stopRetried )
        {
            m_stopRetried = true;
            if( !m_termSent )
                SignalStop();
            m_thread->Reply( m_jobTurn, wxS( "Stopping" ), wxS( "Waiting for the local checker to close." ) );
        }
    }

    bool CanClose()
    {
        if( !m_pid )
            return true;
        if( !m_retired )
            Retire( wxS( "Stopped" ), wxS( "The editor requested that this check stop." ), false );
        return false;
    }

    void DocumentChanging()
    {
        RetireBoardReading();
        ClearPowerQuestion();
        RetireContactReading();
        RetireResistorReading();
        m_checkedIndicatorTurn = 0;
        m_refusalTurn = 0;
        m_turnRefusal = nullptr;
        m_changedDocument = true;
        m_inspectionDraft = {};
        m_previous = nullptr;
        m_previousNet.clear();
        m_localReadTurn = 0;
        m_pullups.reset();
        m_localReadSelection = nullptr;
        m_localReadMessage.clear();
        m_netReadTurn = 0;
        m_turnNetRead = nullptr;
        ForgetKey( m_privateKey );
        Invalidate( wxS( "The document changed. Check the active design before sending again." ) );
        ClearAppliedReadback();
        if( m_turn )
            m_thread->SetActions( m_turn, 0 );
    }

    void RulesChanged()
    {
        RetireBoardReading();
        ClearPowerQuestion();
        RetireContactReading();
        m_openingCopy.reset();
        RetireResistorReading();
        m_checkedIndicatorTurn = 0;
        m_refusalTurn = 0;
        Invalidate( wxS( "The design settings changed. Reopen the saved design before checking this move." ) );
        ClearAppliedReadback();
        m_enabled = false;
        if( m_turn )
            m_thread->SetActions( m_turn, 0 );
        m_thread->SetIntroduction( wxS( "Design settings changed" ),
                wxS( "Reopen this saved design before checking another move." ) );
        ShowEntryNotice( wxS( "Reopen the saved design to load its changed settings." ) );
        UpdateComposer();
    }

    void Stop()
    {
        ForgetKey( m_privateKey );
        m_gate.Invalidate();
        m_checked.reset();

        if( m_viewerProcess )
        {
            m_viewerProcess->Detach();
            m_viewerProcess = nullptr;
            m_viewerPid = 0;
        }

        if( m_process )
        {
            if( !m_termSent )
                SignalStop();

            m_process->Detach();
            m_process = nullptr;
            m_pid = 0;
        }
    }

private:
#ifdef __WXOSX_COCOA__
    static bool IsTypingAccelerator( const wxKeyEvent& key )
    {
        // An explicit menu choice can generate the same wxCHAR as a shortcut.
        // Only consume the matching physical key in the current Cocoa event.
        id native = reinterpret_cast<id>( wxTheApp->MacGetCurrentEvent() );
        if( !native )
            return false;
        // NSEventTypeKeyDown in AppKit/NSEvent.h. The editors compile this header as C++.
        constexpr unsigned long keyDown = 10;
        auto type = reinterpret_cast<unsigned long (*)( id, SEL )>( objc_msgSend );
        if( type( native, sel_registerName( "type" ) ) != keyDown )
            return false;
        auto characters = reinterpret_cast<CFStringRef (*)( id, SEL )>( objc_msgSend );
        CFStringRef text = characters( native, sel_registerName( "charactersIgnoringModifiers" ) );
        return text && CFStringGetLength( text ) == 1
               && wxToupper( CFStringGetCharacterAtIndex( text, 0 ) ) == wxToupper( key.GetKeyCode() );
    }
#endif

    bool IsSchematic() const { return !m_fieldCommand.IsEmpty(); }

    static nlohmann::json FootprintInput( const std::string& bytes )
    {
        const auto input = nlohmann::json::parse( bytes );
        const auto& mode = input.at( "mode" );
        const bool extend = mode == "extend";
        if( input.size() != ( extend ? 4 : 2 ) || !input.at( "pins" ).is_object()
            || ( extend && ( !input.at( "kept" ).is_array() || input.at( "kept" ).empty()
                             || !input.at( "outline" ).is_array() || input.at( "outline" ).size() != 4 ) )
            || ( !extend && mode != "prepare" && mode != "repair" && mode != "available" ) )
            throw CAPTURE_REFUSAL( "Reopen the saved project to refresh its schematic footprint assignments." );
        return input;
    }

    wxString SelectionGuidance() const
    {
        if( m_layoutOnly )
            return wxS( "Select a pad or type “Find pad U1.1”. Choose Net details for tracks, vias and zones. "
                        "Reopen after outside changes. For edits and validation, open a complete saved project. "
                        "KiCad can mark an older import unsaved before any edits." );
        if( m_netReader && wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr ) )
            return wxS( "Choose Inspect or ask “Check BOM sourcing” or “What powers U1?” "
                        "Reopen this saved snapshot after changes." );
        if( m_netReader )
            return wxS( "Ask “Where should I start on this board?” to review the saved project. "
                        "For live copper, select a pad or track and choose Net details. This includes unsaved edits." );
        if( m_projectSymbols )
            return wxS( "Select a numbered pad and choose Compare pin to check it against its linked project symbol. "
                        "Choose Outputs… to review fabrication files." );
        if( m_projectFootprints )
            return wxS( "Choose Outputs… to review Gerbers, drills and the bill of materials. For one flat schematic, Copperpath "
                        "checks up to 24 referenced local footprint files and 2 MiB total, including the library table." );
        if( m_pcbLabel )
        {
            if( m_routeApply )
                return wxS( "Ask “Which pads still need routing?” to check the open board. "
                            "Choose Auto-route to preview new copper.\n\n"
                            "Select a pad to trace its net or compare it with the saved schematic." );
            return wxS( "Select front reference text on the canvas. Try “Move selected left by 0.25 mm”, or choose Move controls. The component and copper stay in place." );
        }
        if( IsSchematic() )
        {
            if( m_movableSchematicReference )
                return wxS( "Choose Move controls… to preview moving the selected J1 reference text up to 0.5 mm to the right." );
            if( m_hasResistor )
                return wxS( "Choose Resistor details for pins and value. Try “Set this resistor to 2.2 kΩ” to review a change. Check both values before applying." );
            if( m_schematicPcbGuidance )
                return m_schematicPcbGuidance( false ) + wxS( "\n\nSelect a symbol and ask “What connects to this part?” "
                                                              "Then try “And pin 3?”\n"
                                                              "For a chip capacitor, select its body and include both values, "
                                                              "for example “Change C2 from 100nF to 82nF”." );
            if( m_indicator )
                return wxS( "Choose Indicator… to preview a power indicator for your working copy. "
                            "If the sheet already has a resistor, select its body to see its value and connections." );
            return wxS( "Select the supported J1 reference or its symbol to preview a label move." );
        }
        return wxS( "Select J1 or J2. Try “Move selected right by 0.5 mm”. This local tool checks a single component move." );
    }

    void SizeDraft( const wxString& aValue )
    {
        const int width = GetClientSize().x - 2 * FromDIP( 10 );
        const int rows = CONVERSATION_VIEW::DraftRows( *m_request, aValue, width );
        const int line = std::max( FromDIP( 16 ), m_request->GetCharHeight() );
        const int height = std::max( FromDIP( 48 ), m_request->GetSizeFromTextSize( width, rows * line ).y );
        if( height != m_request->GetMinSize().y )
            m_request->SetMinSize( wxSize( -1, height ) );
    }

    void UpdateComposer()
    {
        m_request->Enable( m_enabled );
        if( m_inspect ) m_inspect->Enable( m_enabled && !HasPendingWork() );
        m_options->Show( !m_projectFootprints && ( !m_netReader || m_hasRouteSelection )
                         && ( !IsSchematic() || m_movableSchematicReference || m_hasResistor ) );
        m_options->Enable( m_enabled && !m_pid && !( ( m_hasRouteSelection || m_hasResistor ) && m_planVisible ) );
        if( m_indicator ) m_indicator->Enable( m_enabled && !m_pid );
        if( m_useAssistant ) m_useAssistant->Enable( m_enabled && !m_pid );
        if( m_model )
        {
            m_model->Show( m_useAssistant->GetValue() );
            m_model->Enable( m_enabled && !m_pid && m_prepared.is_null() && m_previous.is_null() );
        }
        if( m_finish )
            m_finish->Enable( m_enabled && !m_pid );
        m_send->Show( !m_pid );
        const wxString draft = m_request->GetValue();
        m_send->Enable( m_enabled && !m_pid && draft.find_first_not_of( wxS( " \t\r\n" ) ) != wxString::npos );
        m_stop->Show( m_pid != 0 );
        m_stop->Enable( m_pid && !m_retired );
        SizeDraft( draft );
        Layout();
    }

    void ShowMoveControls( bool open )
    {
        m_moveControls->Show( open );
        m_options->SetLabel( open ? wxS( "Hide move controls" ) : wxS( "Move controls…" ) );
        Layout();
    }

    CONVERSATION_VIEW::ACTION_MASK EditRequestAction() const
    {
        // Inspect buttons and menu items supply generated text, not user messages.
        return ( m_turn != m_inspectionDraft.turn || m_inspectionDraft.Matches( m_turn ) )
                ? CONVERSATION_VIEW::REVISE : 0;
    }

    void RestoreDraft()
    {
        // A preview from ordinary controls has its own settings. The composer belongs to the user.
        if( m_phase != "inspect" && m_turn != m_inspectionDraft.turn && m_request->IsEmpty()
            && !( m_turn && ( m_turn == m_indicatorTurn || m_turn == m_controlTurn ) ) )
        {
            m_request->ChangeValue( m_displayRequest );
            m_request->SetInsertionPointEnd();
        }
    }

    void ReleaseProposal()
    {
        m_outputPower.reset();
        if( m_command == PCB_WIDTH_REVIEW )
        {
            if( m_clearMeasuredPath ) m_clearMeasuredPath();
            m_traceReading.reset();
        }
        m_fabricationHash.clear();
        m_findingIndex = 0;
        m_displayedFinding.reset();
        m_displayedGapStart.reset();
        m_gate.Invalidate();
        m_checked.reset();
        m_prepared = nullptr;
        m_preview( nullptr );
        m_planVisible = false;
    }

    void Retire( const wxString& title, const wxString& reason, bool restoreDraft )
    {
        if( !m_planVisible && ( !m_pid || m_retired ) )
            return;
        RetireResistorReading();
        m_recheckSheet.clear();
        const bool heldOutputs = !m_pid && m_turn && m_turn == m_heldFabricationTurn;
        if( restoreDraft && !heldOutputs )
            RestoreDraft();
        ReleaseProposal();
        if( m_pid )
        {
            m_retired = true;
            m_retireTitle = title;
            m_retireMessage = reason;
            m_stopDeadline = std::chrono::steady_clock::now() + std::chrono::seconds( 3 );
            SignalStop();
            m_thread->Reply( m_jobTurn, wxS( "Stopping" ), wxS( "Waiting for the local checker to close." ) );
        }
        else if( !restoreDraft && m_trackEffectTurn == m_turn && !m_trackAnswer.empty() )
            m_thread->Reply( m_turn, wxS( "Earlier track comparison" ), m_trackAnswer,
                             m_details, CONVERSATION_VIEW::REVISE, true );
        else if( heldOutputs )
            m_thread->SetActions( m_turn, CONVERSATION_VIEW::CHECK_CURRENT_PCB, HeldFabricationHeading() );
        else
            m_thread->Reply( m_turn, title, reason, m_details, CONVERSATION_VIEW::REVISE );
        UpdateComposer();
    }

    void InspectRouteFace( ROUTE_VIEW view )
    {
        if( !m_checked || !m_planVisible || !IsOuterRouteRequest( m_command ) ) return;
        const auto ticket = m_ticket;
        const auto turn = m_turn;
        try
        {
            const auto current = [&]() -> std::optional<PCB_CAPTURE> {
                auto now = m_capture( m_command );
                if( !now || !now->refusal.empty() || !m_planVisible || !m_checked || m_turn != turn
                    || !m_gate.IsCurrent( ticket, now->revision ) || RequestRecord( *now ) != m_checked->request )
                    return {};
                return now;
            };
            const auto now = current();
            if( now )
            {
                const auto route = m_gate.InspectFace( ticket, now->revision, view );
                if( route && m_routePreview( *route, &*m_checked ) && current() )
                {
                    m_thread->SetActions( turn, RouteReviewActions( *route ), CombinedRouteText( *route, m_command ).heading );
                    return;
                }
            }
        }
        catch( const std::exception& ) {}
        if( m_turn == turn && ticket == m_ticket )
            Retire( wxS( "Preview needs a fresh check" ),
                    wxS( "Show all copper layers, tracks and vias, then run Auto-route again." ), true );
    }

    // A different layout may inherit the invitation to review routes, never approval.
    bool CurrentLayoutInvitation( CONVERSATION_VIEW::ID id, const PCB_CAPTURE& now )
    {
        return id && id == m_turn && id == m_afterPlacement && m_checked && m_planVisible
               && IsFootprintTransferRequest( m_command ) && !m_turnFootprintInput.empty()
               && m_gate.IsCurrent( m_ticket, now.revision ) && RequestRecord( now ) == m_checked->request
               && Sha256Hex( ReadResult( m_session + wxS( "/footprint-input.json" ), 32 * 1024 ) ) == m_turnFootprintInput;
    }

    void OnAction( CONVERSATION_VIEW::ID id, CONVERSATION_VIEW::ACTION action )
    {
        if( !m_thread->HasAction( id, action ) )
            return;
        if( action == CONVERSATION_VIEW::CHECK_CURRENT_PCB && id == m_turn && m_phase.empty()
            && m_command == PCB_FABRICATION )
            ReviewFabrication();
        else if( action == CONVERSATION_VIEW::SAVE_ROUTE_COPY && id == m_turn && m_planVisible && !m_pid )
            SaveSurfaceCopy( id );
        else if( action == CONVERSATION_VIEW::SAVE_OUTPUTS && id == m_turn && m_planVisible && !m_pid )
            SaveFabrication( id );
        else if( action == CONVERSATION_VIEW::OPEN_GERBVIEW && id == m_savedFabricationTurn && id == m_turn
                 && m_savedFabrication && !m_pid )
            OpenFabrication( id );
        else if( action == CONVERSATION_VIEW::CHECK_WIDTH_FIT && id == m_turn && !m_planVisible && !m_pid
                 && m_traceReading && m_traceReading->turn == id && m_localReadTurn == id )
            CheckWidthFit( id );
        else if( action == CONVERSATION_VIEW::LOCATE_FINDING && id == m_turn && !m_planVisible && !m_pid
                 && m_traceReading && m_traceReading->turn == id )
            ShowMeasuredTrace( id );
        else if( action == CONVERSATION_VIEW::LOCATE_FINDING && id == m_turn && m_planVisible && !m_pid )
            LocateFinding( id );
        else if( action == CONVERSATION_VIEW::PIN_LAYOUT && id == m_turn && id == m_trackEffectTurn
                 && m_planVisible && !m_pid && !m_gainReading.is_null() && m_limitTurn != id && !m_gainBasis )
        {
            if( !m_request->IsEmpty() )
            {
                ShowEntryNotice( wxS( "Send or clear your draft before pinning this layout." ) );
                return;
            }
            Begin( wxS( "Pin this layout on this Mac" ), nullptr, {}, PCB_FABRICATION, nullptr, false, true );
        }
        else if( action == CONVERSATION_VIEW::DRAFT_COMPARISON && id == m_turn && id == m_trackEffectTurn
                 && m_planVisible && !m_pid && m_thread->HasAction( id, action ) )
            DraftComparison( id );
        else if( action == CONVERSATION_VIEW::REVISE && id == m_turn && id == m_trackEffectTurn
                 && id == m_partTrialTurn && m_planVisible && !m_pid && m_thread->HasAction( id, action ) )
            EditListing( id );
        else if( action == CONVERSATION_VIEW::DRAFT_ON_SHEET && id == m_turn && id == m_limitTurn
                 && id == m_partTrialTurn && m_planVisible && !m_pid )
            SwitchToPart( id );
        else if( action == CONVERSATION_VIEW::SHOW_MODEL_PART && id == m_turn && id == m_limitTurn
                 && m_planVisible && !m_pid )
            LocateFinding( id, true );
        else if( ( action == CONVERSATION_VIEW::FIRST_SAMPLE || action == CONVERSATION_VIEW::SECOND_SAMPLE
                    || action == CONVERSATION_VIEW::FIND_FIT
                    || action == CONVERSATION_VIEW::TRY_TOLERANCES )
                 && id == m_turn && id == m_limitTurn && !m_gainReading.is_null() && !m_pid )
        {
            if( !m_request->IsEmpty() )
            {
                ShowEntryNotice( wxS( "Your draft is still here. Send or clear it before choosing a follow-up." ) );
                FocusComposer();
                return;
            }
            if( action == CONVERSATION_VIEW::FIND_FIT )
            {
                if( !m_fitReading.Available() || !m_planVisible ) return;
                m_request->ChangeValue( wxS( "Find a fit" ) );
            }
            else if( action == CONVERSATION_VIEW::TRY_TOLERANCES )
            {
                if( !m_offerToleranceStudy ) return;
                m_request->ChangeValue( wxS( "Compare tolerances" ) );
            }
            else
            {
                const auto& answer = m_frequencyChoice.options[action == CONVERSATION_VIEW::FIRST_SAMPLE ? 0 : 1];
                if( m_frequencyChoice.Answer( answer ).empty() ) return;
                m_request->ChangeValue( wxString::FromUTF8( answer ) );
            }
            SendMessage();
        }
        else if( action == CONVERSATION_VIEW::SELECT_FINDING_REFERENCE && id == m_turn && m_planVisible && !m_pid )
            SelectFindingReference( id );
        else if( action == CONVERSATION_VIEW::PREVIEW_MARKING && id == m_turn && !m_pid && m_pcbLabel )
        {
            try
            {
                const auto selected = m_capture( PCB_MARKING_REPAIR );
                if( !selected || !selected->refusal.empty() || m_markingRequest.empty()
                    || RequestRecord( *selected ) != m_markingRequest )
                    throw std::runtime_error( "The board or marking changed. Select the intended reference again." );
                Begin( wxString::FromUTF8( PCB_MARKING_REPAIR ) );
            }
            catch( const std::exception& error ) { ShowEntryNotice( wxString::FromUTF8( error.what() ) ); }
        }
        else if( action == CONVERSATION_VIEW::SELECT_GAP_PAD && id == m_turn && m_planVisible && !m_pid )
            SelectGapPad( id );
        else if( action == CONVERSATION_VIEW::OPEN_POWER_SYMBOL && id == m_turn && m_planVisible
                 && !m_pid && !m_padHandoffTurn && IsEnabled() && m_enabled )
            OpenPowerSymbol( id );
        else if( action == CONVERSATION_VIEW::VERIFY && id == m_appliedTurn )
            VerifyCurrentBoard();
        else if( action == CONVERSATION_VIEW::ROUTE_PLACED && id == m_appliedTurn
                 && m_afterPlacement == id && VerifyCurrentBoard() )
            Begin( wxString::FromUTF8( PCB_AUTO_ROUTE ) );
        else if( action == CONVERSATION_VIEW::WORKING_COPY && id == m_appliedTurn && m_partialTurn == id
                 && VerifyCurrentBoard() && m_save )
            m_save();
        else if( action == CONVERSATION_VIEW::SAVE && id == m_appliedTurn && VerifyCurrentBoard() )
        {
            if( m_beforeApply && m_circuitSave && m_beforeApply->CanCopySheet( m_afterApply ) )
                SaveAppliedSheet( id );
            else if( m_save )
                m_save();
        }
        else if( action == CONVERSATION_VIEW::REVEAL && id == m_appliedTurn && IsSchematic() )
        {
            const wxString folder = m_session + wxS( "/inspection" );
            if( !OpenFolder( std::filesystem::path( folder.ToStdString( wxConvUTF8 ) ) ) )
                ReadbackReply( wxS( "Working folder unavailable" ),
                    wxS( "Use File → Save As… in this editor to choose a location for your sheet." ), false );
        }
        else if( action == CONVERSATION_VIEW::CONTINUE_PCB && id == m_appliedTurn && IsSchematic() )
            ContinueSavedProject();
        else if( action == CONVERSATION_VIEW::SHOW_COPY && id == m_appliedTurn && m_beforeApply
                 && !m_savedFolderIdentity.empty() )
        {
            if( SavedFolderIdentity( m_savedProject, *m_beforeApply ) != m_savedFolderIdentity )
            {
                m_savedFolderIdentity.clear();
                const bool canSave = VerifyCurrentBoard();
                if( m_appliedTurn == id )
                    ReadbackReply( wxS( "Saved copy changed or moved" ),
                        canSave ? wxS( "See its last location in the findings, or save a fresh copy from this editor." )
                                : wxS( "See its last location in the findings. Check the open design before exporting again." ), canSave );
            }
            else if( !OpenFolder( m_savedProject.parent_path() ) )
            {
                const bool canSave = VerifyCurrentBoard();
                if( m_appliedTurn == id )
                    ReadbackReply( wxS( "Finder could not open the folder" ),
                        wxS( "Use the saved project path in the findings to locate it." ), canSave );
            }
        }
        else if( id == m_turn && !m_pid && IsEnabled() && m_enabled )
        {
            if( m_boardAction && *m_boardAction == action && !m_planVisible && m_phase.empty()
                && m_previous.is_null() && m_thread->IsLatest( id ) )
            {
                if( !m_request->IsEmpty() )
                {
                    ShowEntryNotice( wxS( "Send or clear your draft before starting another review." ) );
                    return;
                }
                const bool locateTrial = action == CONVERSATION_VIEW::SELECT_TRIAL_PAD;
                const bool compare = action == CONVERSATION_VIEW::COMPARE_PAD;
                bool current = false;
                try
                {
                    const auto now = m_capture( m_command );
                    std::string handoff;
                    current = now && now->refusal.empty() && !m_boardAdvice.is_null()
                              && AssistantRecord( *now, &handoff ).at( "identity" ) == m_boardAdvice
                              && handoff == m_turnFootprintInput
                              && ( locateTrial || compare
                                    ? ( compare ? m_alignmentPad.has_value() : m_trialPad.has_value() )
                                                 && m_findPad && m_routeApply && !m_netReader
                                                 && !m_projectFootprints && m_thread->HasAction( id, action )
                                               : HasReviewSource( action, m_boardAdvice, handoff ) );
                }
                catch( const std::exception& ) {}
                if( !current )
                {
                    ClearBoardAdvice();
                    if( compare ) RetireBoardReading();
                    ShowEntryNotice( compare ? wxS( "Check the selection and ask again. If saved files changed, reopen the project." )
                                             : locateTrial ? wxS( "The design or selection changed. Ask for the comparison again." )
                                                 : wxS( "The PCB, selection or schematic handoff changed. Ask “What’s next?” again." ) );
                    return;
                }
                if( compare )
                {
                    // Selecting a pad can synchronously invalidate all navigation state.
                    const auto pad = *m_alignmentPad;
                    const auto identity = m_boardAdvice;
                    ClearBoardAdvice();
                    CompareBoardFinding( id, pad, identity );
                }
                else if( locateTrial )
                {
                    const auto pad = *m_trialPad;
                    ClearBoardAdvice();
                    std::string selected;
                    auto error = m_findPad( wxString::FromUTF8( pad.reference ), wxS( "1" ), pad.uuid, selected, {} );
                    if( !error.empty() ) ShowEntryNotice( error );
                    else if( selected != pad.uuid ) ShowEntryNotice( wxS( "Check the part and compare again." ) );
                    else ShowEntryNotice( pad.Label() + wxS( " selected. The comparison did not change the design." ) );
                }
                else if( action == CONVERSATION_VIEW::ROUTE_OPTIONS && m_finish && m_finish->IsEnabled() )
                    ChooseRouteScope();
                else if( action == CONVERSATION_VIEW::REVIEW_OUTPUTS )
                    ReviewFabrication();
                else if( action == CONVERSATION_VIEW::PLACE_OPTIONS || action == CONVERSATION_VIEW::REVIEW_LINKS )
                    ReviewFootprints( false, false, nullptr, nlohmann::json::array(), m_turnFootprintInput );
            }
            else if( action == CONVERSATION_VIEW::SELECT_POWER_PAD )
                ShowSupplyPad( id );
            else if( action == CONVERSATION_VIEW::REVIEW_PULLUPS && !IsSchematic() && m_thread->IsLatest( id ) )
                CheckPullups( m_request->GetValue(), false, {}, true );
            else if( action == CONVERSATION_VIEW::ADJUST_PULLUPS && !IsSchematic() && m_thread->IsLatest( id ) )
                CheckPullups( m_request->GetValue(), true );
            else if( action == CONVERSATION_VIEW::READ_NET && !m_inspectSelection.is_null() )
                StartAssistant( true, m_inspectSelection );
            else if( action == CONVERSATION_VIEW::COMPARE_PAD && m_padReading && m_padReading->turn == id
                     && m_padReading->text.heading.empty() && !m_projectFootprints && !m_planVisible )
                StartAssistant( true, m_padReading->identity, {}, true );
            else if( ( ( action == CONVERSATION_VIEW::OPEN_PAD_SHEET && !m_projectFootprints )
                       || ( action == CONVERSATION_VIEW::OPEN_PROJECT_SHEET && m_projectSymbols ) )
                     && !m_planVisible && !m_padHandoffTurn )
                OpenPadSheet( id );
            else if( action == CONVERSATION_VIEW::PAD_PROPERTIES && !m_projectFootprints && !m_planVisible && !m_inPadProperties )
                ReviewPadValue( id );
            else if( action == CONVERSATION_VIEW::SHOW_PCB_VALUE && !m_projectFootprints && !m_planVisible && !m_inPadProperties )
                ShowBoardValue( id );
            else if( action == CONVERSATION_VIEW::REVIEW_PCB_VALUE && !m_projectFootprints && !m_planVisible && !m_inPadProperties )
                StartValueReview( id );
            else if( ( action == CONVERSATION_VIEW::APPLY_PCB_VALUE || action == CONVERSATION_VIEW::CANCEL_PCB_VALUE )
                     && id == m_valueReadyTurn && !m_projectFootprints && !m_planVisible && !m_inPadProperties )
                DecideValueReview( id, action == CONVERSATION_VIEW::APPLY_PCB_VALUE );
            else if( action == CONVERSATION_VIEW::PREVIEW_RANGE )
                PreviewRange( id );
            else if( action == CONVERSATION_VIEW::RECHECK_CHOICE )
                RecheckChoice( id );
            else if( action == CONVERSATION_VIEW::TRACE_PIN )
                TraceSheetPin( id );
            else if( ( action == CONVERSATION_VIEW::LOCATE_PIN || action == CONVERSATION_VIEW::CHOOSE_PIN )
                     && ( id == m_resistorReadTurn || id == m_electricalTurn ) )
                ShowPeerPin( id, action );
            else if( action == CONVERSATION_VIEW::REVIEW_LIMITS && m_formLimits )
                OpenIndicatorForm();
            else if( action == CONVERSATION_VIEW::RECHECK_INDICATOR && !m_recheckSheet.empty()
                     && m_request->IsEmpty() )
                Begin( {}, &m_indicatorInputs, m_recheckSheet );
            else if( action == CONVERSATION_VIEW::RETRY_CIRCUIT && !m_recheckSheet.empty()
                     && m_request->IsEmpty() && m_phase.empty() && IsIndicatorRequest( m_command ) )
            {
                // Finish the existing turn. Starting a new conversation would lose its model receipt.
                const auto sheet = std::exchange( m_recheckSheet, {} );
                m_thread->SetActions( id, 0 );
                if( !CurrentIndicatorReply() )
                    RefuseTurn( wxS( "The earlier circuit proposal changed. Choose Indicator… to review the requirements." ) );
                else
                    StartEngineering( sheet, m_jobRequest );
            }
            else if( action == CONVERSATION_VIEW::WORKING_COPY )
            {
                if( CanCopyRefusedRoute() )
                    m_save();
                else
                    m_thread->Reply( id, wxS( "Board changed" ),
                            wxS( "Check the open board again before saving from this reply." ), {}, CONVERSATION_VIEW::REVISE );
            }
            else if( action == CONVERSATION_VIEW::CONSENT && m_planVisible && !m_prepared.is_null() )
                SendConsented();
            else if( action == CONVERSATION_VIEW::ROUTE_FRONT || action == CONVERSATION_VIEW::ROUTE_BACK
                     || action == CONVERSATION_VIEW::ROUTE_BOTH )
                InspectRouteFace( action == CONVERSATION_VIEW::ROUTE_FRONT ? ROUTE_VIEW::FRONT :
                                  action == CONVERSATION_VIEW::ROUTE_BACK ? ROUTE_VIEW::BACK : ROUTE_VIEW::BOTH );
            else if( action == CONVERSATION_VIEW::APPLY )
                Apply();
            else if( action == CONVERSATION_VIEW::NEXT_LAYOUT && m_transferCount > 1 && m_checked
                     && m_planVisible && IsFootprintTransferRequest( m_command ) )
            {
                try
                {
                    const auto now = m_capture( m_command );
                    if( !now || !now->refusal.empty() || !m_gate.IsCurrent( m_ticket, now->revision )
                        || RequestRecord( *now ) != m_checked->request )
                        throw std::runtime_error( "stale layout" );
                    const bool follow = id == m_afterPlacement;
                    if( follow && !CurrentLayoutInvitation( id, *now ) )
                        throw std::runtime_error( "stale handoff" );
                    m_transferIndex = ( m_transferIndex + 1 ) % m_transferCount;
                    Begin( wxS( "Review footprints" ), nullptr, {}, {}, nullptr, follow );
                }
                catch( const std::exception& ) { Invalidate( wxS( "The PCB changed. Review the footprints and requirements again." ) ); }
            }
            else if( action == CONVERSATION_VIEW::DISCARD && m_planVisible )
            {
                m_checkedIndicatorTurn = 0;
                if( m_trackEffectTurn == id )
                {
                    m_powerReading.reset();
                    m_powerComparison.reset();
                    Retire( wxS( "Comparison closed" ), wxS( "The board is unchanged." ), false );
                }
                else
                    Retire( wxS( "Discarded" ), wxS( "The preview was removed. Your design is unchanged." ), false );
            }
            else if( action == CONVERSATION_VIEW::REVISE )
            {
                const auto comparison = INSPECTION_DRAFT::PowerCheck( m_rangeTurn, m_rangeQuestion );
                const auto& question = comparison.Matches( id ) ? comparison : m_inspectionDraft;
                if( question.Matches( id ) )
                {
                    if( id != m_turn || m_pid || !m_thread->HasAction( id, action ) || m_changedDocument ) return;
                    if( !question.CanRestore( id, m_request->GetValue() ) )
                    {
                        ShowEntryNotice( wxS( "Your new draft is still here. Send or clear it before editing this question." ) );
                        FocusComposer();
                        return;
                    }
                    if( comparison.Matches( id ) )
                        Invalidate( wxS( "Preview closed. Send the question again to compare the current circuit." ), false );
                    m_request->ChangeValue( question.text );
                    m_request->SetInsertionPointEnd();
                    ShowEntryNotice( wxS( "Review the selection and question, then send for a fresh check." ) );
                    UpdateComposer();
                    FocusComposer();
                    return;
                }
                if( IsFootprintTransferRequest( m_command ) && m_transferApply )
                {
                    if( id == m_afterPlacement && m_checked && m_planVisible )
                        ReviewFootprints( false, false, nullptr, nlohmann::json::array(), m_turnFootprintInput, id );
                    else
                        ReviewFootprints();
                    return;
                }
                if( id == m_indicatorTurn )
                {
                    OpenIndicatorForm();
                    return;
                }
                if( id == m_controlTurn )
                {
                    const bool route = IsPcbRouteRequest( m_command );
                    const bool canMove = !route && m_options->IsShown() && !m_hasResistor && !m_hasRouteSelection;
                    const wxString guidance = route ? wxS( "Choose Auto-route for the board, or select a pad or track to work on its net." )
                            : canMove ? wxS( "Choose the distance and select Preview move to check the new position." )
                                      : SelectionGuidance();
                    Invalidate( guidance, false );
                    m_thread->Reply( id, canMove ? wxS( "Revise the move" ) : wxS( "Choose the target" ),
                                     guidance, m_details );
                    if( canMove ) ShowMoveControls( true );
                    return;
                }
                Invalidate( wxS( "Edit your message and send it again to check the new proposal." ) );
                if( m_request->IsEmpty() )
                    RestoreDraft();
                UpdateComposer();
                FocusComposer();
            }
        }
    }

    void SignalStop()
    {
        if( ( IsSchematic() || m_pcbLabel ) && !m_job.IsEmpty() )
            Persist( m_job + wxS( "/cancel" ), "stop" );
        // SIGTERM lets the shared runner retire and reap its own Native group.
        m_termSent = wxProcess::Kill( m_pid, wxSIGTERM ) == wxKILL_OK;
    }

    static bool Persist( const wxString& aName, const std::string& aText )
    {
        wxFile file( aName, wxFile::write_excl );
        return file.IsOpened() && file.Write( aText.data(), aText.size() ) == aText.size()
               && file.Close();
    }

    // The worker's own pipe binds the displayed findings to the in-memory result.
    static std::string WorkerRecord( wxProcess& aProcess )
    {
        auto* stream = aProcess.GetInputStream();
        if( !stream || !aProcess.IsInputAvailable() )
            return {};
        char data[193]{};
        stream->Read( data, sizeof( data ) );
        const auto count = stream->LastRead();
        if( count < 2 || count == sizeof( data ) || data[count - 1] != '\n' )
            return {};
        for( size_t i = 0; i + 1 < count; ++i )
        {
            if( static_cast<unsigned char>( data[i] ) < 32 || static_cast<unsigned char>( data[i] ) > 126 )
                return {};
        }
        return std::string( data, count - 1 );
    }

    static std::array<int, 2> Position( const nlohmann::json& aValue )
    {
        if( !aValue.is_array() || aValue.size() != 2 )
            throw std::runtime_error( "checked position has the wrong shape" );

        std::array<int, 2> result;

        for( size_t i = 0; i < result.size(); ++i )
        {
            if( !aValue[i].is_number_integer()
                || ( aValue[i].is_number_unsigned() && aValue[i].get<std::uint64_t>() > std::numeric_limits<int>::max() ) )
                throw std::runtime_error( "checked position must use integer nanometres" );

            auto number = aValue[i].get<std::int64_t>();

            if( number < std::numeric_limits<int>::min() || number > std::numeric_limits<int>::max() )
                throw std::runtime_error( "checked position is out of range" );

            result[i] = static_cast<int>( number );
        }

        return result;
    }

    std::string RequestRecord( const PCB_CAPTURE& aState ) const
    {
        if( !aState.structuredRequest.empty() )
        {
            if( m_rangeTurn && m_rangeTurn == m_turn && IsPassiveChange( aState.revision.request ) )
                return ValueRequest( aState, m_rangeQuestion );
            if( m_trackEffectTurn && m_trackEffectTurn == m_turn && aState.revision.request == PCB_FABRICATION )
            {
                auto request = nlohmann::json::parse( aState.structuredRequest );
                const auto question = m_displayRequest.ToStdString( wxConvUTF8 );
                auto& effects = request.at( "context" )["track_effects"];
                if( const auto power = BoardPowerQuestion( question ); !power.empty() )
                    effects = { { "resistor_power", power } };
                else if( m_limitTurn && m_limitTurn == m_turn && !m_gainReading.is_null() )
                {
                    effects = { { "reading", m_gainReading }, { "question", question } };
                    if( m_pinLayoutTurn == m_turn )
                        effects["question"] = { { "pin_layout", true } };
                    else if( m_fitTurn == m_turn )
                    {
                        if( !m_fitReading.consumed )
                            throw std::runtime_error( "Review the trial again before looking for a fit." );
                        effects["question"] = { { "fit_for", { { "job", m_fitReading.job },
                                                                  { "sha256", m_fitReading.digest } } } };
                    }
                    else if( m_partTrialTurn == m_turn )
                        effects["question"] = { { "test_value", question } };
                    else if( m_toleranceTurn == m_turn )
                        effects["question"] = { { "test_tolerances", question } };
                }
                else if( CompareLayouts( question ) )
                    effects = "Compare layouts";
                else if( m_gainBasis && GainCheck( question, true, m_gainBasis->contains( "track_question" ) )
                         == GAIN_CHECK::INPUTS )
                    effects = { { "basis", *m_gainBasis }, { "question", question } };
                else
                    effects = question;
                return request.dump();
            }
            if( IsFootprintTransferRequest( aState.revision.request ) )
            {
                auto request = nlohmann::json::parse( aState.structuredRequest );
                request.at( "context" )["mechanics"] = m_transferMechanics;
                request.at( "context" )["alternative"] = m_transferIndex;
                return request.dump();
            }
            if( !m_requiredCopper.empty() && IsPcbRouteRequest( aState.revision.request ) )
            {
                auto request = nlohmann::json::parse( aState.structuredRequest );
                request.at( "context" )["required_copper"] = m_requiredCopper;
                return request.dump();
            }
            return aState.structuredRequest;
        }
        return nlohmann::json{
            { "schema", 1 }, { "editor_format", "clipboard" }, { "request", aState.revision.request },
            { "selection", { { "ref", aState.reference }, { "uid", aState.revision.selection },
                              { "from_nm", aState.from } } }
        }.dump();
    }

    void RecordTrialState( wxButton& aButton )
    {
        if( m_pid || m_readbackCount >= 16 )
        {
            aButton.SetLabel( m_pid ? wxS( "Wait for the check" ) : wxS( "Trial recording limit reached" ) );
            return;
        }

        try
        {
            auto capture = m_capture( IsSchematic() && m_circuitApply ? "Inspect indicator context" :
                                      m_transferApply ? "Review footprints" : "" );
            const wxString file = m_session + wxString::Format( wxS( "/readback-%02u" ), m_readbackCount + 1 )
                                  + ( IsSchematic() ? wxS( ".kicad_sch" ) : wxS( ".kicad_pcb" ) );

            if( !capture || !capture->refusal.empty() || capture->revision.live.empty() )
            {
                aButton.SetLabel( !capture && !IsSchematic() && !m_transferApply
                        ? wxS( "Select one trial part" ) : wxS( "Readback unavailable" ) );
                aButton.SetToolTip( capture && !capture->refusal.empty() ? wxString::FromUTF8( capture->refusal )
                        : wxS( "KiCad could not capture a complete drawing in the current editor state." ) );
                return;
            }

            if( Persist( file, capture->revision.live ) )
            {
                ++m_readbackCount;
                aButton.UnsetToolTip();
                aButton.SetLabel( wxString::Format( wxS( "Trial state %u recorded" ), m_readbackCount ) );
                return;
            }
        }
        catch( const CAPTURE_REFUSAL& refusal )
        {
            aButton.SetLabel( wxS( "Readback unavailable" ) );
            aButton.SetToolTip( wxString::FromUTF8( refusal.what() ) );
            return;
        }
        catch( const std::exception& )
        {
            // A test readback cannot publish a move or change the live board.
        }

        aButton.SetLabel( wxS( "Trial state could not be recorded" ) );
    }

    void ClearAppliedReadback()
    {
        if( m_appliedTurn )
            m_thread->SetActions( m_appliedTurn, 0 );
        m_appliedTurn = 0;
        m_beforeApply.reset();
        m_afterApply.clear();
        m_savedProject.clear();
        m_savedFolderIdentity.clear();
        m_savedHandoffRequested = false;
        m_appliedDetails.clear();
        m_readbackPending = false;
    }

    void ReadbackReply( const wxString& heading, const wxString& body, bool canSave )
    {
        const bool circuit = m_beforeApply && m_beforeApply->CanCopySheet( m_afterApply );
        const bool unpairedSupply = circuit && m_beforeApply->appliedValue
                            && SupplyBandQuestion( m_beforeApply->appliedValue->rangeQuestion )
                            && !m_beforeApply->appliedValue->PairedSupply();
        const bool hasCopy = circuit ? bool( m_circuitSave ) : bool( m_save );
        wxString details = m_appliedDetails;
        if( !m_savedProject.empty() )
        {
            details += wxS( "\n\nLast saved project\n" ) + wxString::FromUTF8( m_savedProject.string() );
            if( m_beforeApply && m_beforeApply->appliedValue && m_beforeApply->appliedValue->PairedPower() )
                details += wxS( "\nThe copy includes the new schematic and matching PCB value. Undo here affects only this sheet." );
            else if( m_beforeApply && m_beforeApply->appliedValue && !m_beforeApply->appliedValue->pairedBoardHash.empty() )
                details += wxS( "\nThe layout and copper are unchanged. Compare the pad before approving a separate PCB value change." );
            else if( m_beforeApply && nlohmann::json::parse( m_beforeApply->revision.saved ).contains(
                                      m_savedProject.stem().string() + ".kicad_pcb" ) )
                details += wxS( "\nExisting custom symbols come from the sheet cache. The saved PCB includes its original embedded footprints." );
        }
        m_thread->Reply( m_appliedTurn, heading, body, details,
                CONVERSATION_VIEW::VERIFY | ( canSave && hasCopy ? ( m_partialTurn == m_appliedTurn
                        ? CONVERSATION_VIEW::WORKING_COPY : CONVERSATION_VIEW::SAVE ) : 0 )
                | ( canSave && m_afterPlacement == m_appliedTurn ? CONVERSATION_VIEW::ROUTE_PLACED : 0 )
                | ( canSave && !m_savedFolderIdentity.empty() ? CONVERSATION_VIEW::SHOW_COPY : 0 )
                | ( canSave && circuit && !unpairedSupply && !m_savedFolderIdentity.empty() && !m_savedHandoffRequested ? CONVERSATION_VIEW::CONTINUE_PCB : 0 )
                | ( !hasCopy && IsSchematic() ? CONVERSATION_VIEW::REVEAL : 0 ) );
    }

    static bool OpenFolder( const std::filesystem::path& folder )
    {
        std::error_code error;
        return folder.is_absolute() && std::filesystem::canonical( folder, error ) == folder && !error
               && std::filesystem::is_directory( folder, error ) && !error
               && wxLaunchDefaultApplication( wxString::FromUTF8( folder.string() ) );
    }

    // This is a location shortcut. Do not open a replacement or grant approval
    // for an edited output. The checked publisher owns the engineering proof.
    static std::string SavedFolderIdentity( const std::filesystem::path& project, const PCB_CAPTURE& applied )
    {
#ifdef __APPLE__
        const auto folder = project.parent_path();
        std::error_code error;
        struct stat info{};
        if( !project.is_absolute() || project.extension() != ".kicad_pro"
            || std::filesystem::canonical( folder, error ) != folder || error
            || lstat( folder.c_str(), &info ) || !S_ISDIR( info.st_mode ) )
            return {};
        auto names = nlohmann::json::parse( applied.revision.saved, nullptr, false );
        auto notices = nlohmann::json::parse( applied.sourceNotices, nullptr, false );
        if( !names.is_object() || !names.contains( project.filename().string() ) || !notices.is_object() )
            return {};
        names.update( notices );
        auto identity = nlohmann::json::array({ info.st_dev, info.st_ino });
        for( const auto& member : names.items() )
        {
            const std::filesystem::path name( member.key() );
            if( name.empty() || name != name.filename() || name == "." || name == ".."
                || lstat( ( folder / name ).c_str(), &info ) || !S_ISREG( info.st_mode ) || info.st_nlink != 1 )
                return {};
            identity.push_back( { member.key(), info.st_dev, info.st_ino, info.st_size,
                                  info.st_ctimespec.tv_sec, info.st_ctimespec.tv_nsec } );
        }
        return Sha256Hex( identity.dump() );
#else
        return {};
#endif
    }

    void SaveAppliedSheet( CONVERSATION_VIEW::ID id )
    {
        const PCB_CAPTURE applied = *m_beforeApply;
        const std::string after = m_afterApply;
        wxWeakRef<PCB_MOVE_REVIEW> alive( this );
        const auto sameTurn = [&, this]{
            if( !alive || IsBeingDeleted() || m_pid || m_appliedTurn != id || !m_beforeApply
                || !( m_beforeApply->revision == applied.revision ) || m_beforeApply->sourceNotices != applied.sourceNotices
                || m_afterApply != after || !m_beforeApply->CanCopySheet( after ) ) return false;
            return true;
        };
        bool staleCheck = false;
        const auto current = [&, this]{
            if( !sameTurn() ) return false;
            if( applied.appliedValue && applied.appliedValue->PairedPower() )
            {
                const auto& change = *applied.appliedValue;
                if( !m_beforeApply->appliedValue || m_beforeApply->appliedValue->resultHash != change.resultHash
                    || applied.pairedProofJob.empty() || m_beforeApply->pairedProofJob != applied.pairedProofJob )
                    return false;
                try
                {
                    VerifyPassiveEvidence( change, { applied.revision.live, after,
                                           ValueRequest( applied, change.rangeQuestion ) }, applied.pairedProofJob );
                }
                catch( const std::exception& )
                {
                    staleCheck = true;
                    throw CAPTURE_REFUSAL( "The linked PCB check is missing or changed. Undo the sheet edit, verify it and compare again." );
                }
            }
            return true;
        };
        const auto publish = m_circuitSave;
        try
        {
            const wxString path = publish( applied, after, current );
            if( path.empty() || !sameTurn() )
                return;
            m_savedProject = std::filesystem::path( path.ToStdString( wxConvUTF8 ) );
            m_savedFolderIdentity = SavedFolderIdentity( m_savedProject, applied );
            m_savedHandoffRequested = false;
            const auto location = m_savedProject.parent_path().parent_path();
            const auto shortLocation = location.has_filename() ? location.filename() : location.root_path();
            const auto stem = m_savedProject.stem().string();
            m_appliedMessage = wxString::Format( wxS( "Saved %s in %s." ), wxString::FromUTF8( stem ),
                                                 wxString::FromUTF8( shortLocation.string() ) );
            if( applied.appliedValue && applied.appliedValue->PairedPower() )
                m_appliedMessage += wxString::FromUTF8( "\n" + applied.appliedValue->reference + " reads "
                    + applied.appliedValue->proposed + " on both documents. Copper is unchanged. Continue to PCB and send “Compare pad "
                    + applied.appliedValue->reference + ".1” to check the saved connection." );
            else if( applied.appliedValue && applied.appliedValue->PairedSupply() )
                m_appliedMessage += wxString::FromUTF8( "\nThe PCB still shows " + applied.appliedValue->reference
                    + " at " + applied.appliedValue->previous + ". Continue to PCB and send “Compare pad "
                    + applied.appliedValue->reference + ".1” to review it before making files." );
            else if( applied.appliedValue && !applied.appliedValue->pairedBoardHash.empty() )
                m_appliedMessage += wxS( "\nThe new schematic and original PCB are in this copy. Continue to PCB and compare pad 1 of " )
                                    + wxString::FromUTF8( applied.appliedValue->reference ) + wxS( "." );
            else if( applied.appliedValue && SupplyBandQuestion( applied.appliedValue->rangeQuestion ) )
                m_appliedMessage += wxS( "\nThe revised schematic and original settings are saved. Check the actual supply and loads before layout." );
            else if( applied.appliedValue )
                m_appliedMessage += wxS( "\nYour new value and original project settings are saved. Continue to place the parts." );
            else if( nlohmann::json::parse( applied.revision.saved ).contains( stem + ".kicad_pcb" ) )
                m_appliedMessage += wxS( "\nThe indicator is on the schematic. The existing PCB was copied unchanged." );
            else
                m_appliedMessage += wxS( "\nThe indicator and its checked connections are on the schematic." );
            ReadbackReply( wxS( "Project copy saved" ), m_appliedMessage, true );
        }
        catch( const std::exception& failure )
        {
            if( sameTurn() )
            {
                const bool canSave = !staleCheck && VerifyCurrentBoard();
                if( m_appliedTurn == id )
                    ReadbackReply( wxS( "Project copy needs attention" ), wxString::FromUTF8( failure.what() ), canSave );
            }
        }
    }

    nlohmann::json AttachedSamples() const
    {
        wxString pin;
        if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_SAMPLE_SHA256" ), &pin ) ) return nullptr;
        const auto bytes = ReadResult( m_session + wxS( "/sample-conditions.json" ), 2048 );
        if( !DigestMatches( bytes, pin.ToStdString() ) )
            throw CAPTURE_REFUSAL( "The test conditions changed. Compare again on the source PCB." );
        const auto data = nlohmann::json::parse( bytes );
        if( !data.is_object() ) throw CAPTURE_REFUSAL( "Recheck the gain limits on the source PCB." );
        return data;
    }

    void ContinueSavedProject()
    {
        if( !m_beforeApply || m_savedProject.empty() || m_savedHandoffRequested || !VerifyCurrentBoard() ) return;
        if( m_beforeApply->appliedValue && SupplyBandQuestion( m_beforeApply->appliedValue->rangeQuestion )
            && !m_beforeApply->appliedValue->PairedSupply() ) return;
        try
        {
            if( m_savedFolderIdentity.empty() || SavedFolderIdentity( m_savedProject, *m_beforeApply ) != m_savedFolderIdentity )
                throw CAPTURE_REFUSAL( "The saved output changed. Verify it and save a fresh project copy." );
            auto context = HandoffContext();
            auto files = nlohmann::json::object();
            const auto pins = nlohmann::json::parse( m_beforeApply->revision.saved );
            for( const char* ext : { ".kicad_pro", ".kicad_sch", ".kicad_pcb", ".kicad_prl", ".kicad_dru" } )
            {
                auto member = m_savedProject;
                member.replace_extension( ext );
                const auto name = member.filename().string();
                if( !pins.contains( name ) )
                {
                    if( std::filesystem::symlink_status( member ).type() != std::filesystem::file_type::not_found )
                        throw CAPTURE_REFUSAL( "A companion appeared after saving. Review the saved project again." );
                    continue;
                }
                const auto& changed = m_beforeApply->appliedValue;
                const auto expected = member.extension() == ".kicad_sch" ? Sha256Hex( m_afterApply )
                        : member.extension() == ".kicad_pcb" && changed && changed->PairedPower()
                        ? changed->marking->board : pins.at( name ).get<std::string>();
                if( !std::filesystem::is_regular_file( std::filesystem::symlink_status( member ) )
                    || !DigestMatches( ReadResult( wxString::FromUTF8( member.string() ), 512 * 1024 ), expected ) )
                    throw CAPTURE_REFUSAL( "A saved design file differs from the verified output. Save a fresh project copy." );
                files[name] = expected;
            }
            const auto samples = AttachedSamples();
            if( !samples.is_null() )
            {
                if( !m_beforeApply->appliedValue || !m_beforeApply->CanCopySheet( m_afterApply ) )
                    throw CAPTURE_REFUSAL( "Recheck the revised part before continuing to the PCB." );
                context["reviewed_gain"] = RevisedGainInputs( samples, *m_beforeApply->appliedValue, m_savedProject, pins );
            }
            // A suggested message, never an approval or an executable handoff.
            if( m_beforeApply->appliedValue
                && ( m_beforeApply->appliedValue->PairedSupply() || m_beforeApply->appliedValue->PairedPower() )
                && m_beforeApply->CanCopySheet( m_afterApply ) )
                context["draft"] = PadComparisonDraft( context.at( "draft" ).get<std::string>(),
                                                       m_beforeApply->appliedValue->reference );
            if( m_beforeApply->appliedValue && !m_beforeApply->appliedValue->PairedSupply()
                && PowerTrialPercent( m_beforeApply->appliedValue->rangeQuestion ).empty()
                && m_beforeApply->CanCopySheet( m_afterApply ) )
            {
                const auto& value = *m_beforeApply->appliedValue;
                if( !value.rangeQuestion.empty() )
                    context["reviewed_gain"] = {
                        { "range_question", value.rangeQuestion }, { "reference", value.reference },
                        { "value", value.proposed }, { "sheet", value.candidateHash },
                        { "project", files.at( m_savedProject.filename().string() ) }
                    };
                else if( context.at( "draft" ) == "" )
                    context["draft"] = "Find pad " + value.reference + ".1";
            }
            context["project"] = m_savedProject.string();
            context["files"] = std::move( files );
            if( !VerifyCurrentBoard() || wxFileExists( m_session + wxS( "/saved-board-handoff.ready" ) )
                || !WriteHandoff( m_session + wxS( "/saved-board-handoff.json" ), context )
                || !Persist( m_session + wxS( "/saved-board-handoff.ready" ), Sha256Hex( context.dump() ) ) )
                throw CAPTURE_REFUSAL( "The saved project could not be handed to the PCB editor. This schematic remains open." );
            m_savedHandoffRequested = true;
            ReadbackReply( wxS( "Opening saved project in PCB Editor" ), m_appliedMessage, true );
        }
        catch( const std::exception& reason )
        {
            ReadbackReply( wxS( "PCB handoff needs attention" ), wxString::FromUTF8( reason.what() ), true );
        }
    }

    bool VerifyCurrentBoard()
    {
        if( !m_appliedTurn || !m_beforeApply )
            return false;
        std::optional<PCB_CAPTURE> observed;
        try
        {
            const auto& command = m_beforeApply->revision.request;
            observed = m_capture( IsPassiveChange( command ) ? command : IsIndicatorRequest( command ) ? "Inspect indicator context" :
                                  ( IsPcbRouteRequest( command ) || IsFootprintTransferRequest( command )
                                    || command == PCB_WIDTH_REVIEW ) ? command : "" );
        }
        catch( const CAPTURE_REFUSAL& reason )
        {
            ReadbackReply( wxS( "Readback unavailable" ), wxString::FromUTF8( reason.what() ), false );
            return false;
        }
        catch( const std::exception& )
        {
            ReadbackReply( wxS( "Readback unavailable" ), wxS( "Select the original item on the canvas to check its state." ), false );
            return false;
        }
        if( !observed || !observed->refusal.empty() )
            ReadbackReply( wxS( "Check current position" ), wxS( "Select the original item to verify the open design." ), false );
        else if( observed->revision.document != m_beforeApply->revision.document
                 || observed->revision.saved != m_beforeApply->revision.saved
                 || observed->sourceNotices != m_beforeApply->sourceNotices )
        {
            m_thread->Reply( m_appliedTurn, wxS( "Earlier document" ),
                             wxS( "The project or its saved files changed. Inspect the current design before continuing." ), m_appliedDetails );
            ClearAppliedReadback();
        }
        else if( observed->revision.selection != m_beforeApply->revision.selection
                 && !IsFootprintTransferRequest( m_beforeApply->revision.request ) )
            ReadbackReply( wxS( "Check current position" ), wxS( "Select the original item to verify the open design." ), false );
        else if( observed->revision.live == m_beforeApply->revision.live )
            ReadbackReply( IsFootprintTransferRequest( m_beforeApply->revision.request ) ? wxS( "Original PCB restored" ) :
                           ( IsIndicatorRequest( m_beforeApply->revision.request ) || IsPassiveChange( m_beforeApply->revision.request ) ) ? wxS( "Original sheet restored" ) : ( IsPcbRouteRequest( m_beforeApply->revision.request ) || m_beforeApply->revision.request == PCB_WIDTH_REVIEW ) ? wxS( "Original copper restored" )
                                                                              : wxS( "Original position restored" ),
                    wxS( "Verified the complete design from before approval, including edits that were already present." ), false );
        else if( !m_afterApply.empty() && observed->revision.live == m_afterApply )
        {
            ReadbackReply( wxS( "Applied in this editor" ), m_appliedMessage, true );
            return true;
        }
        else
            ReadbackReply( wxS( "Editor has changed" ),
                    wxS( "The current design differs from the recorded states. Inspect it in KiCad before saving." ), false );
        return false;
    }

    void Apply()
    {
        m_checkedIndicatorTurn = 0;
        if( !m_planVisible || m_pid || !m_checked
            || !m_thread->HasAction( m_turn, CONVERSATION_VIEW::APPLY ) )
            return;
        std::optional<PCB_CAPTURE> now;
        try { now = m_capture( m_command ); } catch( const std::exception& ) {}
        auto edit = now && now->refusal.empty() && RequestRecord( *now ) == m_checked->request
                ? m_gate.ApproveEdit( now->revision ) : std::nullopt;
        std::function<bool()> widthProof;
        if( edit && std::holds_alternative<WIDTH_CHANGE>( *edit ) )
        {
            if( !m_enabled || !IsEnabled() || !m_routeApply || !m_traceReading || m_traceReading->turn != m_turn || !m_widthShown
                || !m_widthShown() || !m_request->IsEmpty() || !m_thread->IsLatest( m_turn )
                || m_traceReading->hash != std::get<WIDTH_CHANGE>( *edit ).resultHash )
                edit.reset();
            else
                widthProof = [reading = *m_traceReading]{
                    try
                    {
                        CheckedWidthBoards( reading.job, reading.hash, reading.identity );
                        return true;
                    }
                    catch( ... ) { return false; }
                };
        }
        CHECKED_PCB checked = std::move( *m_checked );
        ReleaseProposal();
        m_thread->SetActions( m_turn, 0 );
        if( !edit )
        {
            RestoreDraft();
            m_thread->Reply( m_turn, wxS( "Needs a fresh check" ),
                wxS( "The design changed after this preview. Use Edit request to check it again." ), m_details, CONVERSATION_VIEW::REVISE );
            UpdateComposer();
            return;
        }

        const auto* nominal = std::get_if<PASSIVE_CHANGE>( &*edit );
        if( nominal )
        {
            try
            {
                const std::filesystem::path job( m_job.ToStdString( wxConvUTF8 ) );
                VerifyPassiveEvidence( *nominal, checked, job );
                if( nominal->PairedPower() ) now->pairedProofJob = job;
            }
            catch( ... )
            {
                RestoreDraft();
                m_thread->Reply( m_turn, wxS( "Review the value again" ),
                        wxS( "The files behind this check changed or are unavailable. Nothing was applied." ),
                        m_details, CONVERSATION_VIEW::REVISE );
                UpdateComposer();
                return;
            }
        }
        const auto* move = std::get_if<MOVE>( &*edit );
        const auto* route = std::get_if<ROUTE>( &*edit );
        const auto* width = std::get_if<WIDTH_CHANGE>( &*edit );
        const auto* circuit = std::get_if<INDICATOR>( &*edit );
        const auto* transfer = std::get_if<FOOTPRINT_TRANSFER>( &*edit );
        std::string verifiedBoard;
        const APPLY_RESULT result = move && m_apply ? m_apply( *move, *now, checked )
                : route && m_routeApply ? m_routeApply( *route, *now, checked )
                : width && now->changeWidths ? now->changeWidths( *now, *width, checked, true, widthProof, verifiedBoard )
                : transfer && m_transferApply ? m_transferApply( *now, checked, nlohmann::json::parse( transfer->receipt ), verifiedBoard )
                : ( circuit || nominal ) && m_circuitApply ? m_circuitApply( *edit, *now, checked ) : APPLY_RESULT::REFUSED;
        if( result == APPLY_RESULT::REFUSED )
        {
            m_thread->Reply( m_turn, width ? wxS( "Width change refused" ) : transfer ? wxS( "Footprint change refused" ) :
                             nominal ? wxS( "Value change refused" ) : circuit ? wxS( "Circuit addition refused" ) : route ? wxS( "Copper addition refused" ) : wxS( "Move refused" ),
                    wxS( "KiCad declined the change before commit. Inspect the selection and revise your request." ),
                    m_details, CONVERSATION_VIEW::REVISE );
            return;
        }
        ClearAppliedReadback();
        m_appliedTurn = m_turn;
        m_partialTurn = route && route->combined && route->remainingOpens ? m_turn : 0;
        m_appliedDetails = m_details;
        m_beforeApply = std::move( now );
        if( result == APPLY_RESULT::UNCERTAIN )
        {
            m_enabled = false;
            ReadbackReply( wxS( "Check the editor" ),
                    wxS( "The change could not be confirmed. Inspect the design and the latest edit in KiCad before saving or using Undo." ), false );
            UpdateComposer();
            return;
        }
        try
        {
            auto after = m_capture( nominal ? m_beforeApply->revision.request : circuit ? "Inspect indicator context" : ( route || transfer || width ) ? m_beforeApply->revision.request : "" );
            if( after && after->refusal.empty() && after->revision.document == m_beforeApply->revision.document
                && after->revision.selection == m_beforeApply->revision.selection
                && after->revision.saved == m_beforeApply->revision.saved
                && after->sourceNotices == m_beforeApply->sourceNotices
                 && ( transfer || width ? after->revision.live == verifiedBoard : ( circuit || nominal ) ? after->revision.live == checked.after :
                     route ? after->revision.live != m_beforeApply->revision.live
                             && Sha256Hex( after->revision.live ) == m_beforeApply->appliedRouteDigest
                           : move && after->from == move->to ) )
                m_afterApply = std::move( after->revision.live );
        }
        catch( const std::exception& ) {}
        const double scale = IsSchematic() ? 10000.0 : 1e6;
        const bool preLayout = nominal && !nominal->rangeQuestion.empty() && nominal->pairedBoardHash.empty();
        if( nominal && ( preLayout || !nominal->pairedBoardHash.empty() ) )
            m_beforeApply->appliedValue = *nominal;
        const bool copyLayout = nominal && !preLayout && m_beforeApply->CanCopySheet( m_afterApply );
        m_appliedMessage = ( route && route->combined ? CombinedRouteText( *route, m_beforeApply->revision.request ).applied + wxS( " " ) :
                width ? wxString::FromUTF8( width->AppliedSummary() + " " ) :
                transfer ? wxString( wxS( "The checked footprint changes are on this PCB. " ) ) :
                ( preLayout || ( nominal && nominal->PairedPower() ) ) ? wxString::FromUTF8( nominal->reference + " now reads " + nominal->proposed + ". " ) :
                nominal ? wxString::FromUTF8( nominal->reference + " now reads " + nominal->proposed + ". The PCB needs a separate value review. " ) :
                circuit ? wxS( "The checked indicator is on this sheet. " ) : route ? wxString::Format( wxS( "Added the checked copper to %s. " ), m_target )
                : wxString::Format( wxS( "%s moved to X %s, Y %s mm. " ), m_target,
                Millimetres( move->to[0], scale ), Millimetres( move->to[1], scale ) ) )
                + ( route && route->combined && route->remainingOpens ? wxS( "Save a working copy to keep these changes." ) :
                    preLayout && SupplyBandQuestion( nominal->rangeQuestion ) ?
                        wxS( "Save a project copy to keep this schematic. Undo and Redo stay available here. PCB transfer is separate." ) :
                    preLayout ? wxS( "Save a project copy to keep your settings and continue to PCB. Undo and Redo stay available here." ) :
                    copyLayout && nominal->PairedPower() ?
                        wxS( "Save a project copy to include the matching PCB value. Undo here changes only the sheet." ) :
                    copyLayout ? wxS( "Save a project copy to compare the PCB. Undo and Redo stay available here." ) :
                    nominal ? wxS( "Verify Undo or Redo before saving. Use KiCad Save in this working copy, then reopen the project to compare its PCB." ) :
                    circuit && m_circuitSave ? wxS( "Save a project copy to keep this checked sheet with its original project settings." )
                    : m_save ? wxS( "Save a project copy to keep your changes." )
                           : wxS( "Use KiCad’s Save to keep this working sheet. Show working folder opens its project in Finder." ) );
        if( route && route->combined && route->remainingOpens == 0 && !SelectedAutoRoute( m_command ) )
            m_appliedMessage += wxS( " Choose Outputs… here to check manufacturing files from the routed PCB." );
        if( transfer && !m_afterApply.empty() )
        {
            const nlohmann::json receipt{ { "schema", 1 }, { "job", wxFileName( m_job ).GetFullName().ToStdString() },
                    { "result_sha256", transfer->resultHash }, { "snapshot_sha256", Sha256Hex( m_afterApply ) },
                    { "saved_sha256", nlohmann::json::parse( m_beforeApply->revision.saved ) },
                    { "instance", m_beforeApply->revision.document } };
            if( !Persist( m_job + wxS( "/applied.kicad_pcb" ), m_afterApply )
                || !WriteHandoff( m_session + wxS( "/applied-footprints.json" ), receipt ) )
            {
                m_afterPlacement = 0;
                m_appliedMessage += wxS( " The route checker could not retain this footprint readback." );
            }
            else if( m_afterPlacement == m_turn )
                m_appliedMessage = wxS( "The footprints are in place. Preview remaining routes here, or save a copy to continue later. Copper needs separate approval." );
            else if( m_beforeApply->boardFootprints.value_or( 0 ) && !m_transferMechanics.is_null() )
                m_appliedMessage += wxS( " Check routing support in Auto-route before continuing." );
        }
        if( m_afterApply.empty() )
            ReadbackReply( wxS( "Check the editor" ),
                    wxS( "KiCad committed the change, but its final state could not be read back. Inspect the design before continuing." ), false );
        else
            ReadbackReply( wxS( "Applied in this editor" ), m_appliedMessage, true );
        if( m_moveControls->IsShown() )
        {
            m_moveControls->Hide();
            m_options->SetLabel( wxS( "Move controls…" ) );
        }
        UpdateComposer();
    }

    nlohmann::json CurrentFabrication( CONVERSATION_VIEW::ID turn, const std::string& hash, REVIEW_GATE::TICKET ticket,
                                      wxString* powerNote = nullptr )
    {
        if( IsBeingDeleted() || !m_planVisible || m_pid || m_command != PCB_FABRICATION
            || turn != m_turn || m_fabricationHash != hash || hash.size() != 64 )
            throw std::runtime_error( "The fabrication review expired. Choose Outputs again." );
        auto now = m_capture( PCB_FABRICATION );
        if( now && !now->refusal.empty() )
            throw CAPTURE_REFUSAL( now->refusal );
        if( !now || !m_gate.IsCurrent( ticket, now->revision )
            || RequestRecord( *now ) != m_jobRequest
            || std::filesystem::exists( std::filesystem::symlink_status(
                    std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) ) / "cancel" ) ) )
            throw std::runtime_error( "The board, saved project or selection changed. Choose Outputs to review it again." );
        auto raw = ReadResult( m_job + wxS( "/checked-result.json" ), 2 * 1024 * 1024 );
        if( !DigestMatches( raw, hash ) )
            throw std::runtime_error( "The file review changed. Choose Outputs to generate a fresh review." );
        auto result = nlohmann::json::parse( raw );
        if( result.value( "can_save", false ) )
        {
            wxString pin;
            const bool linked = wxGetEnv( wxS( "COPPERPATH_NATIVE_GAIN_SHA256" ), &pin );
            if( linked != result.at( "members" ).contains( "OperatingLimits.json" )
                || ( linked && ( !m_gainBasis || !DigestMatches(
                     ReadResult( m_session + wxS( "/reviewed-gain.json" ), 4096 ), pin.ToStdString() ) ) ) )
                throw std::runtime_error( "The schematic requirements changed. Reopen the reviewed PCB." );
        }
        if( result.contains( "resistor_power" ) )
        {
            VerifyBoardPower( result );
            if( m_powerComparison ) EarlierPower( m_powerComparison->earlier );
        }
        const auto note = OutputPowerContext( *now );
        if( powerNote ) *powerNote = note;
        return result;
    }

    // A read-only reference survives composing a reply, never an editor change.
    // A new question has its own capture, independent checks and cancellation.
    struct POWER_READING
    {
        std::filesystem::path job;
        std::string hash, question, source;
    };
    struct POWER_COMPARISON
    {
        POWER_READING earlier;
        BOARD_POWER_CHANGE change;
    };

    static wxString EarlierPower( const POWER_READING& earlier )
    {
        const auto answer = PinnedPadReceipt( earlier.job, earlier.hash, 2 * 1024 * 1024 );
        CheckPowerReading( answer, earlier.question );
        VerifyPadReports( earlier.job / "native", answer );
        return wxString::FromUTF8( answer.at( "summary" ).get<std::string>() );
    }

    void VerifyBoardPower( const nlohmann::json& result )
    {
        const auto job = std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) );
        if( std::filesystem::symlink_status( job / "cancel" ).type() != std::filesystem::file_type::not_found )
            throw std::runtime_error( "Power comparison cancelled." );
        CheckPowerReading( result, BoardPowerQuestion( m_displayRequest.ToStdString( wxConvUTF8 ) ) );
        VerifyPadReports( job / "native", result );
    }

    // A file review can reference one earlier result locally. Keep that
    // reference out of the fabrication request, the package and its manifest.
    wxString OutputPowerContext( const PCB_CAPTURE& board, wxString* details = nullptr ) const
    {
        if( !m_outputPower ) return {};
        try
        {
            if( m_outputPower->source == IndicatorSourceHash( board ) )
            {
                const auto summary = EarlierPower( *m_outputPower );
                const auto note = OutputPowerNote( summary );
                if( details ) *details += wxS( "\n\nLast power check on this PCB · editor only\n" ) + summary;
                return note;
            }
        }
        catch( const std::exception& ) {}
        throw CAPTURE_REFUSAL( "The power check changed. Recheck the full power question, then choose Outputs. "
                               "For files alone, choose Outputs again." );
    }

    POWER_READING CurrentPowerReading()
    {
        const auto last = BoardPowerQuestion( m_displayRequest.ToStdString( wxConvUTF8 ) );
        if( !m_powerReading || m_changedDocument || m_jobTurn != m_turn || m_command != PCB_FABRICATION
            || last != m_powerReading->question || m_job.ToStdString( wxConvUTF8 ) != m_powerReading->job )
            throw std::runtime_error( "No current power check" );
        auto now = m_capture( PCB_FABRICATION );
        if( !now || !now->refusal.empty() || !m_powerReading
            || IndicatorSourceHash( *now ) != m_powerReading->source || RequestRecord( *now ) != m_jobRequest )
            throw std::runtime_error( "The earlier board has changed" );
        EarlierPower( *m_powerReading );
        return *m_powerReading;
    }

    bool ReviseBoardPower( const std::string& message )
    {
        if( IsSchematic() || !m_turn || m_trackEffectTurn != m_turn || !m_thread->IsLatest( m_turn ) )
            return false;
        const auto last = BoardPowerQuestion( m_displayRequest.ToStdString( wxConvUTF8 ) );
        if( last.empty() ) return false;
        const auto change = ChangeBoardPower( last, message );
        if( !change )
        {
            const auto words = LocalRequestPhrase( message );
            if( !words.starts_with( "what about " ) && !words.starts_with( "how about " )
                && !words.starts_with( "and for " ) && !words.starts_with( "keep each " )
                && !words.starts_with( "check at " ) && !words.starts_with( "what if the supply is " )
                && !words.starts_with( "compare tracks at " ) && !words.starts_with( "compare the tracks at " )
                && !words.starts_with( "set the per-resistor " ) && !words.starts_with( "set per-resistor " )
                && !words.starts_with( "below " ) && !DifferenceChange( message ) )
                return false;
            ShowEntryNotice( wxS( "Change one assumption. Give a different positive voltage in V, a limit in mW each, "
                                  "or the open board’s track resistance in microohms/sq." ) );
            return true;
        }
        try
        {
            CurrentPowerReading();
        }
        catch( const std::exception& )
        {
            m_powerReading.reset();
            ShowEntryNotice( wxS( "The earlier power check no longer matches. Clear this reply, choose Edit request "
                                  "and check the full question again." ) );
            return true;
        }
        Begin( {}, nullptr, m_powerReading->source, PCB_FABRICATION, nullptr, false, true, {}, change->draft,
               POWER_COMPARISON{ *m_powerReading, *change } );
        return true;
    }

    void ShowBoardPower( const nlohmann::json& result, const wxString& heading )
    {
        const auto& targets = result.at( "locations" );
        CONVERSATION_VIEW::ACTION_MASK actions = CONVERSATION_VIEW::REVISE | CONVERSATION_VIEW::DISCARD;
        if( m_planVisible ) actions |= CONVERSATION_VIEW::LOCATE_FINDING;
        wxString message = m_trackAnswer;
        if( m_powerReading && !m_powerComparison )
            message += wxS( "\nAsk “What about … V?” to compare another voltage." );
        m_thread->Reply( m_turn, heading, message, m_details, actions );
        m_thread->SetCloseReading( m_turn, wxS( "Close" ) );
        if( m_planVisible )
            m_thread->SetFindingTarget( m_turn, ReadFabricationLocation( targets.at( m_findingIndex ), false ).target );
        UpdateComposer();
    }

    bool CanSelectGapPad() const
    {
        // The ordinary Auto-route control exists only in a routing-enabled PCB session.
        return m_findGapStart && m_enabled && m_finish && m_finish->IsEnabled();
    }

    std::string SuggestedComparison( const nlohmann::json& result ) const
    {
        if( !result.contains( "comparison_draft" ) || m_gainReading.is_null()
            || result.value( "can_save", true ) || !result.at( "members" ).empty()
            || result.value( "track_effects", "" ) != "checked" )
            return {};
        const auto& draft = result.at( "comparison_draft" );
        if( !draft.is_object() || draft.size() != 3 ) return {};
        if( m_limitTurn == m_turn )
        {
            // A local shortlist may prefill a value comparison only. Bind the
            // child to the original measurement, not to a listing or a part ID.
            if( m_partTrialTurn != m_turn || !result.value( "listing_check", false )
                || result.contains( "sheet_draft" ) || draft.at( "unit" ) != "nF"
                || result.at( "fitted_parts" ).size() != 1
                || result.at( "fitted_parts" ).at( 0 ).at( "component" ).at( "reference" ) != draft.at( "reference" )
                || nlohmann::json::parse( m_jobRequest ).at( "context" ).at( "track_effects" ).at( "reading" ) != m_gainReading )
                return {};
        }
        else if( !result.contains( "ideal_network" ) || m_gainReading.at( "sha256" ) != m_fabricationHash
                 || m_gainReading.at( "job" ) != m_job.AfterLast( '/' ).ToStdString() )
            return {};
        return TrackComparisonDraft( draft.at( "reference" ).get<std::string>(),
                                     draft.at( "number" ).get<std::string>(),
                                     draft.at( "unit" ).get<std::string>() );
    }

    void EditListing( CONVERSATION_VIEW::ID turn )
    {
        if( !m_request->IsEmpty() )
        {
            ShowEntryNotice( wxS( "Your new draft is still here. Send or clear it before editing the listing." ) );
            FocusComposer();
            return;
        }
        try
        {
            const auto result = CurrentFabrication( turn, m_fabricationHash, m_ticket );
            const auto draft = INSPECTION_DRAFT::ListingQuestion( turn, m_displayRequest, result );
            const auto request = nlohmann::json::parse( m_jobRequest );
            const auto& effects = request.at( "context" ).at( "track_effects" );
            if( !draft.Matches( turn ) || m_gainReading.is_null() || effects.at( "reading" ) != m_gainReading
                || effects.at( "question" ).at( "test_value" ) != draft.text.ToStdString( wxConvUTF8 ) )
                throw std::runtime_error( "Listing expired" );
            m_request->ChangeValue( draft.text );
            UpdateComposer();
            FocusComposer();
            int end = wxNOT_FOUND;
            if( result.at( "listing_question" ) == "A" )
            {
                end = draft.text.Find( wxS( "; or " ) );
                if( end == wxNOT_FOUND ) end = draft.text.Find( wxS( "; vs " ) );
            }
            if( end == wxNOT_FOUND ) m_request->SetInsertionPointEnd();
            else m_request->SetInsertionPoint( end );
            ShowEntryNotice( wxS( "Add the missing detail and send for a fresh check. No parts will change." ) );
        }
        catch( const std::exception& )
        {
            Invalidate( wxS( "The listing review expired. Check this revision again." ), false );
        }
    }

    void DraftComparison( CONVERSATION_VIEW::ID turn )
    {
        if( !m_request->IsEmpty() )
        {
            ShowEntryNotice( wxS( "Send or clear your draft before comparing the suggestion." ) );
            FocusComposer();
            return;
        }
        try
        {
            const auto text = SuggestedComparison( CurrentFabrication( turn, m_fabricationHash, m_ticket ) );
            if( text.empty() ) throw std::runtime_error( "Invalid comparison" );
            // Leave Send to the user. It captures again and checks the linked measurement.
            m_request->ChangeValue( wxString::FromUTF8( text ) );
            UpdateComposer();
            ShowEntryNotice( m_limitTurn == m_turn
                ? wxS( "Value only. Send to recheck. No supplier part will be selected." )
                : wxS( "Adjust the value or send to compare. No parts will change." ) );
            FocusComposer();
        }
        catch( const std::exception& )
        {
            Invalidate( wxS( "This comparison expired. Check the current revision again." ), false );
        }
    }

    void SwitchToPart( CONVERSATION_VIEW::ID turn )
    {
        wxWeakRef<PCB_MOVE_REVIEW> alive( this );
        try
        {
            const auto hash = m_fabricationHash;
            const auto gate = m_ticket;
            const auto close = m_cleanSwitch;
            auto draft = [&]() {
                if( !m_request->IsEmpty() )
                    throw CAPTURE_REFUSAL( "Keep your message before switching. Send it or clear the draft first." );
                if( !close || !close( false ) || m_padHandoffTurn || m_changedDocument )
                    throw CAPTURE_REFUSAL( "Keep this PCB open to preserve its edits and Undo history. Save a copy and compare the target there." );
                return CurrentFabrication( turn, hash, gate ).at( "sheet_draft" ).at( "message" ).get<std::string>();
            };
            const auto message = draft();
            if( !IsPassiveChange( message ) ) throw CAPTURE_REFUSAL( "Review this value directly on the schematic." );
            wxMessageDialog confirm( this, wxString::FromUTF8( message ) +
                    wxS( "\n\nClose this unchanged PCB and open a working copy of its saved schematic? "
                         "You can edit the draft before sending. Neither design will change." ),
                    wxS( "Review on the schematic" ), wxYES_NO | wxNO_DEFAULT | wxICON_QUESTION );
            confirm.SetYesNoLabels( wxS( "Switch to schematic" ), wxS( "Stay on PCB" ) );
            if( confirm.ShowModal() != wxID_YES || !alive || IsBeingDeleted() ) return;
            if( draft() != message ) throw CAPTURE_REFUSAL( "Check the part again. The target changed." );
            // The receiving supervisor recovers the value and symbol from its own
            // checked worker. No command or design authority is in this ticket.
            const nlohmann::json packet{ { "job", wxFileName( m_job ).GetFullName().ToStdString() },
                                         { "sha256", hash }, { "history", m_thread->History() } };
            const wxString marker = m_session + wxS( "/open-part-sheet" );
            const auto pin = Sha256Hex( packet.dump() );
            if( packet.at( "history" ).size() > 64 || packet.at( "history" ).dump().size() > 180 * 1024
                || wxFileExists( marker ) || !WriteHandoff( m_session + wxS( "/part-switch.json" ), packet ) )
                throw CAPTURE_REFUSAL( "The conversation could not be carried safely. Keep this PCB open." );
            if( !close( true ) )
                throw CAPTURE_REFUSAL( "KiCad kept the board open. Finish the current operation before switching." );
            // Only the native frame may authorize a clean close. A veto leaves no launch marker.
            if( !Persist( marker, pin ) )
                wxLogError( wxS( "Could not carry the draft. Open the saved schematic in Copperpath." ) );
        }
        catch( const CAPTURE_REFUSAL& error )
        {
            if( alive ) ShowEntryNotice( wxString::FromUTF8( error.what() ) );
        }
        catch( const std::exception& )
        {
            if( alive ) Invalidate( wxS( "This target is out of date. Check the tracks again on the current board." ), false );
        }
    }

    void ShowTrackReading( const nlohmann::json& result, const wxString& title,
                           const wxString& note, const wxString& close, bool showingPart = false )
    {
        using VIEW = CONVERSATION_VIEW;
        VIEW::ACTION_MASK actions = VIEW::LOCATE_FINDING | VIEW::DISCARD;
        if( m_offerToleranceStudy ) actions |= VIEW::TRY_TOLERANCES;
        wxString next;
        if( result.contains( "fitted_parts" ) )
        {
            const auto& parts = result.at( "fitted_parts" );
            if( m_limitTurn != m_turn || !parts.is_array() || parts.empty() || parts.size() > 8 )
                throw std::runtime_error( "Review this combination again." );
            for( const auto& part : parts )
            {
                if( !part.contains( "component" ) || ReadFabricationLocation( part, false ).target.empty() )
                    throw std::runtime_error( "The part is no longer identified." );
            }
            const auto& part = parts.at( m_findingIndex % parts.size() );
            next = wxString::FromUTF8( part.at( "component" ).at( "reference" ).get<std::string>() );
            if( !showingPart || parts.size() > 1 ) actions |= VIEW::SHOW_MODEL_PART;
        }
        const bool canPin = result.value( "can_pin_layout", false ) && !m_gainBasis
                            && m_limitTurn != m_turn && !m_gainReading.is_null();
        if( canPin ) actions |= VIEW::PIN_LAYOUT;
        if( !SuggestedComparison( result ).empty() ) actions |= VIEW::DRAFT_COMPARISON;
        if( m_partTrialTurn == m_turn && !m_gainReading.is_null() )
        {
            const auto listing = INSPECTION_DRAFT::ListingQuestion( m_turn, m_displayRequest, result );
            if( listing.Matches( m_turn ) )
            {
                // Typing a different draft retires the preview. The ordinary
                // question editor must still know this was a text-only reply.
                // Otherwise generic preview recovery clears the live reading
                // even when just refusing to overwrite a newer draft.
                m_inspectionDraft = listing;
                actions |= VIEW::REVISE;
            }
        }
        if( result.value( "can_find_fit", false ) && m_fitReading.Available() ) actions |= VIEW::FIND_FIT;
        if( m_cleanSwitch && !m_padHandoffTurn && m_partTrialTurn == m_turn && result.contains( "sheet_draft" ) )
            actions |= VIEW::DRAFT_ON_SHEET;
        // Keep the finding in view while framing a part or the return path.
        const bool table = result.contains( "comparison" );
        m_thread->Reply( m_turn, title, table ? m_trackAnswer : note + m_trackAnswer,
                         table ? note + m_details : m_details, actions );
        if( actions & VIEW::DRAFT_COMPARISON )
            m_thread->SetActionTip( m_turn, VIEW::DRAFT_COMPARISON,
                    wxS( "Review or adjust a local comparison before sending. No changes to the board." ) );
        if( actions & VIEW::FIND_FIT )
            m_thread->SetActionTip( m_turn, VIEW::FIND_FIT,
                    wxS( "Check one target value against the same requirements. No design changes." ) );
        if( actions & VIEW::DRAFT_ON_SHEET )
            m_thread->SetActionTip( m_turn, VIEW::DRAFT_ON_SHEET,
                    wxS( "Switch from an unchanged PCB to review the target in an editable schematic draft." ) );
        if( canPin )
            m_thread->SetActionTip( m_turn, VIEW::PIN_LAYOUT,
                    wxS( "Set this project's local comparison reference. Replaces the earlier pin. No CAD edits." ) );
        if( m_partTrialTurn == m_turn || result.contains( "reference_snapshot" ) )
            m_thread->SetComparison( m_turn, result.at( "comparison" ), result.value( "listing_check", false ) );
        if( m_offerToleranceStudy )
            m_thread->SetActionTip( m_turn, VIEW::TRY_TOLERANCES,
                    wxS( "Test a narrower range for one part at a time. No changes to the design." ) );
        m_thread->SetFindingTarget( m_turn, wxS( "return path" ) );
        if( !next.empty() )
            m_thread->SetFindingTarget( m_turn, next, VIEW::SHOW_MODEL_PART, m_findingIndex > 0 );
        m_thread->SetCloseReading( m_turn, close );
    }

    void LocateFinding( CONVERSATION_VIEW::ID turn, bool modelPart = false )
    {
        try
        {
            wxString powerNote;
            const auto result = CurrentFabrication( turn, m_fabricationHash, m_ticket, &powerNote );
            const auto& list = result.at( "locations" );
            const bool ready = result.at( "can_save" ).get<bool>();
            if( !m_focusFinding || !list.is_array() || list.empty() )
                throw std::runtime_error( "This review has no PCB positions to show." );
            const size_t index = m_findingIndex % list.size();
            const auto& finding = list.at( index );
            if( m_trackEffectTurn == turn )
            {
                if( result.contains( "resistor_power" ) )
                {
                    auto part = ReadFabricationLocation( finding, false );
                    part.showNeighbours = true;
                    if( modelPart || !m_focusFinding( part ) )
                        throw std::runtime_error( "Could not show the limiting resistor on the current PCB." );
                    m_findingIndex = ( index + 1 ) % list.size();
                    ShowBoardPower( result, wxS( "Showing " ) + part.target );
                    return;
                }
                if( ready || list.size() != 1 || !result.at( "members" ).empty()
                    || finding.size() != 3 || result.at( "track_effects" ) != "checked" )
                    throw std::runtime_error( "Review the return path again on this board." );
                if( modelPart )
                {
                    const auto& parts = result.at( "fitted_parts" );
                    if( parts.empty() || parts.size() > 8 || turn != m_limitTurn )
                        throw std::runtime_error( "Review the modelled parts again." );
                    const auto& record = parts.at( m_findingIndex % parts.size() );
                    auto part = ReadFabricationLocation( record, false );
                    part.showNeighbours = true;
                    if( !record.contains( "component" ) || !m_focusFinding( part ) )
                        throw std::runtime_error( "Could not highlight this part on the current board." );
                    m_findingIndex = ( m_findingIndex + 1 ) % parts.size();
                    ShowTrackReading( result, part.label, m_partTrialTurn == turn
                                      ? wxS( "Fitted part highlighted. No design changes.\n" )
                                      : m_toleranceTurn == turn
                                      ? wxS( "One option, with the other parts unchanged.\n" )
                                      : wxS( "One part of the failing combination. No edits.\n" ),
                                      wxS( "Hide" ), true );
                    UpdateComposer();
                    return;
                }
                const auto frame = ReadFabricationLocation( finding, true );
                if( frame.path.empty() || !m_focusFinding( frame ) )
                    throw std::runtime_error( "Could not highlight the return path on the open board." );
                // Keep the preview alive. Invalidation, dismissal and view changes
                // must remove the overlay. No Apply or Save action is available.
                ShowTrackReading( result, wxS( "Return path highlighted" ), frame.label + wxS( "\n" ),
                                  wxS( "Hide path" ) );
                m_thread->RemoveAction( turn, CONVERSATION_VIEW::LOCATE_FINDING );
                UpdateComposer();
                return;
            }
            const auto location = ReadFabricationLocation( finding, ready );
            if( !location.path.empty() || !m_focusFinding( location ) )
                throw std::runtime_error( "Copperpath could not frame this finding on the current board." );
            m_findingIndex = ( index + 1 ) % list.size();
            m_displayedFinding = index;
            m_displayedGapStart.reset();
            unsigned actions = CONVERSATION_VIEW::LOCATE_FINDING;
            if( ready )
            {
                actions |= CONVERSATION_VIEW::SAVE_OUTPUTS | CONVERSATION_VIEW::DISCARD;
                if( m_selectFindingReference && finding.contains( "reference_text" ) )
                    actions |= CONVERSATION_VIEW::SELECT_FINDING_REFERENCE;
            }
            else
            {
                actions |= CONVERSATION_VIEW::CHECK_CURRENT_PCB;
                if( CanSelectGapPad() ) m_displayedGapStart = CheckedGapStart( location, m_findGapStart, std::nullopt );
                if( m_displayedGapStart ) actions |= CONVERSATION_VIEW::SELECT_GAP_PAD;
            }
            const auto heading = ready ? wxString::Format( wxS( "PCB finding %zu of %zu" ), index + 1, list.size() ) :
                    location.target + wxString::Format( ( finding.contains( "pad_pair" ) || finding.contains( "track_gap" ) ) ? wxS( " · PCB location %zu of %zu" )
                            : wxS( " · %zu of %zu" ), index + 1, list.size() );
            const auto guidance = finding.contains( "track_gap" ) ? location.label
                    + wxS( "\nThe view includes the whole reported track. Inspect where it should connect before routing." )
                    : location.label;
            m_thread->Reply( turn, heading, powerNote + guidance, m_details, actions );
            if( ready )
                m_thread->SetActionTip( turn, CONVERSATION_VIEW::LOCATE_FINDING, wxS( "Frame the next recorded PCB finding" ) );
            else
                m_thread->SetFindingTarget( turn, ReadFabricationLocation( list.at( m_findingIndex ), false ).target,
                                            CONVERSATION_VIEW::LOCATE_FINDING, list.size() > 1 );
            if( m_displayedGapStart )
                m_thread->SetFindingTarget( turn, wxString::FromUTF8( ReportedPadName( location.padPair->pads.at( *m_displayedGapStart ) ) ),
                                            CONVERSATION_VIEW::SELECT_GAP_PAD );
            if( actions & CONVERSATION_VIEW::SELECT_FINDING_REFERENCE )
                m_thread->SetActionTip( turn, CONVERSATION_VIEW::SELECT_FINDING_REFERENCE,
                        wxS( "Select this marking on the canvas to inspect its KiCad properties" ) );
            UpdateComposer();
        }
        catch( const std::exception& error )
        {
            ReleaseProposal();
            if( turn == m_trackEffectTurn && !BoardPowerQuestion( m_displayRequest.ToStdString( wxConvUTF8 ) ).empty() )
            {
                m_powerReading.reset();
                m_powerComparison.reset();
                m_thread->Reply( turn, wxS( "Check the current board" ),
                                 wxS( "The board or its reports could not be matched. Edit and send the power question again." ),
                                 {}, CONVERSATION_VIEW::REVISE );
                UpdateComposer();
                return;
            }
            m_thread->Reply( turn, wxS( "Review the current board" ), wxString::FromUTF8( error.what() ), m_details,
                             turn == m_heldFabricationTurn ? CONVERSATION_VIEW::CHECK_CURRENT_PCB : 0u );
            UpdateComposer();
        }
    }

    void SelectGapPad( CONVERSATION_VIEW::ID turn )
    {
        try
        {
            const auto result = CurrentFabrication( turn, m_fabricationHash, m_ticket );
            if( !CanSelectGapPad() || !m_displayedFinding || !m_displayedGapStart || result.at( "can_save" ).get<bool>()
                || !result.at( "members" ).is_object() || !result.at( "members" ).empty() )
                throw std::runtime_error( "Choose Outputs and show a current pad-to-pad gap first." );
            const auto location = ReadFabricationLocation( result.at( "locations" ).at( *m_displayedFinding ), false );
            const size_t expected = *m_displayedGapStart;
            if( !location.padPair || expected >= location.padPair->pads.size() )
                throw std::runtime_error( "The displayed gap no longer identifies its start pad. Choose Outputs again." );
            // Changing layer or selection can call back into the pane immediately.
            ReleaseProposal();
            m_thread->SetActions( turn, 0 );
            if( !CheckedGapStart( location, m_findGapStart, expected ) )
                throw std::runtime_error( "KiCad could not confirm the displayed start pad on F.Cu. Choose Outputs to review the current gap." );
            const auto& pair = *location.padPair;
            const auto name = wxString::FromUTF8( ReportedPadName( pair.pads[expected] ) );
            const auto other = wxString::FromUTF8( ReportedPadName( pair.pads[1 - expected] ) );
            m_thread->Reply( turn, name + wxS( " selected on F.Cu" ),
                    wxS( "The " ) + wxString::FromUTF8( pair.net ) + wxS( " gap runs to " ) + other
                    + wxS( ". Choose Auto-route…, then “One gap on the selected net” to preview a route." ), m_details );
        }
        catch( const std::exception& error )
        {
            ReleaseProposal();
            m_thread->Reply( turn, wxS( "Review the current board" ), wxString::FromUTF8( error.what() ), m_details,
                             CONVERSATION_VIEW::CHECK_CURRENT_PCB );
        }
        UpdateComposer();
    }

    void SelectFindingReference( CONVERSATION_VIEW::ID turn )
    {
        try
        {
            const auto result = CurrentFabrication( turn, m_fabricationHash, m_ticket );
            if( !m_displayedFinding || !m_selectFindingReference || !result.value( "can_save", false ) )
                throw std::runtime_error( "Choose Outputs and show a current PCB finding first." );
            const auto& text = result.at( "locations" ).at( *m_displayedFinding ).at( "reference_text" );
            const auto field = text.at( "field" ).get<std::string>();
            const auto parent = text.at( "footprint" ).get<std::string>();
            const auto reference = wxString::FromUTF8( text.at( "reference" ).get<std::string>() );
            // Native selection can deliver an immediate change event. Retire publication before changing it.
            ReleaseProposal();
            if( !m_selectFindingReference( field, parent ) )
                throw std::runtime_error( "KiCad could not select this marking. Check its layer and locks, then choose Outputs again." );
            m_markingRequest.clear();
            if( m_pcbLabel )
            {
                try
                {
                    const auto selected = m_capture( PCB_MARKING_REPAIR );
                    if( selected && selected->refusal.empty() && selected->revision.selection == field )
                        m_markingRequest = RequestRecord( *selected );
                }
                catch( const std::exception& ) {} // The exact native selection remains available in Properties.
            }
            m_thread->Reply( turn, reference + wxS( " reference selected" ),
                    m_markingRequest.empty() ? wxS( "Press E on the canvas to inspect this marking in KiCad Properties." )
                    : wxS( "Preview a checked position, or press E on the canvas to edit the marking in KiCad Properties." ),
                    m_details, m_markingRequest.empty() ? 0 : CONVERSATION_VIEW::PREVIEW_MARKING );
        }
        catch( const std::exception& error )
        {
            ReleaseProposal();
            m_thread->Reply( turn, wxS( "Review the current board" ), wxString::FromUTF8( error.what() ), m_details );
        }
        UpdateComposer();
    }

    void SaveSurfaceCopy( CONVERSATION_VIEW::ID turn )
    {
        namespace fs = std::filesystem;
        wxWeakRef<PCB_MOVE_REVIEW> alive( this );
        const auto ticket = m_ticket;
        const auto job = fs::path( m_job.ToStdString( wxConvUTF8 ) );
        const auto current = [&]() -> std::optional<PCB_CAPTURE>{
            if( !alive || IsBeingDeleted() || m_pid || !m_planVisible || !m_checked || turn != m_turn
                || ticket != m_ticket || m_command != PCB_AUTO_ROUTE_OUTER
                || !m_thread->HasAction( turn, CONVERSATION_VIEW::SAVE_ROUTE_COPY ) ) return {};
            const auto now = m_capture( m_command );
            if( !now || !now->refusal.empty() || !now->saveSurface || RequestRecord( *now ) != m_checked->request
                || !m_gate.SurfaceForCopy( ticket, now->revision ) ) return {};
            if( fs::symlink_status( job / "cancel" ).type() != fs::file_type::not_found ) return {};
            return now;
        };
        try
        {
            if( !current() ) throw std::runtime_error( "expired" );
            const fs::path source = nlohmann::json::parse( m_checked->request ).at( "context" ).at( "document" ).get<std::string>();
            wxDirDialog choose( this, wxString::FromUTF8( "Save routed project in a new " + source.stem().string() + " folder inside…" ),
                                wxEmptyString, wxDD_DEFAULT_STYLE | wxDD_DIR_MUST_EXIST );
            const int decision = choose.ShowModal();
            const auto now = current();
            if( !now ) throw std::runtime_error( "expired" );
            if( decision != wxID_OK ) return;
            const auto route = m_gate.SurfaceForCopy( ticket, now->revision );
            const auto parent = fs::path( choose.GetPath().ToStdString( wxConvUTF8 ) );
            const auto path = wxString::FromUTF8( ( parent / source.filename() ).string() );
            if( !route ) throw std::runtime_error( "expired" );
            // Own these bytes across the modal saved-project dialog.
            const auto checked = *m_checked;
            const bool saved = now->saveSurface( path, *route, checked, [&]{
                const auto fresh = current();
                if( !fresh ) return false;
                VerifySurfaceEvidence( job, m_runtime.ToStdString( wxConvUTF8 ), *fresh, checked );
                return true;
            } );
            if( !alive || IsBeingDeleted() || turn != m_turn || ticket != m_ticket ) return;
            if( !saved )
            {
                const auto fresh = current();
                if( !fresh ) throw std::runtime_error( "expired" );
                VerifySurfaceEvidence( job, m_runtime.ToStdString( wxConvUTF8 ), *fresh, checked );
                return; // Existing destination or other explained save error. Keep the current preview.
            }
            ReleaseProposal();
            m_thread->Reply( turn, wxS( "Routed copy saved" ),
                    wxS( "The reviewed tracks are in " ) + wxString::FromUTF8( ( parent / source.stem() ).string() )
                    + wxS( ". This board is unchanged." ), m_details );
            UpdateComposer();
        }
        catch( const std::exception& )
        {
            if( alive && !IsBeingDeleted() && turn == m_turn && ticket == m_ticket )
                Retire( wxS( "Route needs a fresh check" ),
                        wxS( "The board, request or checks changed. Inspect the design and run Auto-route again." ), true );
        }
    }

    void SaveFabrication( CONVERSATION_VIEW::ID turn )
    {
        using namespace PROJECT_COPY;
        const auto hash = m_fabricationHash;
        const auto ticket = m_ticket;
        const auto job = fs::path( m_job.ToStdString( wxConvUTF8 ) );
        wxWeakRef<PCB_MOVE_REVIEW> alive( this );
        wxString reviewFailure, powerNote;
        const auto current = [&, this]{
            // Publish can add a retained staging path when it rethrows a verification failure.
            // Preserve the source of that failure as well as the complete resulting message.
            try
            {
                if( !alive ) throw std::runtime_error( "The fabrication review expired. Choose Outputs again." );
                auto result = CurrentFabrication( turn, hash, ticket, &powerNote );
                Require( result.value( "can_save", false ) && result.at( "members" ).is_object()
                         && !result.at( "members" ).empty() && result.at( "members" ).size() <= 64,
                         "The checked fabrication files are unavailable. Review the board again." );
                return result;
            }
            catch( const CAPTURE_REFUSAL& )
            {
                reviewFailure = wxS( "Review the source project" );
                throw;
            }
            catch( const std::exception& )
            {
                reviewFailure = wxS( "Refresh the fabrication review" );
                throw;
            }
        };
        try
        {
            auto receipt = current();
            const fs::path source = nlohmann::json::parse( m_jobRequest ).at( "context" ).at( "document" ).get<std::string>();
            const auto name = source.stem().string() + "-fabrication";
            wxDirDialog choose( this, wxString::FromUTF8( "Choose a folder for " + name ),
                                wxEmptyString, wxDD_DEFAULT_STYLE | wxDD_DIR_MUST_EXIST );
            if( choose.ShowModal() != wxID_OK || !alive ) return;
            receipt = current();
            fs::path parent( choose.GetPath().ToStdString( wxConvUTF8 ) );
            Require( parent.is_absolute() && fs::canonical( parent ) == parent
                     && !Within( parent, source.parent_path() ) && !Within( parent, job.parent_path().parent_path().parent_path().parent_path() ),
                     "Choose another folder outside the project and Copperpath’s private working folders." );
            const auto& members = receipt.at( "members" );
            const auto folder = job / "reviewed-files";
            Require( fs::canonical( folder ) == folder, "The reviewed file location changed." );
            FD dir( open( folder.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
            FILES files;
            size_t total = 0;
            const auto checkFiles = [&]{
                struct stat opened{}, named{};
                Require( fstat( dir.fd, &opened ) == 0 && lstat( folder.c_str(), &named ) == 0
                         && S_ISDIR( named.st_mode ) && SameEntry( opened, named ),
                         "The reviewed file folder changed. Generate a fresh preview." );
                auto names = Names( dir.fd );
                Require( names.size() == members.size(), "The reviewed file set changed. Generate a fresh preview." );
                for( const auto& member : names )
                {
                    Require( members.contains( member ), "An unexpected file appeared in the review." );
                    auto bytes = Read( dir.fd, member );
                    Require( DigestMatches( bytes, members.at( member ).get<std::string>() ),
                             "A reviewed fabrication file changed. Choose Outputs for a fresh review." );
                    if( !files.count( member ) )
                    {
                        total += bytes.size();
                        Require( total <= 8 * 1024 * 1024, "This fabrication folder exceeds the supported size." );
                        files.emplace( member, std::move( bytes ) );
                    }
                }
            };
            Require( dir.fd >= 0, "The reviewed file folder is unavailable." );
            checkFiles();
            const auto dest = parent / name;
            FABRICATION_VIEWER::PACKAGE saved;
            Publish( dest, files, [&]( int stage ){
                current();
                checkFiles();
                saved = FABRICATION_VIEWER::Pin( dest, stage, folder, dir.fd, members, files );
            } );
            m_savedFabrication = std::move( saved );
            m_savedFabricationTurn = turn;
            ReleaseProposal();
            m_thread->Reply( turn, wxS( "Fabrication files saved" ),
                    powerNote + wxString::FromUTF8( std::to_string( files.size() ) + " checked files in " + dest.filename().string()
                                        + ". Review the plots and drill positions before ordering." ),
                    wxS( "Saved folder\n" ) + wxString::FromUTF8( dest.string() ) + wxS( "\n\n" ) + m_details,
                    CONVERSATION_VIEW::OPEN_GERBVIEW );
            m_thread->SetActionTip( turn, CONVERSATION_VIEW::OPEN_GERBVIEW,
                    wxS( "Check the saved files and open their Gerbers and drills in the bundled viewer" ) );
            UpdateComposer();
        }
        catch( const std::exception& error )
        {
            if( !alive || IsBeingDeleted() ) return;
            ReleaseProposal();
            m_thread->Reply( turn, reviewFailure.empty() ? wxS( "Check the output folder" ) : reviewFailure,
                             wxString::FromUTF8( error.what() ), m_details,
                             reviewFailure.empty() ? CONVERSATION_VIEW::REVISE : 0u );
            UpdateComposer();
        }
    }

    void OpenFabrication( CONVERSATION_VIEW::ID turn )
    {
        if( m_viewerProcess )
        {
            m_thread->Reply( turn, wxS( "GerbView is already open" ),
                    wxS( "Close the current GerbView window to open this saved package." ), m_details,
                    CONVERSATION_VIEW::OPEN_GERBVIEW );
            return;
        }
        try
        {
            auto process = std::make_unique<wxProcess>( this );
            size_t count = 0;
            auto pid = FABRICATION_VIEWER::Open( *m_savedFabrication, m_runtime.ToStdString( wxConvUTF8 ),
                                                process.get(), count );
            PROJECT_COPY::Require( pid > 0, "GerbView could not start. Reopen the verified Copperpath installation." );
            m_viewerPid = pid;
            m_viewerTurn = turn;
            m_viewerProcess = process.release();
            m_thread->Reply( turn, wxS( "Opening saved fabrication files" ),
                    wxString::Format( wxS( "KiCad Gerber Viewer is opening %zu layers and both drill files from your saved package. Later board edits need a fresh Outputs review." ),
                                      count - 2 ), m_details );
        }
        catch( const std::exception& error )
        {
            m_thread->Reply( turn, wxS( "GerbView could not open this package" ), wxString::FromUTF8( error.what() ), m_details );
        }
    }

    void ShowEntryNotice( const wxString& text, bool routeScope = false )
    {
        m_routeScopeNotice = routeScope;
        m_notice->SetLabelText( text );
        m_notice->Wrap( FromDIP( 235 ) );
        m_notice->Show();
        Layout();
    }

    void CheckPullups( const wxString& draft, bool adjust = false, const std::string& load = {},
                       bool fromGroup = false )
    {
        if( m_layoutOnly )
        {
            ShowEntryNotice( wxS( "Open Inspect copper snapshot with the saved project and schematic to check pull-ups." ) );
            return;
        }
        if( !m_hasRouteSelection || m_planVisible || m_projectFootprints )
        {
            ShowEntryNotice( wxS( "Finish the current review and select a pad on the signal. For a library project, use Inspect copper snapshot." ) );
            return;
        }
        nlohmann::json identity;
        try
        {
            const auto selected = m_capture( PCB_NET_INSPECTION );
            if( !selected || !selected->refusal.empty() ) throw std::runtime_error( "selection" );
            identity = AssistantIdentity( selected->revision, "pcb.net.inspect", selected->reference );
        }
        catch( const std::exception& )
        {
            ShowEntryNotice( wxS( "Select one pad or straight track on the signal to check." ) );
            return;
        }

        const bool suggest = fromGroup || ( !adjust && m_pullups && m_pullups->suggested
                                             && m_pullups->turn == m_turn );
        if( ( adjust || suggest ) && ( !m_pullups || !( suggest ? m_pullups->suggested : m_pullups->answered )
                    || !m_thread->IsLatest( m_turn ) || !m_pullups->Matches( m_turn, identity ) ) )
        {
            ShowEntryNotice( wxS( "The board or selection changed. Select the signal and choose Net details again." ) );
            return;
        }
        wxDialog dialog( this, wxID_ANY, wxS( "Check pull-ups" ) );
        const int gap = dialog.FromDIP( 10 );
        auto* column = new wxBoxSizer( wxVERTICAL );
        auto* title = new wxStaticText( &dialog, wxID_ANY, wxS( "Signal: " )
                + wxString::FromUTF8( identity.at( "reference" ).get<std::string>() ), wxDefaultPosition,
                wxDefaultSize, wxST_NO_AUTORESIZE | wxST_ELLIPSIZE_END );
        title->SetMinSize( dialog.FromDIP( wxSize( 360, -1 ) ) );
        title->SetFont( dialog.GetFont().Bold() );
        column->Add( title, 0, wxEXPAND | wxALL, gap );
        auto* hint = new wxStaticText( &dialog, wxID_ANY, suggest
                ? wxS( "The board suggests these parts. Confirm they are fitted to a pull-up rail. Use the weakest driver’s guaranteed limits. This check changes nothing." )
                : wxS( "Name the fitted resistors to one rail. Use the weakest driver’s guaranteed low level and sink current. This local estimate changes nothing." ) );
        hint->Wrap( dialog.FromDIP( 360 ) );
        column->Add( hint, 0, wxEXPAND | wxLEFT | wxRIGHT, gap );
        auto* grid = new wxFlexGridSizer( 2, gap, gap );
        grid->AddGrowableCol( 1 );
        auto input = [&]( const wxString& name ){
            auto* field = new wxTextCtrl( &dialog, wxID_ANY );
            field->SetName( name );
            grid->Add( new wxStaticText( &dialog, wxID_ANY, name ), 0, wxALIGN_CENTER_VERTICAL );
            grid->Add( field, 1, wxEXPAND );
            return field;
        };
        auto* refs = input( wxS( "Resistors" ) );
        refs->SetHint( wxS( "e.g. R1 R2" ) );
        std::array<wxTextCtrl*, 6> fields{
            input( wxS( "Total load (pF)" ) ), input( wxS( "Max rise, 30–70% (ns)" ) ),
            input( wxS( "Pull-up rail (V)" ) ), input( wxS( "Max low level (V)" ) ),
            input( wxS( "Sink capability (mA)" ) ), input( wxS( "Resistance spread (±%)" ) ) };
        if( adjust || suggest )
        {
            refs->ChangeValue( wxString::FromUTF8( m_pullups->references ) );
            for( size_t i = 0; i < fields.size(); ++i )
                fields[i]->ChangeValue( wxString::FromUTF8( m_pullups->fields[i] ) );
            if( !load.empty() )
                fields.front()->ChangeValue( wxString::FromUTF8( load ) );
            fields.front()->SetFocus();
            fields.front()->SelectAll();
        }
        column->Add( grid, 0, wxEXPAND | wxALL, gap );
        auto* fitted = new wxCheckBox( &dialog, wxID_ANY, wxS( "Keep fitted resistors · check load only" ) );
        fitted->SetValue( adjust && m_pullups->fittedOnly );
        fitted->SetToolTip( wxS( "When off, Copperpath can also compare a replacement. This check never changes a part." ) );
        column->Add( fitted, 0, wxLEFT | wxRIGHT | wxBOTTOM, gap );
        wxCheckBox* both = nullptr;
        std::optional<std::array<std::string, 6>> prior;
        std::string priorGroup;
        if( adjust && m_netReader && !m_pullups->fittedOnly )
        {
            priorGroup = PullupReferences( m_pullups->references );
            prior = m_pullups->other.value_or( m_pullups->fields );
            both = new wxCheckBox( &dialog, wxID_ANY, wxS( "Also meet the earlier operating limits" ) );
            both->SetValue( m_pullups->other.has_value() );
            column->Add( both, 0, wxLEFT | wxRIGHT, gap );
            auto* earlier = new wxStaticText( &dialog, wxID_ANY, wxS( "Earlier · " )
                    + wxString::FromUTF8( PullupRequest( priorGroup, *prior ) ) );
            earlier->Wrap( dialog.FromDIP( 360 ) );
            column->Add( earlier, 0, wxLEFT | wxRIGHT | wxBOTTOM, gap );
            fitted->Enable( !both->GetValue() );
            both->Bind( wxEVT_CHECKBOX, [=]( wxCommandEvent& ){ fitted->Enable( !both->GetValue() ); } );
            fitted->Bind( wxEVT_CHECKBOX, [=]( wxCommandEvent& ){ both->Enable( !fitted->GetValue() ); } );
        }
        auto* notice = new wxStaticText( &dialog, wxID_ANY, load.empty()
                ? wxS( "Use the same spread for each resistor." )
                : suggest ? wxS( "Review the load and supply the remaining limits." )
                : wxS( "New load with the previous limits. Review before checking." ) );
        column->Add( notice, 0, wxLEFT | wxRIGHT, gap );
        column->Add( dialog.CreateButtonSizer( wxOK | wxCANCEL ), 0, wxEXPAND | wxALL, gap );
        dialog.FindWindow( wxID_OK )->SetLabel( wxS( "Check locally" ) );
        dialog.SetSizerAndFit( column );
        auto initialTurn = m_turn;
        wxWeakRef<PCB_MOVE_REVIEW> alive( this );
        while( dialog.ShowModal() == wxID_OK )
        {
            if( !alive || m_turn != initialTurn || m_request->GetValue() != draft || m_pid ) return;
            std::array<std::string, 6> values;
            for( size_t i = 0; i < fields.size(); ++i )
                values[i] = fields[i]->GetValue().Trim().Trim( false ).ToStdString( wxConvUTF8 );
            const auto references = refs->GetValue().Trim().Trim( false ).ToStdString( wxConvUTF8 );
            const auto other = both && both->GetValue() ? prior : std::nullopt;
            const auto request = PullupRequest( references, values, fitted->GetValue(), other );
            if( other && ( PullupReferences( references ) != priorGroup || request.empty() ) )
            {
                notice->SetLabel( wxS( "Keep the same resistors and spread. Enter a different operating point." ) );
                notice->Wrap( dialog.FromDIP( 360 ) );
                dialog.Fit();
                continue;
            }
            if( request.empty() )
            {
                notice->SetLabel( wxS( "Use separate R numbers, positive decimals and 0–99.99% spread." ) );
                dialog.Fit();
                continue;
            }
            const bool button = ( fromGroup || adjust ) && load.empty();
            StartAssistant( true, identity, wxString::FromUTF8( request ), false, {}, {}, button );
            if( alive && m_pid && m_turn != initialTurn )
            {
                m_pullups = PULLUP_INPUTS{ m_turn, identity, references, values, false, false, fitted->GetValue(), other };
                if( !button && m_request->GetValue() == draft )
                {
                    m_inspectionDraft.Remember( draft );
                    m_request->ChangeValue( {} );
                }
            }
            return;
        }
    }

    void ChooseInspection()
    {
        if( !m_inspect || !m_enabled || HasPendingWork() || !IsEnabled() || IsSchematic() ) return;
        const auto pad = m_snapshotPad;
        const auto turn = m_turn;
        wxMenu menu;
        std::map<int, std::string> questions;
        auto offer = [&]( const auto& labels ){
            for( const char* label : labels )
                questions.emplace( menu.Append( wxID_ANY, wxString::FromUTF8( label ) )->GetId(), label );
        };
        offer( SAVED_BOARD_QUESTIONS );
        if( m_hasRouteSelection && CanonicalPcbId( pad ) )
        {
            menu.AppendSeparator();
            offer( SAVED_PAD_QUESTIONS );
        }
        const auto below = m_inspect->ClientToScreen( wxPoint( 0, m_inspect->GetSize().y ) );
        wxWeakRef<PCB_MOVE_REVIEW> self( this );
        const int id = GetPopupMenuSelectionFromUser( menu, ScreenToClient( below ) );
        const auto it = questions.find( id );
        if( !self || id == wxID_NONE || it == questions.end() || !m_enabled || !IsEnabled()
            || HasPendingWork() || m_turn != turn ) return;
        const bool project = ProjectSnapshotQuestion( it->second );
        if( ( SnapshotQuestion( it->second ).empty() && TrackQuestion( it->second ).empty() ) || !m_netReader
            || !wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr )
            || ( !project && ( !m_hasRouteSelection || !CanonicalPcbId( pad ) || pad != m_snapshotPad ) ) )
        {
            ShowEntryNotice( wxS( "Check the selection and choose Inspect again." ) );
            return;
        }
        // Capture again in the normal reader. Its identity check binds this pad
        // even when the editor has not yet reported a selection change.
        StartAssistant( true, nullptr, wxString::FromUTF8( it->second ), false,
                        project ? std::string{} : pad, {}, true );
    }

    void SendMessage()
    {
        if( !m_enabled || m_pid || !IsEnabled() ) return;
        const wxString text = m_request->GetValue();
        if( const auto draft = WithheldMessageDraft( text ) )
        {
            if( *draft == text )
                ShowEntryNotice( wxS( "This hyphenated wording resembles an API key. For a design term, replace the hyphen with a space and send again. Your draft is still here." ) );
            else
            {
                m_request->ChangeValue( *draft );
                ShowEntryNotice( wxS( "A possible API key was removed. Check your draft before sending. Enter keys only in the private field." ) );
            }
            m_request->SetFocus();
            UpdateComposer();
            return;
        }
        const auto request = text.ToStdString( wxConvUTF8 );
        if( !IsSchematic() && request.size() > 128 && request.find( "; part " ) != request.npos )
        {
            ShowEntryNotice( wxString::Format(
                    wxS( "Local listing check · %zu of 128 bytes. Remove extra spaces or check one listing at a time. Your draft is still here." ),
                    request.size() ) );
            FocusComposer();
            return;
        }
        if( ReviseBoardPower( request ) ) return;
        const bool haveSamples = m_gainBasis && m_gainBasis->contains( "track_question" );
        const auto gain = GainCheck( request, m_gainBasis.has_value(), haveSamples );
        const bool linked = m_limitTurn && m_limitTurn == m_turn && m_thread->IsLatest( m_turn )
                            && !m_gainReading.is_null();
        const bool study = !IsSchematic() && ToleranceQuestion( request );
        if( study && ( !linked || !m_offerToleranceStudy ) )
        {
            ShowEntryNotice( wxS( "Check a gain limit first. Narrower tolerances can help when nominal values "
                                  "fit but the allowed variation can miss." ) );
            return;
        }
        const auto gainReply = study ? m_displayRequest.ToStdString( wxConvUTF8 )
                                   : linked ? m_frequencyChoice.Answer( request ) : std::string();
        if( !IsSchematic() && gainReply.empty() && !GAIN_FREQUENCY_CHOICE::Frequency( request ).empty() )
        {
            ShowEntryNotice( wxS( "There’s no open frequency question. Compare track effects first, then ask "
                                  "about a minimum or maximum gain." ) );
            return;
        }
        const bool seek = !IsSchematic() && FitAlternative( request );
        // Typing retires the canvas overlay, while its checked, read-only
        // observation stays available until the design or selection changes.
        if( seek && ( !linked || !m_fitReading.Available() ) )
        {
            ShowEntryNotice( wxS( "Compare a replacement on these tracks first. Find a fit is available "
                                  "when neither value meets all the checked limits." ) );
            return;
        }
        const bool partTrial = seek || ( !IsSchematic() && OnMeasuredTracks( request ) );
        const bool trial = !IsSchematic() && ( partTrial || GainLimitTrial( request ) || !gainReply.empty() );
        const auto power = !IsSchematic() ? BoardPowerQuestion( request ) : std::string{};
        if( !IsSchematic() && power.empty() && LocalRequestPhrase( request ).starts_with( "dc power " )
            && LocalRequestPhrase( request ).find( "microohm" ) != std::string::npos )
        {
            ShowEntryNotice( wxS( "Use your own pins, voltage, power limit and sheet resistance. Example only: DC power from J1.1 to J1.2 at 5 V, below 10 mW each, 500 microohms/sq" ) );
            return;
        }
        if( !IsSchematic() && ( !power.empty() || TrackEffectQuestion( request ) || gain != GAIN_CHECK::OTHER || trial ) )
        {
            if( !m_routeApply || m_projectFootprints || m_netReader )
                ShowEntryNotice( wxS( "Open a complete saved PCB project in Copperpath to compare the tracks." ) );
            else if( CompareLayouts( request ) && m_gainBasis )
                ShowEntryNotice( wxS( "Keep the current schematic limits attached. Check this board with them first. "
                                      "Compare pinned layouts separately from the saved PCB." ) );
            else if( m_planVisible && !( trial && m_trackEffectTurn == m_turn && !m_gainReading.is_null() ) )
                ShowEntryNotice( wxS( "Finish or dismiss this review first." ) );
            else if( partTrial && m_gainReading.is_null() )
                ShowEntryNotice( haveSamples
                        ? wxS( "The earlier measurement is no longer current. Your draft is still here. Save its text, send “Check this revision”, then ask about the part again." )
                        : wxS( "Compare track effects on this PCB first, then ask about the part again. Your draft is still here." ) );
            else if( trial && m_gainReading.is_null() )
                ShowEntryNotice( wxS( "Run Compare track effects on this board first. Then ask about a minimum or maximum "
                                      "gain at a checked frequency." ) );
            else if( gain != GAIN_CHECK::OTHER && !m_gainBasis )
                ShowEntryNotice( wxS( "No linked gain limits in this session. Open the PCB copy from the reviewed schematic, "
                                      "or send “Compare track effects” for the full inputs." ) );
            else if( haveSamples && gain == GAIN_CHECK::ASK )
                ShowEntryNotice( wxS( "Send “Check this revision” for the earlier limits or compare track effects with new inputs." ) );
            else if( gain == GAIN_CHECK::ASK )
            {
                m_request->ChangeValue( {} );
                m_notice->Hide();
                m_turn = m_thread->Append( text, m_context );
                m_thread->Reply( m_turn, wxS( "Two inputs for the routed model" ),
                        wxS( "Which pad is the return at the load, and what sheet resistance should I use? "
                             "Example only: “Return J2.2, 480 uohm/sq”. I’ll reuse the signal pins, source, load, "
                             "tolerances and limits from the reviewed schematic." ) );
                m_request->SetFocus();
                UpdateComposer();
            }
            else if( LocalRequestPhrase( request ) == "compare track effects" || request.size() > 128 )
                ShowEntryNotice( wxS( "Include signal/return pins, source and load, effective tolerances and sheet resistance. "
                                      "Example only: Compare track effects J1.1/J1.2 to J2.1/J2.2 at 100 and 1600 Hz "
                                      "source 50ohm load 100kohm R0.1% C1% 480uohm/sq" ) );
            else
                Begin( {}, nullptr, {}, PCB_FABRICATION, nullptr, false, true, {}, gainReply );
            return;
        }
        if( !IsSchematic() )
        {
            if( const auto pad = AddressedComparison( request ) )
            {
                std::string id;
                const auto dot = pad->find( '.' );
                if( dot == pad->npos || request.size() > 2048 )
                    ShowEntryNotice( wxS( "Name one pad, for example “Compare pad R4.1”. Request any edit separately." ) );
                else if( !m_findPad || !m_routeApply || m_netReader || m_projectFootprints || m_projectSymbols )
                    ShowEntryNotice( wxS( "Open a linked board with standard libraries to compare a pad by name." ) );
                else if( m_planVisible )
                    ShowEntryNotice( wxS( "Finish or cancel this review before comparing another pad." ) );
                else if( const auto error = m_findPad( wxString::FromUTF8( pad->substr( 0, dot ) ),
                                                       wxString::FromUTF8( pad->substr( dot + 1 ) ), {}, id, {} ); !error.empty() )
                    ShowEntryNotice( error );
                else if( !m_hasRouteSelection || !CanonicalPcbId( id ) )
                    ShowEntryNotice( wxS( "Choose a numbered pad on a named net, then select Compare pin." ) );
                else
                    StartAssistant( true, nullptr, text, true, id );
                return;
            }
        }
        const auto lookup = IsSchematic() ? PAD_QUESTION{} : AddressedPadQuestion( request );
        const auto& question = lookup.terminal;
        const bool snapshot = m_netReader && wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr );
        // A direct lookup changes only the selection. Snapshot-only questions
        // must not silently substitute a saved design for the current PCB.
        if( m_findPad && ( snapshot || ( ( m_netReader || ( m_routeApply && !m_projectFootprints ) )
                                         && question.empty() ) ) )
        {
            auto address = SnapshotPadRequest( request );
            if( !question.empty() ) address = question;
            if( address )
            {
                std::string selectedId;
                const auto dot = address->find( '.' );
                if( dot == std::string::npos )
                    ShowEntryNotice( wxS( "Enter one reference and pad number, for example “Find pad J2.1”." ) );
                else if( m_planVisible )
                    ShowEntryNotice( wxS( "Finish or cancel the current review first." ) );
                else if( const auto error = m_findPad( wxString::FromUTF8( address->substr( 0, dot ) ),
                                                       wxString::FromUTF8( address->substr( dot + 1 ) ), {}, selectedId, {} ); !error.empty() )
                    ShowEntryNotice( error );
                else if( !question.empty() )
                {
                    if( !m_hasRouteSelection || !CanonicalPcbId( selectedId ) )
                        ShowEntryNotice( wxS( "No readable net on this pad. Check the pad number or choose another pad." ) );
                    else
                        StartAssistant( true, nullptr, text, false, selectedId );
                }
                else
                {
                    m_request->ChangeValue( {} );
                    m_notice->Hide();
                    UpdateComposer();
                    m_turn = m_thread->Append( text, m_context );
                    m_thread->Reply( m_turn, wxString::FromUTF8( *address ) + wxS( " selected" ),
                                     m_layoutOnly ? wxS( "Choose Net details to inspect this connection on the open board copy." )
                                     : snapshot ? wxS( "Choose Net details or ask “Which sheet is this pad on?”" )
                                     : m_netReader ? wxS( "Choose Net details or ask “Check pull-ups” on this signal." )
                                              : wxS( "Ask “What drives this pin?” or choose Compare pin to check the saved schematic." ) );
                }
                return;
            }
        }
        if( !question.empty() )
        {
            ShowEntryNotice( wxS( "Choose Inspect copper snapshot in Copperpath to locate this pad, then send the question again." ) );
            return;
        }
        if( !IsSchematic() && FindPullupQuestion( request ) )
        {
            if( m_layoutOnly || m_projectFootprints )
                ShowEntryNotice( wxS( "Choose a complete project and Inspect copper snapshot to check the component assignments." ) );
            else if( !m_hasRouteSelection || m_planVisible )
                ShowEntryNotice( wxS( "Finish the current review and select a pad or straight track on the signal." ) );
            else
                StartAssistant( true, nullptr, text );
            return;
        }
        if( !IsSchematic() && m_pullups )
        {
            const auto load = RevisedPullupLoad( request );
            if( !load.empty() )
            {
                CheckPullups( text, !m_pullups->suggested, load, m_pullups->suggested );
                return;
            }
        }
        if( !IsSchematic() && PullupQuestion( request ) )
        {
            CheckPullups( text );
            return;
        }
        if( !IsSchematic() && BypassQuestion( request ) )
        {
            if( m_projectFootprints )
                ShowEntryNotice( wxS( "Choose Inspect copper snapshot in Copperpath, then select a front supply pad (VDD, VCC, VCAP, VDDA, AVDD or AVCC)." ) );
            else if( !m_hasRouteSelection )
                ShowEntryNotice( wxS( "Select one front supply pad (VDD, VCC, VCAP, VDDA, AVDD or AVCC) on the IC and send your question again." ) );
            else if( m_planVisible )
                ShowEntryNotice( wxS( "Finish or cancel the current review first." ) );
            else
                StartAssistant( true, nullptr, text );
            return;
        }
        if( !IsSchematic() && m_localReadTurn && m_turn == m_localReadTurn && m_thread->IsLatest( m_localReadTurn ) )
        {
            const auto limits = RevisedPadLimit( m_localReadMessage, request );
            if( !limits.question.empty() || !limits.clarify.empty() )
            {
                if( !m_localReadSelection.is_object() && RouteDifferenceQuestion( m_localReadMessage ) )
                    ShowEntryNotice( wxS( "The board or selection changed. Clear this draft, then choose Edit request to check both paths again." ) );
                else if( m_planVisible || !m_localReadSelection.is_object() )
                    ShowEntryNotice( wxS( "Finish this review and ask again with both pads and the limit." ) );
                else if( !limits.clarify.empty() )
                {
                    ShowEntryNotice( wxString::FromUTF8( limits.clarify ) );
                    m_request->SetFocus();
                    m_request->SetInsertionPointEnd();
                }
                else
                    StartAssistant( true, m_localReadSelection, text );
                return;
            }
            const auto revised = RevisedDcStrip( m_localReadMessage, request );
            if( auto plan = TraceQuestion( m_localReadMessage ); plan && !plan->gap.empty()
                && RevisedTrace( m_localReadMessage, request ).empty() )
            {
                auto single = *plan;
                single.gap.clear();
                if( !RevisedTrace( single.Question(), request ).empty() )
                {
                    ShowEntryNotice( wxS( "Which measurement? Say “Use 0.2 mm track gap” or “Use 0.2 mm minimum width” with your value." ) );
                    return;
                }
            }
            if( !revised.empty() || !RevisedLength( m_localReadMessage, request ).empty()
                || !RevisedTrace( m_localReadMessage, request ).empty() )
            {
                if( m_planVisible || !m_hasRouteSelection || !m_localReadSelection.is_object() )
                    ShowEntryNotice( wxS( "Finish the current review, select the pad or track and repeat the full question." ) );
                else
                    StartAssistant( true, m_localReadSelection, text );
                return;
            }
        }
        if( !IsSchematic() )
        {
            // A previous answer is only a hint for recovery, never authority
            // to choose the terminals after a failed or intervening request.
            const auto value = DcRevisionValue( request, true );
            const bool width = value.ends_with( "mm" );
            const bool loop = m_localReadMessage.starts_with( DC_EXTRA_PREFIX );
            if( ( width && LocalRequestPhrase( request ).starts_with( "compare " ) )
                || ( loop && ( width || value.ends_with( "mV" ) || value.ends_with( "A" )
                               || value.ends_with( "mOhm/sq" ) ) ) )
            {
                if( !loop || !m_localReadTurn || m_turn != m_localReadTurn || !m_thread->IsLatest( m_turn ) )
                    ShowEntryNotice( wxS( "Select the feed pad again. Repeat the full question with both paths, extra current and sheet resistance before changing one value." ) );
                else if( width && m_localReadMessage.find( ", limit " ) == std::string::npos )
                    ShowEntryNotice( wxS( "What drop limit should I compare against? Try “Use 8 mV” with your limit." ) );
                else if( width )
                    ShowEntryNotice( wxS( "Try “Compare 0.5 mm” using a width from 0.001 to 10 mm with up to three decimal places." ) );
                else
                    ShowEntryNotice( wxS( "Change one positive value at a time. Use A, mV or mOhm/sq with up to three decimal places." ) );
                return;
            }
        }
        if( !IsSchematic() && TraceTopic( request.substr( 0, request.find( " at " ) ) )
            && !TraceQuestion( request ) && !IsPcbNetInspectionRequest( request ) )
        {
            ShowEntryNotice( wxS( "Use your own limits. Example only\n"
                                  "Check this trace at 0.2 A, minimum width 0.25 mm, maximum drop 2 mV, track gap 0.2 mm\n"
                                  "I’ll ask for sheet resistance if needed." ) );
            return;
        }
        if( !IsSchematic() && DcStripTopic( request ) )
        {
            if( m_projectFootprints )
            {
                ShowEntryNotice( wxS( "Choose Inspect copper snapshot, then select a source pad or a two-pad net." ) );
                return;
            }
            if( DcStripQuestion( request ).empty() )
            {
                if( ExtraDropTopic( request ) )
                {
                    ShowEntryNotice( wxS( "Select the feed pad. Name both paths, the extra current and the sheet resistance. "
                                          "Example only: Estimate extra DC drop from U1.1 to J2.1, return J2.2 to U1.2 "
                                          "at 0.2 A and 0.5 mOhm/sq, limit 15 mV" ) );
                    return;
                }
                ShowEntryNotice( wxS( "What current and sheet resistance should I use? For example, “Estimate DC drop at "
                                      "0.2 A and 0.5 mOhm/sq”. For branches, select the supply pad and name every load, e.g. "
                                      "“Estimate DC drop with U2.3 0.2 A, C1.1 0 A at 0.5 mOhm/sq”. Use your operating values." ) );
                return;
            }
        }
        if( !IsSchematic() && m_projectFootprints && ( PcbClassQuestion( request ) || FillQuestion( request )
                                                       || ViaAreaQuestion( request ) ) )
        {
            ShowEntryNotice( wxS( "Choose Inspect copper snapshot in Copperpath, select one track or pad and ask again." ) );
            return;
        }
        if( !IsSchematic() && ContactQuestion( request ) && !m_netReader )
        {
            std::string component;
            if( m_projectFootprints )
                ShowEntryNotice( wxS( "Open the PCB editor or Inspect copper snapshot to compare pad labels." ) );
            else if( m_planVisible )
                ShowEntryNotice( wxS( "Finish or cancel the current preview before checking pads." ) );
            else if( RequestedContactPins( request, component ).empty() )
                ShowEntryNotice( wxS( "List each numbered pad once with its exact net label. Try “Check J1 against 1=+5V, 2=GND” with your own labels." ) );
            else
                StartAssistant( true, nullptr, text );
            return;
        }
        if( !IsSchematic() && m_projectFootprints && !TrackQuestion( request ).empty() )
        {
            ShowEntryNotice( wxS( "Open Inspect copper snapshot in Copperpath for this saved project. Select a pad or track and ask again." ) );
            return;
        }
        if( !IsSchematic() && PlacementObservation( request ) && !m_projectFootprints )
        {
            if( m_planVisible )
                ShowEntryNotice( wxS( "Finish or cancel the current preview before measuring the board." ) );
            else
                StartAssistant( true, nullptr, text );
            return;
        }
        if( !IsSchematic() && !m_netReader && !m_projectFootprints && m_routeApply
            && ( !LivePinQuestion( request ).empty() || SavedOrderQuestion( request ) ) )
        {
            if( m_planVisible )
                ShowEntryNotice( wxS( "Finish or cancel the current preview before checking parts." ) );
            else
                StartAssistant();
            return;
        }
        if( !IsSchematic() && m_netReader && !m_layoutOnly && !m_projectFootprints
            && !wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr )
            && DirectProjectQuestion( request ) )
        {
            if( m_planVisible )
                ShowEntryNotice( wxS( "Finish or cancel the current review before checking the project." ) );
            else
                StartAssistant( true, nullptr, text );
            return;
        }
        if( !IsSchematic() && !SnapshotQuestion( request ).empty()
            && !( m_netReader && wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr ) ) )
        {
            ShowEntryNotice( ProjectSnapshotQuestion( request )
                             ? wxS( "Choose Inspect copper snapshot in Copperpath and ask again. This reads the saved project only." )
                             : wxS( "Choose Inspect copper snapshot in Copperpath, then select a pad or track and ask again. Unsaved edits stay here." ) );
            return;
        }
        if( m_netReader && !IsSchematic() && !SheetSubjectFollowup( request ).empty() )
        {
            const auto follow = SnapshotFollowup( m_localReadMessage, request );
            if( m_planVisible || follow.empty() || !m_localReadTurn || m_turn != m_localReadTurn
                || !m_thread->IsLatest( m_localReadTurn ) || !m_localReadSelection.is_object()
                || ( !m_hasRouteSelection && !ProjectSnapshotQuestion( follow ) ) )
                ShowEntryNotice( wxS( "Which part? Name it in the question, for example “Check startup on U5” or “What powers U5?”" ) );
            else
                StartAssistant( true, m_localReadSelection, text );
            return;
        }
        if( m_netReader && !IsPcbNetInspectionRequest( request ) )
        {
            ShowEntryNotice( SelectionGuidance() );
            return;
        }
        const bool shortCap = IsSchematic() && ShortCapacitorTopic( request );
        if( IsSchematic() && ( shortCap || ShortResistorTopic( request ) ) )
        {
            if( m_planVisible )
            {
                ShowEntryNotice( wxS( "Finish or cancel the current review before changing a value." ) );
                return;
            }
            try
            {
                const auto part = m_capture( shortCap ? INSPECT_CAPACITOR : "Inspect selected resistor context" );
                if( !part || !part->refusal.empty() || part->schematicInspectionOnly || part->selectedResistor.empty() )
                {
                    ShowEntryNotice( shortCap ? wxS( "Select one unpolarized Device:C capacitor on an editable sheet and try again." )
                                              : wxS( "Select one stock resistor body on an editable sheet and try again." ) );
                    return;
                }
                const auto change = shortCap ? BindCapacitorDraft( request, part->selectedResistor, part->resistorMarking )
                                             : BindResistorDraft( request, part->selectedResistor, part->resistorMarking );
                if( change.empty() )
                {
                    ShowEntryNotice( shortCap
                            ? wxS( "Check the selected capacitor and use a different value that fits its label. "
                                   "Try “Set this capacitor to 33 nF” with pF, nF or uF." )
                            : wxS( "Match the selected resistor and use a different value with units that fits its label. "
                                          "For example, “Set this resistor to 2.2 kΩ”." ) );
                    return;
                }
                Begin( {}, nullptr, IndicatorSourceHash( *part ), change );
            }
            catch( const CAPTURE_REFUSAL& err ) { ShowEntryNotice( wxString::FromUTF8( err.what() ) ); }
            catch( const std::exception& ) { ShowEntryNotice( wxS( "Check the selected part and current sheet." ) ); }
            return;
        }
        if( IsSchematic() && IsPassiveChange( request ) )
        {
            Begin();
            return;
        }
        if( IsSchematic() && IsSheetCheck( request ) )
        {
            CheckSheet( text );
            return;
        }
        const auto padRequest = IsSchematic() ? PAD_COMPARISON_REQUEST::OTHER : PadComparisonRequest( request );
        if( padRequest != PAD_COMPARISON_REQUEST::OTHER )
        {
            if( padRequest == PAD_COMPARISON_REQUEST::SEPARATE )
                ShowEntryNotice( wxS( "Send the pad comparison on its own. Use a separate request for edits." ) );
            else if( m_projectSymbols )
                ShowEntryNotice( wxS( "Select a numbered PCB pad and choose Compare pin to read its linked project symbol." ) );
            else if( m_projectFootprints )
                ShowEntryNotice( wxS( "This project supplies a footprint table only. Open its schematic in KiCad to inspect this pin." ) );
            else if( !m_hasRouteSelection )
                ShowEntryNotice( wxS( "Select one numbered PCB pad on a named net, then send the comparison again." ) );
            else if( m_planVisible )
                ShowEntryNotice( wxS( "Finish or cancel the current review, then send the comparison again." ) );
            else
                StartAssistant( true, nullptr, text, true );
            return;
        }
        if( IsSchematic() && IsSchematicPcbNavigation( request ) )
        {
            const wxString guidance = m_thread->HasAction( m_appliedTurn, CONVERSATION_VIEW::CONTINUE_PCB )
                    ? wxS( "Choose Continue to PCB on the saved project reply to open that separate copy." )
                    : m_schematicPcbGuidance ? m_schematicPcbGuidance( true )
                    : wxS( "This sheet has no saved-project PCB link. To view an existing board, open its saved project in Copperpath." );
            // A new transcript row retires the preceding row's controls. Keep those controls and
            // the navigation draft together when an earlier preview, save or follow-up is actionable.
            if( HasPendingWork() || m_thread->HasCurrentActions() )
                ShowEntryNotice( guidance );
            else
            {
                m_notice->Hide();
                const auto turn = m_thread->Append( text, m_context );
                m_thread->Reply( turn, wxS( "PCB for this schematic" ), guidance );
                m_request->ChangeValue( {} );
                UpdateComposer();
            }
            return;
        }
        if( m_pcbLabel && !m_projectFootprints && PcbCommandName( request ) == PcbCommandName( PCB_MARKING_REPAIR ) )
        {
            Begin( {}, nullptr, {}, PCB_MARKING_REPAIR );
            return;
        }
        if( m_projectFootprints )
        {
            if( PcbCommandName( request ) == PcbCommandName( PCB_FABRICATION ) )
                Begin( {}, nullptr, {}, PCB_FABRICATION );
            else
                StartAssistant();
        }
        else if( !IsSchematic() && IsPcbNetInspectionRequest( request ) )
        {
            if( !m_hasRouteSelection && !ProjectSnapshotQuestion( request ) )
                ShowEntryNotice( SnapshotQuestion( request ).starts_with( "Read saved selected." )
                                 ? wxS( "Select a linked pad or name the part, for example “What powers U1?”" )
                                 : wxS( "Select one pad or straight track on a named net, then send your message again." ) );
            else if( m_planVisible )
                ShowEntryNotice( wxS( "Finish or cancel the current review, then send your message again." ) );
            else
                StartAssistant( true, nullptr, text );
        }
        else if( m_transferApply && IsFootprintTransferRequest( request ) )
            ReviewFootprints( true );
        else if( !IsSchematic() && IsPcbRouteRequest( request ) )
            Begin();
        else if( !IsSchematic() && m_routeApply )
            StartAssistant();
        else if( m_useAssistant && m_useAssistant->GetValue() ) StartAssistant();
        else Begin();
    }

    void OpenIndicatorForm()
    {
        if( !m_enabled || m_pid || !IsEnabled() ) return;
        const auto turn = m_turn;
        const auto context = m_context;
        const auto recovery = m_formLimits;
        if( recovery )
        {
            try
            {
                auto now = m_capture( InspectionCommand() );
                if( !m_request->IsEmpty() || !now || !now->refusal.empty()
                    || IndicatorSourceHash( *now ) != recovery->sheet )
                    throw std::runtime_error( "expired indicator settings" );
            }
            catch( const std::exception& )
            {
                m_formLimits.reset();
                RefuseTurn( wxS( "The design or message changed. Open Indicator… to enter limits for the current sheet." ) );
                return;
            }
        }
        wxWeakRef<PCB_MOVE_REVIEW> alive( this );
        const auto choice = ChooseIndicator( *this, recovery ? recovery->inputs : m_indicatorInputs,
                                             recovery.has_value() );
        if( !alive || !choice || IsBeingDeleted() || m_turn != turn || m_context != context )
            return;
        if( recovery && !m_formLimits )
        {
            RefuseTurn( wxS( "The design or message changed. Review the current sheet before checking this circuit." ) );
            return;
        }
        Begin( {}, &*choice, recovery ? recovery->sheet : std::string() );
    }

    struct POWER_QUESTION
    {
        CONVERSATION_VIEW::ID turn;
        std::string text, source;
        std::pair<std::filesystem::path, std::string> receipt;
    };

    void ClearPowerQuestion()
    {
        if( m_powerQuestion )
        {
            m_thread->RemoveAction( m_powerQuestion->turn, CONVERSATION_VIEW::RECHECK_CHOICE );
            m_powerQuestion.reset();
        }
    }

    void RecheckChoice( CONVERSATION_VIEW::ID id )
    {
        if( !m_powerQuestion || !id || m_powerQuestion->turn != id || id != m_turn
            || m_pid || m_planVisible || !IsSchematic() || !m_enabled || !IsEnabled()
            || !m_thread->IsLatest( id ) || !m_phase.empty() ) return;
        if( !m_request->IsEmpty() )
        {
            ShowEntryNotice( wxS( "Send or clear your draft first. The comparison is still here." ) );
            return;
        }
        const auto prior = *m_powerQuestion;
        try
        {
            const auto& [job, hash] = prior.receipt;
            const auto result = PinnedPadReceipt( job, hash, 2 * 1024 * 1024 );
            VerifyPadReports( job / "native", result );
            const auto locations = SheetPinLocations( result.at( "sheet_review" ) );
            const auto fresh = m_capture( SHEET_CHECK );
            if( !fresh || PowerQuestionSource( *fresh ) != prior.source
                || PowerTrialPercent( prior.text ).empty() || SheetNetworkQuery( prior.text ) != prior.text
                || !m_powerQuestion || m_powerQuestion->turn != id || id != m_turn
                || !m_thread->HasAction( id, CONVERSATION_VIEW::RECHECK_CHOICE ) )
                throw std::runtime_error( "comparison changed" );
            if( !fresh->selectedSheetSymbol || SelectedPowerTrial( locations, fresh->revision.selection ).empty() )
            {
                ShowEntryNotice( wxS( "Click the body of one suggested resistor on the sheet, then check it again." ) );
                return;
            }
            // Start an ordinary local inspection. Require the entire new
            // selection at dispatch and readback, even after pin navigation.
            const auto expected = AssistantIdentity( fresh->revision, "schematic.electrical.inspect", "" );
            ClearPowerQuestion();
            StartAssistant( true, expected, wxString::FromUTF8( prior.text ) );
        }
        catch( const std::exception& )
        {
            if( id != m_turn ) return;
            ClearPowerQuestion();
            RetireResistorReading();
            ShowEntryNotice( wxS( "The sheet or report changed. Check the power again with both pins and your limit." ) );
        }
    }

    void PreviewRange( CONVERSATION_VIEW::ID id )
    {
        if( !id || id != m_electricalTurn || id != m_turn || !IsSchematic() || !m_circuitApply
            || m_pid || m_planVisible || m_shownSheetPin || !m_thread->IsLatest( id ) ) return;
        if( !m_request->IsEmpty() )
        {
            ShowEntryNotice( wxS( "Send or clear the draft first. No value has changed." ) );
            return;
        }
        try
        {
            if( m_peerReceipts.size() != 1 || m_lastSheet.is_null()
                || !m_sheetQuestion.starts_with( "Check sheet " ) )
                throw std::runtime_error( "missing comparison" );
            const auto question = m_sheetQuestion.substr( std::string( "Check sheet " ).size() );
            const bool supply = SupplyBandQuestion( question );
            const auto percent = PowerTrialPercent( question );
            if( percent.empty() && ( ( !supply && !question.starts_with( "gain " ) )
                || !ValueTrialPins( m_peerLocations, supply ) ) )
                throw std::runtime_error( "unsupported comparison" );
            const auto [job, hash] = m_peerReceipts.front();
            const auto result = PinnedPadReceipt( job, hash, 2 * 1024 * 1024 );
            VerifyPadReports( job / "native", result );
            const auto& review = result.at( "sheet_review" );
            const auto fresh = m_capture( SHEET_CHECK );
            if( !fresh || !fresh->refusal.empty() || !fresh->selectedSheetSymbol
                || AssistantIdentity( fresh->revision, "schematic.electrical.inspect", "" ) != m_lastSheet
                || SheetPinLocations( review ) != m_peerLocations || id != m_electricalTurn )
                throw std::runtime_error( "comparison changed" );
            const auto part = m_capture( "Inspect selected resistor context" );
            if( part && part->schematicInspectionOnly )
            {
                ShowEntryNotice( wxS( "This sheet supports comparison only. Change the value in KiCad and check the sheet again." ) );
                return;
            }
            const auto target = percent.empty() ? m_peerLocations.at( 0 ).reference
                    : SelectedPowerTrial( m_peerLocations, fresh->revision.selection );
            if( !part || !part->refusal.empty() || part->selectedResistor.empty() || part->selectedResistor != target
                || part->revision.selection != fresh->revision.selection || part->revision.saved != fresh->revision.saved
                || part->revision.document != fresh->revision.document || part->sourceNotices != fresh->sourceNotices
                || id != m_turn || id != m_electricalTurn )
                throw std::runtime_error( "wrong selected component" );
            const auto marking = percent.empty() ? review.at( "trial_marking" ).get<std::string>()
                    : TightenedMarking( part->resistorMarking, percent );
            if( marking.empty() || ( percent.empty() && ( !TrialResistorMarking( marking, supply )
                || !TrialResistorMarking( part->resistorMarking, supply ) || marking.size() > part->resistorMarking.size() ) ) )
                throw std::runtime_error( "unsupported label" );
            const auto change = "Change " + part->selectedResistor + " from " + part->resistorMarking + " to " + marking;
            Begin( wxString::FromUTF8( "Preview " + part->selectedResistor + " at " + marking ),
                   nullptr, IndicatorSourceHash( *part ), change, nullptr, false, false, question );
        }
        catch( const std::exception& )
        {
            ShowEntryNotice( wxS( "Select the resistor body and repeat the full comparison. Use a marking that fits its label." ) );
        }
    }

    void Begin( wxString typed = {}, const INDICATOR_INPUTS* form = nullptr, std::string expectedSheet = {},
                const std::string& canonical = {}, const PCB_CAPTURE* routingScope = nullptr,
                bool continueLayout = false, bool trackEffects = false, std::string rangeQuestion = {},
                const std::string& trackFollowup = {}, std::optional<POWER_COMPARISON> comparison = {} )
    {
        if( !IsEnabled() || !m_enabled || m_pid )
            return;
        m_phase.clear();
        m_turnOrdinaryIndicator = false;
        m_understood.clear();
        m_intentDetails.clear();
        const bool fromMessage = !form && typed.empty();
        if( form )
            typed = form->Command();
        else if( fromMessage )
            typed = m_request->GetValue();
        if( typed.find_first_not_of( wxS( " \t\r\n" ) ) == wxString::npos )
            return;

        std::optional<POWER_READING> outputPower;
        if( m_powerReading && m_turn && m_turn == m_trackEffectTurn && m_thread->IsLatest( m_turn )
            && !trackEffects && !form && !IsSchematic()
            && ( canonical == PCB_FABRICATION || ( canonical.empty() && typed == wxString::FromUTF8( PCB_FABRICATION ) ) ) )
        {
            try
            {
                outputPower = CurrentPowerReading();
                expectedSheet = outputPower->source;
            }
            catch( const std::exception& )
            {
                Invalidate( wxS( "The power check changed." ), false );
                ShowEntryNotice( wxS( "Recheck the full power question before reviewing files. "
                                      "Choose Outputs again for files alone." ) );
                return;
            }
        }
        m_notice->Hide();
        RetireResistorReading();
        Invalidate( wxS( "A new request replaced this preview." ), false );
        m_requiredCopper = nlohmann::json::object();
        const bool tooLong = typed.length() > 128 || typed.utf8_str().length() > 128;
        m_displayRequest = form ? form->Request() : typed;
        RetirePadReading();
        m_turn = m_thread->Append( tooLong ? m_displayRequest.Left( 128 ) + wxS( "…" ) : m_displayRequest, m_context );
        // The transcript keeps the user's words. Recovery and the supervised
        // read use the complete, standalone question, never a bare frequency.
        if( trackEffects && !trackFollowup.empty() ) m_displayRequest = wxString::FromUTF8( trackFollowup );
        m_powerComparison = std::move( comparison );
        m_outputPower = std::move( outputPower );
        m_trackEffectTurn = trackEffects ? m_turn : 0;
        m_pinLayoutTurn = trackEffects && !fromMessage && typed == wxS( "Pin this layout on this Mac" ) ? m_turn : 0;
        m_fitTurn = trackEffects && FitAlternative( m_displayRequest.ToStdString( wxConvUTF8 ) ) ? m_turn : 0;
        m_fitReading.Begin( m_fitTurn != 0 );
        m_partTrialTurn = trackEffects && ( m_fitTurn || OnMeasuredTracks( m_displayRequest.ToStdString( wxConvUTF8 ) ) ) ? m_turn : 0;
        m_limitTurn = trackEffects && ( m_pinLayoutTurn || m_partTrialTurn || GainLimitTrial( m_displayRequest.ToStdString( wxConvUTF8 ) ) )
                      ? m_turn : 0;
        m_toleranceTurn = m_limitTurn && ToleranceQuestion( typed.ToStdString( wxConvUTF8 ) ) ? m_turn : 0;
        if( !m_limitTurn ) m_gainReading = nullptr;
        m_trackAnswer.clear();
        m_rangeQuestion = std::move( rangeQuestion );
        m_rangeTurn = m_rangeQuestion.empty() ? 0 : m_turn;
        m_afterPlacement = continueLayout ? m_turn : 0;
        if( !fromMessage && !form )
            m_controlTurn = m_turn;
        if( form )
        {
            m_indicatorInputs = *form;
            m_indicatorTurn = m_turn;
        }
        m_details.clear();
        m_target.clear();
        m_command.clear();
        if( tooLong )
        {
            RefuseTurn( wxS( "Enable Ask AI for a description, or choose one of the ordinary controls." ) );
            return;
        }

        wxStringTokenizer words( typed );
        while( words.HasMoreTokens() )
        {
            if( !m_command.empty() )
                m_command += ' ';
            m_command += words.GetNextToken().ToStdString( wxConvUTF8 );
        }
        if( !canonical.empty() )
            m_command = canonical;
        else if( IsFootprintTransferRequest( m_command ) )
            m_command = "Review footprints";
        if( fromMessage )
            m_request->ChangeValue( wxEmptyString );
        if( m_moveControls->IsShown() )
            ShowMoveControls( false );
        m_thread->Reply( m_turn, wxS( "Preparing" ), wxS( "Reading the current selection and design." ) );
        StartEngineering( expectedSheet, {}, routingScope );
    }

    void RefuseTurn( const wxString& why )
    {
        RetireResistorReading();
        m_recheckSheet.clear();
        m_gate.Invalidate();
        m_thread->Reply( m_turn, wxS( "Check this request" ), why, {}, EditRequestAction() );
        UpdateComposer();
    }

    static std::string IndicatorSourceHash( const PCB_CAPTURE& captured )
    {
        // Inspection and preview are different requests to the same editor state.
        const auto& src = captured.revision;
        return Sha256Hex( nlohmann::json::array( { src.document, src.selection, Sha256Hex( src.live ),
                                                   src.saved, captured.sourceNotices } ).dump() );
    }

    bool HasOrdinaryIndicatorReview() const
    {
        return m_checkedIndicatorTurn && m_checkedIndicatorTurn == m_turn && m_ordinaryIndicator.is_object();
    }

    bool TurnUsesCheckedIndicator() const
    {
        return IsSchematic() && ( m_turnOrdinaryIndicator || m_previous.contains( "engineering" ) );
    }

    bool CurrentIndicatorReply() const
    {
        return m_indicatorInputs.Command().ToStdString() == m_command
               && RetainedIndicatorReply( m_job.ToStdString( wxConvUTF8 ), m_previous, m_command, m_jobRequest );
    }

    bool CanRecheckHeldCircuit() const
    {
        if( !m_enabled || m_changedDocument || !IsSchematic() || !m_phase.empty() || !m_request->IsEmpty()
            || !IsIndicatorRequest( m_command ) || m_recheckSheet.empty() )
            return false;
        try
        {
            auto now = m_capture( m_command );
            return now && now->refusal.empty() && m_gate.IsCurrent( m_ticket, now->revision )
                   && m_recheckSheet == IndicatorSourceHash( *now ) && RequestRecord( *now ) == m_jobRequest
                   && CurrentIndicatorReply();
        }
        catch( const std::exception& ) { return false; }
    }

    void StartEngineering( const std::string& expectedSheet = {}, const std::string& expectedRequest = {},
                           const PCB_CAPTURE* routingScope = nullptr )
    {
        if( !HasRoutingChoice( m_command, routingScope ) )
        {
            RefuseTurn( wxS( "Choose Auto-route… and select the copper faces to preview." ) );
            return;
        }
        std::optional<PCB_CAPTURE> captured;

        try
        {
            captured = m_capture( m_command );
        }
        catch( const CAPTURE_REFUSAL& refusal )
        {
            RefuseTurn( wxString::FromUTF8( refusal.what() ) );
            return;
        }
        catch( const std::exception& )
        {
            RefuseTurn( wxS( "KiCad could not read this selection. Reselect the item before sending again." ) );
            return;
        }

        if( !captured || !captured->refusal.empty() )
        {
            RefuseTurn( captured ? wxString::FromUTF8( captured->refusal ) : SelectionGuidance() );
            return;
        }

        if( routingScope && !SameRoutingScope( *routingScope, *captured ) )
        {
            RefuseTurn( wxS( "The board, selection or routing settings changed. Choose Auto-route again to see the current connections." ) );
            return;
        }
        const auto request = RequestRecord( *captured );
        if( ( !expectedSheet.empty() && expectedSheet != IndicatorSourceHash( *captured ) )
            || ( !expectedRequest.empty() && expectedRequest != request ) )
        {
            RefuseTurn( m_powerComparison || m_outputPower ? wxS( "The board or its saved project changed. Edit and resend the full power question." )
                        : IsPassiveChange( m_command )
                        ? wxS( "The component, sheet or project changed. Reselect the part and check the proposed value again." )
                        : wxS( "The sheet, selection or project files changed since the earlier request. "
                             "Choose Indicator… to check the requirements on the current sheet." ) );
            return;
        }
        Dispatch( *captured, request );
    }

    void Dispatch( const PCB_CAPTURE& captured, const std::string& record, const std::string* key = nullptr )
    {
        if( m_phase.empty() && IsFootprintTransferRequest( m_command ) && record.size() > 8192 )
        {
            RefuseTurn( wxS( "The placement request exceeds the editor’s size limit. All constraints are retained. "
                             "Review the placement in KiCad. Nothing was applied." ) );
            return;
        }
        if( m_phase.empty() && IsPcbRouteRequest( m_command ) && record.size() > 8192 )
        {
            RefuseTurn( wxS( "The complete routing scope and rules exceed this editor’s request limit. "
                             "Use the saved-project workflow or route in KiCad. Nothing was applied." ) );
            return;
        }
        m_jobRequest = record;
        wxString id = KIID().AsString();
        id.Replace( wxS( "-" ), wxEmptyString );
        m_job = m_session + wxS( "/native-jobs/" ) + id;
        if( !wxFileName::Mkdir( m_job, 0700, wxPATH_MKDIR_FULL )
            || !Persist( m_job + wxS( "/request.json" ), record )
            || !Persist( m_job + ( IsSchematic() ? wxS( "/snapshot.kicad_sch" ) : wxS( "/snapshot.kicad_pcb" ) ),
                         captured.revision.live )
            || ( m_phase.empty() && IsIndicatorRequest( m_command ) && ( captured.proposedSheet.empty()
                 || !Persist( m_job + wxS( "/proposed.kicad_sch" ), captured.proposedSheet ) ) ) )
        {
            RefuseTurn( wxS( "The private check copy could not be created. Check available storage before sending again." ) );
            return;
        }

        m_ticket = m_gate.Begin( captured.revision );
        m_jobTurn = m_turn;
        m_changedDocument = false;
        m_retired = false;
        m_termSent = false;
        m_stopRetried = false;
        m_process = new wxProcess( this );
        m_process->Redirect();
        std::vector<wxString> args{ m_python, wxS( "-I" ), wxS( "-B" ), m_checker };
        if( !IsSchematic() )
            args.insert( args.end(), { wxS( "--runtime" ), m_runtime } );
        args.insert( args.end(), { wxS( "--job" ), m_job } );
        if( key ) args.push_back( wxS( "--private-input" ) );
        std::vector<std::wstring> wideArgs;
        std::vector<const wchar_t*> argv;

        for( const wxString& arg : args )
            wideArgs.push_back( arg.ToStdWstring() );

        for( const std::wstring& arg : wideArgs )
            argv.push_back( arg.c_str() );
        argv.push_back( nullptr );
        wxExecuteEnv env;
        env.cwd = m_job;
        for( const wxString& key : { wxS( "HOME" ), wxS( "PATH" ), wxS( "TMPDIR" ), wxS( "USER" ),
                                    wxS( "LANG" ), wxS( "LC_ALL" ), wxS( "KICAD_CONFIG_HOME" ),
                                    wxS( "KICAD_CACHE_HOME" ), wxS( "KICAD_DOCUMENTS_HOME" ) } )
        {
            wxString value;

            if( wxGetEnv( key, &value ) )
                env.env[key] = value;
        }
        m_pid = wxExecute( argv.data(), wxEXEC_ASYNC | wxEXEC_HIDE_CONSOLE, m_process, &env );

        if( !m_pid )
        {
            delete m_process;
            m_process = nullptr;
            m_gate.Invalidate();
            RefuseTurn( wxS( "The local checker could not start. Reopen the installed editors before trying again." ) );
            return;
        }

        if( key )
        {
            auto* input = m_process->GetOutputStream();
            if( input ) input->Write( key->data(), key->size() );
            const bool sent = input && input->LastWrite() == key->size();
            m_process->CloseOutput();
            if( !sent )
            {
                Retire( wxS( "Request stopped" ), wxS( "Private input could not be delivered. Check the attempt before sending again." ), true );
                return;
            }
        }
        m_deadline = std::chrono::steady_clock::now() + std::chrono::seconds( IsSchematic() ? 100 : 50 );
        m_progress = m_phase == "send" ? ( m_provider == wxS( "controlled" )
                    ? wxS( "Reading the controlled reply." ) : wxS( "Waiting for the requested model response." ) )
                : m_phase == "inspect" ? ( m_command == SHEET_CHECK ? wxS( "Checking the open sheet’s connections and electrical rules with KiCad." )
                                                         : m_displayRequest.StartsWith( wxS( "Check trace fit at " ) )
                                                         ? wxS( "Checking both the original and trial widths in KiCad. Your tracks stay unchanged." )
                                                         : IsSchematic() ? wxS( "Reading the selected resistor's connections with KiCad." )
                                                         : m_command == PCB_LIVE_CONTACTS
                                                         ? wxS( "Comparing your pin list with the open PCB." )
                                                         : m_command == PCB_LIVE_DISTANCES
                                                         ? wxS( "Measuring pad centres on the open PCB." )
                                                         : m_command == PCB_SNAPSHOT_REVIEW
                                                         ? wxS( "Checking the saved design and its project files." )
                                                         : m_command == PCB_PROJECT_PAD_COMPARISON
                                                         ? wxS( "Checking the selected pad against its linked project symbol and KiCad netlist." )
                                                         : PadComparisonRequest( m_displayRequest.ToStdString( wxConvUTF8 ) ) == PAD_COMPARISON_REQUEST::COMPARE
                                                         ? wxS( "Checking the selected pad against the saved schematic and its electrical findings." )
                                                         : wxS( "Reading pads, track widths and layers from the open PCB." ) )
                : m_phase == "prepare" ? wxS( "Inspecting the current design and its available tools." )
                : m_pinLayoutTurn && m_pinLayoutTurn == m_jobTurn
                ? wxS( "Checking the board and the original result before pinning the reference on this Mac." )
                : m_trackEffectTurn && m_trackEffectTurn == m_jobTurn && CompareLayouts( m_displayRequest.ToStdString( wxConvUTF8 ) )
                ? wxS( "Checking this layout in KiCad and replaying the pinned model with the same inputs." )
                : m_fitTurn && m_fitTurn == m_jobTurn
                ? wxS( "Checking the fitted value first, then testing one-part alternatives against the same limits and copper." )
                : m_partTrialTurn && m_partTrialTurn == m_jobTurn
                ? wxS( "Rechecking the original response, then testing one alternative with the same traces and tolerances." )
                : m_toleranceTurn && m_toleranceTurn == m_jobTurn
                ? wxS( "Testing narrower tolerances one part at a time against the same circuit and limits." )
                : m_limitTurn && m_limitTurn == m_jobTurn
                ? wxS( "Matching your board and selection to the checked gain ranges." )
                : m_trackEffectTurn && m_trackEffectTurn == m_jobTurn
                ? wxS( "Checking the open PCB and saved schematic before modelling the copper. No files will be delivered." )
                : m_rangeTurn && m_rangeTurn == m_jobTurn && !PowerTrialPercent( m_rangeQuestion ).empty()
                ? wxS( "Checking both drawings in KiCad and recalculating peak power for every resistor." )
                : m_rangeTurn && m_rangeTurn == m_jobTurn ? wxS( "Checking both values, pin connections and operating limits on the original and proposed sheets." )
                : IsPassiveChange( m_command ) ? wxS( "Checking both values, pin connections and saved PCB links with KiCad." )
                : wxS( "The local checker is preparing a private copy." );
        if( m_outputPower )
            m_progress = wxS( "Checking the files against this design. Your power estimate stays in this editor." );
        if( m_powerComparison && m_trackEffectTurn && m_trackEffectTurn == m_jobTurn )
            m_progress = wxString::FromUTF8( m_powerComparison->change.caption )
                    + wxS( " · Rechecking the board, schematic and peak power. No changes to the design." );
        m_thread->Reply( m_jobTurn, wxS( "Checking" ), WithIntent( m_progress ), m_intentDetails );
        UpdateComposer();
    }

    bool CurrentRefusedRoute() const
    {
        if( !m_enabled || m_changedDocument || !m_pcbLabel || !m_phase.empty() || !IsPcbRouteRequest( m_command ) )
            return false;
        try
        {
            auto fresh = m_capture( m_command );
            return fresh && fresh->refusal.empty() && !fresh->structuredRequest.empty()
                   && RequestRecord( *fresh ) == m_jobRequest;
        }
        catch( const std::exception& ) { return false; }
    }

    bool CanCopyRefusedRoute() const
    {
        return m_save && wxGetEnv( wxS( "COPPERPATH_NATIVE_INSPECT_SOURCE" ), nullptr ) && CurrentRefusedRoute();
    }

    wxString ReviewRefusedIndicator( const std::string& payload )
    {
        // This reply has the refusal exit code. It can populate an editable form only.
        m_formLimits.reset();
        try
        {
            const auto report = nlohmann::json::parse( payload );
            const auto sent = nlohmann::json::parse( m_jobRequest );
            if( !IsSchematic() || m_phase != "send" || !m_request->IsEmpty()
                || report.size() != 3 || report.at( "request" ) != Sha256Hex( m_jobRequest )
                || sent.at( "previous" ) != nullptr || sent.contains( "indicator_preview" ) )
                throw std::runtime_error( "different indicator request" );
            auto fresh = m_capture( InspectionCommand() );
            if( !fresh || !fresh->refusal.empty() || fresh->schematicInspectionOnly || !fresh->selectedResistor.empty()
                || !m_gate.IsCurrent( m_ticket, fresh->revision ) || m_assistantSheet != IndicatorSourceHash( *fresh )
                || AssistantRecord( *fresh ).at( "identity" ) != sent.at( "identity" ) )
                throw std::runtime_error( "different sheet or selection" );
            const auto limits = CheckedIndicatorInputs( report.at( "limits" ) );
            const auto& suggested = report.at( "suggested_mv" );
            if( !suggested.is_array() || suggested.size() != 2
                || !suggested[0].is_number_integer() || !suggested[1].is_number_integer()
                || suggested[0] <= 0 || suggested[0] > suggested[1] || suggested[1] > 100000
                || ( suggested[0] == limits.minimumMv && suggested[1] == limits.maximumMv ) )
                throw std::runtime_error( "invalid voltage disagreement" );
            m_formLimits = FORM_LIMITS{ limits, m_assistantSheet };
            return wxString::Format( wxS( "Your supply is %s to %s V. The assistant suggested %s to %s V. "
                                           "Review your stated limits to check the circuit locally." ),
                    INDICATOR_INPUTS::Decimal( limits.minimumMv ), INDICATOR_INPUTS::Decimal( limits.maximumMv ),
                    INDICATOR_INPUTS::Decimal( suggested[0].get<int>() ), INDICATOR_INPUTS::Decimal( suggested[1].get<int>() ) );
        }
        catch( const std::exception& )
        {
            return wxS( "The suggested range could not be verified for this sheet. Open Indicator… to review your limits." );
        }
    }

    void Finished( wxProcessEvent& aEvent )
    {
        if( m_viewerProcess && aEvent.GetPid() == m_viewerPid )
        {
            delete m_viewerProcess;
            m_viewerProcess = nullptr;
            m_viewerPid = 0;
            if( m_viewerTurn == m_turn && m_savedFabricationTurn == m_turn && m_savedFabrication )
            {
                const bool closed = aEvent.GetExitCode() == 0;
                const auto message = closed ? wxString::FromUTF8( "Saved package: " + m_savedFabrication->destination.string() )
                        : wxString::Format( wxS( "GerbView stopped with exit status %d. Check the installed viewer before retrying." ),
                                            aEvent.GetExitCode() );
                m_thread->Reply( m_turn, closed ? wxS( "GerbView closed" ) : wxS( "GerbView stopped" ),
                                 message, m_details, CONVERSATION_VIEW::OPEN_GERBVIEW );
            }
            return;
        }
        if( aEvent.GetPid() != m_pid || !m_process )
            return;

        const std::string worker = WorkerRecord( *m_process );
        delete m_process;
        m_process = nullptr;
        m_pid = 0;
        UpdateComposer();
        if( !m_jobTurn || m_jobTurn != m_turn )
            return;
        if( m_retired )
        {
            m_thread->Reply( m_jobTurn, m_retireTitle, m_retireMessage, m_details,
                             m_enabled && !m_changedDocument ? EditRequestAction() : 0 );
            return;
        }
        const int code = aEvent.GetExitCode();
        const bool expired = std::chrono::steady_clock::now() >= m_deadline;
        if( expired || code != 0 )
        {
            RetireResistorReading();
            const bool blockedPath = !expired && code == REVIEW_CLARIFY_EXIT && m_pcbLabel && m_phase.empty()
                                     && IsPcbRouteRequest( m_command ) && worker.starts_with( "blocked " )
                                     && worker.size() > 8;
            const bool footprintCheck = m_pcbLabel && m_phase.empty() && IsFootprintTransferRequest( m_command );
            wxString status = wxS( "KiCad could not verify this move. Inspect the selected item before sending again." );
            if( expired )
                status = TimeoutGuidance();
            else if( IsSchematic() || m_pcbLabel )
            {
                const std::string prefix = blockedPath ? "blocked " : code == REVIEW_HELD_EXIT ? "held " : "refused ";
                if( worker.rfind( prefix, 0 ) == 0 && worker.size() > prefix.size() )
                    status = wxString::FromUTF8( worker.substr( prefix.size() ) );
            }
            else if( code == REVIEW_HELD_EXIT || code == REVIEW_CLARIFY_EXIT )
            {
                status = code == REVIEW_HELD_EXIT ? wxS( "The check was paused. Try again when the Mac is ready." )
                                                  : wxS( "Check the current selection and revise the move request." );
                try
                {
                    bool current = true;
                    if( code == REVIEW_CLARIFY_EXIT )
                    {
                        auto fresh = m_capture( m_command );
                        current = fresh && m_gate.IsCurrent( m_ticket, fresh->revision );
                    }
                    if( current )
                    {
                        const auto name = code == REVIEW_HELD_EXIT ? wxS( "/held.txt" ) : wxS( "/clarify.txt" );
                        auto reason = wxString::FromUTF8( ReadResult( m_job + name, 256 ) );
                        if( !reason.IsEmpty() )
                            status = reason;
                    }
                }
                catch( const std::exception& )
                {
                    // Missing guidance cannot create a proposal.
                }
            }
            const std::string formPrefix = "refused indicator-form/1 ";
            if( !expired && code == REVIEW_CLARIFY_EXIT && m_phase == "send" && worker.starts_with( formPrefix ) )
                status = ReviewRefusedIndicator( worker.substr( formPrefix.size() ) );
            const bool heldCircuit = !expired && HasResourceHold( code, worker ) && CanRecheckHeldCircuit();
            if( !heldCircuit )
                m_recheckSheet.clear();
            m_gate.Invalidate();
            wxString details;
            if( footprintCheck && !expired && code == REVIEW_CLARIFY_EXIT )
            {
                status = wxS( "The footprint findings could not be verified for this PCB. Review the footprints again." );
                try
                {
                    auto now = m_capture( m_command );
                    const auto bytes = ReadResult( m_job + wxS( "/footprint-refusal.json" ), 32 * 1024 );
                    if( !now || !now->refusal.empty() || RequestRecord( *now ) != m_jobRequest
                        || !worker.starts_with( "blocked " ) || !DigestMatches( bytes, worker.substr( 8 ) ) )
                        throw std::runtime_error( "stale footprint refusal" );
                    const auto report = nlohmann::json::parse( bytes );
                    const auto summary = report.at( "summary" ).get<std::string>(), detail = report.at( "details" ).get<std::string>();
                    if( report.at( "schema" ) == 1 && report.at( "operation" ) == "pcb.footprint.transfer"
                        && report.at( "source_sha256" ) == Sha256Hex( now->revision.live )
                        && report.at( "request_sha256" ) == Sha256Hex( m_jobRequest )
                        && !summary.empty() && summary.size() <= 2048 && !detail.empty() && detail.size() <= 16384 )
                    {
                        status = wxString::FromUTF8( summary );
                        details = wxString::FromUTF8( detail );
                    }
                }
                catch( const std::exception& ) {}
            }
            bool currentPath = blockedPath && CurrentRefusedRoute();
            if( blockedPath && worker.size() == 72 && worker.find_first_not_of( "0123456789abcdef", 8 ) == std::string::npos )
            {
                // A verified refusal is evidence for a read-only question. It can never enable Apply.
                try
                {
                    const auto hash = worker.substr( 8 );
                    const auto payload = ReadResult( m_job + wxS( "/route-refusal.json" ), 16 * 1024 );
                    if( !currentPath || !DigestMatches( payload, hash ) ) throw std::runtime_error( "changed refusal" );
                    const auto finding = nlohmann::json::parse( payload );
                    if( finding.at( "schema" ) != "copperpath.route-refusal/1"
                        || finding.at( "request_sha256" ) != Sha256Hex( m_jobRequest )
                        || finding.at( "snapshot_sha256" ) != nlohmann::json::parse( m_jobRequest ).at( "context" ).at( "revision_sha256" ) )
                        throw std::runtime_error( "unbound refusal" );
                    const auto summary = finding.at( "summary" ).get<std::string>();
                    const auto explanation = finding.at( "details" ).get<std::string>();
                    if( summary.empty() || summary.size() > 400 || explanation.empty() || explanation.size() > 4096 )
                        throw std::runtime_error( "unreadable findings" );
                    status = wxString::FromUTF8( summary );
                    details = wxString::FromUTF8( explanation );
                    m_refusalLink = { { "job", wxFileName( m_job ).GetFullName().ToStdString() }, { "sha256", hash } };
                    m_refusalTurn = m_turn;
                }
                catch( const std::exception& )
                {
                    currentPath = false;
                    m_refusalTurn = 0;
                    status = wxS( "The earlier findings no longer match this selection. Check the current net for a fresh result." );
                }
            }
            const bool offerCopy = currentPath && m_save && wxGetEnv( wxS( "COPPERPATH_NATIVE_INSPECT_SOURCE" ), nullptr );
            if( offerCopy )
            {
                if( !details.empty() ) details += wxS( "\n\n" );
                details += wxS( "A working copy keeps the board as it is, including unfinished routing. "
                                "Use Finish gaps in the saved-project workspace to review the remaining connections." );
            }
            if( heldCircuit )
            {
                status += wxS( " When ready, check this plan locally. It uses the same limits and no model request." );
                details = m_intentDetails;
            }
            m_thread->Reply( m_jobTurn, expired ? wxS( "Check timed out" )
                    : code == REVIEW_HELD_EXIT ? wxS( "Check paused" )
                    : m_phase == "inspect" ? wxS( "Inspection unavailable" )
                    : !m_phase.empty() ? wxS( "Request needs attention" )
                    : m_command == PCB_FABRICATION ? wxS( "Fabrication review stopped" )
                    : footprintCheck ? wxS( "Footprint review stopped" )
                    : IsPcbRouteRequest( m_command ) ? wxS( "Routing refused" )
                    : IsPassiveChange( m_command ) ? wxS( "Value check stopped" )
                    : IsIndicatorRequest( m_command ) ? wxS( "Circuit check stopped" ) : wxS( "Move refused" ),
                    heldCircuit ? WithIntent( status ) : status, details,
                    EditRequestAction() | ( offerCopy ? CONVERSATION_VIEW::WORKING_COPY : 0 )
                                              | ( m_formLimits ? CONVERSATION_VIEW::REVIEW_LIMITS : 0 )
                                              | ( heldCircuit ? CONVERSATION_VIEW::RETRY_CIRCUIT : 0 ) );
            return;
        }

        try
        {
            auto fresh = m_capture( m_command );

            if( !fresh || !fresh->refusal.empty() )
                throw std::runtime_error( "stale check" );

            const auto payload = ReadResult( m_job + wxS( "/checked-result.json" ), 2 * 1024 * 1024 );
            if( worker.rfind( "checked ", 0 ) != 0 || !DigestMatches( payload, worker.substr( 8 ) ) )
                throw std::runtime_error( "worker report changed before review" );
            auto value = nlohmann::json::parse( payload );
            if( !m_phase.empty() )
            {
                FinishAssistant( *fresh, value, worker.substr( 8 ) );
                return;
            }
            if( m_command == PCB_FABRICATION )
            {
                if( !m_gate.IsCurrent( m_ticket, fresh->revision ) || RequestRecord( *fresh ) != m_jobRequest
                    || value.at( "schema" ) != "copperpath.fabrication-review/1"
                    || !DigestMatches( m_jobRequest, value.at( "request_sha256" ).get<std::string>() )
                    || !DigestMatches( fresh->revision.live, value.at( "snapshot_sha256" ).get<std::string>() )
                    || !value.at( "can_save" ).is_boolean() || !value.at( "members" ).is_object() )
                    throw std::runtime_error( "Fabrication review changed" );
                const bool ready = value.at( "can_save" ).get<bool>();
                if( ready != !value.at( "members" ).empty() ) throw std::runtime_error( "Incomplete file review" );
                m_details = wxString::FromUTF8( value.at( "details" ).get<std::string>() );
                const auto& locations = value.at( "locations" );
                if( !locations.is_array() ) throw std::runtime_error( "Invalid finding locations." );
                if( value.contains( "resistor_power" ) && m_trackEffectTurn != m_turn )
                    throw std::runtime_error( "Unexpected power result." );
                if( m_trackEffectTurn == m_turn )
                {
                    if( value.contains( "resistor_power" ) ||
                        !BoardPowerQuestion( m_displayRequest.ToStdString( wxConvUTF8 ) ).empty() )
                    {
                        VerifyBoardPower( value );
                        m_trackAnswer = wxString::FromUTF8( value.at( "summary" ).get<std::string>() );
                        const auto source = IndicatorSourceHash( *fresh );
                        wxString heading = wxS( "Power · open PCB" );
                        if( m_powerComparison )
                        {
                            const auto& prior = m_powerComparison->earlier;
                            if( prior.source != source || wxString::FromUTF8( m_powerComparison->change.draft ) != m_displayRequest )
                                throw std::runtime_error( "The operating point changed." );
                            const auto previous = EarlierPower( prior );
                            heading = wxS( "Power · " ) + wxString::FromUTF8( m_powerComparison->change.caption );
                            m_trackAnswer = wxS( "Before · " ) + previous.BeforeFirst( '\n' )
                                    + wxS( "\n" ) + previous.AfterFirst( '\n' ).BeforeFirst( '\n' )
                                    + wxS( "\nNow · " ) + m_trackAnswer;
                            m_details += wxS( "\n\nPrevious check on this board\n" ) + previous;
                        }
                        m_powerReading = POWER_READING{ m_job.ToStdString( wxConvUTF8 ), worker.substr( 8 ),
                                                        value.at( "resistor_power" ).get<std::string>(), source };
                        m_planVisible = bool( m_focusFinding );
                        m_fabricationHash = m_planVisible ? worker.substr( 8 ) : std::string();
                        m_findingIndex = 0;
                        m_offerToleranceStudy = false;
                        ShowBoardPower( value, heading );
                        return;
                    }
                    // A physical question can frame the return, never export
                    // the internal verification set or arm a design change.
                    const bool measured = value.at( "track_effects" ) == "checked";
                    if( ready || ( !measured && value.at( "track_effects" ) != "held" )
                        || locations.size() != ( measured ? 1u : 0u ) )
                        throw std::runtime_error( "Invalid track comparison." );
                    if( measured && ReadFabricationLocation( locations.front(), true ).path.empty() )
                        throw std::runtime_error( "Missing return path." );
                    m_planVisible = measured && m_focusFinding;
                    m_fabricationHash = m_planVisible ? worker.substr( 8 ) : std::string();
                    m_findingIndex = 0;
                    const bool limit = m_limitTurn == m_turn;
                    const bool study = m_toleranceTurn == m_turn;
                    const bool part = m_partTrialTurn == m_turn;
                    const bool pinned = m_pinLayoutTurn == m_turn;
                    const bool pair = CompareLayouts( m_displayRequest.ToStdString( wxConvUTF8 ) );
                    if( ( measured && ( part || pair ) ) != value.contains( "comparison" )
                        || ( measured && pair ) != value.contains( "reference_snapshot" )
                        || ( measured && pinned ) != value.value( "layout_pinned", false )
                        || ( measured && part ) != value.contains( "value_trial" )
                        || ( measured && part && ( !limit || study || value.at( "fitted_parts" ).size() != 1
                                                   || value.contains( "can_test_tolerances" ) ) ) )
                        throw std::runtime_error( "Recheck the part on the measured board." );
                    if( measured && study != value.contains( "tolerance_trials" ) )
                        throw std::runtime_error( "Recheck the limit before reviewing component options." );
                    if( value.value( "can_find_fit", false ) )
                    {
                        if( !measured || !part || m_fitTurn || m_gainReading.is_null() )
                            throw std::runtime_error( "Recheck the part before seeking an alternative." );
                        m_fitReading = { m_job.AfterLast( '/' ).ToStdString(), worker.substr( 8 ) };
                    }
                    if( measured && m_fitTurn && !value.contains( "fit_search" ) )
                        throw std::runtime_error( "No verified alternative." );
                    m_offerToleranceStudy = measured && limit && !study && value.value( "can_test_tolerances", false );
                    if( measured && !limit && !pair && value.contains( "measurements" ) )
                        m_gainReading = { { "job", m_job.AfterLast( '/' ).ToStdString() }, { "sha256", worker.substr( 8 ) } };
                    m_trackAnswer = wxString::FromUTF8( value.at( "summary" ).get<std::string>() );
                    if( limit && !measured && value.contains( "frequency_choice" ) )
                    {
                        const auto& slot = value.at( "frequency_choice" );
                        if( slot.at( "options" ).size() != 2 || m_gainReading.is_null() )
                            throw std::runtime_error( "Check both frequencies again." );
                        GAIN_FREQUENCY_CHOICE choice{ slot.at( "question" ).get<std::string>(),
                                          slot.at( "options" ).get<std::array<std::string, 2>>() };
                        if( choice.options[0] == choice.options[1] || choice.Answer( choice.options[0] ).empty()
                            || choice.Answer( choice.options[1] ).empty() )
                            throw std::runtime_error( "Check both frequencies again." );
                        m_frequencyChoice = choice;
                        m_thread->Reply( m_turn, wxS( "Choose a frequency" ), m_trackAnswer, m_details,
                                CONVERSATION_VIEW::FIRST_SAMPLE | CONVERSATION_VIEW::SECOND_SAMPLE | EditRequestAction() );
                        m_thread->SetFrequencyChoices( m_turn, choice.options );
                        FocusComposer();
                    }
                    else if( m_planVisible )
                        ShowTrackReading( value, pair ? wxS( "Pinned vs open PCB" )
                                                 : m_fitTurn ? wxS( "Suggested value · review only" )
                                                 : pinned ? wxS( "Compare another layout" )
                                                 : part ? wxS( "Gain on these tracks" )
                                                 : study ? wxS( "Tighter tolerance options" )
                                                 : limit ? wxS( "What if · same checked PCB" )
                                                      : wxS( "Ideal vs routed · open PCB" ), {}, wxS( "Close" ) );
                    else
                        m_thread->Reply( m_turn, pair ? wxS( "Check the reference layout" ) :
                                         part ? wxS( "Check the part or units" ) :
                                         limit ? wxS( "Check the limit" ) : wxS( "Track estimate unavailable" ),
                                         m_trackAnswer, m_details, EditRequestAction() );
                    UpdateComposer();
                    return;
                }
                if( value.contains( "track_effects" ) )
                    throw std::runtime_error( "This comparison is not a fabrication review." );
                const auto powerNote = OutputPowerContext( *fresh, &m_details );
                if( !ready )
                    for( const auto& location : locations ) ReadFabricationLocation( location, false );
                const auto locate = m_focusFinding && !locations.empty() ? CONVERSATION_VIEW::LOCATE_FINDING : 0u;
                const auto powerPins = PowerSymbolChoices( value );
                const auto openSheet = !powerPins.empty() && !m_projectFootprints && !m_padHandoffTurn
                                       ? CONVERSATION_VIEW::OPEN_POWER_SYMBOL : 0u;
                const unsigned navigation = locate | openSheet;
                m_heldFabricationTurn = ready ? 0 : m_turn;
                m_fabricationHash = ready || navigation ? worker.substr( 8 ) : std::string();
                m_findingIndex = 0;
                m_displayedFinding.reset();
                m_displayedGapStart.reset();
                m_planVisible = ready || navigation;
                m_thread->Reply( m_turn, ready ? wxS( "Fabrication files for review" ) : HeldFabricationHeading(),
                        powerNote + wxString::FromUTF8( value.at( "summary" ).get<std::string>() ), m_details,
                        ready ? CONVERSATION_VIEW::SAVE_OUTPUTS | CONVERSATION_VIEW::DISCARD | locate
                              : navigation | CONVERSATION_VIEW::CHECK_CURRENT_PCB );
                if( !ready && locate )
                    m_thread->SetFindingTarget( m_turn, ReadFabricationLocation( locations.front(), false ).target );
                UpdateComposer();
                return;
            }
            auto& plan = value.at( "plan" );
            auto& findings = value.at( "findings" );
            const auto details = wxString::FromUTF8( findings.at( "details" ).get<std::string>() );
            const std::string request = RequestRecord( *fresh );
            const bool sheet = IsSchematic();
            CHECKED_PCB checked{
                sheet ? fresh->revision.live : value.at( "before" ).get<std::string>(),
                value.at( "candidate" ).get<std::string>(), request
            };
            if( details.IsEmpty() || value.at( "schema" ) != 1 || value.at( "status" ) != "checked"
                || value.at( "request" ).dump() != request
                || !DigestMatches( request, value.at( "request_sha256" ).get<std::string>() )
                || !DigestMatches( fresh->revision.live, value.at( "snapshot_sha256" ).get<std::string>() )
                || !DigestMatches( checked.before, value.at( "checked_before_sha256" ).get<std::string>() )
                || !DigestMatches( checked.after, value.at( "checked_candidate_sha256" ).get<std::string>() ) )
                throw std::runtime_error( "the checked board or request has changed" );

            if( sheet && IsPassiveChange( m_command ) )
            {
                PASSIVE_CHANGE change{ plan.at( "selection" ), plan.at( "reference" ), plan.at( "symbol_uuid" ),
                        plan.at( "old" ), plan.at( "new" ), value.at( "snapshot_sha256" ),
                        value.at( "checked_candidate_sha256" ), worker.substr( 8 ),
                        findings.value( "checked_divider", false ), m_rangeTurn == m_turn ? m_rangeQuestion : "" };
                const auto& context = value.at( "request" ).at( "context" );
                auto name = std::filesystem::path( context.at( "document" ).get<std::string>() );
                name.replace_extension( ".kicad_pcb" );
                const bool hasBoard = context.at( "saved_sha256" ).contains( name.filename().string() );
                const bool preLayout = !change.rangeQuestion.empty() && !hasBoard;
                if( hasBoard && !change.rangeQuestion.empty() && !findings.contains( "layout_copy" ) )
                    throw CAPTURE_REFUSAL( "The PCB was not verified. Compare the saved parts and try again." );
                if( findings.contains( "layout_copy" ) )
                {
                    const auto& layout = findings.at( "layout_copy" );
                    if( !hasBoard || layout.size() != 2 + layout.count( "marking" ) )
                        throw CAPTURE_REFUSAL( "The board handoff needs a new comparison." );
                    if( layout.contains( "marking" ) )
                        change.marking = ReadPairedMarking( layout.at( "marking" ) );
                    change.pairedBoardHash = layout.at( "board" ).get<std::string>();
                    change.stockModels = layout.at( "models" ).get<decltype( change.stockModels )>();
                    if( !change.MatchesLayoutCopy( fresh->revision, checked.after,
                                context.at( "saved_sha256" ).at( name.filename().string() ).get<std::string>() ) )
                        throw CAPTURE_REFUSAL( "Recheck the saved PCB and schematic before continuing." );
                }
                const auto limits = VerifyPassiveEvidence( change, checked, std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) ) );
                if( findings.value( "before_layout", false ) != preLayout
                    || !m_circuitApply || fresh->schematicInspectionOnly || fresh->selectedResistor != change.reference
                    || value.at( "request" ).at( "context" ).at( "operation" ) !=
                       ( IsCapacitorChange( m_command ) ? "schematic.capacitor.value" : "schematic.resistor.value" )
                    || value.at( "request" ).at( "context" ).at( "selected_ids" ) != nlohmann::json::array( { change.symbol } )
                    || !m_gate.Receive( m_ticket, fresh->revision, change ) )
                    throw std::runtime_error( "This value change is no longer current." );
                m_checked = std::move( checked );
                m_planVisible = true;
                m_details = details;
                if( !limits.empty() )
                    m_details = wxS( "Original PCB and gain requirements\n" ) + limits
                              + wxS( "\nBoth limits still need a fresh check on the revised PCB.\n\n" ) + details;
                m_thread->SetApplyLabel( m_turn, wxS( "Apply value" ) );
                m_thread->Reply( m_turn, wxString::FromUTF8( findings.at( "summary" ).get<std::string>() ),
                        !limits.empty() && change.pairedBoardHash.empty() ?
                        wxS( "Both gain limits fit with ideal wiring. Working sheet only. Check the rating. This project cannot continue to PCB here." ) :
                        !limits.empty() ?
                        wxS( "Both gain limits fit with ideal wiring. Only the sheet changes. Check the rating, update the PCB marking and recheck the tracks." ) :
                        change.PairedPower() ?
                        wxS( "Apply changes only this sheet. Save project copy will also update the PCB value. Copper stays unchanged. Check real ratings and loads." ) :
                        preLayout ? wxS( "KiCad verified unchanged pins and nets. Only the sheet value will change. Verify the part and ratings separately." ) :
                        wxS( "KiCad verified the same pins and nets. Check the rating and circuit behavior. "
                             "This changes the schematic only. The PCB will still show the old value." ), m_details,
                        CONVERSATION_VIEW::APPLY | CONVERSATION_VIEW::DISCARD | CONVERSATION_VIEW::REVISE );
                UpdateComposer();
                return;
            }
            if( sheet && IsIndicatorRequest( m_command ) )
            {
                ShowCheckedCircuit( *fresh, value, std::move( checked ), details, worker.substr( 8 ) );
                return;
            }
            if( !sheet && IsPcbRouteRequest( m_command ) )
            {
                if( fresh->planePreview )
                    checked.surfaceReceipt = worker.substr( 8 );
                ShowCheckedRoute( *fresh, value, std::move( checked ), details );
                return;
            }
            if( !sheet && IsFootprintTransferRequest( m_command ) )
            {
                const auto& context = value.at( "request" ).at( "context" );
                const auto summary = wxString::FromUTF8( findings.at( "summary" ).get<std::string>() );
                const auto count = value.at( "placement_count" );
                const auto index = value.at( "placement_index" );
                const auto routeHold = value.at( "placement_route_hold" ).get<std::string>();
                FOOTPRINT_TRANSFER transfer{ fresh->revision.selection, plan.at( "source_sha256" ).get<std::string>(),
                        plan.at( "candidate_sha256" ).get<std::string>(), plan.dump(), worker.substr( 8 ) };
                if( !m_transferApply || !m_transferPreview || summary.empty() || context.at( "operation" ) != "pcb.footprint.transfer"
                    || context.at( "mechanics" ) != m_transferMechanics || context.at( "alternative" ) != m_transferIndex
                    || !count.is_number_integer() || count < 0 || count > 3 || !index.is_number_integer() || index != m_transferIndex
                    || ( m_transferMechanics.is_null() ? count != 0 : count <= index )
                    || !DigestMatches( checked.after, transfer.candidateHash )
                    || !m_gate.Receive( m_ticket, fresh->revision, transfer ) || !m_transferPreview( *fresh, checked, plan ) )
                    throw std::runtime_error( "footprint preview differs from the native PCB" );
                m_checked = std::move( checked );
                m_planVisible = true;
                m_transferCount = count.get<int>();
                if( !routeHold.empty() )
                    m_afterPlacement = 0;
                else if( m_finish && fresh->boardFootprints == 0 && !m_transferMechanics.is_null()
                         && count.get<int>() > 0 && value.at( "native" ).at( "candidate" )
                                .at( "normalized" ).at( "opens" ).get<int>() > 0 )
                    m_afterPlacement = m_turn;
                m_details = details;
                m_thread->SetApplyLabel( m_turn, wxS( "Apply footprints" ) );
                m_thread->Reply( m_turn, m_transferCount > 1 ? wxString::Format( wxS( "Footprint layout %d of %d" ),
                        m_transferIndex + 1, m_transferCount ) : wxString( wxS( "Footprints on the PCB canvas" ) ),
                        summary, details, CONVERSATION_VIEW::APPLY | CONVERSATION_VIEW::DISCARD | CONVERSATION_VIEW::REVISE
                        | ( m_transferCount > 1 ? CONVERSATION_VIEW::NEXT_LAYOUT : 0 ) );
                UpdateComposer();
                return;
            }
            MOVE move{ plan.at( sheet ? "symbol_uuid" : "uid" ).get<std::string>(),
                       Position( plan.at( sheet ? "from_iu" : "from_nm" ) ),
                       Position( plan.at( sheet ? "to_iu" : "to_nm" ) ) };

            wxString summary;
            if( sheet )
            {
                const auto& input = value.at( "request" );
                const auto& native = value.at( "native" );
                const auto separator = fresh->revision.document.rfind( '@' );
                if( input.value( "schema", 0 ) == 3 )
                {
                    const auto& action = value.at( "action" );
                    for( const auto& [key, expected] : input.at( "editor_context" ).items() )
                        if( action.at( key ) != expected )
                            throw std::runtime_error( "the checked schematic context changed" );
                    if( action.at( "schema" ) != "copperpath.editor-action/1"
                        || action.at( "requires_editor_approval" ) != true || action.at( "state" ) != "proposed"
                        || action.at( "iu_per_mm" ) != 10000 || Position( action.at( "to_iu" ) ) != move.to )
                        throw std::runtime_error( "schematic proposal is unavailable" );
                }
                if( separator == std::string::npos || value.at( "document" ) != fresh->revision.document.substr( 0, separator )
                    || value.at( "saved_inputs_sha256" ).dump() != fresh->revision.saved
                    || plan.at( "field" ) != "Reference" || plan.at( "iu_per_mm" ) != 10000
                    || plan.at( "sheet_path" ) != input.at( "sheet_path" )
                    || plan.at( "sheet_uuid" ) != input.at( "sheet_uuid" )
                    || plan.at( "reference" ) != input.at( "reference" )
                    || move.to != fresh->proposedTo
                    || native.at( "source" ).at( "observation" ) != native.at( "candidate" ).at( "observation" ) )
                    throw std::runtime_error( "schematic report no longer matches the live sheet" );
                summary = wxString::FromUTF8( findings.at( "summary" ).get<std::string>() );
                if( !summary.IsEmpty() )
                    summary = wxS( "Unchanged from the current sheet\n" ) + summary;
            }
            else
            {
                if( plan.at( "ref" ) != fresh->reference )
                    throw std::runtime_error( "footprint changed" );
                if( m_pcbLabel )
                {
                    const auto& action = value.at( "action" );
                    const auto context = nlohmann::json::parse( request ).at( "context" );
                    for( const auto& [key, expected] : context.items() )
                        if( action.at( key ) != expected )
                            throw std::runtime_error( "label context changed" );
                    if( action.at( "schema" ) != "copperpath.editor-action/1"
                        || action.at( "state" ) != "proposed" || action.at( "requires_editor_approval" ) != true
                        || action.at( "iu_per_mm" ) != 1000000 || Position( action.at( "to_iu" ) ) != move.to )
                        throw std::runtime_error( "label proposal is unavailable" );
                }
                summary = wxString::Format( wxS( "No new findings. Existing open connections %d, Warnings %d" ),
                                            findings.at( "opens" ).get<int>(), findings.at( "warnings" ).get<int>() );
            }

            if( m_command == PCB_MARKING_REPAIR )
            {
                const int cleared = value.at( "cleared_marking_warnings" ).get<int>();
                if( !m_pcbLabel || cleared < 1 || cleared > 10000 )
                    throw std::runtime_error( "The selected marking repair was not verified." );
                summary = cleared == 1 ? wxString( wxS( "KiCad cleared the marking warning at this position." ) )
                        : wxString::Format( wxS( "KiCad cleared all %d warnings on this marking." ), cleared );
                summary += wxS( " Other findings are unchanged." );
            }

            if( summary.IsEmpty() || move.from != fresh->from || !m_gate.Receive( m_ticket, fresh->revision, move ) )
                throw std::runtime_error( "check no longer matches the selected item" );

            if( m_apply )
                m_checked = std::move( checked );

            if( !m_preview( &move ) )
                throw std::runtime_error( "proposal was not drawn on the current canvas" );
            m_planVisible = true;
            m_target = wxString::FromUTF8( fresh->reference )
                       + ( sheet || m_pcbLabel ? wxS( " Reference text" ) : wxString() );
            m_details = WithIntentDetails( details );
            m_thread->Reply( m_turn, m_apply ? wxS( "Ready to apply" ) : wxS( "Preview only" ),
                    WithIntent( MoveSummary( m_target, move, sheet ? 10000.0 : 1e6 ).AfterFirst( '\n' )
                    + wxS( "\n" ) + summary ), m_details,
                    ( m_apply ? CONVERSATION_VIEW::APPLY : 0 ) | CONVERSATION_VIEW::DISCARD | CONVERSATION_VIEW::REVISE );
        }
        catch( const std::exception& )
        {
            const bool pairedReview = m_outputPower.has_value();
            RetireResistorReading();
            ReleaseProposal();
            if( pairedReview )
            {
                m_thread->Reply( m_turn, wxS( "Review expired" ),
                        wxS( "The files and power check could not be matched. Recheck the full power question "
                             "or choose Outputs again for files alone." ) );
                UpdateComposer();
                return;
            }
            if( m_command == PCB_PROJECT_PAD_COMPARISON )
            {
                m_thread->Reply( m_turn, wxS( "Pin comparison unavailable" ),
                        wxS( "The result could not be matched to the current pad and project files. Select the pad again, "
                             "or reopen the saved PCB if its libraries changed." ) );
                UpdateComposer();
                return;
            }
            RestoreDraft();
            m_thread->Reply( m_turn, wxS( "Needs a fresh check" ),
                    wxS( "The result could not be verified. Check the current design and selection, then ask again." ),
                    {}, EditRequestAction() );
            UpdateComposer();
        }
    }

    std::string InspectionCommand() const
    {
        if( IsSchematic() ) return m_hasResistor ? "Inspect selected resistor context" : "Inspect indicator context";
        return m_hasRouteSelection ? "Finish gaps on the selected net" : "Move selected left by 0.25 mm";
    }

    void RetireResistorReading()
    {
        m_openedPin = {};
        m_shownSheetPin.reset();
        if( m_electricalTurn )
        {
            if( m_powerQuestion && m_powerQuestion->turn == m_electricalTurn
                && m_thread->IsLatest( m_electricalTurn ) )
                m_thread->SetActions( m_electricalTurn, CONVERSATION_VIEW::RECHECK_CHOICE,
                                      wxS( "Earlier limits · check your selection" ) );
            else
                m_thread->MarkEarlierReading( m_electricalTurn, wxS( "Earlier electrical check" ) );
            m_electricalTurn = 0;
            m_lastPart.clear();
            m_lastLoad.clear();
            m_lastSheet = nullptr;
        }
        m_peerLocations.clear();
        m_peerReceipts.clear();
        m_resistorReading.reset();
        m_resistorFollowupTurn = 0;
        if( m_resistorReadTurn )
        {
            m_thread->MarkEarlierReading( m_resistorReadTurn );
            m_resistorReadTurn = 0;
        }
    }

    static std::vector<SCHEMATIC_PEER_PIN> CheckedPeerPins( const nlohmann::json& result,
                                                           const nlohmann::json& reading, bool ordinary )
    {
        const bool choices = result.contains( "peer_choices" );
        const auto& entry = result.at( choices ? "peer_choices" : "peer_location" );
        if( choices && ( !ordinary || result.contains( "peer_location" ) || !entry.is_array()
                         || entry.size() < 2 || entry.size() > 8 ) )
            throw std::runtime_error( "invalid pin choices" );
        const auto source = reading.at( "reference" ).get<std::string>();
        const auto& pins = reading.at( "pins" );
        if( source.empty() || !pins.is_array() || pins.size() != 2
            || pins[0].at( "number" ) != "1" || pins[1].at( "number" ) != "2" )
            throw std::runtime_error( "incomplete resistor terminals" );
        std::map<std::pair<std::string, std::string>, std::string> expected;
        for( const auto& terminal : pins )
        {
            const auto sourcePin = terminal.at( "number" ).get<std::string>();
            const auto& peers = terminal.at( "peers" );
            if( !peers.is_array() ) throw std::runtime_error( "invalid resistor terminals" );
            for( const auto& peer : peers )
            {
                const auto ref = peer.at( "reference" ).get<std::string>();
                const auto number = peer.at( "pin" ).get<std::string>();
                if( ref.empty() || ref == source || number.empty()
                    || !expected.emplace( std::make_pair( ref, number ), sourcePin ).second )
                    throw std::runtime_error( "ambiguous resistor terminal" );
            }
        }
        const size_t count = choices ? entry.size() : 1;
        if( ordinary && expected.size() != count )
            throw std::runtime_error( "the locations omit a checked terminal" );

        const auto validId = []( const std::string& id ){
            return KIID::SniffTest( wxString::FromUTF8( id ) ) && id != niluuid.AsStdString()
                   && id[8] == '-' && id[13] == '-' && id[18] == '-' && id[23] == '-'
                   && std::count( id.begin(), id.end(), '-' ) == 4 && id.find_first_of( "ABCDEF" ) == std::string::npos;
        };
        std::vector<SCHEMATIC_PEER_PIN> checked;
        for( size_t i = 0; i < count; ++i )
        {
            const auto& marker = choices ? entry[i] : entry;
            if( !marker.is_object() || marker.size() != 5 )
                throw std::runtime_error( "invalid peer location" );
            SCHEMATIC_PEER_PIN pin{ source, marker.at( "source_pin" ).get<std::string>(),
                                    marker.at( "reference" ).get<std::string>(), marker.at( "number" ).get<std::string>(),
                                    marker.at( "symbol_uuid" ).get<std::string>(), marker.at( "pin_uuid" ).get<std::string>() };
            const auto matched = expected.find( { pin.reference, pin.number } );
            if( matched == expected.end() || matched->second != pin.sourcePin || !validId( pin.symbolUuid )
                || !validId( pin.pinUuid ) || pin.symbolUuid == pin.pinUuid )
                throw std::runtime_error( "the pin location differs from its checked terminal" );
            expected.erase( matched );
            for( const auto& previous : checked )
                if( ( previous.reference == pin.reference ) != ( previous.symbolUuid == pin.symbolUuid )
                    || previous.pinUuid == pin.pinUuid || previous.symbolUuid == pin.pinUuid || previous.pinUuid == pin.symbolUuid )
                    throw std::runtime_error( "the pin locations disagree about their placed identities" );
            if( !ordinary && std::any_of( expected.begin(), expected.end(), [&]( const auto& other ){
                        return other.first.first == pin.reference;
                    } ) ) throw std::runtime_error( "the named peer has multiple terminals" );
            checked.push_back( std::move( pin ) );
        }
        return checked;
    }

    void TraceSheetPin( CONVERSATION_VIEW::ID id )
    {
        if( !id || !IsSchematic() || m_lastSheet.is_null() || m_lastPart.empty()
            || m_peerReceipts.size() != 1 || !m_phase.empty() || m_planVisible
            || id != m_turn || id != m_electricalTurn ) return;
        const auto receipts = m_peerReceipts;
        const auto identity = m_lastSheet;
        const auto question = m_sheetQuestion;
        const auto& [job, digest] = receipts.front();
        try
        {
            const auto result = PinnedPadReceipt( job, digest, 2 * 1024 * 1024 );
            const auto& review = result.at( "sheet_review" );
            auto fresh = m_capture( SHEET_CHECK );
            if( !fresh || !fresh->refusal.empty() || !fresh->schematicInspectionOnly
                || ( question.starts_with( "Check sheet selected." ) && !fresh->selectedSheetSymbol )
                || AssistantIdentity( fresh->revision, "schematic.electrical.inspect", "" ) != identity )
                throw std::runtime_error( "old pin reading" );
            const auto rows = SheetTraceChoices( review, question );
            if( rows.empty() ) throw std::runtime_error( "missing pins" );
            wxArrayString labels;
            for( const auto& [number, net] : rows )
                labels.Add( wxS( "Pin " ) + wxString::FromUTF8( number ) + wxS( "    " )
                            + wxString::FromUTF8( RouteScopeNetName( net ) ) );
            const auto part = m_lastPart == "selected" ? wxString( wxS( "the selected part" ) )
                                                       : wxString::FromUTF8( m_lastPart );
            wxSingleChoiceDialog dialog( this, wxS( "Check connections on " ) + part,
                                         wxS( "Trace a pin" ), labels );
            wxWeakRef<PCB_MOVE_REVIEW> alive( this );
            if( dialog.ShowModal() != wxID_OK || !alive || IsBeingDeleted() ) return;
            // Only a canonical pin number contributes to the new local
            // question. Neither the popup label nor an unsent draft does.
            const auto request = wxString::FromUTF8( PinTraceQuestion( question, rows.at( dialog.GetSelection() ).first ) );
            if( id != m_turn || id != m_electricalTurn || !m_thread->HasAction( id, CONVERSATION_VIEW::TRACE_PIN )
                || m_peerReceipts != receipts || m_lastSheet != identity || m_sheetQuestion != question
                || m_pid || !m_phase.empty() || m_planVisible ) return;
            VerifyPadReports( job / "native", PinnedPadReceipt( job, digest, 2 * 1024 * 1024 ) );
            // StartAssistant captures again after the modal event loop, compares
            // identity and dispatches a new read-only netlist and ERC check.
            StartAssistant( true, identity, request, false, {}, {}, true );
        }
        catch( const std::exception& )
        {
            if( id != m_turn || id != m_electricalTurn ) return;
            RetireResistorReading();
            ShowEntryNotice( wxS( "The sheet, selection or earlier report changed. Ask for the part’s pins again." ) );
        }
    }

    void ShowPeerPin( CONVERSATION_VIEW::ID id, CONVERSATION_VIEW::ACTION action )
    {
        const bool electrical = id && id == m_electricalTurn;
        if( !m_focusPin || m_peerLocations.empty() || !IsSchematic() || m_planVisible
            || ( action == CONVERSATION_VIEW::CHOOSE_PIN ) != ( m_peerLocations.size() > 1 )
            || id != m_turn || id != ( electrical ? m_electricalTurn : m_resistorReadTurn ) ) return;
        const auto offered = m_peerLocations;
        const auto receipts = m_peerReceipts;
        size_t index = 0; // The direct shortcut has exactly one target.
        if( action == CONVERSATION_VIEW::CHOOSE_PIN )
        {
            std::vector<wxString> labels;
            for( const auto& pin : offered )
                labels.push_back( electrical ? wxString::FromUTF8( pin.reference ) + wxS( " pin " ) + wxString::FromUTF8( pin.number )
                                  : wxString::FromUTF8( pin.sourceReference ) + wxS( " pin " ) + wxString::FromUTF8( pin.sourcePin )
                                  + wxS( " → " ) + wxString::FromUTF8( pin.reference ) + wxS( " pin " ) + wxString::FromUTF8( pin.number ) );
            wxWeakRef<PCB_MOVE_REVIEW> self( this );
            const int chosen = m_thread->ChoosePin( id, labels );
            // The native popup processes events, including editor changes and closing the pane.
            if( !self || chosen < 0 || static_cast<size_t>( chosen ) >= offered.size()
                || m_peerLocations != offered || m_peerReceipts != receipts
                || id != m_turn || id != ( electrical ? m_electricalTurn : m_resistorReadTurn ) ) return;
            index = static_cast<size_t>( chosen );
        }
        const auto& pin = offered[index];
        if( electrical )
        {
            try
            {
                if( receipts.size() != 1 || m_lastSheet.is_null() || !pin.sheetReading )
                    throw std::runtime_error( "missing sheet reading" );
                const auto& [job, digest] = receipts.front();
                const auto result = PinnedPadReceipt( job, digest, 2 * 1024 * 1024 );
                VerifyPadReports( job / "native", result );
                const auto& review = result.at( "sheet_review" );
                const auto fresh = m_capture( SHEET_CHECK );
                if( !fresh || !fresh->refusal.empty() || !fresh->schematicInspectionOnly
                    || ( m_sheetQuestion.starts_with( "Check sheet selected." ) && !fresh->selectedSheetSymbol )
                    || AssistantIdentity( fresh->revision, "schematic.electrical.inspect", "" ) != m_lastSheet
                    || SheetPinLocations( review ) != offered || m_peerLocations != offered
                    || receipts != m_peerReceipts || id != m_turn || id != m_electricalTurn
                    || !m_thread->HasAction( id, action ) || !m_focusPin( pin ) )
                    throw std::runtime_error( "sheet pin unavailable" );
                if( id != m_turn || id != m_electricalTurn || m_peerLocations != offered
                    || m_peerReceipts != receipts ) return;
                m_shownSheetPin = pin;
                const bool named = !ShownPinContext( review, offered, pin ).empty();
                const bool choosing = m_powerQuestion && m_powerQuestion->turn == id;
                wxString hint = !named
                        ? wxString( wxS( "Location only. Select a part for a new question." ) )
                        : wxS( "Ask “What drives it?” to check " ) + wxString::FromUTF8( pin.reference + "." + pin.number )
                          + wxS( ". Selection unchanged." );
                wxString handoff;
                if( named && m_request->GetValue().empty() && !PadComparisonDraft( "", pin.reference, pin.number ).empty()
                    && wxGetEnv( wxS( "COPPERPATH_NATIVE_PCB_HANDOFF" ), &handoff ) && handoff == wxS( "available" ) )
                    hint += wxS( "\nOpen PCB to draft a check of the matching pad. The design stays unchanged." );
                if( IsRoutedPowerCheck( m_sheetQuestion ) && m_inspectionDraft.Matches( id ) )
                    hint += wxS( "\nEdit request restores the supply pins and limit." );
                if( choosing )
                    hint = wxS( "Click the body of " ) + wxString::FromUTF8( pin.reference )
                         + wxS( ", then choose Check selected part to use the same limits." );
                m_thread->Reply( id, wxS( "Showing " ) + wxString::FromUTF8( pin.reference ) + wxS( " pin " )
                                + wxString::FromUTF8( pin.number ), hint + wxS( "\n\nEarlier check · " )
                                + wxString::FromUTF8( review.at( "summary" ).get<std::string>() ),
                                wxString::FromUTF8( review.at( "details" ).get<std::string>() ),
                                action | ( review.contains( "pin_choices" ) ? CONVERSATION_VIEW::TRACE_PIN : 0ULL )
                                       | ( choosing ? CONVERSATION_VIEW::RECHECK_CHOICE : 0ULL )
                                       | ( IsRoutedPowerCheck( m_sheetQuestion ) ? EditRequestAction() : 0ULL ) );
            }
            catch( const std::exception& )
            {
                if( id != m_turn || id != m_electricalTurn ) return;
                RetireResistorReading();
                ShowEntryNotice( wxS( "This pin is hidden or the sheet or reading changed. Ask again on the current sheet." ) );
            }
            return;
        }
        try
        {
            const auto fresh = m_capture( "Inspect selected resistor context" );
            if( !fresh || !fresh->refusal.empty() || fresh->selectedResistor != pin.sourceReference
                || m_assistantSheet.empty() || IndicatorSourceHash( *fresh ) != m_assistantSheet )
                throw std::runtime_error( "resistor context changed" );
            for( const auto& [job, digest] : receipts )
            {
                const auto result = job / "checked-result.json";
                if( std::filesystem::canonical( job ) != job
                    || std::filesystem::symlink_status( job / "cancel" ).type() != std::filesystem::file_type::not_found
                    || !std::filesystem::is_regular_file( std::filesystem::symlink_status( result ) )
                    || !DigestMatches( ReadResult( wxString::FromUTF8( result.string() ), 2 * 1024 * 1024 ), digest ) )
                    throw std::runtime_error( "resistor reading changed" );
            }
            if( m_peerLocations != offered || receipts.empty() || receipts != m_peerReceipts || id != m_turn
                || id != m_resistorReadTurn || !m_thread->HasAction( id, action ) ) return;
            if( !m_focusPin( pin ) ) throw std::runtime_error( "pin unavailable" );
            if( m_peerLocations != offered || id != m_turn || id != m_resistorReadTurn ) return;
            m_thread->Reply( id, wxS( "Showing " ) + wxString::FromUTF8( pin.reference ) + wxS( " pin " )
                                + wxString::FromUTF8( pin.number ), m_understood, m_intentDetails, action );
        }
        catch( const std::exception& )
        {
            if( id != m_turn || id != m_resistorReadTurn ) return;
            RetireResistorReading();
            m_thread->Reply( id, wxS( "Pin could not be located" ), m_understood
                    + wxS( "\nSelect the resistor and choose Resistor details for a fresh reading." ), m_intentDetails );
        }
    }

    static nlohmann::json AssistantIdentity( const REVISION& revision, const std::string& operation,
                                             const std::string& reference )
    {
        const auto delimiter = revision.document.rfind( '@' );
        if( delimiter == std::string::npos ) throw std::runtime_error( "missing editor identity" );
        return { { "instance", revision.document }, { "document", revision.document.substr( 0, delimiter ) },
                 { "revision_sha256", Sha256Hex( revision.live, operation == "pcb.net.inspect" || operation == "pcb.snapshot.inspect" ) },
                 { "saved_sha256", nlohmann::json::parse( revision.saved ) },
                 { "operation", operation }, { "target", revision.selection }, { "reference", reference } };
    }

    struct SUPPLY_READING
    {
        CONVERSATION_VIEW::ID turn;
        nlohmann::json identity;
        std::filesystem::path job;
        std::string digest;
        std::vector<SUPPLY_PAD> pads;
        size_t next = 0;
    };

    void CheckWidthFit( CONVERSATION_VIEW::ID id )
    {
        if( !m_request->IsEmpty() )
        {
            ShowEntryNotice( wxS( "Send or clear the draft before checking the trial." ) );
            return;
        }
        try
        {
            const auto reading = *m_traceReading;
            const auto receipt = PinnedPadReceipt( reading.job, reading.hash, 128 * 1024 );
            if( m_netReader || IsSchematic() || !m_phase.empty() || m_command != PCB_NET_INSPECTION
                || !m_thread->IsLatest( id ) || reading.identity != m_localReadSelection
                || receipt.at( "snapshot_sha256" ) != reading.identity.at( "revision_sha256" )
                || receipt.at( "provider" ) != "local" || !receipt.at( "trace_review" ).contains( "trial_min_nm" )
                || RevisedTrace( m_localReadMessage, "Check trial fit" ).empty() )
                throw std::runtime_error( "stale trial" );
            StartAssistant( true, reading.identity, wxS( "Check trial fit" ) );
        }
        catch( const std::exception& )
        {
            m_thread->RemoveAction( id, CONVERSATION_VIEW::CHECK_WIDTH_FIT );
            ShowEntryNotice( wxS( "This comparison expired. Select the pad and repeat your width and drop question." ) );
        }
    }

public:
    // Recheck the saved comparison as well as the open reports before
    // display and again when an operator follows a pin from this answer.
    static void SavedWiringEvidence( const std::filesystem::path& job, const nlohmann::json& result )
    {
        const auto base = job / "saved-wiring";
        const auto& review = result.at( "sheet_review" );
        if( !review.contains( "saved_wiring" ) )
        {
            if( std::filesystem::symlink_status( base ).type() != std::filesystem::file_type::not_found )
                throw CAPTURE_REFUSAL( "Review both schematic versions again." );
            return;
        }
        const auto& hashes = review.at( "saved_wiring" );
        if( !hashes.is_object() || hashes.size() != 2 || review.contains( "board_drc_sha256" )
            || review.contains( "trial_marking" ) || review.contains( "pin_choices" ) )
            throw CAPTURE_REFUSAL( "The saved wiring check is incomplete. Check the sheet again." );
        const auto request = nlohmann::json::parse( ValueFile( job / "request.json",
                result.at( "request_sha256" ).get<std::string>(), 32 * 1024 ) );
        const auto& identity = request.at( "identity" );
        const auto leaf = std::filesystem::path( identity.at( "document" ).get<std::string>() ).filename();
        if( leaf.extension() != ".kicad_sch" || identity.at( "operation" ) != "schematic.electrical.inspect"
            || identity.at( "revision_sha256" ) != result.at( "snapshot_sha256" ) )
            throw CAPTURE_REFUSAL( "The sheet changed. Check the open drawing again." );
        ValueFile( base / "source" / leaf, identity.at( "saved_sha256" ).at( leaf.string() ).get<std::string>(),
                   512 * 1024 );
        ValueFile( job / "native" / "source" / leaf, result.at( "snapshot_sha256" ).get<std::string>(), 512 * 1024 );
        ValueFile( base / "source-netlist.net", hashes.at( "netlist" ).get<std::string>(), 2 * 1024 * 1024 );
        ValueFile( base / "source-erc.json", hashes.at( "erc" ).get<std::string>(), 2 * 1024 * 1024 );
    }

    static std::vector<int> WidthTrialEvidence( const std::filesystem::path& job,
                                               const nlohmann::json& identity, const nlohmann::json& review,
                                               bool paired = false )
    {
        namespace fs = std::filesystem;
        const auto& fit = review.at( "fit" );
        const auto& reports = fit.at( "reports" );
        const auto& widths = fit.at( "widths_nm" );
        const auto& state = fit.at( "state" );
        auto invalid = []{ throw CAPTURE_REFUSAL( "The trial or its KiCad reports changed. Repeat the width check." ); };
        // Both callers first recheck the entire live identity. Detached inputs use the
        // saved filename, never the editor instance suffix. A real filename may contain '@'.
        const auto& document = identity.at( "document" ).get_ref<const std::string&>();
        const auto& instance = identity.at( "instance" ).get_ref<const std::string&>();
        const auto delimiter = instance.rfind( '@' );
        if( delimiter == instance.npos || instance.substr( 0, delimiter ) != document
            || delimiter + 1 == instance.size() || instance.find_first_not_of( "0123456789", delimiter + 1 ) != instance.npos
            || !fs::path( document ).is_absolute() || fs::path( document ).extension() != ".kicad_pcb" )
            invalid();
        size_t count = widths.size();
        if( paired )
        {
            const auto& back = fit.at( "return_widths_nm" );
            const auto& floor = review.at( "trial_min_nm" );
            if( !back.is_array() || back.empty() || state != "clear" || reports.size() != 2
                || back.size()+1 != ReadFabricationLocation( review.at( "return_path" ), true ).path.size()
                || count + back.size() > 128 || !floor.is_number_unsigned() || floor == 0 || floor > 10000000u
                || !fit.at( "margin_uv" ).is_number_unsigned() || fit.at( "margin_uv" ) > 999999u
                || floor.get<unsigned>() % 1000 || fit.at( "return_net" ) == identity.at( "reference" )
                || !fit.at( "return_net" ).is_string() || fit.at( "return_net" ).get_ref<const std::string&>().empty() )
                invalid();
            for( const auto* leg : { &widths, &back } )
                for( const auto& w : *leg )
                    if( !w.is_number_unsigned() || w < floor || w > 2000000000u ) invalid();
            count += back.size();
        }
        if( !reports.is_object() || ( reports.size() != 2 && reports.size() != 4 )
            || ( state != "clear" && state != "trial" && state != "source" )
            || !widths.is_array() || widths.empty() || widths.size() > 256
            || widths.size() + 1 != ReadFabricationLocation( review.at( "location" ), true ).path.size()
            || !fit.at( "changed" ).is_number_unsigned() || fit.at( "changed" ) == 0
            || fit.at( "changed" ) > count || !review.contains( "trial_min_nm" ) )
            invalid();
        std::vector<int> result;
        for( const auto& width : widths )
        {
            if( !width.is_number_unsigned() || width == 0 || width > 2000000000u ) invalid();
            result.push_back( width.get<int>() );
        }
        auto verify = [&]( const fs::path& file, const nlohmann::json& pin, size_t limit ){
            if( fs::canonical( file ) != file || !fs::is_regular_file( fs::symlink_status( file ) )
                || !DigestMatches( ReadResult( wxString::FromUTF8( file.string() ), limit ), pin.get<std::string>() ) )
                invalid();
        };
        for( const auto* phase : { "source", "candidate", "protected-artwork/source", "protected-artwork/candidate" } )
        {
            if( reports.size() == 2 && std::string_view( phase ).starts_with( "protected-" ) ) continue;
            const auto folder = ( paired ? job / "copper" : job ) / "native" / phase;
            const auto& record = reports.at( phase );
            verify( folder / "drc.json", record.at( "drc" ), 2 * 1024 * 1024 );
            verify( folder / "inputs" / fs::path( document ).filename(), record.at( "board" ), 512 * 1024 );
        }
        if( reports.at( "source" ).at( "board" ) == reports.at( "candidate" ).at( "board" ) ) invalid();
        return result;
    }

    // Only the local, completed two-copy run can supply an editor preview.
    // Re-read both reports and their actual inputs again at the decision boundary.
    static CHECKED_PCB CheckedWidthBoards( const std::filesystem::path& job, const std::string& hash,
                                           const nlohmann::json& identity )
    {
        namespace fs = std::filesystem;
        const auto result = PinnedPadReceipt( job, hash, 128 * 1024 );
        const bool paired = result.contains( "loop_paths" );
        const auto& review = result.at( paired ? "loop_paths" : "trace_review" );
        const auto& fit = review.at( "fit" );
        const auto& reports = fit.at( "reports" );
        const auto& decision = result.at( "decision" );
        const auto request = nlohmann::json::parse( ValueFile( job / "request.json",
                             result.at( "request_sha256" ).get<std::string>(), 32 * 1024 ) );
        const auto leaf = fs::path( identity.at( "document" ).get<std::string>() ).filename();
        const auto& saved = identity.at( "saved_sha256" );
        const auto stem = leaf.stem().string();
        auto invalid = []{ throw CAPTURE_REFUSAL( "Only a clear, current width trial can change a track." ); };
        const auto& message = request.at( "message" ).get_ref<const std::string&>();
        if( paired )
        {
            std::array<std::string,4> terminals;
            if( result.contains( "trace_review" ) || result.contains( "net_path" )
                || request.at( "phase" ) != "inspect" || result.at( "phase" ) != "inspect"
                || !message.starts_with( DC_EXTRA_PREFIX ) || ExtraDropQuestion( message, &terminals ) != message
                || message.find( ", limit " ) == message.npos || message.find( ", compare " ) != message.npos
                || fit.at( "terminals" ) != nlohmann::json( terminals ) )
                invalid();
            if( result.contains( "inspected_erc_sha256" ) || result.contains( "inspected_netlist_sha256" ) )
                VerifyPadReports( job / "native", result );
        }
        else if( !message.starts_with( "Check trace fit at " ) ) invalid();
        if( request.at( "identity" ) != identity || identity.at( "operation" ) != "pcb.net.inspect"
            || result.at( "snapshot_sha256" ) != identity.at( "revision_sha256" )
            || decision.at( "operation" ) != "pcb.net.inspect" || decision.at( "status" ) != "answered"
            || decision.at( "parameters" ).at( "net" ) != identity.at( "reference" )
            || !decision.at( "command" ).is_null() || decision.at( "requires_editor_approval" ) != false
            || result.at( "provider" ) != "local" || result.at( "metrics" ).at( "request_count" ) != 0
            || fit.at( "state" ) != "clear" || reports.size() != 2 || !saved.is_object()
            || saved.size() != 3 || !saved.contains( leaf.string() ) || !saved.contains( stem+".kicad_pro" )
            || !saved.contains( stem+".kicad_sch" ) ) invalid();
        WidthTrialEvidence( job, identity, review, paired );
        ValueFile( job / "snapshot.kicad_pcb", identity.at( "revision_sha256" ), 512 * 1024 );
        nlohmann::json disabled;
        auto checked = [&]( const char* role ){
            const auto base = ( paired ? job / "copper" : job ) / "native" / role;
            const auto& pins = reports.at( role );
            const auto inputs = base / "inputs";
            const std::set<std::string> names{ leaf.string(), stem+".kicad_pro", stem+".kicad_sch" };
            PROJECT_COPY::FD directory( open( inputs.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
            if( directory.fd < 0 || fs::canonical( inputs ) != inputs || PROJECT_COPY::Names( directory.fd ) != names )
                invalid();
            const auto report = nlohmann::json::parse( ValueFile( base / "drc.json", pins.at( "drc" ), 2 * 1024 * 1024 ) );
            if( report.at( "kicad_version" ) != "10.0.8" || report.at( "source" ) != leaf.string()
                || report.at( "included_severities" ) != nlohmann::json::array({ "error", "warning", "exclusion" })
                || !report.at( "ignored_checks" ).is_array()
                || fit.at( "ignored" ) != report.at( "ignored_checks" ).size() ) invalid();
            if( disabled.is_null() ) disabled = report.at( "ignored_checks" );
            if( report.at( "ignored_checks" ) != disabled ) invalid();
            for( auto field : { "violations", "unconnected_items", "schematic_parity" } )
                if( report.at( field ) != nlohmann::json::array() ) invalid();
            for( const auto& suffix : { ".kicad_pro", ".kicad_sch" } )
                ValueFile( base / "inputs" / ( stem+suffix ), saved.at( stem+suffix ), 512 * 1024 );
            const auto board = ValueFile( inputs / leaf, pins.at( "board" ), 512 * 1024 );
            struct stat opened{}, named{};
            if( fstat( directory.fd, &opened ) || lstat( inputs.c_str(), &named )
                || !PROJECT_COPY::SameEntry( opened, named ) || fs::canonical( inputs ) != inputs
                || PROJECT_COPY::Names( directory.fd ) != names ) invalid();
            return board;
        };
        return { checked( "source" ), checked( "candidate" ) };
    }

private:
    void OfferWidthChange( const FABRICATION_LOCATION& frame, const nlohmann::json& receipt )
    {
        const auto& review = receipt.at( frame.pairedReturn ? "loop_paths" : "trace_review" );
        const auto& fit = review.at( "fit" );
        if( fit.at( "state" ) != "clear" || !m_enabled || !IsEnabled() || !m_routeApply || !m_save || m_projectFootprints || m_netReader
            || !m_widthShown || !m_traceReading || !m_request->IsEmpty() || !m_thread->IsLatest( m_turn ) )
            return;
        const auto reading = *m_traceReading;
        try
        {
            const auto fresh = m_capture( PCB_WIDTH_REVIEW );
            if( !fresh || !fresh->refusal.empty() || !fresh->changeWidths || !m_widthShown()
                || AssistantIdentity( fresh->revision, "pcb.net.inspect", fresh->reference ) != reading.identity )
                throw std::runtime_error( "context" );
            auto checked = CheckedWidthBoards( reading.job, reading.hash, reading.identity );
            checked.request = RequestRecord( *fresh );
            WIDTH_CHANGE change{ fresh->revision.selection, fresh->reference, Sha256Hex( fresh->revision.live ),
                    Sha256Hex( checked.before ), Sha256Hex( checked.after ), reading.hash, frame.path,
                    frame.trialWidths, fit.at( "changed" ).get<size_t>() };
            if( frame.pairedReturn )
                change.paired = RETURN_WIDTHS{ fit.at( "return_net" ).get<std::string>(),
                        fit.at( "terminals" ).get<std::array<std::string,4>>(), frame.neighbour,
                        frame.returnWidths, review.at( "trial_min_nm" ).get<int>() };
            std::string replay;
            if( !change.Matches( fresh->revision ) ||
                fresh->changeWidths( *fresh, change, checked, false, {}, replay ) != APPLY_RESULT::VERIFIED )
                throw std::runtime_error( "replay" );
            const auto bounds = std::minmax_element( change.widths.begin(), change.widths.end() );
            wxString sizes = Millimetres( *bounds.first, 1e6 );
            if( *bounds.first != *bounds.second ) sizes += wxS( "–" ) + Millimetres( *bounds.second, 1e6 );
            const wxString message = ( change.paired ? wxString::Format(
                wxS( "%s and %s · %zu sections on F.Cu.\nMinimum %s mm. Model margin ≥ %u µV.\nWider tracks and side branches stay as drawn.\n" ),
                wxString::FromUTF8( change.net ), wxString::FromUTF8( change.paired->net ), change.changed,
                Millimetres( change.paired->floor, 1e6 ), fit.at( "margin_uv" ).get<unsigned>() ) : wxString::Format(
                wxS( "%s · widen %zu section%s on F.Cu.\nFinal path widths · %s mm. Amber shows the new edges. The path stays in place.\n" ),
                wxString::FromUTF8( change.net ), change.changed, change.changed == 1 ? wxS( "" ) : wxS( "s" ), sizes ) )
                + wxString::Format( wxS( "No reported conflicts · %zu checks disabled. " ), fit.at( "ignored" ).get<size_t>() )
                + ( change.paired ? wxS( "Ideal DC only. Check margin, heat and fabrication." )
                                  : wxS( "DC estimate only. Check heat and switching limits." ) );
            m_ticket = m_gate.Begin( fresh->revision );
            if( !m_gate.Receive( m_ticket, fresh->revision, change ) )
                throw std::runtime_error( "expired" );
            m_command = PCB_WIDTH_REVIEW;
            m_checked = std::move( checked );
            m_details = m_understood + wxS( "\n\n" ) + m_intentDetails;
            m_planVisible = true;
            m_thread->SetApplyLabel( m_turn, wxS( "Apply widths" ) );
            m_thread->Reply( m_turn, change.paired ? wxS( "Review both paths" ) : wxS( "Review track widths" ),
                             change.paired ? m_understood.BeforeFirst( '\n' ) + "\n" + message : message, m_details,
                             CONVERSATION_VIEW::APPLY | CONVERSATION_VIEW::DISCARD, true );
            UpdateComposer();
        }
        catch( const std::exception& )
        {
            if( m_command == PCB_WIDTH_REVIEW ) ReleaseProposal();
            ShowEntryNotice( wxS( "Preview only. Applying needs a visible, unlocked front path, the saved Default rules and current checks." ) );
        }
    }

    void ShowMeasuredTrace( CONVERSATION_VIEW::ID id )
    {
        constexpr auto action = CONVERSATION_VIEW::LOCATE_FINDING;
        const bool comparison = m_command == PCB_LIVE_DISTANCES || m_command == PCB_SNAPSHOT_REVIEW;
        try
        {
            const auto reading = *m_traceReading;
            const auto receipt = PinnedPadReceipt( reading.job, reading.hash, 128 * 1024 );
            if( comparison )
            {
                const bool saved = m_command == PCB_SNAPSHOT_REVIEW;
                const std::string operation = saved ? "pcb.snapshot.inspect" : "pcb.placement.measure";
                const auto paths = ReadComparedPaths( receipt, m_localReadMessage, operation );
                const auto request = ValueFile( reading.job / "request.json",
                        receipt.at( "request_sha256" ).get<std::string>(), 32 * 1024 );
                ValueFile( reading.job / "snapshot.kicad_pcb", receipt.at( "snapshot_sha256" ).get<std::string>(),
                           PcbInspectionLimit( m_netReader ),
                           saved ? HASH_INPUT::NET_READING : HASH_INPUT::DOCUMENT );
                const auto current = m_capture( m_command );
                if( request != m_jobRequest || !current || !current->refusal.empty() || IsSchematic()
                    || !m_focusFinding || !m_phase.empty() || m_localReadTurn != id || !m_thread->IsLatest( id )
                    || !m_thread->HasAction( id, action ) || !m_traceReading || reading.identity != m_localReadSelection
                    || !current->reference.empty() || !current->revision.selection.empty()
                    || AssistantIdentity( current->revision, operation, "" ) != reading.identity
                    || receipt.at( "snapshot_sha256" ) != reading.identity.at( "revision_sha256" )
                    || !m_focusFinding( paths ) )
                    throw std::runtime_error( "Comparison changed" );
                return;
            }
            const bool fromNet = receipt.contains( "net_path" );
            const auto current = m_capture( PCB_NET_INSPECTION );
            if( !current || !current->refusal.empty() || !m_focusFinding || IsSchematic()
                || !m_phase.empty() || m_command != PCB_NET_INSPECTION
                || ( fromNet ? !current->selectedPad || m_netReadTurn != id : m_localReadTurn != id )
                || AssistantIdentity( current->revision, "pcb.net.inspect", current->reference ) != reading.identity
                || receipt.at( "snapshot_sha256" ) != reading.identity.at( "revision_sha256" )
                || receipt.at( "decision" ).at( "operation" ) != "pcb.net.inspect" )
                throw std::runtime_error( "selection changed" );
            const bool loop = receipt.contains( "loop_paths" );
            const auto& review = receipt.at( loop ? "loop_paths" : fromNet ? "net_path" : "trace_review" );
            auto frame = ReadFabricationLocation( review.at( "location" ), true );
            frame.measuredSelection = true;
            if( !loop && review.contains( "fit" ) )
                frame.trialWidths = WidthTrialEvidence( reading.job, reading.identity, review );
            else if( loop || review.contains( "neighbour" ) )
            {
                const auto peer = ReadFabricationLocation( review.at( loop ? "return_path" : "neighbour" ), true );
                if( peer.path.empty() || ( !loop && peer.path.size() != 2 ) )
                    throw std::runtime_error( "neighbour unavailable" );
                frame.pairedReturn = loop;
                frame.neighbour = peer.path;
                if( loop && review.contains( "fit" ) )
                {
                    CheckedWidthBoards( reading.job, reading.hash, reading.identity );
                    const auto& fit = review.at( "fit" );
                    frame.trialWidths = fit.at( "widths_nm" ).get<std::vector<int>>();
                    frame.returnWidths = fit.at( "return_widths_nm" ).get<std::vector<int>>();
                }
                for( size_t i : { 0u, 1u } )
                {
                    frame.bounds[i] = std::min( frame.bounds[i], peer.bounds[i] );
                    frame.bounds[i+2] = std::max( frame.bounds[i+2], peer.bounds[i+2] );
                }
            }
            if( frame.path.empty() || !m_traceReading || id != m_turn || !m_thread->HasAction( id, action )
                || !m_focusFinding( frame ) )
                throw std::runtime_error( "path unavailable" );
            if( !frame.trialWidths.empty() ) OfferWidthChange( frame, receipt );
        }
        catch( const std::exception& )
        {
            if( id == m_turn )
            {
                m_thread->RemoveAction( id, action );
                m_thread->RemoveAction( id, CONVERSATION_VIEW::CHECK_WIDTH_FIT );
                if( m_clearMeasuredPath ) m_clearMeasuredPath();
                m_traceReading.reset();
                ShowEntryNotice( comparison ? wxS( "I can’t verify both paths now. Use Edit request to check them again." )
                                 : wxS( "I can’t verify that path now. Select the pad or track again and repeat the check." ) );
            }
        }
    }

    void RetireContactReading()
    {
        if( !m_contactTurn ) return;
        const auto id = m_contactTurn;
        m_contactTurn = 0;
        if( m_supplyReading && m_supplyReading->turn == id ) m_supplyReading.reset();
        m_thread->SetActions( id, m_inspectionDraft.Matches( id ) ? CONVERSATION_VIEW::REVISE : 0,
                              wxS( "Earlier pad labels · recheck the PCB" ) );
    }

    void RetireZoneReading()
    {
        if( !m_layoutOnly || !m_supplyReading ) return;
        m_thread->RemoveAction( m_supplyReading->turn, CONVERSATION_VIEW::SELECT_POWER_PAD );
        m_supplyReading.reset();
    }

    void ShowZoneReading( const nlohmann::json& review, std::optional<size_t> selected )
    {
        const auto& reading = *m_supplyReading;
        const auto turn = reading.turn;
        const auto action = CONVERSATION_VIEW::SELECT_POWER_PAD;
        const auto next = reading.pads.at( reading.next ).Label();
        const bool returning = review.at( "role" ) == "return";
        wxString title = wxS( "No drop estimate" );
        wxString text = wxString::FromUTF8( review.at( "counts" ).get<std::string>() );
        wxString details;
        if( selected )
        {
            const auto& row = review.at( "pads" ).at( *selected );
            title = reading.pads.at( *selected ).Label() + wxS( " · No drop estimate" );
            text = wxString::FromUTF8( row.at( "summary" ).get<std::string>() );
            for( const auto& item : row.at( "details" ) )
                details += wxString::FromUTF8( item.get<std::string>() ) + wxS( "\n" );
        }
        else
        {
            text += wxS( " Fill can carry current outside the tracks.\n" );
            text += returning ? wxS( "Inspect the return at " ) : wxS( "Inspect the feed at " );
            text += reading.pads[0].Label() + wxS( " and " ) + reading.pads[1].Label() + wxS( "." );
        }
        details += wxS( "Stored copper samples only. No connectivity, voltage or current rating verified." );
        if( selected ) text += wxS( " Connectivity unverified." );
        m_thread->Reply( turn, title, text, details, action | EditRequestAction() );
        m_thread->SetFindingTarget( turn, next, action, selected.has_value() );
        m_thread->SetActionTip( turn, action, wxS( "Select this pad in the open copy and show its local fill observations." ) );
        UpdateComposer();
    }

    void ShowSupplyPad( CONVERSATION_VIEW::ID id )
    {
        constexpr auto action = CONVERSATION_VIEW::SELECT_POWER_PAD;
        if( !m_supplyReading || id != m_supplyReading->turn || !m_thread->HasAction( id, action )
            || !m_findPad || IsSchematic() || m_planVisible || !m_phase.empty() ) return;
        const bool live = !m_netReader;
        const bool direct = m_netReader && !m_layoutOnly
                            && !wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr );
        if( ( m_layoutOnly || live || direct ) && !m_request->IsEmpty() )
        {
            ShowEntryNotice( wxS( "Send or clear this draft before changing the selection." ) );
            return;
        }
        try
        {
            const auto reading = *m_supplyReading;
            const auto receipt = PinnedPadReceipt( reading.job, reading.digest, 64 * 1024 );
            const bool bypass = receipt.contains( "bypass_pad" );
            const bool zone = receipt.contains( "zone_review" );
            if( zone != m_layoutOnly || ( zone && !m_thread->IsLatest( id ) ) )
                throw std::runtime_error( "wrong pad review" );
            if( live && ( !m_routeApply || m_projectFootprints || zone || bypass || !m_thread->IsLatest( id )
                          || !receipt.contains( "contact_pads" )
                          || receipt.at( "decision" ).at( "operation" ) != "pcb.contacts.compare" ) )
                throw std::runtime_error( "wrong contact comparison" );
            if( direct && ( !m_thread->IsLatest( id ) || bypass || !receipt.contains( "power_pads" ) ) )
                throw std::runtime_error( "wrong direct supply review" );
            const auto question = ( live || direct ) ? receipt.at( "decision" ).at( "parameters" ).at( "question" ).get<std::string>()
                                       : std::string{};
            const bool inspectNet = bypass || zone;
            const auto current = m_capture( inspectNet ? PCB_NET_INSPECTION : live ? PCB_LIVE_CONTACTS : PCB_SNAPSHOT_REVIEW );
            if( !current || !current->refusal.empty()
                || ( bypass && ( !current->selectedPad || id != m_localReadTurn || !m_thread->IsLatest( id ) ) )
                || ( zone && !current->selectedPad )
                || AssistantIdentity( current->revision, inspectNet ? "pcb.net.inspect"
                                      : live ? "pcb.contacts.compare" : "pcb.snapshot.inspect",
                                      inspectNet ? current->reference : "" ) != reading.identity
                || ( !zone && SupplyPads( receipt ) != reading.pads )
                || id != m_turn || !m_thread->HasAction( id, action ) )
                throw std::runtime_error( "supply review expired" );
            const auto& pad = reading.pads.at( reading.next );
            std::string selected;
            if( zone ) m_zoneDestination = wxString::FromUTF8( pad.uuid );
            auto error = m_findPad( wxString::FromUTF8( pad.reference ), wxString::FromUTF8( pad.number ), pad.uuid, selected, question );
            m_zoneDestination.clear();
            if( !m_supplyReading || id != m_turn || !m_thread->HasAction( id, action ) ) return;
            if( !error.empty() )
            {
                ShowEntryNotice( error );
                return;
            }
            if( selected != pad.uuid ) throw std::runtime_error( "different supply pad" );
            if( live || direct )
            {
                const auto after = m_capture( live ? PCB_LIVE_CONTACTS : PCB_SNAPSHOT_REVIEW );
                if( !after || !after->refusal.empty()
                    || AssistantIdentity( after->revision, live ? "pcb.contacts.compare" : "pcb.snapshot.inspect", "" ) != reading.identity
                    || !m_supplyReading || id != m_turn || !m_thread->HasAction( id, action ) )
                    throw std::runtime_error( "PCB changed during contact selection" );
            }
            m_notice->Hide();
            if( bypass )
            {
                // The original power question belongs to the device, not this newly selected capacitor.
                m_localReadTurn = 0;
                m_supplyReading.reset();
                m_thread->Reply( id, wxS( "Selected " ) + pad.Label() + wxS( " · capacitor on the PCB" ),
                                 wxString::FromUTF8( receipt.at( "decision" ).at( "summary" ).get<std::string>() ),
                                 IntentDetails( receipt.at( "decision" ) ), 0 );
                UpdateComposer();
                return;
            }
            const auto next = ( reading.next + 1 ) % reading.pads.size();
            if( zone )
            {
                auto expected = reading.identity;
                expected["target"] = pad.uuid;
                expected["reference"] = receipt.at( "zone_review" ).at( "net" );
                const auto after = m_capture( PCB_NET_INSPECTION );
                if( !after || !after->selectedPad || !after->refusal.empty()
                    || AssistantIdentity( after->revision, "pcb.net.inspect", after->reference ) != expected
                    || !m_supplyReading || m_supplyReading->turn != id || !m_thread->HasAction( id, action ) )
                    throw std::runtime_error( "changed while selecting contact" );
                m_supplyReading->identity = std::move( expected );
                m_supplyReading->next = next;
                ShowZoneReading( receipt.at( "zone_review" ), reading.next );
                return;
            }
            m_supplyReading->next = next;
            m_thread->Reply( id, wxS( "Selected " ) + pad.Label() + ( direct ? wxS( " · open PCB, saved sheet" )
                                  : live ? wxS( " · open PCB" ) : wxS( " · PCB snapshot" ) ),
                             wxString::FromUTF8( receipt.at( "decision" ).at( "summary" ).get<std::string>() ),
                             IntentDetails( receipt.at( "decision" ) ), action |
                             ( live && m_inspectionDraft.Matches( id ) ? CONVERSATION_VIEW::REVISE : 0 ) );
            m_thread->SetFindingTarget( id, reading.pads[next].Label(), action, reading.pads.size() > 1 );
            UpdateComposer();
        }
        catch( const std::exception& )
        {
            m_zoneDestination.clear();
            if( id != m_turn ) return;
            if( live ) RetireContactReading();
            else
            {
                m_supplyReading.reset();
                m_thread->RemoveAction( id, action );
            }
            ShowEntryNotice( direct ? wxS( "This review changed. Keep any edits, then ask again on the saved project." )
                                  : live ? wxS( "The PCB or pin list changed. Send your list again to check the open board." )
                                  : wxS( "The pad or review changed. Select the original pad and ask again. Reopen the snapshot if saved files changed." ) );
        }
    }

    bool PadReadingCurrent()
    {
        if( !m_padReading || m_padReading->turn != m_turn ) return false;
        const auto current = m_capture( m_projectSymbols ? PCB_PROJECT_PAD_COMPARISON : PCB_NET_INSPECTION );
        if( !current || !current->refusal.empty() || !current->selectedPad
            || AssistantIdentity( current->revision, "pcb.net.inspect", current->reference ) != m_padReading->identity )
            return false;
        if( m_projectSymbols )
            VerifyPadReports( m_padReading->job / "native", ReadPadReceipt(), true );
        return true;
    }

    CONVERSATION_VIEW::ACTION_MASK PadReadingActions() const
    {
        if( !m_padReading || m_padReading->turn != m_turn || m_padReading->job.empty() ) return 0;
        if( m_projectFootprints )
            return m_projectSymbols && !m_padHandoffTurn ? CONVERSATION_VIEW::OPEN_PROJECT_SHEET : 0u;
        CONVERSATION_VIEW::ACTION_MASK actions = m_padHandoffTurn ? 0u : CONVERSATION_VIEW::OPEN_PAD_SHEET;
        if( m_padReading->text.onlyValueDiffers && m_padProperties
            && m_padProperties( m_padReading->identity.at( "target" ).get<std::string>(), m_padReading->footprint, false ) )
            actions |= CONVERSATION_VIEW::PAD_PROPERTIES;
        if( m_padValue && !m_padHandoffTurn && m_padReading->text.valueChange && m_valueReviewTurn != m_turn )
        {
            const auto& change = *m_padReading->text.valueChange;
            if( m_padValue( change, nullptr, false, {} ) == APPLY_RESULT::VERIFIED )
                actions |= CONVERSATION_VIEW::REVIEW_PCB_VALUE;
            else if( m_showValue && m_showValue( change, false, {} ) )
                actions |= CONVERSATION_VIEW::SHOW_PCB_VALUE;
        }
        return actions;
    }

    static nlohmann::json PinnedPadReceipt( const std::filesystem::path& job, const std::string& hash, size_t limit )
    {
        namespace fs = std::filesystem;
        const auto receipt = job / "checked-result.json";
        if( fs::canonical( receipt ) != receipt
            || !fs::is_regular_file( fs::symlink_status( receipt ) )
            || fs::symlink_status( job / "cancel" ).type() != fs::file_type::not_found )
            throw CAPTURE_REFUSAL( "The selected pad, saved sheet or reading changed. Compare the current pad again." );
        const auto raw = ReadResult( wxString::FromUTF8( receipt.string() ), limit );
        if( !DigestMatches( raw, hash ) )
            throw CAPTURE_REFUSAL( "The checked reading changed. Compare the current pad again." );
        return nlohmann::json::parse( raw );
    }

    nlohmann::json ReadPadReceipt() const
    {
        return PinnedPadReceipt( m_padReading->job, m_padReading->hash, m_valueReviewTurn == m_turn ? 128 * 1024 : 64 * 1024 );
    }

    nlohmann::json CurrentPadReceipt()
    {
        if( !PadReadingCurrent() )
            throw CAPTURE_REFUSAL( "The selected pad, saved sheet or reading changed. Compare the current pad again." );
        return ReadPadReceipt();
    }

    static void VerifyPadReports( const std::filesystem::path& reports, const nlohmann::json& result, bool netlistOnly = false )
    {
        for( const auto& [pin, name] : { std::pair{ "inspected_netlist_sha256", "source-netlist.net" },
                                          std::pair{ "inspected_erc_sha256", "source-erc.json" } } )
        {
            const auto file = reports / name;
            if( netlistOnly && std::string_view( pin ) == "inspected_erc_sha256" )
            {
                if( result.contains( pin ) || std::filesystem::symlink_status( file ).type() != std::filesystem::file_type::not_found )
                    throw CAPTURE_REFUSAL( "The project pin reading contains an unexpected electrical-rule report. Compare the pad again." );
                continue;
            }
            if( std::filesystem::canonical( file ) != file
                || !std::filesystem::is_regular_file( std::filesystem::symlink_status( file ) )
                || !DigestMatches( ReadResult( wxString::FromUTF8( file.string() ), 2 * 1024 * 1024 ),
                                   result.at( pin ).get<std::string>() ) )
                throw CAPTURE_REFUSAL( "The schematic reports changed. Run the electrical inspection again." );
        }
        if( !netlistOnly && result.contains( "sheet_review" ) )
            SavedWiringEvidence( reports.parent_path(), result );
        if( !netlistOnly && result.contains( "sheet_review" ) && result.at( "sheet_review" ).contains( "board_drc_sha256" ) )
        {
            const auto file = reports.parent_path() / "sense-pcb/native/source/drc.json";
            if( std::filesystem::canonical( file ) != file
                || !std::filesystem::is_regular_file( std::filesystem::symlink_status( file ) )
                || !DigestMatches( ReadResult( wxString::FromUTF8( file.string() ), 2 * 1024 * 1024 ),
                                   result.at( "sheet_review" ).at( "board_drc_sha256" ).get<std::string>() ) )
                throw CAPTURE_REFUSAL( "The PCB check changed. Compare the saved board again." );
        }
    }

    // Read fixed worker paths through an anchored descriptor. Also bind the directory name
    // after the read so an exchanged staging directory cannot supply another proposal.
    static std::string ValueFile( const std::filesystem::path& path, const std::string& hash, size_t limit,
                                  HASH_INPUT input = HASH_INPUT::DOCUMENT )
    {
        using namespace PROJECT_COPY;
        const auto parent = path.parent_path();
        Require( std::filesystem::canonical( path ) == path, "The checked design files moved." );
        FD directory( open( parent.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
        const auto bytes = Read( directory.fd, path.filename().string(), limit );
        struct stat opened{}, named{};
        Require( fstat( directory.fd, &opened ) == 0 && lstat( parent.c_str(), &named ) == 0
                 && SameEntry( opened, named ) && std::filesystem::canonical( path ) == path
                 && hash.size() == 64 && BoundedSha256( bytes, input ) == hash, "The checked design files changed." );
        return bytes;
    }

    static void ValueInputs( const std::filesystem::path& job, const nlohmann::json& result,
                             const PCB_VALUE_CHANGE& change, const nlohmann::json& identity, const char* command )
    {
        const auto request = nlohmann::json::parse( ValueFile( job / "request.json",
                        result.at( "request_sha256" ).get<std::string>(), 32 * 1024 ) );
        if( request.at( "identity" ) != identity || request.at( "message" ) != command
            || result.at( "snapshot_sha256" ) != change.sourceHash )
            throw CAPTURE_REFUSAL( "The saved source or checked pad changed. Compare the pad again." );
        ValueFile( job / "snapshot.kicad_pcb", change.sourceHash, 512 * 1024 );
        VerifyPadReports( job / "native", result );
        const auto saved = nlohmann::json::parse( change.saved );
        for( const auto& [name, pin] : saved.items() )
        {
            const std::filesystem::path part( name );
            if( part.empty() || part != part.filename() || name == "." || name == ".." )
                throw CAPTURE_REFUSAL( "This value review needs a flat stock-library project." );
            ValueFile( job / "native" / "source" / part, pin.get<std::string>(), 512 * 1024 );
        }
    }

    static PAIRED_MARKING ReadPairedMarking( const nlohmann::json& row )
    {
        if( !row.is_object() || row.size() != 6 || !row.at( "offset" ).is_number_unsigned() )
            throw CAPTURE_REFUSAL( "Recheck this PCB marking." );
        return { row.at( "offset" ).get<size_t>(), row.at( "value_field" ), row.at( "after" ),
                 row.at( "source" ), row.at( "candidate" ), row.at( "plot" ) };
    }

    wxString VerifyPassiveEvidence( const PASSIVE_CHANGE& change, const CHECKED_PCB& checked,
                                const std::filesystem::path& job ) const
    {
        namespace fs = std::filesystem;
        const auto report = nlohmann::json::parse( ValueFile( job / "checked-result.json", change.resultHash, 2 * 1024 * 1024 ) );
        if( report.at( "request" ).dump() != checked.request || report.at( "candidate" ) != checked.after
            || !DigestMatches( checked.after, change.candidateHash ) || !DigestMatches( checked.before, change.sourceHash )
            || fs::symlink_status( job / "cancel" ).type() != fs::file_type::not_found )
            throw CAPTURE_REFUSAL( "The value check changed or was cancelled." );
        ValueFile( job / "request.json", Sha256Hex( checked.request ), 32 * 1024 );
        ValueFile( job / "snapshot.kicad_sch", change.sourceHash, 512 * 1024 );
        if( change.PairedPower() )
        {
            const auto& copy = report.at( "findings" ).at( "layout_copy" );
            const auto& mark = *change.marking;
            if( mark != ReadPairedMarking( copy.at( "marking" ) ) || copy.at( "board" ) != change.pairedBoardHash
                || copy.at( "models" ) != nlohmann::json( change.stockModels ) )
                throw CAPTURE_REFUSAL( "The paired board check changed." );
            const fs::path stem( report.at( "request" ).at( "context" ).at( "project" ).get<std::string>() );
            if( stem.empty() || stem != stem.filename() || stem == "." || stem == ".." )
                throw CAPTURE_REFUSAL( "Check the saved project name." );
            const auto old = job / "layout-source/native/source";
            const auto next = job / "layout-candidate/native/source";
            const auto pcb = fs::path( "inputs" ) / ( stem.string() + ".kicad_pcb" );
            const auto sheet = fs::path( "inputs" ) / ( stem.string() + ".kicad_sch" );
            const auto& saved = report.at( "request" ).at( "context" ).at( "saved_sha256" );
            std::set<std::string> names{ pcb.filename().string(), sheet.filename().string(), stem.string()+".kicad_pro" };
            for( const auto* ext : { ".kicad_dru", ".kicad_prl" } )
                if( saved.contains( stem.string() + ext ) ) names.insert( stem.string() + ext );
            if( names.size() != saved.size() || saved.at( pcb.filename().string() ) != change.pairedBoardHash )
                throw CAPTURE_REFUSAL( "Check the project files before reviewing this value again." );
            nlohmann::json disabled;
            auto recheck = [&]( const fs::path& base, const std::string& boardHash,
                                const std::string& sheetHash, const std::string& drcHash ){
                const auto path = base / "inputs";
                PROJECT_COPY::FD dir( open( path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
                if( dir.fd < 0 || fs::canonical( path ) != path || PROJECT_COPY::Names( dir.fd ) != names )
                    throw CAPTURE_REFUSAL( "The file set behind this PCB check changed." );
                const auto drc = nlohmann::json::parse( ValueFile( base / "drc.json", drcHash, 2 * 1024 * 1024 ) );
                if( disabled.is_null() ) disabled = drc.at( "ignored_checks" );
                if( drc.at( "source" ) != pcb.filename().string() || drc.at( "kicad_version" ) != "10.0.8"
                    || drc.at( "included_severities" ) != nlohmann::json::array({ "error", "warning", "exclusion" })
                    || !disabled.is_array() || drc.at( "ignored_checks" ) != disabled
                    || drc.at( "violations" ) != nlohmann::json::array()
                    || drc.at( "unconnected_items" ) != nlohmann::json::array()
                    || drc.at( "schematic_parity" ) != nlohmann::json::array() )
                    throw CAPTURE_REFUSAL( "Review PCB findings and the project checks before changing this value." );
                for( const auto& name : names )
                    if( name != pcb.filename().string() && name != sheet.filename().string() )
                        ValueFile( path / name, saved.at( name ), 512 * 1024 );
                ValueFile( base / sheet, sheetHash, 512 * 1024 );
                const auto data = ValueFile( base / pcb, boardHash, 512 * 1024 );
                struct stat opened{}, named{};
                if( fstat( dir.fd, &opened ) || lstat( path.c_str(), &named ) || !PROJECT_COPY::SameEntry( opened, named )
                    || fs::canonical( path ) != path || PROJECT_COPY::Names( dir.fd ) != names )
                    throw CAPTURE_REFUSAL( "The checked project folder changed." );
                return data;
            };
            const auto original = recheck( old, change.pairedBoardHash, change.sourceHash, mark.sourceDRC );
            if( change.MarkedBoard( original ) != recheck( next, mark.board, change.candidateHash, mark.candidateDRC ) )
                throw CAPTURE_REFUSAL( "The copy would change more than the reviewed PCB value." );
            ValueFile( next / "value.svg", mark.plot, 2 * 1024 * 1024 );
        }
        for( const std::string phase : { "source", "candidate" } )
        {
            const auto& hashes = report.at( "native" ).at( phase ).at( "sha256" );
            ValueFile( job / "native" / ( phase + "-erc.json" ), hashes.at( "erc" ), 2 * 1024 * 1024 );
            ValueFile( job / "native" / ( phase + "-netlist.net" ), hashes.at( "netlist" ), 2 * 1024 * 1024 );
        }
        const fs::path runtime( m_runtime.ToStdString( wxConvUTF8 ) );
        const auto contents = runtime.parent_path().parent_path();
        const fs::path self( wxStandardPaths::Get().GetExecutablePath().ToStdString( wxConvUTF8 ) );
        const auto& pins = report.at( "library_files_sha256" );
        if( runtime != contents / "Resources/Copperpath" || fs::canonical( runtime ) != runtime
            || self != contents / "Applications/eeschema.app/Contents/MacOS/eeschema" || fs::canonical( self ) != self
            || !pins.is_object() || pins.size() < 4 || pins.size() > 258 || !pins.contains( "symbols/Device.kicad_sym" )
            || !pins.contains( "template/fp-lib-table" ) || !pins.contains( "template/sym-lib-table" ) )
            throw CAPTURE_REFUSAL( "Recheck the selected part in the installed Schematic Editor." );
        const auto stock = contents / "Resources/Validation/KiCad.app/Contents/SharedSupport";
        for( const auto& [name, pin] : change.stockModels )
            if( !name.starts_with( "3dmodels/" ) || pins.at( name ) != pin
                || PROJECT_COPY::StockModelSuffix( "${KICAD10_3DMODEL_DIR}/" + name.substr( 9 ) ).string() != name.substr( 9 ) )
                throw CAPTURE_REFUSAL( "Recheck the installed 3D models for this project." );
        for( const auto& [name, pin] : pins.items() )
        {
            if( !( name.starts_with( "symbols/" ) || name.starts_with( "footprints/" ) || name.starts_with( "template/" )
                   || change.stockModels.count( name ) )
                || name.find( ".." ) != std::string::npos )
                throw CAPTURE_REFUSAL( "Unsupported library location." );
            ValueFile( stock / name, pin.get<std::string>(), STOCK_LIBRARY_BYTES, HASH_INPUT::STOCK_LIBRARY );
        }
        const auto samples = AttachedSamples();
        const auto& findings = report.at( "findings" );
        if( samples.is_null() && !findings.contains( "sample_sha256" ) ) return {};
        wxString pin;
        if( samples.is_null() || !wxGetEnv( wxS( "COPPERPATH_NATIVE_SAMPLE_SHA256" ), &pin )
            || findings.at( "sample_sha256" ) != pin.ToStdString() )
            throw CAPTURE_REFUSAL( "Compare the gain limits again before applying this value." );
        const auto& context = report.at( "request" ).at( "context" );
        CheckSampleInputs( samples, change, context.at( "document" ).get<std::string>(), context.at( "saved_sha256" ) );
        return wxString::FromUTF8( samples.at( "label" ).get<std::string>() );
    }

    CHECKED_PCB CurrentValuePreview( const PCB_VALUE_CHANGE& change ) const
    {
        if( !m_padReading || m_padReading->turn != m_turn || m_valueReviewTurn != m_turn
            || m_expectedValue != change || m_padReading->text.valueChange != change
            || m_valueSourceJob.empty() || m_valueSourceJob == m_padReading->job )
            throw CAPTURE_REFUSAL( "Compare the selected part again to review its value." );
        const auto& job = m_padReading->job;
        const auto result = ReadPadReceipt();
        const auto source = PinnedPadReceipt( m_valueSourceJob, m_valueSourceReceipt, 64 * 1024 );
        ValueInputs( m_valueSourceJob, source, change, m_padReading->identity, PCB_PAD_COMPARISON );
        ValueInputs( job, result, change, m_padReading->identity, PCB_VALUE_REVIEW );
        const auto& proof = result.at( "value_preview" );
        const bool extended = RequireValueLibraries( change.footprint, change.oldValue );
        if( !proof.is_object() || proof.size() != ( extended ? 8u : 7u )
            || proof.at( "schema" ) != ( change.oldValue.ends_with( " 1%" ) ? "copperpath.pcb-value-preview/4" :
                                          extended ? "copperpath.pcb-value-preview/3" : "copperpath.pcb-value-preview/2" )
            || !proof.at( "verify_physical_partition" ).is_boolean()
            || proof.at( "source_sha256" ) != change.sourceHash || proof.at( "candidate_sha256" ) == change.sourceHash )
            throw CAPTURE_REFUSAL( "The checked PCB value preview is incomplete." );
        if( extended )
        {
            namespace fs = std::filesystem;
            const fs::path runtime( m_runtime.ToStdString( wxConvUTF8 ) );
            const auto contents = runtime.parent_path().parent_path();
            const fs::path self( wxStandardPaths::Get().GetExecutablePath().ToStdString( wxConvUTF8 ) );
            if( runtime != contents / "Resources/Copperpath" || fs::canonical( runtime ) != runtime
                || self != contents / "Applications/pcbnew.app/Contents/MacOS/pcbnew" || fs::canonical( self ) != self )
                throw CAPTURE_REFUSAL( "Review the part in the installed PCB Editor." );
            const auto stock = contents / "Resources/Validation/KiCad.app/Contents/SharedSupport";
            size_t remaining = 96 * 1024 * 1024;
            VerifyValueLibraries( change.footprint, proof.at( "library_files_sha256" ),
                    [&]( const std::string& name, const std::string& pin ){
                        const size_t limit = name.starts_with( "symbols/" ) ? STOCK_LIBRARY_BYTES : 128 * 1024;
                        remaining -= ValueFile( stock / name, pin, std::min( remaining, limit ),
                                                HASH_INPUT::STOCK_LIBRARY ).size();
                    }, change.oldValue );
        }
        const auto native = job / "value-review" / "native";
        const auto board = std::filesystem::path( m_padReading->identity.at( "document" ).get<std::string>() ).filename();
        const auto reports = [&]( const auto& base, const nlohmann::json& pins ){
            for( const char* phase : { "source", "candidate" } )
                ValueFile( base / phase / "drc.json", pins.at( std::string( phase ) + "_drc_sha256" ).get<std::string>(), 2 * 1024 * 1024 );
        };
        reports( native, proof );
        const auto& protectedArt = proof.at( "protected_artwork" );
        if( !protectedArt.is_null() )
        {
            if( !protectedArt.is_object() || protectedArt.size() != 2 )
                throw CAPTURE_REFUSAL( "The protected artwork checks changed." );
            reports( native / "protected-artwork", protectedArt );
        }
        else if( std::filesystem::symlink_status( native / "protected-artwork" ).type() != std::filesystem::file_type::not_found )
            throw CAPTURE_REFUSAL( "The protected artwork evidence changed." );
        return { ValueFile( native / "source" / "inputs" / board, change.sourceHash, 512 * 1024 ),
                 ValueFile( native / "candidate" / "inputs" / board, proof.at( "candidate_sha256" ).get<std::string>(), 512 * 1024 ),
                 {}, {}, proof.at( "verify_physical_partition" ).get<bool>() };
    }

    void ReplyToPadReading( const wxString& note = {} )
    {
        const auto& reading = m_padReading->text;
        const auto actions = PadReadingActions();
        wxString body = reading.body;
        if( actions & CONVERSATION_VIEW::SHOW_PCB_VALUE )
            body += wxS( "\nThe front fabrication layer (F.Fab) is hidden." );
        else if( reading.valueChange && !( actions & CONVERSATION_VIEW::REVIEW_PCB_VALUE ) )
            body += wxS( "\nTo review this value, show F.Fab and footprint values in Appearance, enable text selection, "
                         "and compare the pad again. You can also inspect Footprint Properties." );
        if( !note.empty() ) body += wxS( "\n" ) + note;
        m_thread->Reply( m_turn, reading.heading, body, reading.details, actions );
    }

    void ShowBoardValue( CONVERSATION_VIEW::ID id )
    {
        if( !m_showValue || !m_padReading || m_padReading->turn != id || !m_padReading->text.valueChange ) return;
        wxWeakRef<PCB_MOVE_REVIEW> alive( this );
        const auto change = *m_padReading->text.valueChange;
        const auto hash = m_padReading->hash;
        const auto current = [&]{
            if( !alive || m_turn != id || !m_padReading || m_padReading->turn != id || m_padReading->hash != hash
                || m_valueReviewTurn == id || m_padHandoffTurn || m_pid || m_inPadProperties || m_planVisible ) return false;
            const auto receipt = CurrentPadReceipt();
            ValueInputs( m_padReading->job, receipt, change, m_padReading->identity, PCB_PAD_COMPARISON );
            return true;
        };
        try
        {
            const auto show = m_showValue;
            const bool shown = show( change, true, current );
            if( !alive || m_turn != id ) return;
            if( !shown && !current() ) throw CAPTURE_REFUSAL( "The checked marking changed." );
            ReplyToPadReading( shown ? wxString::FromUTF8( change.reference + "’s " + change.oldValue + " marking is visible on F.Fab." )
                                     : wxString( wxS( "KiCad could not reveal the marking in the current view." ) ) );
        }
        catch( const std::exception& )
        {
            if( !alive || m_turn != id ) return;
            RetirePadReading();
            ShowEntryNotice( wxS( "The selected pad, its display controls or its saved evidence changed. Compare the current pad again." ) );
        }
    }

    void StartValueReview( CONVERSATION_VIEW::ID id )
    {
        if( !m_padReading || m_padReading->turn != id || !m_padReading->text.valueChange || !m_padValue || m_padHandoffTurn ) return;
        try
        {
            const auto change = *m_padReading->text.valueChange;
            const auto identity = m_padReading->identity;
            const auto sourceJob = m_padReading->job;
            const auto sourceReceipt = m_padReading->hash;
            ValueInputs( sourceJob, CurrentPadReceipt(), change, identity, PCB_PAD_COMPARISON );
            if( m_padValue( change, nullptr, false, {} ) != APPLY_RESULT::VERIFIED )
                throw CAPTURE_REFUSAL( "The selected part is no longer editable." );
            StartAssistant( true, identity, wxString::FromUTF8( PCB_VALUE_REVIEW ), true, change.padId, change );
            if( m_turn != id && m_valueReviewTurn == m_turn )
            {
                m_valueSourceJob = sourceJob;
                m_valueSourceReceipt = sourceReceipt;
            }
        }
        catch( const std::exception& )
        {
            RetirePadReading();
            ShowEntryNotice( wxS( "The selected part, its visibility, or its saved evidence changed. Compare the current pad again." ) );
        }
    }

    static wxString ValueChangeText( const PCB_VALUE_CHANGE& c )
    {
        return wxString::FromUTF8( c.reference + " on the PCB: " + c.oldValue + " → " + c.newValue
                + "\nSaved schematic symbol · " + ( c.footprint.starts_with( "Capacitor_SMD:" ) ? "Device:C" : "Device:R" )
                + "\nFootprint · " + c.footprint
                + "\nPad 1 · " + c.pins[0].net + "     Pad 2 · " + c.pins[1].net );
    }

    void DecideValueReview( CONVERSATION_VIEW::ID id, bool apply )
    {
        if( !m_padValue || !m_padReading || id != m_valueReadyTurn || !m_padReading->text.valueChange ) return;
        wxWeakRef<PCB_MOVE_REVIEW> alive( this );
        const auto change = *m_padReading->text.valueChange;
        const auto details = m_padReading->text.details;
        try
        {
            if( apply )
            {
                CurrentPadReceipt();
                const auto checked = CurrentValuePreview( change );
                if( m_padValue( change, &checked, false, {} ) != APPLY_RESULT::VERIFIED )
                    throw CAPTURE_REFUSAL( "The selected part or PCB changed." );
                m_inPadProperties = true;
                {
                    wxMessageDialog confirm( this, ValueChangeText( change ) + wxS( "\n\nUpdate this PCB Value field? KiCad Undo can restore it." ),
                            wxS( "Apply PCB value" ), wxOK | wxCANCEL | wxCANCEL_DEFAULT | wxICON_QUESTION );
                    confirm.SetOKCancelLabels( wxS( "Apply PCB value" ), wxS( "Cancel" ) );
                    apply = confirm.ShowModal() == wxID_OK;
                }
                if( !alive ) return;
                m_inPadProperties = false;
                if( !m_padReading || id != m_turn || id != m_valueReadyTurn || m_pid || !IsEnabled() || m_planVisible )
                    throw CAPTURE_REFUSAL( "The preview expired while the confirmation was open." );
                if( apply )
                {
                    CurrentPadReceipt();
                    const auto filesCurrent = [&]{
                        if( !alive || id != m_turn || id != m_valueReadyTurn ) return false;
                        const auto bytes = CurrentValuePreview( change );
                        return bytes.before == checked.before && bytes.after == checked.after
                                   && bytes.verifyValuePartition == checked.verifyValuePartition;
                    };
                    const auto handler = m_padValue;
                    const auto outcome = handler( change, &checked, true, filesCurrent );
                    if( !alive ) return;
                    RetirePadReading();
                    if( outcome == APPLY_RESULT::REFUSED ) throw CAPTURE_REFUSAL( "The value preview expired." );
                    m_thread->Reply( id, outcome == APPLY_RESULT::VERIFIED ? wxS( "PCB value updated" ) : wxS( "Verify the PCB in KiCad" ),
                            outcome == APPLY_RESULT::VERIFIED ? wxString::FromUTF8( change.reference + " is now " + change.newValue
                                    + ". Use KiCad Undo to restore " + change.oldValue + "." )
                                    : wxS( "KiCad could not verify the final transaction. Inspect the value and Undo history before continuing." ), details, 0 );
                    return;
                }
            }
            RetirePadReading();
            m_thread->Reply( id, wxS( "Value change cancelled" ), wxS( "The checked proposal was discarded." ), details, 0 );
        }
        catch( const std::exception& )
        {
            if( !alive ) return;
            m_inPadProperties = false;
            RetirePadReading();
            m_thread->Reply( id, wxS( "Check the current PCB value" ),
                    wxS( "The selected part, saved evidence, or PCB preview changed. Compare the current pad again." ), details, 0 );
        }
    }

    void ReviewPadValue( CONVERSATION_VIEW::ID id )
    {
        if( !m_padReading || m_padReading->turn != id || !m_padReading->text.onlyValueDiffers || !m_padProperties ) return;
        wxWeakRef<PCB_MOVE_REVIEW> alive( this );
        try
        {
            const auto result = CurrentPadReceipt();
            VerifyPadReports( m_padReading->job / "native", result );
            const auto before = m_padReading->identity;
            const auto pad = before.at( "target" ).get<std::string>();
            const auto footprint = m_padReading->footprint;
            // KiCad owns the modal edit and its Undo record. Hold only the periodic reading check
            // while the dialog is open; an actual modification still retires this reading.
            m_inPadProperties = true;
            const auto open = m_padProperties;
            const bool opened = open( pad, footprint, true );
            if( !alive ) return;
            m_inPadProperties = false;
            if( !opened )
            {
                RetirePadReading();
                ShowEntryNotice( wxS( "KiCad could not open these properties. Finish the active tool, check the footprint’s locks and selection filters, then compare the pad again." ) );
                return;
            }
            if( id != m_turn || m_pid ) return;
            const auto current = m_capture( PCB_NET_INSPECTION );
            if( !current || !current->refusal.empty() || !current->selectedPad
                || current->selectedPad->footprintId != footprint || current->revision.selection != pad )
            {
                RetirePadReading();
                ShowEntryNotice( wxS( "Select the pad again to compare its current PCB value with the saved schematic." ) );
                return;
            }
            const auto now = AssistantIdentity( current->revision, "pcb.net.inspect", current->reference );
            if( m_padReading && now == before ) return; // Cancel with the same reading.
            RetirePadReading();
            if( now.at( "instance" ) != before.at( "instance" ) || now.at( "saved_sha256" ) != before.at( "saved_sha256" ) )
            {
                ShowEntryNotice( wxS( "The project changed. Inspect the current design before comparing its pins." ) );
                return;
            }
            m_turn = m_thread->Append( wxS( "Review PCB value" ), m_context );
            // This offers a new read on the live selection. The former reading grants no edit authority.
            m_padReading = PAD_READING{ m_turn, now, {} };
            m_thread->Reply( m_turn, wxS( "Check the current value" ),
                    wxS( "Compare this pad again to see what the PCB and saved schematic record." ), {},
                    CONVERSATION_VIEW::COMPARE_PAD );
        }
        catch( const std::exception& )
        {
            if( !alive ) return;
            m_inPadProperties = false;
            RetirePadReading();
            ShowEntryNotice( wxS( "The selected pad or its checked schematic evidence is no longer current. Compare the pad again." ) );
        }
    }

    void RequestSavedSheet( CONVERSATION_VIEW::ID turn, const nlohmann::json& ticket )
    {
        namespace fs = std::filesystem;
        const fs::path session( m_session.ToStdString( wxConvUTF8 ) );
        for( const auto* output : { "pad-sheet-handoff.json", "pad-sheet-handoff.ready", "pad-sheet-handoff-status.json" } )
            if( fs::symlink_status( session / output ).type() != fs::file_type::not_found )
                throw CAPTURE_REFUSAL( "This PCB session already requested a saved schematic. Look for its Schematic Editor window." );
        if( !Persist( m_session + wxS( "/pad-sheet-handoff.json" ), ticket.dump() )
            || !Persist( m_session + wxS( "/pad-sheet-handoff.ready" ), "open checked saved schematic" ) )
            throw CAPTURE_REFUSAL( "The saved schematic could not be opened. Your PCB and its draft are still here." );
        m_padHandoffTurn = turn;
        m_padHandoffDeadline = std::chrono::steady_clock::now() + std::chrono::seconds( 48 );
    }

    void OpenPowerSymbol( CONVERSATION_VIEW::ID turn )
    {
        namespace fs = std::filesystem;
        if( IsSchematic() || m_projectFootprints || m_command != PCB_FABRICATION ) return;
        const auto hash = m_fabricationHash;
        const auto ticket = m_ticket;
        const fs::path job( m_job.ToStdString( wxConvUTF8 ) );
        wxWeakRef<PCB_MOVE_REVIEW> alive( this );
        try
        {
            const auto review = CurrentFabrication( turn, hash, ticket );
            const auto choices = PowerSymbolChoices( review );
            if( choices.empty() ) return;
            size_t picked = 0;
            if( choices.size() > 1 )
            {
                wxArrayString labels;
                for( const auto& choice : choices ) labels.Add( choice.label );
                wxSingleChoiceDialog dialog( this,
                        wxS( "Choose a reported symbol to highlight in a separate copy of the saved schematic. Your PCB stays open." ),
                        wxS( "Power symbols on the saved schematic" ), labels );
                if( dialog.ShowModal() != wxID_OK || !alive || IsBeingDeleted() ) return;
                picked = static_cast<size_t>( dialog.GetSelection() );
            }
            // The chooser runs an event loop. Recheck the board, source and exact report after it closes.
            const auto current = CurrentFabrication( turn, hash, ticket );
            const auto path = job / "schematic" / "source-erc.json";
            if( !fs::is_regular_file( fs::symlink_status( path ) ) || fs::canonical( path ) != path
                || !DigestMatches( ReadResult( wxString::FromUTF8( path.string() ), 2 * 1024 * 1024 ),
                                   current.at( "power_inputs" ).at( "erc_sha256" ).get<std::string>() ) )
                throw CAPTURE_REFUSAL( "The electrical-rule report changed. Choose Outputs again before opening the schematic." );
            const auto& choice = choices.at( picked );
            RequestSavedSheet( turn, { { "job", job.filename().string() }, { "receipt_sha256", hash },
                                       { "power_pin", choice.pinId } } );
            m_thread->Reply( turn, HeldFabricationHeading(), wxS( "Opening " ) + choice.label
                    + wxS( " on the saved schematic. Your PCB stays open." ), m_details, CONVERSATION_VIEW::CHECK_CURRENT_PCB );
        }
        catch( const std::exception& )
        {
            if( alive && m_turn == turn )
                Invalidate( wxS( "The electrical finding or its project is no longer current. Choose Outputs again before opening the schematic." ), false );
        }
    }

    void OpenPadSheet( CONVERSATION_VIEW::ID id )
    {
        if( !m_padReading || id != m_padReading->turn || m_padReading->job.empty() ) return;
        try
        {
            const auto& job = m_padReading->job;
            auto cancelDir = std::make_unique<PROJECT_COPY::FD>( open( job.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC ) );
            struct stat opened{}, named{};
            if( std::filesystem::canonical( job ) != job || fstat( cancelDir->fd, &opened ) != 0
                || opened.st_uid != getuid() || ( opened.st_mode & 077 ) || lstat( job.c_str(), &named ) != 0
                || !PROJECT_COPY::SameEntry( opened, named ) ) throw CAPTURE_REFUSAL( "Compare the current pad again before opening its sheet." );
            CurrentPadReceipt();
            RequestSavedSheet( id, { { "job", job.filename().string() }, { "receipt_sha256", m_padReading->hash } } );
            m_padHandoffJob = std::move( cancelDir );
            const auto& t = m_padReading->text;
            m_thread->Reply( id, t.heading, t.body + wxS( "\n\nOpening the saved schematic in a separate editor…" ), t.details );
        }
        catch( const std::exception& reason )
        {
            RetirePadReading();
            ShowEntryNotice( wxString::FromUTF8( reason.what() ) );
        }
    }

    void ReadSavedPcbOpenStatus()
    {
        const auto now = std::chrono::steady_clock::now();
        if( now < m_nextSavedCopyCheck ) return;
        m_nextSavedCopyCheck = now + std::chrono::seconds( 1 );
        if( m_savedCopyDeadline == std::chrono::steady_clock::time_point{} )
        {
            m_savedCopyDeadline = now + std::chrono::seconds( 48 );
            ShowEntryNotice( wxS( "Opening the saved PCB in a separate editor…" ) );
        }
        wxString message;
        try
        {
            namespace fs = std::filesystem;
            const auto file = fs::path( m_session.ToStdString( wxConvUTF8 ) ) / "open-saved-copy-status.json";
            const auto type = fs::symlink_status( file ).type();
            if( type == fs::file_type::not_found && now < m_savedCopyDeadline ) return;
            if( type == fs::file_type::regular )
            {
                const auto data = nlohmann::json::parse( ReadResult( wxString::FromUTF8( file.string() ), 2048 ) );
                if( data.size() == 3 && data.at( "id" ) == pendingSavedPcbRequest.second )
                {
                    if( data.at( "status" ) == "opened" )
                    {
                        const auto child = data.at( "session" ).get<std::string>();
                        if( child.size() == 32 && child.find_first_not_of( "0123456789abcdef" ) == std::string::npos
                            && child != file.parent_path().filename().string() )
                            message = wxS( "The saved PCB is open in its own editor. Your draft and Undo history are still here." );
                    }
                    else if( data.at( "status" ) == "refused" )
                    {
                        const auto reason = data.at( "message" ).get<std::string>();
                        if( !reason.empty() && reason.size() <= 512 && reason.find_first_of( "\r\n" ) == std::string::npos )
                            message = wxString::FromUTF8( reason );
                    }
                }
            }
        }
        catch( const std::exception& ) {}
        pendingSavedPcbRequest = {};
        if( message.empty() ) message = wxS( "Opening the saved copy could not be confirmed. Your current PCB is still open." );
        ShowEntryNotice( message );
    }

    void ReadPadSheetStatus()
    {
        namespace fs = std::filesystem;
        wxString message;
        const auto path = fs::path( m_session.ToStdString( wxConvUTF8 ) ) / "pad-sheet-handoff-status.json";
        try
        {
            const auto type = fs::symlink_status( path ).type();
            if( type == fs::file_type::not_found && std::chrono::steady_clock::now() < m_padHandoffDeadline ) return;
            if( type == fs::file_type::regular && fs::canonical( path ) == path )
            {
                const auto outcome = nlohmann::json::parse( ReadResult( wxString::FromUTF8( path.string() ), 2048 ) );
                if( m_projectSymbols && m_padReading && outcome.at( "status" ) == "started" )
                    message = wxS( "Opening the gate in Schematic Editor. Confirm its highlighted unit there." );
                else if( outcome.at( "status" ) == "opened" && !( m_projectSymbols && m_padReading ) )
                    message = wxS( "The saved working copy is open in Schematic Editor. You can continue on this PCB." );
                else if( outcome.at( "status" ) == "refused" )
                    message = wxString::FromUTF8( outcome.at( "message" ).get<std::string>() ).Left( 320 );
            }
        }
        catch( const std::exception& ) {}
        m_padHandoffDeadline = {};
        // For a stock pad, retirement must also end an implicit reference in
        // the already-open child. A project-library view has no such shortcut.
        if( m_projectSymbols ) m_padHandoffJob.reset();
        if( message.empty() ) message = wxS( "Opening could not be confirmed. Your PCB is still open. Use Choose a design to inspect a saved schematic." );
        if( m_padReading && m_padReading->turn == m_padHandoffTurn && m_turn == m_padHandoffTurn )
        {
            const auto& t = m_padReading->text;
            m_thread->Reply( m_turn, t.heading, t.body + wxS( "\n\n" ) + message, t.details, PadReadingActions() );
        }
        else if( m_turn == m_padHandoffTurn && m_command == PCB_FABRICATION && m_planVisible && !m_pid )
        {
            try
            {
                const auto current = CurrentFabrication( m_turn, m_fabricationHash, m_ticket );
                m_thread->Reply( m_turn, HeldFabricationHeading(),
                        wxString::FromUTF8( current.at( "summary" ).get<std::string>() ) + wxS( "\n\n" ) + message,
                        m_details, CONVERSATION_VIEW::CHECK_CURRENT_PCB );
            }
            catch( const std::exception& ) { Invalidate( wxS( "Choose Outputs to check the current board and schematic again." ), false ); }
        }
    }

    void RetirePadReading()
    {
        m_valueReadyTurn = 0;
        if( !m_padReading ) return;
        if( m_padHandoffJob && m_padHandoffTurn == m_padReading->turn )
        {
            // Retiring a reference after launch must not relabel a completed comparison as cancelled.
            const char* name = m_padHandoffDeadline == std::chrono::steady_clock::time_point{} ? "pad-retired" : "cancel";
            PROJECT_COPY::FD marker( openat( m_padHandoffJob->fd, name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600 ) );
            m_padHandoffJob.reset();
        }
        if( m_padReading->text.heading.empty() )
            m_thread->RemoveAction( m_padReading->turn, CONVERSATION_VIEW::COMPARE_PAD );
        else
            m_thread->MarkEarlierReading( m_padReading->turn, wxS( "Earlier · " ) + m_padReading->text.heading );
        m_padReading.reset();
    }

    nlohmann::json AssistantRecord( const PCB_CAPTURE& captured, std::string* handoff = nullptr ) const
    {
        const auto& revision = captured.revision;
        if( IsSchematic() && m_phase == "inspect" && m_command == SHEET_CHECK )
        {
            if( m_sheetQuestion.starts_with( "Check sheet selected." ) && !captured.selectedSheetSymbol )
                throw CAPTURE_REFUSAL( "Select one component body on the open sheet, or ask by reference." );
            return { { "schema", "copperpath.native-assistant-job/1" }, { "phase", m_phase },
                     { "identity", AssistantIdentity( revision, "schematic.electrical.inspect", "" ) },
                     { "message", m_sheetQuestion }, { "previous", nullptr }, { "preparation", nullptr } };
        }
        if( m_command == PCB_LIVE_DISTANCES || m_command == PCB_LIVE_CONTACTS )
        {
            const auto text = m_displayRequest.ToStdString( wxConvUTF8 );
            const bool contacts = m_command == PCB_LIVE_CONTACTS;
            std::string reference;
            if( IsSchematic() || m_projectFootprints || m_phase != "inspect"
                || ( contacts ? m_netReader || RequestedContactPins( text, reference ).empty() : !PlacementObservation( text ) )
                || !captured.reference.empty() || !revision.selection.empty()
                || wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr ) )
                throw CAPTURE_REFUSAL( contacts ? "Check the pin list again on the open PCB."
                                                : "Open the current PCB and name both pads again." );
            return { { "schema", "copperpath.native-assistant-job/1" }, { "phase", m_phase },
                     { "identity", AssistantIdentity( revision, contacts ? "pcb.contacts.compare" : "pcb.placement.measure", "" ) },
                     { "message", text }, { "previous", nullptr }, { "preparation", nullptr } };
        }
        if( m_command == PCB_SNAPSHOT_REVIEW )
        {
            auto text = m_displayRequest.ToStdString( wxConvUTF8 );
            if( !m_netReader || IsSchematic() || m_phase != "inspect" || !ProjectSnapshotQuestion( text )
                || !captured.reference.empty() || !revision.selection.empty() )
                throw CAPTURE_REFUSAL( "Reopen Inspect copper snapshot and ask about the saved project again." );
            return { { "schema", "copperpath.native-assistant-job/1" }, { "phase", m_phase },
                     { "identity", AssistantIdentity( revision, "pcb.snapshot.inspect", "" ) },
                     { "message", SnapshotQuestion( text ) }, { "previous", nullptr }, { "preparation", nullptr } };
        }
        std::string operation = IsSchematic() ? ( ( m_phase == "inspect" || captured.schematicInspectionOnly )
                                                  ? "schematic.resistor.inspect" : "schematic.indicator.insert" )
                                : IsPcbSelectionInspection( m_command ) ? "pcb.net.inspect"
                                : ( m_projectFootprints || IsFootprintTransferRequest( m_command ) ) ? "pcb.work.inspect"
                                : m_hasRouteSelection ? "pcb.route.finish_gaps" : "pcb.reference.translate";
        std::string reference = IsSchematic() ? captured.selectedResistor : captured.reference;
        std::string referenceSelection;
        if( IsSchematic() && reference.empty() )
        {
            // The original J1 operation has additional selection and fixture preconditions.
            // An unavailable reference operation does not revoke an eligible whole-sheet operation.
            try
            {
                auto label = m_capture( "Move J1 Reference right by 0.25 mm" );
                if( label && label->refusal.empty() && label->reference == "J1"
                    && label->revision.live == revision.live && label->revision.document == revision.document )
                {
                    reference = "J1";
                    const auto ids = nlohmann::json::parse( captured.structuredRequest ).at( "context" ).at( "selected_ids" );
                    const auto saved = nlohmann::json::parse( revision.saved );
                    const auto labelFiles = nlohmann::json::parse( label->revision.saved );
                    bool sameFiles = labelFiles.is_object() && !labelFiles.empty();
                    for( const auto& entry : labelFiles.items() )
                        sameFiles = sameFiles && saved.contains( entry.key() ) && saved.at( entry.key() ) == entry.value();
                    if( sameFiles && ids.is_array() && ids.size() == 1 && ids.front().is_string() )
                        referenceSelection = ids.front().get<std::string>();
                }
            }
            catch( const std::exception& ) {}
        }
        auto identity = AssistantIdentity( revision, operation, reference );
        if( operation == "schematic.indicator.insert" )
            identity["indicator_source_sha256"] = IndicatorSourceHash( captured );
        if( !captured.selectedResistor.empty() )
            identity["resistor_source_sha256"] = IndicatorSourceHash( captured );
        if( !referenceSelection.empty() ) identity["reference_selection_id"] = referenceSelection;
        if( !IsSchematic() && m_phase != "inspect" )
        {
            nlohmann::json open = nullptr;
            if( !m_projectFootprints && m_routeApply )
            {
                auto board = m_capture( PCB_AUTO_ROUTE );
                if( board && board->refusal.empty() && board->revision.document == revision.document
                    && board->revision.live == revision.live && board->revision.saved == revision.saved )
                {
                    const auto groups = nlohmann::json::parse( board->structuredRequest ).at( "context" ).at( "pad_groups" );
                    int count = 0;
                    for( const auto& net : groups )
                    {
                        if( !net.is_array() || net.empty() ) throw std::runtime_error( "invalid pad groups" );
                        count += static_cast<int>( net.size() ) - 1;
                    }
                    open = count;
                }
            }
            std::string mode = "unavailable";
            if( !m_projectFootprints && m_transferApply )
                try
                {
                    const auto state = m_capture( "Review footprints" );
                    if( state && state->refusal.empty() && state->revision.document == revision.document
                        && state->revision.live == revision.live && state->revision.saved == revision.saved && state->boardFootprints )
                    {
                        const auto bytes = ReadResult( m_session + wxS( "/footprint-input.json" ), 32 * 1024 );
                        const auto input = FootprintInput( bytes );
                        if( handoff ) *handoff = Sha256Hex( bytes );
                        mode = input.at( "mode" ).get<std::string>();
                        if( mode == "prepare" && *state->boardFootprints ) mode = "available";
                        if( mode == "extend" && *state->boardFootprints != input.at( "kept" ).size() ) mode = "unavailable";
                    }
                }
                catch( const std::exception& ) {}
            identity["board_work"] = { { "open_pad_connections", open }, { "footprint_mode", mode } };
        }
        auto message = m_displayRequest.ToStdString( wxConvUTF8 );
        if( m_command == PCB_PROJECT_PAD_COMPARISON )
        {
            if( !m_projectSymbols || m_phase != "inspect" || !captured.selectedPad )
                throw CAPTURE_REFUSAL( "Select a numbered pad on the open project PCB and choose Compare pin." );
            message = PCB_PROJECT_PAD_COMPARISON;
        }
        else if( m_expectedValue && m_turn == m_valueReviewTurn && m_phase == "inspect"
                 && !m_projectFootprints && !IsSchematic() && captured.selectedPad )
            message = PCB_VALUE_REVIEW;
        else if( m_phase == "inspect" && !IsSchematic() && !message.starts_with( "Check pull-ups R" )
                 && !message.starts_with( "Keep pull-ups R" ) )
        {
            auto question = m_netReader ? SnapshotQuestion( message ) : std::string{};
            if( const auto pad = AddressedComparison( message ) )
            {
                if( m_netReader || pad->empty() || !captured.selectedPad
                    || *pad != captured.selectedPad->reference + "." + captured.selectedPad->number )
                    throw CAPTURE_REFUSAL( "The selected pad changed. Send the comparison again." );
            }
            const auto lookup = AddressedPadQuestion( message );
            const auto& target = lookup.terminal;
            if( !target.empty() )
            {
                if( !m_netReader || !captured.selectedPad || !wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr )
                    || wxString::FromUTF8( captured.selectedPad->reference + "." + captured.selectedPad->number )
                           .CmpNoCase( wxString::FromUTF8( target ) ) )
                    throw CAPTURE_REFUSAL( "The selected pad changed. Send the pad question again." );
            }
            const auto track = TrackQuestion( message );
            message = !target.empty() ? lookup.operation :
                      ViaAreaQuestion( message ) ? PCB_VIA_EXCLUSIONS :
                      FillQuestion( message ) ? PCB_FILL_REVIEW :
                      BypassQuestion( message ) ? PCB_BYPASS_REVIEW :
                      !track.empty() ? track : !question.empty() ? question :
                      PadComparisonRequest( message ) == PAD_COMPARISON_REQUEST::COMPARE ? PCB_PAD_COMPARISON : PCB_NET_INSPECTION;
        }
        if( identity.contains( "board_work" ) && m_phase == "prepare" && !m_netReader
            && !m_projectFootprints && m_routeApply )
        {
            const auto local = LivePinQuestion( message );
            if( !local.empty() ) message = local;
        }
        nlohmann::json record = { { "schema", "copperpath.native-assistant-job/1" }, { "phase", m_phase },
                 { "identity", identity }, { "message", message },
                 { "previous", m_phase == "inspect" || m_projectFootprints ? nlohmann::json( nullptr ) : m_previous },
                 { "preparation", m_phase == "send" ? m_prepared : nlohmann::json( nullptr ) } };
        if( m_command == PCB_PROJECT_PAD_COMPARISON ) return record;
        if( m_model && m_phase != "inspect" )
            record["assistant_model"] = m_model->GetStringSelection().ToStdString();
        if( identity.contains( "board_work" ) )
            record["allow_interpretation"] = m_useAssistant && m_useAssistant->GetValue();
        if( ( m_phase == "prepare" || m_phase == "send" ) && m_indicatorQuestion
            && m_previous.contains( "reply_to_question" ) )
        {
            if( operation != "schematic.indicator.insert"
                || m_indicatorQuestion->sheet != identity.at( "indicator_source_sha256" ).get<std::string>() )
                throw CAPTURE_REFUSAL( "The sheet, selection or project files changed since the current question. "
                                       "Choose Indicator… to confirm the supply and current on this sheet." );
            record[m_indicatorQuestion->NeedsSupply() ? "supply_question" : "current_question"] = true;
        }
        if( m_hasRouteSelection && !m_turnNetRead.is_null() ) record["net_observation"] = m_turnNetRead;
        if( m_resistorFollowupTurn && m_resistorFollowupTurn == m_turn && ( m_phase == "prepare" || m_phase == "send" ) )
        {
            if( !m_resistorReading || captured.selectedResistor != m_resistorReading->reference
                || IndicatorSourceHash( captured ) != m_resistorReading->sheet )
                throw CAPTURE_REFUSAL( "The resistor or its sheet changed. Choose Resistor details for a fresh reading." );
            record["resistor_observation"] = m_resistorReading->link;
        }
        if( m_hasRouteSelection && !m_turnRefusal.is_null() ) record["route_refusal"] = m_turnRefusal;
        if( ( m_phase == "prepare" || m_phase == "send" ) && TurnUsesCheckedIndicator() )
        {
            if( m_checkedIndicatorSheet != IndicatorSourceHash( captured ) )
                throw CAPTURE_REFUSAL( "The sheet or selection changed. Check the indicator settings again." );
            if( m_turnOrdinaryIndicator )
                record["indicator_preview"] = m_ordinaryIndicator;
        }
        if( m_turnHandoff && IsSchematic() ) record["inspectable_handoff"] = true;
        return record;
    }

    void StartAssistant( bool localRead = false, nlohmann::json expectedSelection = nullptr,
                         const wxString& submitted = {}, bool comparePad = false,
                         const std::string& displayedPad = {}, std::optional<PCB_VALUE_CHANGE> valueReview = {},
                         bool preserveDraft = false )
    {
        const bool sheetCheck = localRead && IsSchematic() && IsSheetCheck( submitted.ToStdString( wxConvUTF8 ) );
        std::string sheetTarget;
        if( sheetCheck )
        {
            const auto question = submitted.ToStdString( wxConvUTF8 );
            const auto network = SheetNetworkQuery( question );
            sheetTarget = network.empty() ? SheetPinQuery( question ) : network;
            const auto volts = SettingFollowup( question, true );
            const auto accuracy = AccuracyFollowup( question );
            const auto revision = SheetGainRevision( question );
            const auto difference = DifferenceChange( question );
            auto load = SheetLoad( question );
            // A canvas location never transfers a calculation to a new part.
            if( m_shownSheetPin && ( revision || difference || !volts.empty() || !accuracy.empty()
                    || ( !load.resistance.empty() && load.terminals.empty() ) ) )
            {
                ShowEntryNotice( wxS( "After showing a pin, repeat the calculation with the part or both endpoints." ) );
                return;
            }
            if( difference )
            {
                if( !m_thread->IsLatest( m_electricalTurn ) || m_turn != m_electricalTurn
                    || m_lastSheet.is_null() || ( sheetTarget = RevisedDifference( m_sheetQuestion, *difference ) ).empty() )
                {
                    if( difference->field == DIFFERENCE_CHANGE::POWER_LIMIT )
                        ShowEntryNotice( wxS( "First give both pins and the voltage. Try “DC power from J1.1 to J1.2 at 5 V”, then “Keep each below 10 mW”." ) );
                    else if( difference->field == DIFFERENCE_CHANGE::TRACKS && IsNetworkPowerCheck( m_sheetQuestion ) )
                        ShowEntryNotice( wxS( "First check the per-resistor power limit without a tolerance trial. Then compare the saved PCB at your sheet resistance." ) );
                    else if( IsRoutedPowerCheck( m_sheetQuestion ) )
                        ShowEntryNotice( wxS( "The saved PCB comparison uses the fitted parts. Start a fresh schematic power check to try a different part." ) );
                    else if( IsNetworkPowerCheck( m_sheetQuestion ) )
                        ShowEntryNotice( wxS( "Check both pins with your limit in milliwatts each, then try one resistor at a tighter tolerance." ) );
                    else
                        ShowEntryNotice( wxS( "First check the difference with both pin pairs. Try “Is J2.1 minus J2.2 within 25 mV at 3.3 V from J1.1 to J1.2?”" ) );
                    return;
                }
                expectedSelection = m_lastSheet;
            }
            else if( revision )
            {
                if( !m_thread->IsLatest( m_electricalTurn ) || m_turn != m_electricalTurn
                    || m_lastSheet.is_null() || ( sheetTarget = RevisedGain( m_sheetQuestion, *revision ) ).empty() )
                {
                    if( m_sheetQuestion.starts_with( "Check sheet gain " )
                        && m_sheetQuestion.find( " choose " ) != std::string::npos )
                    {
                        ShowEntryNotice( wxS( "Repeat the full gain question with both frequencies and limits. "
                                               "To revise just the load, ask “What if the load is 10 kohm?”" ) );
                        return;
                    }
                    ShowEntryNotice( revision->field == GAIN_FIELD::CUTOFF || revision->field == GAIN_FIELD::PART
                        ? wxS( "First size the same part. Try “Gain J1.1 to J2.1 return J1.2 size C1 for cutoff at 1.5 kHz source 50 ohm load 100 kohm”." )
                        : wxS( "Start with the pins, frequency and source. Try “Gain J1.1 to J2.1 return J1.2 at 1500 Hz source 50 ohm load 100000 ohm”." ) );
                    return;
                }
                expectedSelection = m_lastSheet;
            }
            if( !volts.empty() && m_sheetQuestion.starts_with( "Check sheet dc power " ) )
            {
                if( !m_thread->IsLatest( m_electricalTurn ) || m_turn != m_electricalTurn
                    || m_lastSheet.is_null() || ( sheetTarget = RevisedDcPower( m_sheetQuestion, question ) ).empty() )
                {
                    ShowEntryNotice( m_sheetQuestion.starts_with( "Check sheet dc power in " )
                            ? wxS( "Name the resistor and drop again. Try “DC power in R1 at 2 V drop”." )
                            : wxS( "Name both pins again. Try “DC power from J1.1 to J1.2 at 5 V”." ) );
                    return;
                }
                expectedSelection = m_lastSheet;
            }
            else if( !volts.empty() || !accuracy.empty() )
            {
                if( accuracy.empty() && SettingFollowup( question ).empty() )
                {
                    ShowEntryNotice( wxS( "For DC power, give both pins and the test voltage. Regulator targets accept up to three decimal places." ) );
                    return;
                }
                if( !m_thread->IsLatest( m_electricalTurn ) || m_turn != m_electricalTurn
                    || m_lastPart.empty() || m_lastSheet.is_null()
                    || ( sheetTarget = RevisedSetting( m_sheetQuestion, question ) ).empty() )
                {
                    if( !accuracy.empty() )
                    {
                        ShowEntryNotice( wxS( "Name the regulator and output target. Try “Which resistor would set U1 to 3.3 V within " )
                                         + wxString::FromUTF8( accuracy ) + wxS( "?”" ) );
                        return;
                    }
                    ShowEntryNotice( wxS( "Which regulator? Try “Which resistor would set U1 to " )
                                     + wxString::FromUTF8( volts ) + wxS( "?”" ) );
                    return;
                }
                expectedSelection = m_lastSheet;
            }
            if( auto followup = SheetReadingFollowup( m_sheetQuestion, question ) )
            {
                if( !m_thread->IsLatest( m_electricalTurn ) || m_turn != m_electricalTurn || m_lastSheet.is_null() )
                {
                    ShowEntryNotice( wxS( "Name the part and pin again, for example “What drives U1 pin 3?”" ) );
                    return;
                }
                if( m_openedPin && m_openedPin() != m_sheetQuestion )
                {
                    RetireResistorReading();
                    ShowEntryNotice( wxS( "The saved pin or project changed. Name the pin on this sheet or compare the pad again." ) );
                    return;
                }
                if( m_shownSheetPin )
                {
                    try
                    {
                        followup = SheetReadingFollowup( CheckedShownPin(), question );
                    }
                    catch( const std::exception& )
                    {
                        RetireResistorReading();
                        ShowEntryNotice( wxS( "The pin or earlier report changed. Ask about the part again by name." ) );
                        return;
                    }
                }
                if( !followup || followup->empty() )
                {
                    ShowEntryNotice( wxS( "Which part or net? Name a pin, for example “What drives U1 pin 3?”" ) );
                    return;
                }
                expectedSelection = m_lastSheet;
                sheetTarget = *followup;
            }
            else if( const auto driver = SheetDriverQuery( question ); !driver.empty() )
                sheetTarget = driver + " drivers";
            if( !load.resistance.empty() )
            {
                if( load.terminals.empty() )
                {
                    if( !m_thread->IsLatest( m_electricalTurn ) || m_turn != m_electricalTurn
                        || m_lastLoad.empty() || m_lastSheet.is_null() )
                    {
                        ShowEntryNotice( wxS( "Which two pins? Try “What if I connect " )
                                + wxString::FromUTF8( load.resistance ) + wxS( " between J1.1 and J1.2?”" ) );
                        return;
                    }
                    load.terminals = m_lastLoad;
                    expectedSelection = m_lastSheet;
                }
                sheetTarget = load.terminals + " load " + load.resistance;
            }
        }
        const bool sameRead = localRead && !IsSchematic() && m_localReadTurn && m_localReadTurn == m_turn
                && m_thread->IsLatest( m_localReadTurn ) && m_localReadSelection.is_object() && m_localReadSelection == expectedSelection;
        const auto prompt = submitted.ToStdString( wxConvUTF8 );
        const auto follow = sameRead && PlacementObservation( m_localReadMessage )
                            ? RevisedPadLimit( m_localReadMessage, prompt ).question
                            : sameRead && m_netReader ? SnapshotFollowup( m_localReadMessage, prompt ) : std::string{};
        const bool projectQuestion = localRead && m_netReader && !IsSchematic()
                               && ProjectSnapshotQuestion( follow.empty() ? prompt : follow )
                               && ( wxGetEnv( wxS( "COPPERPATH_NATIVE_COPPER_SNAPSHOT" ), nullptr )
                                    || ( !m_layoutOnly && !m_projectFootprints && follow.empty()
                                         && DirectProjectQuestion( prompt ) ) );
        const bool liveDistances = localRead && !IsSchematic() && !projectQuestion
                                   && PlacementObservation( follow.empty() ? prompt : follow );
        const bool liveContacts = localRead && !IsSchematic() && !m_netReader && !m_projectFootprints
                                  && ContactQuestion( prompt );
        const bool projectPad = localRead && comparePad && m_projectSymbols && CanonicalPcbId( displayedPad );
        if( !m_enabled || m_pid || !IsEnabled() || ( localRead && ( ( m_projectFootprints && !projectPad )
            || ( !m_hasRouteSelection && !m_hasResistor && !sheetCheck && !projectQuestion && !liveDistances && !liveContacts )
            || m_planVisible ) ) ) return;
        wxString text = submitted;
        if( text.empty() )
        {
            text = m_request->GetValue();
            if( localRead )
                text = IsSchematic() ? wxS( "Inspect the selected part" )
                                    : wxString::FromUTF8( comparePad ? PCB_PAD_COMPARISON : PCB_NET_INSPECTION );
        }
        if( text.find_first_not_of( wxS( " \t\n\r" ) ) == wxString::npos ) return;
        m_notice->Hide();
        m_turnOrdinaryIndicator = !localRead && HasOrdinaryIndicatorReview();
        if( !localRead && m_previous.is_object() )
        {
            // Preserve the user's requirements. A discarded or superseded preview supplies no findings.
            if( !m_checkedIndicatorTurn || m_checkedIndicatorTurn != m_turn || m_turnOrdinaryIndicator )
                m_previous.erase( "engineering" );
            m_previous.erase( "reply_to_question" );
            if( m_currentQuestionTurn && m_turn == m_currentQuestionTurn )
                m_previous["reply_to_question"] = true;
        }
        const auto revisedLength = sameRead && follow.empty() ? RevisedLength( m_localReadMessage, prompt ) : std::string{};
        const auto revisedDc = sameRead && follow.empty() ? RevisedDcStrip( m_localReadMessage, prompt ) : std::string{};
        const auto revisedTrace = sameRead && follow.empty() ? RevisedTrace( m_localReadMessage, prompt ) : std::string{};
        m_localReadTurn = 0;
        m_pullups.reset();
        // Only the immediately preceding visible answer can supply "the width you just showed".
        // A local Net details read is independent of the paid conversation's turn count.
        m_turnNetRead = !localRead && m_netReadTurn && m_turn == m_netReadTurn ? m_netRead : nlohmann::json( nullptr );
        m_netReadTurn = 0;
        m_turnRefusal = !localRead && m_refusalTurn && m_refusalTurn == m_turn && CurrentRefusedRoute()
                        ? m_refusalLink : nlohmann::json( nullptr );
        m_refusalTurn = 0;
        m_turnHandoff = !localRead && m_hasCheckedHandoff && TurnUsesCheckedIndicator();
        m_checkedIndicatorTurn = 0;
        RetirePadReading();
        Invalidate( wxS( "A new message replaced the earlier preview." ), false );
        const bool followResistor = !localRead && m_hasResistor && m_resistorReading
                                    && m_resistorReadTurn && m_resistorReadTurn == m_turn;
        ClearPowerQuestion();
        if( !followResistor ) RetireResistorReading();
        else
        {
            m_peerLocations.clear();
            m_peerReceipts.clear();
        }
        m_requiredCopper = nlohmann::json::object();
        m_displayRequest = !follow.empty() ? wxString::FromUTF8( follow )
                           : !revisedTrace.empty() ? wxString::FromUTF8( revisedTrace )
                           : !revisedLength.empty() ? wxString::FromUTF8( revisedLength )
                           : revisedDc.empty() ? text : wxString::FromUTF8( revisedDc );
        m_turn = m_thread->Append( text.Left( 2048 ), m_context );
        m_inspectionDraft = { localRead ? m_turn : 0, {} };
        if( localRead && !follow.empty() && RouteDifferenceQuestion( follow ) )
            m_inspectionDraft.Remember( m_displayRequest );
        // A stopped check no longer has a previous turn to resolve "Check trial fit".
        // Offer the full editable limits, without retaining any result or starting a job.
        if( localRead && prompt == "Check trial fit" && !revisedTrace.empty() )
            m_inspectionDraft.Remember( wxString::FromUTF8( revisedTrace ) );
        if( sheetCheck && !expectedSelection.is_null() && ( IsNetworkPowerCheck( "Check sheet " + sheetTarget )
                                                           || IsRoutedPowerCheck( "Check sheet " + sheetTarget ) ) )
            m_inspectionDraft.Remember( wxString::FromUTF8( sheetTarget ) );
        m_expectedValue = std::move( valueReview );
        m_valueReviewTurn = m_expectedValue ? m_turn : 0;
        m_resistorFollowupTurn = followResistor ? m_turn : 0;
        m_prepared = nullptr;
        m_understood.clear();
        m_intentDetails.clear();
        m_details.clear();
        if( text.utf8_str().length() > 2048 )
        {
            RefuseTurn( wxS( "Shorten this message to 2,048 bytes. Earlier confirmed requirements stay in the conversation." ) );
            return;
        }
        if( sheetCheck )
        {
            m_sheetQuestion = sheetTarget.empty() ? std::string( SHEET_CHECK )
                                                   : std::string( SHEET_CHECK ) + " " + sheetTarget;
        }
        m_command = sheetCheck ? SHEET_CHECK : projectPad ? PCB_PROJECT_PAD_COMPARISON : m_projectFootprints ? PCB_FABRICATION
                    : projectQuestion ? PCB_SNAPSHOT_REVIEW : liveDistances ? PCB_LIVE_DISTANCES
                    : liveContacts ? PCB_LIVE_CONTACTS
                    : localRead && !IsSchematic() ? PCB_NET_INSPECTION : InspectionCommand();
        m_phase = localRead ? "inspect" : "prepare";
        try
        {
            auto captured = m_capture( m_command );
            if( !m_projectFootprints && !localRead && m_hasRouteSelection && ( !captured || !captured->refusal.empty() ) )
            {
                // A read-only selection can still be inspected when native routing is unavailable.
                m_command = PCB_NET_INSPECTION;
                captured = m_capture( m_command );
            }
            if( !m_projectFootprints && !localRead && !IsSchematic() && !m_hasRouteSelection && ( !captured || !captured->refusal.empty() ) )
            {
                // An interruption can arrive before FinishAssistant receives a reply.
                m_inspectionDraft = INSPECTION_DRAFT::BoardQuestion( m_turn, m_displayRequest );
                m_command = "Review footprints";
                captured = m_capture( m_command );
            }
            if( !captured || !captured->refusal.empty() )
            {
                RefuseTurn( captured && !captured->refusal.empty() ? wxString::FromUTF8( captured->refusal )
                          : wxS( "Select a supported pad, track or reference, or open a single schematic sheet." ) );
                return;
            }
            if( localRead && m_netReader && !captured->selectedPad
                && SnapshotQuestion( m_displayRequest.ToStdString( wxConvUTF8 ) ).starts_with( "Read saved selected." ) )
            {
                RefuseTurn( wxS( "Select one linked pad on the part or ask by reference, for example “What powers U1?”" ) );
                return;
            }
            if( comparePad && ( !localRead || IsSchematic() || !captured->selectedPad ) )
            {
                RefuseTurn( wxS( "Select a numbered pad on a named PCB net to compare it with its schematic pin." ) );
                return;
            }
            if( !displayedPad.empty() && captured->revision.selection != displayedPad )
            {
                RefuseTurn( comparePad ? wxS( "The selection changed. Select the pad you want and choose Compare pin." )
                                       : wxS( "The selection changed. Send the pad question again." ) );
                return;
            }
            m_turnFootprintInput.clear();
            const auto record = AssistantRecord( *captured, &m_turnFootprintInput );
            const auto& identity = record.at( "identity" );
            m_assistantSheet = identity.value( "indicator_source_sha256", std::string() );
            if( m_assistantSheet.empty() && !captured->selectedResistor.empty() )
                m_assistantSheet = IndicatorSourceHash( *captured );
            if( localRead && IsSchematic() && !sheetCheck && captured->selectedResistor.empty() )
            {
                RefuseTurn( wxS( "Select the body of one resistor on this sheet to inspect its connections." ) );
                return;
            }
            if( !expectedSelection.is_null() && expectedSelection != identity )
            {
                RefuseTurn( !follow.empty() && RouteDifferenceQuestion( follow )
                                        ? wxS( "The board or selection changed. Check both routes again before revising the limit." )
                                        : !follow.empty() && PlacementObservation( follow )
                                        ? wxS( "The board changed. Repeat the check with both pad names and your limit." )
                                        : !follow.empty()
                                        ? wxS( "The board or selection changed. Ask about the part again by name or select its pad." )
                                        : !revisedLength.empty()
                                        ? wxS( "The board or selection changed. Repeat the full path comparison with your limit." )
                                        : !revisedTrace.empty()
                                        ? wxS( "The board or selection changed. Give the current, minimum width and drop limit for this path." )
                                        : !revisedDc.empty()
                                        ? wxS( "The board or selection changed. Ask again with both current and sheet resistance." )
                                        : sheetCheck && SheetGainRevision( submitted.ToStdString( wxConvUTF8 ) )
                                        ? wxS( "The sheet changed. Repeat the complete gain question with the pins and load." )
                                        : sheetCheck && sheetTarget.find( ".setting " ) != std::string::npos
                                        ? wxS( "The drawing or selection changed. Repeat the regulator, target voltage and required accuracy." )
                                        : sheetCheck ? wxS( "The drawing or selection changed. Ask again about the selected part or name the reference and pin." )
                                        : wxS( "The selection changed before inspection. Choose Net details for the current pad or track." ) );
                return;
            }
            if( !localRead ) m_request->ChangeValue( {} );
            if( !m_projectFootprints && !localRead && m_hasRouteSelection && !m_previousNet.empty() && captured->reference != m_previousNet )
            {
                m_gate.Invalidate();
                m_phase.clear();
                m_inspectSelection = identity;
                m_inspectSelection["operation"] = "pcb.net.inspect";
                m_thread->Reply( m_turn, wxS( "Different net selected" ),
                    wxS( "The earlier request was about " ) + wxString::FromUTF8( m_previousNet )
                    + wxS( ". You selected " ) + wxString::FromUTF8( captured->reference )
                    + wxS( ". Inspect this net locally, or reselect the earlier net to continue that conversation." ),
                    {}, CONVERSATION_VIEW::READ_NET );
                UpdateComposer();
                return;
            }
            Dispatch( *captured, record.dump() );
            if( m_pid && !preserveDraft && !submitted.empty() && m_request->GetValue() == submitted )
            {
                if( localRead && !m_inspectionDraft.Matches( m_turn ) ) m_inspectionDraft.Remember( submitted );
                m_request->ChangeValue( {} );
            }
        }
        catch( const CAPTURE_REFUSAL& e ) { RefuseTurn( wxString::FromUTF8( e.what() ) ); }
        catch( const std::exception& ) { RefuseTurn( wxS( "The current editor facts could not be captured. Check the design and try again." ) ); }
    }

    void SendConsented()
    {
        if( m_pid || !m_planVisible || m_prepared.is_null() ) return;
        const bool controlled = m_provider == wxS( "controlled" );
        try
        {
            auto captured = m_capture( m_command );
            const auto reviewed = nlohmann::json::parse( m_jobRequest );
            const auto& reviewedIdentity = reviewed.at( "identity" );
            if( !captured || !m_gate.IsCurrent( m_ticket, captured->revision )
                || ( !reviewedIdentity.contains( "indicator_source_sha256" ) && !captured->selectedResistor.empty()
                     && m_assistantSheet != IndicatorSourceHash( *captured ) )
                || ( reviewedIdentity.contains( "indicator_source_sha256" )
                     && reviewedIdentity.at( "indicator_source_sha256" ) != IndicatorSourceHash( *captured ) ) )
                throw std::runtime_error( "expired" );
            const auto ticket = m_ticket;
            const auto preparation = m_prepared;
            bool retain = false;
            if( !m_privateKey.empty() && std::chrono::steady_clock::now() >= m_keyExpires )
                ForgetKey( m_privateKey );
            const bool reuse = !m_privateKey.empty();
            const auto consent = ConfirmAssistantData( *this, controlled, m_profileDisclosure, m_disclosure,
                                                       m_privateKey, retain, m_keyExpires );
            if( consent != ASSISTANT_CONSENT::SEND )
            {
                ForgetKey( m_privateKey );
                if( consent == ASSISTANT_CONSENT::EXPIRED )
                    Retire( wxS( "Review timed out" ),
                            wxS( "Your draft is back in the message box. Choose Send to prepare a fresh review when you’re ready." ), true );
                else
                    Retire( wxS( "Request cancelled" ), wxS( "No request was sent. Your design is unchanged." ), true );
                return;
            }
            auto fresh = m_capture( m_command );
            if( !fresh || !m_planVisible || ticket != m_ticket || m_prepared != preparation
                || !m_gate.IsCurrent( ticket, fresh->revision ) )
                throw std::runtime_error( "expired during review" );
            m_phase = "send";
            const auto request = AssistantRecord( *fresh );
            if( IsSchematic() && ( request.at( "identity" ) != reviewedIdentity
                || request.value( "resistor_observation", nlohmann::json( nullptr ) )
                   != reviewed.value( "resistor_observation", nlohmann::json( nullptr ) )
                || ( !reviewedIdentity.contains( "indicator_source_sha256" ) && !fresh->selectedResistor.empty()
                     && m_assistantSheet != IndicatorSourceHash( *fresh ) ) ) )
                throw std::runtime_error( "the schematic changed during consent" );
            if( !controlled && ( m_privateKey.empty() || ( reuse && std::chrono::steady_clock::now() >= m_keyExpires ) ) )
            {
                ForgetKey( m_privateKey );
                Retire( wxS( "Private entry expired" ),
                        wxS( "Your draft is back in the message box. Choose Send for a fresh review." ), true );
                return;
            }
            m_planVisible = false;
            m_thread->SetActions( m_turn, 0 );
            Dispatch( *fresh, request.dump(), controlled ? nullptr : &m_privateKey );
            m_prepared = nullptr;
            if( retain && !reuse && m_pid ) m_keyExpires = std::chrono::steady_clock::now() + std::chrono::minutes( 5 );
            else ForgetKey( m_privateKey );
        }
        catch( const std::exception& )
        {
            ForgetKey( m_privateKey );
            ReleaseProposal();
            RefuseTurn( wxS( "The design or request changed while you reviewed it. Inspect it again before sharing." ) );
        }
    }

    wxString WithIntent( const wxString& text ) const
    {
        return m_understood.empty() ? text : m_understood + wxS( "\n" ) + text;
    }

    wxString WithIntentDetails( const wxString& checks ) const
    {
        return m_intentDetails.empty() ? checks : checks + wxS( "\n\n" ) + m_intentDetails;
    }

    static wxString IntentDetails( const nlohmann::json& decision, bool omitRepeatedSummary = false )
    {
        wxString result;
        for( const auto& fact : decision.at( "facts" ) )
            if( !omitRepeatedSummary || fact != decision.at( "summary" ) )
                result += wxString::FromUTF8( fact.get<std::string>() ) + wxS( "\n" );
        const auto& req = decision.at( "requirements" );
        if( req.contains( "min_mv" ) && req.contains( "max_mv" ) )
            result += wxString::Format( wxS( "Requested supply %s to %s V DC\n" ),
                                        INDICATOR_INPUTS::Decimal( req.at( "min_mv" ).get<int>() ),
                                        INDICATOR_INPUTS::Decimal( req.at( "max_mv" ).get<int>() ) );
        if( req.contains( "max_ua" ) )
            result += wxString::Format( wxS( "Requested current ceiling %s mA\n" ),
                                        INDICATOR_INPUTS::Decimal( req.at( "max_ua" ).get<int>() ) );
        for( const auto& item : decision.at( "unknowns" ) )
            result += wxString::FromUTF8( item.get<std::string>() ) + wxS( "\n" );
        return result.Trim();
    }

    void CompareBoardFinding( CONVERSATION_VIEW::ID id, const SUPPLY_PAD& pad, const nlohmann::json& before )
    {
        const auto request = PadComparisonDraft( {}, pad.reference, pad.number );
        std::string selected;
        const auto error = m_findPad( wxString::FromUTF8( pad.reference ), wxString::FromUTF8( pad.number ),
                                      pad.uuid, selected, request );
        if( !error.empty() )
        {
            ShowEntryNotice( error );
            return;
        }
        nlohmann::json target;
        try
        {
            auto now = m_capture( PCB_NET_INSPECTION );
            if( now && now->refusal.empty() && now->selectedPad && selected == pad.uuid
                && now->selectedPad->reference == pad.reference && now->selectedPad->number == pad.number )
            {
                const auto fresh = AssistantIdentity( now->revision, "pcb.net.inspect", now->reference );
                if( SameBoardAtPad( before, fresh, pad ) ) target = fresh;
            }
        }
        catch( const std::exception& ) {}
        if( target.is_null() || m_turn != id || !m_thread->IsLatest( id ) || !m_request->IsEmpty()
            || !m_hasRouteSelection || m_changedDocument || m_pid || !m_phase.empty() || m_planVisible )
        {
            ShowEntryNotice( wxS( "Check the selection and ask again. If saved files changed, reopen the project." ) );
            return;
        }
        StartAssistant( true, target, wxString::FromUTF8( request ), true, selected, {}, true );
    }

    void RunBoardStep( const nlohmann::json& step, const PCB_CAPTURE& fresh,
                       const nlohmann::json* localIdentity = nullptr )
    {
        const auto status = step.at( "status" ).get<std::string>();
        const auto& params = step.at( "parameters" );
        const wxString message = wxString::FromUTF8( step.at( "summary" ).get<std::string>() );
        if( status != "proposed" )
        {
            if( !step.at( "command" ).is_null() ||
                ( status != "answered" && status != "unsupported" && status != "clarification" ) )
                throw std::runtime_error( "unverified PCB decision" );
            CONVERSATION_VIEW::ACTION_MASK actions = CONVERSATION_VIEW::REVISE;
            ClearBoardAdvice();
            wxString findings = m_intentDetails;
            if( step.contains( "trace_analysis" ) )
            {
                if( !localIdentity || status != "answered" || !m_hasRouteSelection
                    || params.at( "net" ) != fresh.reference || !step.at( "details" ).is_array() )
                    throw std::runtime_error( "the trace check no longer matches the selection" );
                for( const auto& row : step.at( "details" ) )
                    findings += wxS( "\n" ) + wxString::FromUTF8( row.get<std::string>() );
            }
            else if( localIdentity && m_previous.is_null() && !m_projectFootprints )
            {
                const auto option = ReviewShortcut( step, *localIdentity );
                if( params.contains( "compare_pad" ) )
                {
                    const auto pad = ComparisonTarget( step );
                    if( m_findPad && m_routeApply && !m_netReader && !m_projectSymbols )
                    {
                        m_alignmentPad = pad;
                        m_boardAdvice = *localIdentity;
                        m_boardAction = CONVERSATION_VIEW::COMPARE_PAD;
                        actions |= *m_boardAction;
                    }
                }
                else if( params.contains( "trial_pad" ) )
                {
                    const auto& row = params.at( "trial_pad" );
                    SUPPLY_PAD pad{ row.at( "reference" ).get<std::string>(), row.at( "number" ).get<std::string>(),
                                    row.at( "uuid" ).get<std::string>() };
                    const auto detail = params.at( "comparison" ).get<std::string>();
                    if( status != "answered" || params.size() != 2 || row.size() != 3 || step.size() != 4
                        || !CanonicalPcbId( pad.uuid ) || pad.number != "1" || detail.empty() || detail.size() > 4096
                        || !std::regex_match( pad.reference, std::regex( "[RC][1-9][0-9]{0,5}" ) ) )
                        throw std::runtime_error( "invalid component comparison" );
                    findings = wxString::FromUTF8( detail );
                    if( m_findPad && m_routeApply && !m_netReader )
                    {
                        m_trialPad = pad;
                        m_boardAdvice = *localIdentity;
                        m_boardAction = CONVERSATION_VIEW::SELECT_TRIAL_PAD;
                        actions |= *m_boardAction;
                    }
                }
                else if( option && HasReviewSource( *option, *localIdentity, m_turnFootprintInput )
                    && ( ( *option == CONVERSATION_VIEW::ROUTE_OPTIONS && m_finish )
                       || ( *option == CONVERSATION_VIEW::REVIEW_OUTPUTS && m_pcbLabel )
                       || ( ( *option == CONVERSATION_VIEW::PLACE_OPTIONS || *option == CONVERSATION_VIEW::REVIEW_LINKS )
                            && m_transferApply && m_transferPreview ) ) )
                {
                    m_boardAdvice = *localIdentity;
                    m_boardAction = option;
                    actions |= *option;
                }
            }
            if( localIdentity && !m_trialPad && !step.contains( "trace_analysis" ) )
            {
                m_inspectionDraft = INSPECTION_DRAFT::BoardQuestion( m_turn, m_displayRequest );
                if( !m_inspectionDraft.Matches( m_turn ) ) actions &= ~CONVERSATION_VIEW::REVISE;
                if( status == "answered" ) m_boardReading = m_turn;
            }
            m_thread->Reply( m_turn, step.contains( "trace_analysis" ) ? wxS( "Width and drop · ideal DC model" ) :
                    m_trialPad ? wxS( "What if · saved limits" ) :
                    status == "answered" ? wxS( "PCB at this check" ) : status == "unsupported"
                    ? wxS( "Outside current support" ) : wxS( "One detail needed" ), message, findings,
                    actions );
            if( step.contains( "trace_analysis" ) && step.at( "trace_analysis" ).contains( "comparison" ) )
                m_thread->SetComparison( m_turn, step.at( "trace_analysis" ).at( "comparison" ) );
            if( m_trialPad )
                m_thread->SetFindingTarget( m_turn, wxString::FromUTF8( m_trialPad->reference ),
                                            CONVERSATION_VIEW::SELECT_TRIAL_PAD );
            if( m_alignmentPad )
                m_thread->SetFindingTarget( m_turn, m_alignmentPad->Label(), CONVERSATION_VIEW::COMPARE_PAD );
            UpdateComposer();
            return;
        }
        const auto command = step.at( "command" ).get<std::string>();
        if( !params.is_object() || command.empty() || command.size() > 128 )
            throw std::runtime_error( "invalid proposed PCB task" );
        if( m_projectFootprints && ( command != PCB_FABRICATION || !params.empty() ) )
            throw std::runtime_error( "this project supports fabrication review only" );
        m_thread->Reply( m_turn, wxS( "Reviewing your request" ), message, m_intentDetails );
        if( command == "Review footprints" && m_transferApply )
        {
            for( const auto& item : params.items() )
                if( item.key() != "region_nm" && item.key() != "after_scope"
                    && item.key() != "pad_limit" && item.key() != "revise_limit" && item.key() != "pad_limits"
                    && item.key() != "first_board" )
                    throw std::runtime_error( "unsupported placement requirement" );
            if( params.contains( "after_scope" ) && params.at( "after_scope" ) != "all_missing" )
                throw std::runtime_error( "unsupported subsequent route" );
            if( params.contains( "pad_limit" ) != params.contains( "revise_limit" )
                || ( params.contains( "pad_limit" ) && ( !params.at( "pad_limit" ).is_object()
                                                        || !params.at( "revise_limit" ).is_boolean() ) ) )
                throw std::runtime_error( "invalid placement distance" );
            auto distances = nlohmann::json::array();
            if( params.contains( "pad_limits" ) )
            {
                distances = params.at( "pad_limits" );
                if( params.contains( "pad_limit" ) || !distances.is_array() || distances.size() < 2
                    || distances.size() > PLACEMENT_FORM::MAX_DISTANCES )
                    throw std::runtime_error( "invalid placement distance list" );
            }
            else if( params.contains( "pad_limit" ) )
                distances.push_back( { { "pad_limit", params.at( "pad_limit" ) },
                                       { "revise_limit", params.at( "revise_limit" ) } } );
            m_afterPlacement = params.contains( "after_scope" ) ? m_turn : 0;
            // From this point the placement form owns revision of the actual tool settings.
            m_inspectionDraft = {};
            ReviewFootprints( false, true, params.value( "region_nm", nlohmann::json( nullptr ) ),
                              distances, m_turnFootprintInput, 0, params.value( "first_board", nlohmann::json::object() ) );
            return;
        }
        if( command == PCB_FABRICATION && params.empty() && m_pcbLabel )
        {
            m_command = command;
            StartEngineering();
            return;
        }
        if( IsPcbAutoRouteRequest( command ) )
        {
            if( command == PCB_AUTO_ROUTE_BACK || IsOuterRouteRequest( command ) )
                throw std::runtime_error( "Confirm back copper in Auto-route." );
            const bool one = command == PCB_AUTO_ROUTE_SELECTED;
            if( params.size() != 4 || params.at( "scope" ) != ( one ? "selected_net" : "all_missing" )
                || params.at( "layer" ) != "F.Cu" || params.at( "preserve_existing" ) != true
                || params.at( "allow_vias" ) != false || ( one && !m_hasRouteSelection ) )
                throw std::runtime_error( "routing scope or protections changed" );
            m_routeChoice = one ? 1 : 0;
        }
        else if( command == "Finish gaps on the selected net" && m_hasRouteSelection && !step.contains( "operation" ) )
        {
            if( !params.empty() )
                m_requiredCopper = MeasuredGapLimit( params, fresh, m_turnNetRead );
            m_routeChoice = 2;
        }
        else if( step.contains( "operation" ) || !params.empty() || command != m_displayRequest.ToStdString( wxConvUTF8 ) )
            throw std::runtime_error( "unavailable local PCB command" );
        m_command = command;
        StartEngineering( {}, {}, m_requiredCopper.empty() ? nullptr : &fresh );
    }

    void FinishAssistant( const PCB_CAPTURE& fresh, const nlohmann::json& value, const std::string& hash )
    {
        const bool localRead = m_phase == "inspect";
        const bool localPreparation = m_phase == "prepare" && value.at( "provider" ) == "local";
        const bool projectPad = localRead && m_projectSymbols && m_command == PCB_PROJECT_PAD_COMPARISON;
        if( m_projectFootprints && !projectPad && ( !localPreparation || !value.contains( "board_step" ) ) )
            throw std::runtime_error( "this project needs a local fabrication review decision" );
        const bool quantityReply = !localRead && m_indicatorQuestion && m_previous.contains( "reply_to_question" );
        if( !m_gate.IsCurrent( m_ticket, fresh.revision )
            || ( !localRead && TurnUsesCheckedIndicator() && m_checkedIndicatorSheet != IndicatorSourceHash( fresh ) )
            || value.at( "schema" ) != "copperpath.native-assistant-result/1" || value.at( "phase" ) != m_phase
            || value.at( "provider" ) != ( localRead || localPreparation ? "local" : m_provider.ToStdString() )
            || value.at( "request_sha256" ) != Sha256Hex( m_jobRequest )
            || value.at( "snapshot_sha256" ) != Sha256Hex( fresh.revision.live, m_netReader && localRead ) )
            throw std::runtime_error( "expired assistant result" );
        const auto dispatched = nlohmann::json::parse( m_jobRequest );
        if( value.contains( "zone_review" ) )
        {
            if( !localRead || !m_layoutOnly || !m_netReader || IsSchematic() || !m_findPad
                || m_command != PCB_NET_INSPECTION || !fresh.selectedPad || dispatched != AssistantRecord( fresh )
                || !m_thread->IsLatest( m_turn ) || m_turn != m_jobTurn )
                throw std::runtime_error( "unexpected zone review" );
            const auto& source = dispatched.at( "identity" );
            auto pads = ZoneInspectionPads( value, dispatched.at( "message" ).get<std::string>(), source );
            m_gate.Invalidate();
            m_phase.clear();
            m_localReadTurn = 0;
            m_supplyReading = SUPPLY_READING{ m_turn, source, std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) ),
                                               hash, std::move( pads ) };
            ShowZoneReading( value.at( "zone_review" ), std::nullopt );
            return;
        }
        if( m_command == SHEET_CHECK || value.contains( "sheet_review" ) )
        {
            const auto metrics = nlohmann::json{ { "request_count", 0 }, { "cost_nano_usd", 0 }, { "transport", "local" } };
            if( !IsSchematic() || !localRead || m_command != SHEET_CHECK || !fresh.schematicInspectionOnly
                || dispatched != AssistantRecord( fresh ) || value.size() != 9 || value.at( "metrics" ) != metrics )
                throw std::runtime_error( "the electrical review no longer matches the sheet" );
            const auto& review = value.at( "sheet_review" );
            const auto trace = SheetTraceChoices( review, m_sheetQuestion );
            const bool tracked = m_sheetQuestion.starts_with( "Check sheet dc power tracks " );
            const bool routedPower = IsRoutedPowerCheck( m_sheetQuestion );
            const bool suggested = review.contains( "suggested_tolerance" );
            const auto suggestion = review.value( "suggested_tolerance", std::string{} );
            if( review.size() != 2u + review.count( "locations" ) + review.count( "pin_choices" )
                               + review.count( "suggested_tolerance" )
                               + review.count( "trial_marking" ) + review.count( "board_drc_sha256" ) + review.count( "saved_wiring" )
                || ( suggested && ( !OfferedTolerance( suggestion ) || !IsNetworkPowerCheck( m_sheetQuestion )
                                    || m_sheetQuestion.find( " try " ) != m_sheetQuestion.npos || !review.contains( "locations" )
                                    || review.contains( "trial_marking" ) || review.contains( "pin_choices" )
                                    || review.contains( "saved_wiring" ) ) )
                || ( !tracked && review.contains( "board_drc_sha256" ) )
                || ( tracked && ( ( !IsDifferenceCheck( m_sheetQuestion ) && !routedPower )
                        || suggested || review.contains( "trial_marking" )
                        || review.contains( "pin_choices" ) || !review.contains( "board_drc_sha256" ) ) )
                || review.at( "summary" ).get_ref<const std::string&>().empty()
                || review.at( "details" ).get_ref<const std::string&>().empty() )
                throw std::runtime_error( "incomplete electrical report" );
            VerifyPadReports( std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) ) / "native", value );
            m_phase.clear();
            m_gate.Invalidate();
            m_shownSheetPin.reset();
            m_electricalTurn = m_turn;
            m_lastSheet = nullptr;
            // Retain only the subject named by the user. No text in the reply
            // can supply a new target, previous answer, or approval.
            m_lastPart = SheetQuestionReference( m_sheetQuestion );
            m_lastLoad.clear();
            const bool connector = m_sheetQuestion.starts_with( "Check sheet connector " );
            const bool gain = m_sheetQuestion.starts_with( "Check sheet gain " );
            const auto split = gain || connector ? std::string::npos : m_sheetQuestion.find( " load " );
            if( split != std::string::npos )
            {
                const auto first = std::string( SHEET_CHECK ).size() + 1;
                m_lastLoad = m_sheetQuestion.substr( first, split - first );
            }
            // A general check can locate a verified pair without making either
            // part the implicit subject of a later command.
            const bool overview = m_sheetQuestion == SHEET_CHECK;
            const bool pair = SheetPairNavigation( m_sheetQuestion );
            const bool difference = IsDifferenceCheck( m_sheetQuestion );
            const bool power = IsNetworkPowerCheck( m_sheetQuestion );
            const bool show = m_focusPin && ( overview || pair || connector || gain || difference || power
                                               || routedPower || !m_lastPart.empty() )
                              && review.contains( "locations" );
            if( difference ? show : ( gain || m_sheetQuestion.starts_with( "Check sheet dc power " )
                || show || !m_lastPart.empty() || !m_lastLoad.empty() ) )
                m_lastSheet = dispatched.at( "identity" );
            CONVERSATION_VIEW::ACTION_MASK actions = 0;
            if( show || !trace.empty() )
                m_peerReceipts.emplace_back( std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) ), hash );
            if( show )
            {
                m_peerLocations = SheetPinLocations( review );
                if( ( power || routedPower )
                    && std::any_of( m_peerLocations.begin(), m_peerLocations.end(),
                                    []( const auto& pin ){ return pin.number != "1"; } ) )
                    throw std::runtime_error( "The power check has an unexpected pin target." );
                actions = m_peerLocations.size() == 1 ? CONVERSATION_VIEW::LOCATE_PIN : CONVERSATION_VIEW::CHOOSE_PIN;
            }
            if( !trace.empty() ) actions |= CONVERSATION_VIEW::TRACE_PIN;
            const bool sizing = gain && ( m_sheetQuestion.find( " size " ) != std::string::npos
                                          || m_sheetQuestion.find( " estimate " ) != std::string::npos );
            const bool choosing = gain && m_sheetQuestion.find( " choose " ) != std::string::npos;
            const bool supply = m_sheetQuestion.starts_with( "Check sheet " )
                    && SupplyBandQuestion( m_sheetQuestion.substr( std::string( "Check sheet " ).size() ) );
            wxString rangeHint;
            if( power && show && m_circuitApply && !wxGetEnv( wxS( "COPPERPATH_NATIVE_PAD_PARENT" ), nullptr ) )
            {
                const auto text = suggested ? SuggestedPowerCheck( m_sheetQuestion, suggestion )
                                            : m_sheetQuestion.substr( std::string( "Check sheet " ).size() );
                // The worker can read some longer or nonnumeric pin names
                // outside the narrower edit contract. Keep the reading visible.
                if( suggested && text.empty() )
                    rangeHint = wxS( "\nThis comparison supports inspection only. No change has been prepared." );
                const auto percent = PowerTrialPercent( text );
                if( percent.empty() && !suggested && rangeHint.empty() && text.find( " limit " ) != std::string::npos )
                {
                    const auto context = nlohmann::json::parse( fresh.structuredRequest ).at( "context" );
                    if( context.at( "saved_sha256" ).contains( context.at( "project" ).get<std::string>() + ".kicad_pcb" ) )
                        rangeHint = wxS( "\nTo include tracks, ask “Compare the saved PCB at … microohms per square” using your copper value." );
                }
                if( !percent.empty() )
                {
                    const auto context = nlohmann::json::parse( fresh.structuredRequest ).at( "context" );
                    const auto target = SelectedPowerTrial( m_peerLocations, fresh.revision.selection );
                    const bool linked = context.at( "saved_sha256" ).contains(
                            context.at( "project" ).get<std::string>() + ".kicad_pcb" );
                    m_powerQuestion = POWER_QUESTION{ m_turn, text, PowerQuestionSource( fresh ),
                                                      m_peerReceipts.front() };
                    if( !suggested && fresh.selectedSheetSymbol && !target.empty() )
                    {
                        actions |= CONVERSATION_VIEW::PREVIEW_RANGE;
                        rangeHint = wxS( "\nPreview " ) + wxString::FromUTF8( target + " at " + percent )
                                    + ( linked ? wxS( ". Check both documents for a separate project copy." )
                                               : wxS( " with the same resistance." ) );
                    }
                    else
                    {
                        actions |= CONVERSATION_VIEW::RECHECK_CHOICE;
                        rangeHint = fresh.selectedSheetSymbol && !target.empty()
                                ? wxString::FromUTF8( "\nCheck " + target + " at " + percent + " before previewing a change." )
                                : wxS( "\nSelect a suggested resistor, then choose Check selected part." );
                    }
                }
            }
            if( ( choosing || supply ) && show && review.contains( "trial_marking" ) && ValueTrialPins( m_peerLocations, supply )
                && m_circuitApply && TrialResistorMarking( review.at( "trial_marking" ).get<std::string>(), supply ) )
            {
                const auto& pin = m_peerLocations.front();
                const auto& part = pin.reference;
                if( fresh.selectedSheetSymbol && fresh.revision.selection.ends_with(
                        "@" + Sha256Hex( nlohmann::json::array( { pin.symbolUuid } ).dump() ) ) )
                {
                    actions |= CONVERSATION_VIEW::PREVIEW_RANGE;
                    rangeHint = wxS( "\nPreview " ) + wxString::FromUTF8( part + " at " + review.at( "trial_marking" ).get<std::string>() )
                              + wxS( " before applying." );
                }
                else
                    rangeHint = wxS( "\nTo preview a change, select the " ) + wxString::FromUTF8( part )
                              + wxS( " body and repeat this comparison." );
            }
            wxString handoff;
            if( routedPower && show && !BoardPowerDraft( m_sheetQuestion ).empty()
                && wxGetEnv( wxS( "COPPERPATH_NATIVE_PCB_HANDOFF" ), &handoff ) && handoff == wxS( "available" ) )
                rangeHint += wxS( "\nOpen PCB to check these limits on the board." );
            const auto title = choosing ? wxS( "Compare part values · open sheet" )
                    : supply ? wxS( "Output voltage · open sheet" )
                    : sizing ? wxS( "Cutoff estimate · open sheet" )
                    : routedPower ? wxS( "Power · saved PCB vs ideal" )
                    : tracked ? wxS( "Voltage · saved PCB vs ideal" )
                    : difference ? wxS( "Voltage difference · open sheet" )
                    : m_sheetQuestion.starts_with( "Check sheet dc power " ) ? wxS( "DC power · open sheet" )
                    : connector ? wxS( "Pin assignments · open sheet" )
                    : gain ? wxS( "Loaded gain · open sheet" )
                    : m_sheetQuestion.ends_with( ".supplies" ) ? wxS( "Power inputs · open sheet" )
                    : actions && overview ? wxS( "Check these pins · open sheet" )
                    : review.contains( "saved_wiring" ) ? wxS( "Open and saved wiring" )
                    : actions ? wxS( "Pin connections · open sheet" ) : wxS( "Electrical check · open sheet" );
            m_thread->Reply( m_turn, title, wxString::FromUTF8( review.at( "summary" ).get<std::string>() ) + rangeHint,
                             wxString::FromUTF8( review.at( "details" ).get<std::string>() ), actions );
            UpdateComposer();
            return;
        }
        const bool reviewValue = localRead && !projectPad && m_valueReviewTurn == m_turn && m_expectedValue
                                 && dispatched.at( "message" ) == PCB_VALUE_REVIEW;
        const bool comparePad = reviewValue || ( localRead
                                 && dispatched.at( "message" ) == ( projectPad ? PCB_PROJECT_PAD_COMPARISON : PCB_PAD_COMPARISON ) );
        if( projectPad || comparePad || value.contains( "pad_comparison" ) )
        {
            const auto metrics = nlohmann::json{ { "request_count", 0 }, { "cost_nano_usd", 0 }, { "transport", "local" } };
            if( !comparePad || IsSchematic() || m_projectFootprints != projectPad || !m_hasRouteSelection || !fresh.selectedPad
                || m_command != ( projectPad ? PCB_PROJECT_PAD_COMPARISON : PCB_NET_INSPECTION )
                || dispatched.size() != 6 || dispatched.at( "phase" ) != "inspect" || dispatched.at( "previous" ) != nullptr
                || dispatched.at( "preparation" ) != nullptr || value.size() != ( projectPad ? 8u : reviewValue ? 11u : 9u )
                || value.at( "metrics" ) != metrics
                || AssistantIdentity( fresh.revision, "pcb.net.inspect", fresh.reference ) != dispatched.at( "identity" ) )
                throw std::runtime_error( "the comparison no longer matches the live selected pad" );
            const auto reports = std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) ) / "native";
            VerifyPadReports( reports, value, projectPad );
            auto reading = CheckedPadComparison( fresh, value.at( "pad_comparison" ) );
            if( reviewValue && ( !m_padValue || !reading.valueChange || reading.valueChange != m_expectedValue ) )
                throw CAPTURE_REFUSAL( "The checked part or schematic value changed. Compare the pad again." );
            m_gate.Invalidate();
            m_phase.clear();
            m_padReading = PAD_READING{ m_turn, dispatched.at( "identity" ), reading,
                                        std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) ), hash, fresh.selectedPad->footprintId };
            m_nextPadCheck = std::chrono::steady_clock::now() + std::chrono::seconds( 3 );
            if( reviewValue )
            {
                wxString guidance = wxS( "The checked PCB findings could not be read. Compare the current pad and review the findings again." );
                try
                {
                    const auto& findings = value.at( "value_findings" );
                    const auto count = [&]( const char* name ){
                        const auto& n = findings.at( name );
                        if( !n.is_number_integer() || n < 0 || n > 1000000 )
                            throw CAPTURE_REFUSAL( "The checked PCB findings are incomplete." );
                        return n.get<int>();
                    };
                    if( !findings.is_object() || findings.size() != 3 ) throw CAPTURE_REFUSAL( "Incomplete PCB findings." );
                    const auto raw = findings.at( "details" ).get<std::string>();
                    const auto details = wxString::FromUTF8( raw.data(), raw.size() );
                    if( raw.empty() || raw.size() > 24 * 1024 || details.ToStdString( wxConvUTF8 ) != raw )
                        throw CAPTURE_REFUSAL( "The checked PCB findings exceed the display limit." );
                    for( wxUniChar c : details )
                    {
                        const auto n = c.GetValue();
                        if( ( n < 32 && n != '\n' ) || ( n >= 0x7f && n <= 0x9f ) || ( n >= 0x2028 && n <= 0x202e )
                            || ( n >= 0x2066 && n <= 0x2069 ) ) throw CAPTURE_REFUSAL( "Invalid PCB findings." );
                    }
                    guidance = wxS( "The saved comparison or its preview files changed. Compare the current pad again." );
                    const auto checked = CurrentValuePreview( *m_expectedValue );
                    guidance = wxS( "KiCad could not reproduce this value as the only change on the current PCB. Inspect the component in Footprint Properties." );
                    if( m_padValue( *m_expectedValue, &checked, false, {} ) != APPLY_RESULT::VERIFIED )
                        throw CAPTURE_REFUSAL( "KiCad could not reproduce the checked value on the current board." );
                    const auto& comparison = value.at( "pad_comparison" );
                    auto& text = m_padReading->text;
                    text.heading = wxString::FromUTF8( m_expectedValue->reference + " PCB value change" );
                    text.body = ValueChangeText( *m_expectedValue )
                            + wxString::Format( wxS( "\nPCB checks found %d open connections, %d warnings. Saved schematic ERC found %d errors, %d warnings." ),
                                    count( "opens" ), count( "warnings" ), comparison.at( "errors" ).get<int>(),
                                    comparison.at( "warnings" ).get<int>() );
                    text.body += wxString::Format( wxS( " %d ERC checks disabled. Choose Show findings for the full list." ),
                                                   int( comparison.at( "disabled_erc" ).size() ) );
                    text.details += wxS( "\n\nPCB checks for the proposed value\n" ) + details;
                    m_valueReadyTurn = m_turn;
                    m_thread->Reply( m_turn, text.heading, text.body, text.details,
                            CONVERSATION_VIEW::APPLY_PCB_VALUE | CONVERSATION_VIEW::CANCEL_PCB_VALUE );
                }
                catch( ... )
                {
                    RetirePadReading();
                    m_thread->Reply( m_turn, wxS( "PCB value change unavailable" ),
                            guidance,
                            reading.details, 0 );
                }
                UpdateComposer();
                return;
            }
            ReplyToPadReading();
            UpdateComposer();
            return;
        }
        if( !localRead )
        {
            // A send consumes m_prepared at dispatch. Its immutable request digest
            // binds that consent link; compare the still-live design and question here.
            std::string handoff;
            const auto current = AssistantRecord( fresh, &handoff );
            if( handoff != m_turnFootprintInput )
                throw CAPTURE_REFUSAL( "The schematic handoff changed. Ask about this board again." );
            if( current.at( "identity" ) != dispatched.at( "identity" ) || current.at( "previous" ) != dispatched.at( "previous" )
                || current.value( "allow_interpretation", false ) != dispatched.value( "allow_interpretation", false )
                || current.value( "net_observation", nlohmann::json( nullptr ) )
                   != dispatched.value( "net_observation", nlohmann::json( nullptr ) )
                || current.value( "resistor_observation", nlohmann::json( nullptr ) )
                   != dispatched.value( "resistor_observation", nlohmann::json( nullptr ) )
                || current.value( "current_question", false ) != dispatched.value( "current_question", false )
                || current.value( "supply_question", false ) != dispatched.value( "supply_question", false ) )
                throw std::runtime_error( "the assistant request no longer matches this design and question" );
        }
        if( localPreparation )
        {
            RetireResistorReading();
            const nlohmann::json metrics = { { "request_count", 0 }, { "cost_nano_usd", 0 }, { "transport", "local" } };
            if( value.size() != 7 || value.at( "metrics" ) != metrics )
                throw std::runtime_error( "invalid local preparation" );
            if( value.contains( "board_step" ) )
            {
                if( IsSchematic() || !dispatched.at( "identity" ).contains( "board_work" ) )
                    throw std::runtime_error( "the PCB task has no current capture" );
                ReleaseProposal();
                m_phase.clear();
                RunBoardStep( value.at( "board_step" ), fresh, &dispatched.at( "identity" ) );
                return;
            }
            if( value.contains( "local_current" ) || value.contains( "local_supply" ) )
            {
                const bool supply = value.contains( "local_supply" );
                if( !quantityReply || supply != m_indicatorQuestion->NeedsSupply()
                    || !dispatched.value( supply ? "supply_question" : "current_question", false ) )
                    throw std::runtime_error( "the answer does not match the current question" );
                const auto& limits = value.at( supply ? "local_supply" : "local_current" );
                const auto inputs = CheckedIndicatorInputs( limits );
                for( const auto& quantity : m_indicatorQuestion->confirmed.items() )
                    if( limits.at( quantity.key() ) != quantity.value() )
                        throw std::runtime_error( "the answer changed a previously confirmed requirement" );
                const auto sheet = m_indicatorQuestion->sheet;
                m_indicatorQuestion.reset();
                m_currentQuestionTurn = 0;
                m_previous.erase( "reply_to_question" );
                ReleaseProposal();
                m_phase.clear();
                m_indicatorInputs = inputs;
                m_indicatorTurn = m_turn;
                m_command = inputs.Command().ToStdString();
                m_understood = supply
                    ? wxString::Format( wxS( "Using your %s to %s V supply and the earlier %s mA limit." ),
                                        INDICATOR_INPUTS::Decimal( inputs.minimumMv ), INDICATOR_INPUTS::Decimal( inputs.maximumMv ),
                                        INDICATOR_INPUTS::Decimal( inputs.maximumUa ) )
                    : wxString::Format( wxS( "Using your %s mA limit and the supply from the preceding question." ),
                                        INDICATOR_INPUTS::Decimal( inputs.maximumUa ) );
                m_intentDetails = wxS( "Copperpath read this quantity locally. No model request was sent for this answer." );
                StartEngineering( sheet );
                return;
            }
            const auto& identity = dispatched.at( "identity" );
            if( ( IsSchematic() ? !identity.contains( "reference_selection_id" )
                                   : identity.at( "operation" ) != "pcb.reference.translate" )
                || value.at( "unchanged_reference" ) != identity.at( "reference" ) )
                throw std::runtime_error( "the selected reference changed" );
            ReleaseProposal();
            m_phase.clear();
            m_currentQuestionTurn = 0;
            m_indicatorQuestion.reset();
            if( m_previous.is_object() ) m_previous.erase( "reply_to_question" );
            m_thread->Reply( m_turn, wxS( "Reference kept in place" ), wxS( "This request made no change to " )
                    + wxString::FromUTF8( identity.at( "reference" ).get<std::string>() ) + wxS( "’s reference text." ) );
            UpdateComposer();
            return;
        }
        const nlohmann::json link{ { "job", wxFileName( m_job ).GetFullName().ToStdString() }, { "sha256", hash } };
        if( m_phase == "prepare" )
        {
            m_prepared = link;
            m_disclosure = wxString::FromUTF8( value.at( "disclosure" ).get<std::string>() );
            m_profileDisclosure = wxString::FromUTF8( value.at( "profile_disclosure" ).get<std::string>() );
            m_planVisible = true;
            const auto facts = wxString::FromUTF8( value.at( "summary" ).get<std::string>() );
            m_thread->Reply( m_turn, m_provider == wxS( "controlled" ) ? wxS( "Controlled reply ready" ) : wxS( "Ready to ask AI" ),
                    facts + ( m_provider == wxS( "controlled" ) ? wxS( " Review the offline test input." )
                                                               : wxS( " Review the data and cost before sending." ) ),
                    m_disclosure, CONVERSATION_VIEW::CONSENT | CONVERSATION_VIEW::REVISE | CONVERSATION_VIEW::DISCARD );
            UpdateComposer();
            return;
        }
        const auto& decision = value.at( "decision" );
        const bool answered = decision.at( "status" ) == "answered";
        const auto opName = decision.at( "operation" );
        const auto trace = TraceQuestion( dispatched.at( "message" ).get_ref<const std::string&>() );
        const bool netPath = value.contains( "net_path" );
        const bool loopPaths = value.contains( "loop_paths" );
        const bool comparedPaths = value.contains( "compared_paths" );
        if( comparedPaths )
        {
            if( !localRead || IsSchematic() || ( m_command != PCB_LIVE_DISTANCES && m_command != PCB_SNAPSHOT_REVIEW )
                || m_jobTurn != m_turn || !m_thread->IsLatest( m_turn ) )
                throw std::runtime_error( "The route comparison is no longer current." );
            ReadComparedPaths( value, dispatched.at( "message" ).get_ref<const std::string&>(),
                               m_command == PCB_LIVE_DISTANCES ? "pcb.placement.measure" : "pcb.snapshot.inspect" );
        }
        // Reconstruct the request while its inspection phase is still live.
        // Presentation clears that phase and no longer has the same context.
        if( value.contains( "resistor_group" ) )
        {
            if( !localRead || !answered || IsSchematic() || opName != "pcb.net.inspect"
                || m_command != PCB_NET_INSPECTION || m_turn != m_jobTurn || !m_thread->IsLatest( m_turn )
                || !PULLUP_INPUTS::CheckedRead( dispatched, AssistantRecord( fresh ), value.at( "metrics" ) )
                || AssistantIdentity( fresh.revision, "pcb.net.inspect", fresh.reference ) != dispatched.at( "identity" ) )
                throw std::runtime_error( "Select the signal again and choose Net details." );
        }
        if( loopPaths )
        {
            const auto& paths = value.at( "loop_paths" );
            const auto& question = dispatched.at( "message" ).get_ref<const std::string&>();
            const auto metrics = nlohmann::json{ { "request_count", 0 }, { "cost_nano_usd", 0 }, { "transport", "local" } };
            if( !localRead || !answered || IsSchematic() || !fresh.selectedPad || trace || netPath
                || value.contains( "trace_review" ) || m_command != PCB_NET_INSPECTION
                || !question.starts_with( DC_EXTRA_PREFIX ) || question != ExtraDropQuestion( question )
                || value.at( "provider" ) != "local" || metrics != value.at( "metrics" )
                || opName != "pcb.net.inspect" || !decision.at( "command" ).is_null()
                || decision.at( "requires_editor_approval" ) != false || dispatched != AssistantRecord( fresh )
                || paths.size() != ( paths.contains( "fit" ) ? 4u : 2u )
                || ReadFabricationLocation( paths.at( "location" ), true ).path.empty()
                || ReadFabricationLocation( paths.at( "return_path" ), true ).path.empty() )
                throw std::runtime_error( "Select the feed pad and check both paths again." );
            if( paths.contains( "fit" ) )
                CheckedWidthBoards( std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) ),
                                    hash, dispatched.at( "identity" ) );
        }
        if( netPath )
        {
            const auto& path = value.at( "net_path" );
            const auto metrics = nlohmann::json{ { "request_count", 0 }, { "cost_nano_usd", 0 }, { "transport", "local" } };
            if( !localRead || !answered || IsSchematic() || !fresh.selectedPad || m_netReader
                || m_command != PCB_NET_INSPECTION || dispatched.at( "message" ) != PCB_NET_INSPECTION
                || opName != "pcb.net.inspect" || dispatched != AssistantRecord( fresh )
                || metrics != value.at( "metrics" ) || path.size() != 2
                || path.at( "caption" ).get_ref<const std::string&>().size() > 384
                || ReadFabricationLocation( path.at( "location" ), true ).path.empty() )
                throw std::runtime_error( "Select the pad again and check Net details." );
        }
        if( trace || value.contains( "trace_review" ) )
        {
            const auto metrics = nlohmann::json{ { "request_count", 0 }, { "cost_nano_usd", 0 }, { "transport", "local" } };
            if( !trace || !localRead || !answered || m_command != PCB_NET_INSPECTION
                || !value.contains( "trace_review" ) || dispatched.at( "message" ) != trace->Question()
                || dispatched != AssistantRecord( fresh ) || metrics != value.at( "metrics" ) )
                throw std::runtime_error( "The local trace limits changed. Check this selection again." );
            const auto& review = value.at( "trace_review" );
            if( trace->fit != review.contains( "fit" ) )
                throw std::runtime_error( "Missing or unexpected width trial." );
            if( trace->fit )
                WidthTrialEvidence( std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) ),
                                    dispatched.at( "identity" ), review );
        }
        const bool liveDistances = m_command == PCB_LIVE_DISTANCES;
        const bool liveContacts = m_command == PCB_LIVE_CONTACTS;
        const bool snapshotReview = m_command == PCB_SNAPSHOT_REVIEW || liveDistances || liveContacts;
        const auto pads = SupplyPads( value );
        const bool bypassPad = value.contains( "bypass_pad" );
        if( bypassPad && ( !fresh.selectedPad || dispatched.at( "message" ) != "Read saved selected.supplies"
                          || fresh.revision.selection == pads.front().uuid
                          || decision.at( "parameters" ).at( "net" ) != fresh.reference ) )
            throw std::runtime_error( "bypass selection changed" );
        if( snapshotReview || opName == "pcb.snapshot.inspect" || opName == "pcb.placement.measure" || opName == "pcb.contacts.compare" )
        {
            const auto& params = decision.at( "parameters" );
            const auto metrics = nlohmann::json{ { "request_count", 0 }, { "cost_nano_usd", 0 }, { "transport", "local" } };
            if( !snapshotReview || !answered || opName != ( liveDistances ? "pcb.placement.measure" :
                                                             liveContacts ? "pcb.contacts.compare" : "pcb.snapshot.inspect" )
                || ( liveDistances && !pads.empty() ) || dispatched != AssistantRecord( fresh )
                || ( liveContacts && ( !localRead || m_netReader || m_projectFootprints
                      || ( !pads.empty() && !value.contains( "contact_pads" ) ) ) )
                || value.at( "metrics" ) != metrics || params.size() != 1
                || params.at( "question" ) != dispatched.at( "message" ) )
                throw std::runtime_error( "the board or its question changed" );
        }
        // Reconstruct the exact record while the inspect phase is still active.
        const bool partReading = value.contains( "read_subject" );
        if( partReading )
        {
            const auto ref = SnapshotSubject( dispatched.at( "message" ).get_ref<const std::string&>() );
            if( !localRead || !m_netReader || !answered || ref.empty() || value.at( "read_subject" ) != ref
                || ( ref == "selected" ? m_command != PCB_NET_INSPECTION || opName != "pcb.net.inspect"
                                           || dispatched != AssistantRecord( fresh ) : !snapshotReview ) )
                throw std::runtime_error( "the saved component question changed" );
        }
        const bool boardTask = !IsSchematic() && !localRead && dispatched.at( "identity" ).contains( "board_work" )
                               && ( opName == "pcb.work.inspect" || opName == "pcb.route.auto" || opName == "pcb.footprint.transfer"
                                    || opName == "pcb.fabrication.review" );
        const bool previewAnswer = answered && !localRead && TurnUsesCheckedIndicator()
                                   && decision.at( "operation" ) == "schematic.indicator.inspect_preview";
        const bool boardAnswer = answered && IsSchematic() && !localRead && m_turnHandoff
                                 && decision.at( "operation" ) == "schematic.indicator.inspect_pcb";
        const bool resistorAnswer = answered && IsSchematic() && !fresh.selectedResistor.empty()
                                 && decision.at( "operation" ) == "schematic.resistor.inspect"
                                 && decision.at( "parameters" ).at( "reference" ) == fresh.selectedResistor;
        const bool reviewedResistor = value.contains( "reviewed_resistor" );
        if( reviewedResistor && ( !resistorAnswer || localRead || !dispatched.contains( "resistor_observation" )
            || value.at( "reviewed_resistor" ) != dispatched.at( "resistor_observation" )
            || value.contains( "resistor_proof" ) || value.contains( "inspected_netlist_sha256" )
            || value.contains( "inspected_erc_sha256" ) ) )
            throw std::runtime_error( "the earlier resistor reading does not match this request" );
        if( resistorAnswer && ( m_assistantSheet.empty() || m_assistantSheet != IndicatorSourceHash( fresh ) ) )
            throw std::runtime_error( "the resistor or its sheet changed" );
        if( resistorAnswer && !reviewedResistor )
        {
            auto hasPin = [&]( const char* name ) {
                const auto pin = value.value( name, std::string() );
                return pin.size() == 64 && pin.find_first_not_of( "0123456789abcdef" ) == std::string::npos;
            };
            const bool hasFindings = decision.at( "parameters" ).contains( "sheet_erc" );
            if( !value.contains( "resistor_proof" ) || !hasPin( "inspected_netlist_sha256" )
                || value.contains( "inspected_erc_sha256" ) != hasFindings || ( hasFindings && !hasPin( "inspected_erc_sha256" ) ) )
                throw std::runtime_error( "the resistor findings and their source reports differ" );
        }
        const bool refusalAnswer = answered && !IsSchematic() && !localRead && m_hasRouteSelection && !m_turnRefusal.is_null()
                                   && decision.at( "operation" ) == "pcb.route.inspect_refusal"
                                   && decision.at( "parameters" ).at( "net" ) == fresh.reference;
        if( ( m_phase != "send" && !localRead ) || ( localRead && !answered )
            || decision.at( "schema" ) != "copperpath.native-intent/1"
            || decision.at( "requires_editor_approval" ) != !answered
            || ( answered && !decision.at( "command" ).is_null() )
            || ( answered && !snapshotReview && !boardTask && !previewAnswer && !boardAnswer && !refusalAnswer && !resistorAnswer && ( IsSchematic() || !m_hasRouteSelection || decision.at( "operation" ) != "pcb.net.inspect"
                                                || decision.at( "parameters" ).at( "net" ) != fresh.reference ) )
            || ( !answered && decision.at( "status" ) != "proposed" && decision.at( "status" ) != "clarification"
                 && decision.at( "status" ) != "unsupported" ) )
            throw std::runtime_error( "invalid assistant decision" );
        std::vector<SCHEMATIC_PEER_PIN> peerLocations;
        bool invalidPeerChoices = false;
        if( value.contains( "peer_location" ) || value.contains( "peer_choices" ) )
        {
            if( !resistorAnswer ) throw std::runtime_error( "unexpected pin location" );
            try { peerLocations = CheckedPeerPins( value, decision.at( "parameters" ), localRead ); }
            catch( const std::exception& )
            {
                if( !value.contains( "peer_choices" ) ) throw;
                invalidPeerChoices = true;
            }
        }
        if( previewAnswer || boardAnswer )
        {
            const nlohmann::json checkedLimits = { { "min_mv", m_indicatorInputs.minimumMv },
                    { "max_mv", m_indicatorInputs.maximumMv }, { "max_ua", m_indicatorInputs.maximumUa } };
            if( decision.at( "requirements" ) != checkedLimits )
                throw std::runtime_error( "the circuit requirements changed" );
        }
        m_indicatorQuestion.reset();
        const auto& limits = decision.at( "requirements" );
        if( !localRead && IsSchematic() && decision.at( "status" ) == "clarification"
            && decision.at( "operation" ) == "schematic.indicator.insert"
            && ( ( decision.at( "conversation" ).at( "pending_reason" ) == "current_limit"
                   && limits.size() == 2 && SupportedIndicatorSupply( limits ) )
                 || ( decision.at( "conversation" ).at( "pending_reason" ) == "supply_range"
                      && limits.size() == 1 && SupportedIndicatorCurrent( limits ) ) ) )
        {
            const auto& state = decision.at( "conversation" );
            if( fresh.schematicInspectionOnly || !decision.at( "command" ).is_null()
                || decision.at( "parameters" ) != nlohmann::json::object()
                || state.at( "operation" ) != decision.at( "operation" ) || state.at( "requirements" ) != limits
                || m_assistantSheet != IndicatorSourceHash( fresh ) )
                throw std::runtime_error( "the source of the current question changed" );
            m_indicatorQuestion = INDICATOR_QUESTION{ limits, m_assistantSheet };
        }
        if( !localRead )
        {
            m_previous = link;
            m_previousNet = !IsSchematic() && m_hasRouteSelection ? fresh.reference : std::string();
        }
        m_currentQuestionTurn = decision.at( "status" ) == "clarification" ? m_turn : 0;
        m_phase.clear();
        RetireResistorReading();
        m_gate.Invalidate();
        m_understood = wxString::FromUTF8( decision.at( "summary" ).get<std::string>() );
        m_intentDetails = IntentDetails( decision, snapshotReview );
        if( !localRead && m_provider == wxS( "controlled" ) ) m_understood.Prepend( wxS( "Controlled reply · " ) );
        if( boardTask )
        {
            RunBoardStep( decision, fresh );
            return;
        }
        if( answered )
        {
            if( previewAnswer || boardAnswer )
            {
                m_recheckSheet = m_checkedIndicatorSheet;
                const auto title = previewAnswer ? wxS( "Checked preview calculation" ) : wxS( "PCB transfer review" );
                m_thread->Reply( m_turn, title, m_understood, m_intentDetails,
                                 CONVERSATION_VIEW::RECHECK_INDICATOR );
            }
            else if( resistorAnswer )
            {
                m_resistorReadTurn = m_turn;
                if( !peerLocations.empty() && m_focusPin )
                {
                    m_peerLocations = std::move( peerLocations );
                    const std::filesystem::path job( m_job.ToStdString( wxConvUTF8 ) );
                    m_peerReceipts.emplace_back( job, hash );
                    if( reviewedResistor )
                    {
                        const auto& original = value.at( "reviewed_resistor" );
                        m_peerReceipts.emplace_back( job.parent_path() / original.at( "job" ).get<std::string>(),
                                                     original.at( "sha256" ).get<std::string>() );
                    }
                }
                const auto title = reviewedResistor && !m_peerLocations.empty() ? wxS( "Checked pin connection" ) : wxS( "Selected resistor" );
                unsigned actions = 0;
                if( !m_peerLocations.empty() )
                    actions = m_peerLocations.size() == 1 ? CONVERSATION_VIEW::LOCATE_PIN : CONVERSATION_VIEW::CHOOSE_PIN;
                if( invalidPeerChoices )
                    m_intentDetails += wxS( "\nThe locations on the sheet could not be matched to every checked terminal." );
                m_thread->Reply( m_turn, title, m_understood, m_intentDetails, actions );
                if( m_peerLocations.size() == 1 )
                    m_thread->SetActionTip( m_turn, CONVERSATION_VIEW::LOCATE_PIN,
                            wxS( "Highlight " ) + wxString::FromUTF8( m_peerLocations.front().reference )
                            + wxS( " pin " ) + wxString::FromUTF8( m_peerLocations.front().number ) + wxS( " on this sheet" ) );
                // Only the job that read KiCad's reports can ground the next question.
                if( !reviewedResistor )
                    m_resistorReading = RESISTOR_READING{ link, fresh.selectedResistor, m_assistantSheet };
            }
            else if( refusalAnswer )
                m_thread->Reply( m_turn, wxS( "Why the route stopped" ), m_understood, m_intentDetails );
            else
            {
                const auto& message = dispatched.at( "message" ).get_ref<const std::string&>();
                const bool interpretedTrace = !localRead && value.contains( "trace_analysis" );
                const bool comparingWidth = value.contains( "comparison_minimum_nm" ) || interpretedTrace;
                if( !comparingWidth && ( !localRead || message == PCB_NET_INSPECTION ) )
                {
                    m_netRead = link;
                    m_netReadTurn = m_turn;
                }
                else if( partReading || ( localRead && snapshotReview && PlacementObservation( message ) ) )
                {
                    m_localReadSelection = dispatched.at( "identity" );
                    m_localReadMessage = message;
                    m_localReadTurn = m_turn;
                    if( RouteDifferenceQuestion( message ) )
                        m_understood += wxS( "\nTo change the limit only, try “Use 1.5 mm” with your value." );
                    else if( DrawnPathQuestion( message ) )
                        m_intentDetails += wxS( "\nTo test another limit, type “Use 5 mm” with your value. "
                                                "For several paths, add “for” and a pad from one pair." );
                }
                else if( m_command == PCB_NET_INSPECTION && ( trace || IsLengthRead( message ) || !DcStripQuestion( message ).empty() )
                         && AssistantIdentity( fresh.revision, "pcb.net.inspect", fresh.reference ) == dispatched.at( "identity" ) )
                {
                    m_localReadSelection = dispatched.at( "identity" );
                    m_localReadMessage = message;
                    m_localReadTurn = m_turn;
                    if( trace )
                        m_intentDetails += wxS( "\nKeep this selection to change one input. Try “Use 3 mV instead” "
                                                 "with your limit. All other inputs stay the same." );
                    else if( IsLengthRead( message ) )
                        m_intentDetails += wxS( "\nKeep this selection and ask “Are they within 0.2 mm?” using your limit. "
                                                 "This compares planar length only." );
                    else if( message.starts_with( DC_EXTRA_PREFIX ) )
                        m_intentDetails += wxS( "\nKeep this feed pad selected to revise one value. "
                                                "“What about 0.3 A?” replaces the extra current. "
                                                "“Use 10 mV” sets the limit. With a limit, try “Compare 0.5 mm” to see "
                                                "how widening either path would affect the estimate. Other inputs stay the same." );
                    else if( message.starts_with( DC_LOAD_PREFIX ) )
                    {
                        const auto start = DC_LOAD_PREFIX.size();
                        m_intentDetails += wxS( "\nKeep the source selected. To change just one load, type “Use 0.15 A at " )
                                + wxString::FromUTF8( message.substr( start, message.find( ' ', start ) - start ) )
                                + wxS( "” with your own current and pad." );
                    }
                    else
                        m_intentDetails += wxS( "\nKeep this selection and change one input, for example “What about 0.3 A?” "
                                                 "or “Use 0.6 mOhm/sq instead”. The other value stays the same." );
                }
                if( localRead && m_layoutOnly && m_command == PCB_NET_INSPECTION )
                {
                    if( PcbClassQuestion( m_displayRequest.ToStdString( wxConvUTF8 ) ) )
                        m_understood.Prepend( wxS( "No project rules in this PCB copy.\n" ) );
                    m_intentDetails += wxS( "\nOnly the open layout is available. Reopen the complete saved project "
                                            "to check rules and schematic pin assignments." );
                }
                else if( localRead && m_command == PCB_NET_INSPECTION && dispatched.at( "message" ) == PCB_NET_INSPECTION )
                {
                    const auto rules = TrackClassSummary( fresh, decision.at( "parameters" ) );
                    if( PcbClassQuestion( m_displayRequest.ToStdString( wxConvUTF8 ) ) )
                    {
                        m_intentDetails.Prepend( m_understood + wxS( "\n" ) );
                        m_understood = rules;
                    }
                    else
                        m_intentDetails.Prepend( rules + wxS( "\n" ) );
                    m_intentDetails += wxS( "\nClass values at inspection only. Custom rules, local overrides and pair constraints need KiCad checks." );
                    if( fresh.trackClass && !fresh.trackClass->defaultOnly )
                        m_intentDetails += wxS( "\nSelect one pad or straight track to check a gap. One extra class needs exact net names and explicit dimensions. Board-wide routing needs unassigned Default." );
                }
                if( !comparingWidth && !m_netReader && m_routeApply && fresh.trackClass && fresh.trackClass->defaultOnly
                    && ( !localRead || dispatched.at( "message" ) == PCB_NET_INSPECTION )
                    && decision.at( "parameters" ).at( "widths" ).size() == 1 )
                    m_intentDetails += wxS( "\n\nIf a gap remains, keep this selection and ask "
                                             "“Repair this gap using that width.” Review the preview before applying." );
                const auto prompt = m_displayRequest.ToStdString( wxConvUTF8 );
                const bool askedGroup = localRead && !IsSchematic() && FindPullupQuestion( prompt );
                const bool readGroup = localRead && !IsSchematic() && !m_layoutOnly && !m_projectFootprints
                        && m_command == PCB_NET_INSPECTION && message == PCB_NET_INSPECTION
                        && ( askedGroup || prompt == PCB_NET_INSPECTION );
                bool suggest = false;
                if( readGroup && value.contains( "resistor_group" ) )
                {
                    const auto& group = value.at( "resistor_group" );
                    const bool hold = group.contains( "hold" );
                    const auto& info = group.at( hold ? "hold" : "connection" ).get_ref<const std::string&>();
                    if( group.size() != ( hold ? 1u : 2u ) || info.empty() || info.size() > 1024
                        || info.find_first_of( "\r\n\t\0", 0, 4 ) != std::string::npos )
                        throw std::runtime_error( "Check the resistor assignments on this signal." );
                    if( !hold )
                    {
                        const auto& refs = group.at( "references" ).get_ref<const std::string&>();
                        // A lone resistor can serve many purposes. Offer the
                        // calculation for it only when the user actually asks.
                        if( askedGroup || refs.find( ' ' ) != std::string::npos )
                        {
                            m_pullups = PULLUP_INPUTS::Suggest( m_turn, dispatched.at( "identity" ), refs );
                            suggest = true;
                            m_understood.Prepend( wxString::FromUTF8( info )
                                    + wxS( "\nConfirm which parts are fitted and whether they pull this signal up.\n" ) );
                        }
                    }
                    else if( askedGroup )
                        m_understood.Prepend( wxString::FromUTF8( info ) + wxS( "\n" ) );
                }
                else if( askedGroup )
                    m_understood.Prepend( wxS( "I couldn’t verify a single group of resistors to one common endpoint. "
                                                "Check the connections and fitted parts in the schematic.\n" ) );
                const bool compare = localRead && !IsSchematic() && !m_netReader && !m_projectFootprints && fresh.selectedPad
                        && m_command == PCB_NET_INSPECTION && dispatched.at( "message" ) == PCB_NET_INSPECTION
                        && AssistantIdentity( fresh.revision, "pcb.net.inspect", fresh.reference ) == dispatched.at( "identity" );
                const bool adjust = localRead && !IsSchematic() && m_command == PCB_NET_INSPECTION
                        && m_pullups && m_pullups->Matches( m_turn, dispatched.at( "identity" ) )
                        && AssistantIdentity( fresh.revision, "pcb.net.inspect", fresh.reference ) == m_pullups->selection
                        && message == m_pullups->Request();
                if( adjust )
                {
                    m_pullups->answered = true;
                    m_understood += value.contains( "resistor_group" ) && value.at( "resistor_group" ).value( "estimated", false )
                            ? wxS( "\nAsk about another load in pF, or adjust the limits." )
                            : wxS( "\nReview the inputs before checking again." );
                }
                if( compare ) m_padReading = PAD_READING{ m_turn, dispatched.at( "identity" ), {} };
                const bool navigate = ( snapshotReview || bypassPad ) && localRead && m_findPad && !pads.empty();
                if( liveContacts ) m_contactTurn = m_turn;
                const bool showTrace = m_focusFinding && ( ( netPath && m_netReadTurn == m_turn )
                        || ( ( loopPaths || comparedPaths ) && m_localReadTurn == m_turn )
                        || ( trace && m_localReadTurn == m_turn && value.at( "trace_review" ).contains( "location" ) ) );
                const bool checkedWidth = trace && trace->fit;
                const bool checkWidth = showTrace && trace && !checkedWidth && !m_netReader && fresh.selectedPad
                        && value.at( "trace_review" ).value( "can_check_fit", false );
                if( netPath )
                    m_understood.Prepend( wxString::FromUTF8( value.at( "net_path" ).at( "caption" ).get<std::string>() )
                                          + wxS( "\n" ) );
                if( showTrace )
                    m_traceReading = PAD_READING{ m_turn, dispatched.at( "identity" ), {},
                                        std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) ), hash };
                if( navigate )
                    m_supplyReading = SUPPLY_READING{ m_turn, dispatched.at( "identity" ),
                                std::filesystem::path( m_job.ToStdString( wxConvUTF8 ) ), hash, pads };
                m_thread->Reply( m_turn, checkedWidth ? wxS( "Width trial · KiCad check" )
                                 : askedGroup ? wxS( "Resistors on this signal" )
                                 : ( trace || interpretedTrace ) ? wxS( "Width and drop · ideal DC model" )
                                 : dispatched.at( "message" ).get_ref<const std::string&>().starts_with( "Keep pull-ups R" )
                                 ? wxS( "Load limit · fitted resistors" )
                                 : dispatched.at( "message" ).get_ref<const std::string&>().starts_with( "Check pull-ups R" )
                                 ? wxS( "Pull-up estimate" )
                                 : message.starts_with( DC_EXTRA_PREFIX ) ? wxS( "Feed and return · added DC load" )
                                 : dispatched.at( "message" ).get_ref<const std::string&>().starts_with( "Estimate DC drop " ) ? wxS( "Trace drop · ideal DC estimate" )
                                 : dispatched.at( "message" ).get_ref<const std::string&>().starts_with( "Check direct paths within " ) ? wxS( "Direct path lengths" )
                                 : dispatched.at( "message" ).get_ref<const std::string&>().starts_with( "Check length within " ) ? wxS( "Planar length check" )
                                 : comparingWidth ? wxS( "Drawn widths · your minimum" )
                                 : snapshotReview && RouteDifferenceQuestion( message )
                                 ? ( liveDistances ? wxS( "Route comparison · open PCB" ) : wxS( "Route comparison · saved PCB" ) )
                                 : snapshotReview && DrawnPathQuestion( message )
                                 ? ( liveDistances ? wxS( "Track length · open PCB" ) : wxS( "Track length · saved PCB" ) )
                                 : PlacementObservation( message ) && LocalRequestPhrase( message ).starts_with( "check one " )
                                 ? ( liveDistances ? wxS( "Capacitor spacing · open PCB" ) : wxS( "Capacitor spacing · saved PCB" ) )
                                 : liveDistances ? wxS( "Pad distances · open PCB" )
                                 : PlacementObservation( message ) ? wxS( "Pad distances · saved PCB" )
                                 : liveContacts ? wxS( "Pad labels · open PCB" )
                                 : ContactQuestion( message ) ? wxS( "Pad labels · saved PCB" )
                                 : message.starts_with( "Compare USB data paths" ) ? wxS( "USB data · PCB labels and lengths" )
                                 : message.starts_with( "Compare paths through " ) ? wxS( "Planar lengths · both sections" )
                                 : message.starts_with( "Find nearest vias on " ) ? wxS( "Layer changes · via distances" )
                                 : message.starts_with( "Measure parallel runs within " ) ? wxS( "Parallel runs" )
                                 : !TrackQuestion( dispatched.at( "message" ).get_ref<const std::string&>() ).empty() ? wxS( "Track spacing" )
                                 : dispatched.at( "message" ) == PCB_FILL_REVIEW ? wxS( "Adjacent fill · selected net" )
                                 : dispatched.at( "message" ) == PCB_VIA_EXCLUSIONS ? wxS( "Via keepouts · selected net" )
                                 : dispatched.at( "message" ) == PCB_BYPASS_REVIEW ? wxS( "Bypass geometry · PCB only" )
                                 : dispatched.at( "message" ) == PCB_RAIL_SETTING ? wxS( "Saved voltage setting" )
                                 : message == PCB_FIRST_REVIEW ? wxS( "First checks · saved project" )
                                 : message == PCB_POWER_REVIEW ? wxS( "Power checks · saved schematic" )
                                 : message.starts_with( "Read saved " ) && message.ends_with( ".startup" )
                                   ? wxS( "Startup · saved schematic" )
                                 : bypassPad ? wxS( "Supply · saved sheet and PCB" )
                                 : message.starts_with( "Read saved " ) ? wxS( "Power · saved schematic" )
                                 : dispatched.at( "message" ) == PCB_SHEET_LINKS ? wxS( "Project links · saved sheets" )
                                 : dispatched.at( "message" ) == PCB_POSITION_SCOPE ? wxS( "SMD positions · saved PCB" )
                                 : message == PCB_ASSEMBLY_REVIEW || SavedOrderQuestion( message )
                                   ? wxS( "Parts review · saved project" )
                                 : dispatched.at( "message" ) == PCB_NET_LINKS ? wxS( "Saved pin assignments" )
                                 : dispatched.at( "message" ) == PCB_PIN_SHEETS ? wxS( "Saved schematic sheets" )
                                 : wxS( "Selected net details" ), m_understood, m_intentDetails,
                                 ( ( liveContacts || ( snapshotReview && RouteDifferenceQuestion( message ) ) )
                                   && m_inspectionDraft.Matches( m_turn ) ? CONVERSATION_VIEW::REVISE : 0 ) |
                                 ( showTrace ? CONVERSATION_VIEW::LOCATE_FINDING : 0 ) |
                                 ( suggest ? CONVERSATION_VIEW::REVIEW_PULLUPS : 0 ) |
                                 ( checkWidth ? CONVERSATION_VIEW::CHECK_WIDTH_FIT : 0 ) |
                                 ( navigate ? CONVERSATION_VIEW::SELECT_POWER_PAD :
                                   adjust ? CONVERSATION_VIEW::ADJUST_PULLUPS : compare ? CONVERSATION_VIEW::COMPARE_PAD : 0 ) );
                if( navigate )
                    m_thread->SetFindingTarget( m_turn, pads.front().Label(), CONVERSATION_VIEW::SELECT_POWER_PAD );
                if( trace && value.at( "trace_review" ).contains( "comparison" ) )
                    m_thread->SetComparison( m_turn, value.at( "trace_review" ).at( "comparison" ) );
                if( interpretedTrace && value.at( "trace_analysis" ).contains( "comparison" ) )
                    m_thread->SetComparison( m_turn, value.at( "trace_analysis" ).at( "comparison" ) );
                if( checkWidth )
                    m_thread->SetActionTip( m_turn, CONVERSATION_VIEW::CHECK_WIDTH_FIT,
                            wxS( "Run KiCad on two private copies with your current rules. No tracks will change." ) );
                if( showTrace )
                {
                    const bool neighbour = trace && value.at( "trace_review" ).contains( "neighbour" );
                    const bool pairedFit = loopPaths && value.at( "loop_paths" ).contains( "fit" );
                    m_thread->SetFindingTarget( m_turn, pairedFit ? wxS( "proposed widths" ) : ( loopPaths || comparedPaths ) ? wxS( "both paths" ) :
                                                       checkedWidth ? wxS( "trial" ) : netPath ? wxS( "path" ) :
                                                       neighbour ? wxS( "both tracks" ) : wxS( "trace" ) );
                    m_thread->SetActionTip( m_turn, CONVERSATION_VIEW::LOCATE_FINDING,
                            pairedFit ? wxS( "Review both proposed edges on the board. Apply and Discard are separate actions." ) :
                            comparedPaths ? wxS( "Cyan follows the first path and amber the second on F.Cu. No copper will change." ) :
                            loopPaths ? wxS( "Cyan follows the feed. Amber follows the return. No copper will change." ) :
                            checkedWidth ? wxS( "Amber outlines show the proposed widths. The cyan line follows existing copper. Nothing will be applied." ) : neighbour
                            ? wxS( "Cyan follows your trace. Amber marks its closest neighbour in the comparison. No copper will change." )
                            : wxS( "Highlight the measured centreline. No copper will change." ) );
                }
            }
            UpdateComposer();
            return;
        }
        if( decision.at( "status" ) != "proposed" )
        {
            const bool missing = decision.at( "status" ) == "clarification";
            if( m_indicatorQuestion )
                m_understood += m_indicatorQuestion->NeedsSupply()
                    ? wxS( " Reply with both voltage limits, or a voltage and its tolerance, to check it locally." )
                    : wxS( " Reply with just the value and its unit to check it locally." );
            m_thread->Reply( m_turn, missing ? wxS( "One detail needed" ) : wxS( "Outside current support" ),
                             m_understood, m_intentDetails );
            m_request->SetHint( wxS( "Reply or revise a requirement…" ) );
            return;
        }
        const auto op = decision.at( "operation" ).get<std::string>();
        m_command = decision.at( "command" ).get<std::string>();
        if( m_command.empty() || m_command.size() > 128 ||
            !( ( IsSchematic() && op == "schematic.indicator.insert" && IsIndicatorRequest( m_command ) )
               || ( !IsSchematic() && op == "pcb.route.finish_gaps" && IsSingleGapCommand( m_command ) )
               || ( op == ( IsSchematic() ? "schematic.reference.translate" : "pcb.reference.translate" )
                    && !IsIndicatorRequest( m_command ) && !IsPassiveChange( m_command ) && !IsPcbRouteRequest( m_command )
                    && !IsFootprintTransferRequest( m_command ) ) ) )
            throw std::runtime_error( "unavailable engineering operation" );
        if( op == "schematic.indicator.insert" )
        {
            m_indicatorInputs = IndicatorProposalInputs( decision );
            m_recheckSheet = IndicatorSourceHash( fresh );
        }
        if( op == "pcb.route.finish_gaps" )
        {
            const auto& limits = decision.at( "requirements" );
            const auto& parameters = decision.at( "parameters" );
            if( !limits.is_object() || !parameters.is_object() || parameters.at( "net" ) != fresh.reference
                || parameters.size() != limits.size() + 1 )
                throw std::runtime_error( "invalid routing requirements" );
            for( const auto& [key, value] : limits.items() )
            {
                const bool width = key == "width_nm" && value.is_number_integer() && value > 0 && value <= 2000000000;
                const bool layer = key == "layer" && ( value == "F.Cu" || value == "B.Cu" );
                if( !( width || layer ) || parameters.at( key ) != value )
                    throw std::runtime_error( "unsupported routing requirement" );
            }
            m_requiredCopper = limits;
        }
        // This is still preparation. The ordinary native tool recaptures and checks the current document.
        m_thread->Reply( m_turn, wxS( "Checking the proposed change" ), m_understood );
        StartEngineering( m_recheckSheet );
    }

    void ShowCheckedCircuit( const PCB_CAPTURE& fresh, const nlohmann::json& value,
                             CHECKED_PCB checked, const wxString& details, const std::string& checkedHash )
    {
        const auto& a = value.at( "action" );
        const auto& ctx = value.at( "request" ).at( "context" );
        if( !m_circuitApply || !m_circuitPreview || a.at( "schema" ) != "copperpath.editor-indicator/1"
            || a.at( "state" ) != "proposed" || a.at( "requires_editor_approval" ) != true
            || a.at( "operation" ) != "schematic.indicator.insert" || ctx.at( "operation" ) != a.at( "operation" )
            || a != ctx.at( "approved" ) || ctx.at( "candidate_sha256" ) != Sha256Hex( checked.after )
            || fresh.proposedSheet != checked.after )
            throw std::runtime_error( "indicator readback differs" );
        INDICATOR circuit{ a.at( "selection" ).get<std::string>(), a.at( "min_mv" ).get<int>(),
            a.at( "max_mv" ).get<int>(), a.at( "max_ua" ).get<int>(), a.at( "resistance_ohm" ).get<int>(),
            a.at( "refs" ).get<std::vector<std::string>>(), a.at( "nets" ).get<std::vector<std::string>>(),
            a.at( "item_ids" ).get<std::vector<std::string>>(), a.at( "ink_bounds" ).get<std::array<int,4>>() };
        if( !m_gate.Receive( m_ticket, fresh.revision, circuit ) || !m_circuitPreview( circuit, checked ) )
            throw std::runtime_error( "indicator preview no longer fits" );
        m_recheckSheet.clear();
        m_indicatorInputs = { circuit.minMv, circuit.maxMv, circuit.maxUa };
        m_checked = std::move( checked );
        m_planVisible = true;
        const nlohmann::json engineering = { { "job", wxFileName( m_job ).GetFullName().ToStdString() },
                                             { "sha256", checkedHash } };
        m_ordinaryIndicator = nullptr;
        m_checkedIndicatorSheet = IndicatorSourceHash( fresh );
        if( m_indicatorTurn != m_turn && !m_understood.empty() && m_previous.is_object() )
            m_previous["engineering"] = engineering;
        else
            m_ordinaryIndicator = engineering;
        const auto& handoff = value.at( "pcb_handoff" ).at( "status" );
        m_checkedIndicatorTurn = m_turn;
        m_hasCheckedHandoff = handoff == "pending_transfer" || handoff == "no_board";
        m_details = WithIntentDetails( details );
        m_thread->SetApplyLabel( m_turn, wxS( "Add indicator" ) );
        wxString summary = wxString::FromUTF8( value.at( "findings" ).at( "summary" ).get<std::string>() );
        m_thread->Reply( m_turn, wxS( "Preview on the sheet" ), WithIntent( summary ), m_details,
                         CONVERSATION_VIEW::APPLY | CONVERSATION_VIEW::DISCARD | CONVERSATION_VIEW::REVISE );
    }

    void ShowCheckedRoute( const PCB_CAPTURE& aFresh, const nlohmann::json& aResult,
                           CHECKED_PCB aChecked, const wxString& aDetails )
    {
        const auto& context = aResult.at( "request" ).at( "context" );
        const auto& action = aResult.at( "action" );
        const bool combined = IsPcbAutoRouteRequest( m_command );
        if( !m_pcbLabel || !m_routeApply || !m_routePreview
            || context.at( "operation" ) != ( combined ? "pcb.route.auto" : "pcb.route.finish_gaps" )
            || action.at( "schema" ) != ( combined ? "copperpath.editor-auto-route/1" : "copperpath.editor-route/1" )
            || action.at( "state" ) != "proposed" || action.at( "requires_editor_approval" ) != true )
            throw std::runtime_error( "selected-net routing is unavailable" );
        for( const auto& [key, expected] : context.items() )
            if( action.at( key ) != expected )
                throw std::runtime_error( "selected-net scope has changed" );

        const auto& plan = aResult.at( "plan" );
        ROUTE route{ combined ? aFresh.revision.selection : context.at( "target_id" ).get<std::string>(),
                     combined ? std::string() : context.at( "net" ).get<std::string>(), {} };
        ReadRouteVias( aFresh, context, action, plan, route );
        if( combined )
        {
            route.combined = true;
            route.planePreview = aFresh.planePreview;
            route.outerFaces = IsOuterRouteRequest( m_command );
            route.sourceOpens = plan.at( "source_opens" ).get<int>();
            route.remainingOpens = plan.at( "remaining_opens" ).get<int>();
            route.affectedNets = plan.at( "nets" ).get<std::vector<std::string>>();
            route.padGroups = plan.at( "pad_groups" ).get<decltype( route.padGroups )>();
            if( context.at( "layer" ) != ( route.outerFaces ? "outer" : m_command == PCB_AUTO_ROUTE_BACK ? "B.Cu" : "F.Cu" )
                || context.at( "allow_vias" ) != route.via.has_value() ||
                context.at( "preserve_existing" ) != true || plan.at( "complete" ) != ( route.remainingOpens == 0 )
                || route.remainingOpens < 0 || route.sourceOpens <= route.remainingOpens ||
                ( SelectedAutoRoute( m_command ) && context.at( "nets" ) != plan.at( "nets" ) ) )
                throw std::runtime_error( "the combined routing scope changed" );
            if( SelectedAutoRoute( m_command ) )
                CheckSelectedRouteCounts( context, plan, route );
        }
        if( context.value( "required_copper", nlohmann::json::object() ) != m_requiredCopper )
            throw std::runtime_error( "the requested copper dimensions changed" );
        const auto& segments = action.at( "segments" );
        if( !segments.is_array() || segments.empty() || ( combined && plan.at( "segments" ) != segments )
            || segments.size() > ( combined ? ROUTE::MAX_COMBINED_SEGMENTS : ROUTE::MAX_SEGMENTS ) )
            throw std::runtime_error( "no bounded additive route" );
        for( const auto& segment : segments )
        {
            const auto& width = segment.at( "width" );
            if( ( combined && !route.outerFaces && segment.at( "layer" ) != context.at( "layer" ) )
                || !width.is_number_integer() || width <= 0 || width > std::numeric_limits<int>::max()
                || ( m_requiredCopper.contains( "width_nm" ) && m_requiredCopper.at( "width_nm" ) != width )
                || ( m_requiredCopper.contains( "layer" ) && m_requiredCopper.at( "layer" ) != segment.at( "layer" ) ) )
                throw std::runtime_error( "invalid copper width" );
            route.segments.push_back( { segment.at( "uuid" ).get<std::string>(),
                    segment.at( "layer" ).get<std::string>(), Position( segment.at( "start" ) ),
                    Position( segment.at( "end" ) ), width.get<int>(), combined ? segment.at( "net" ).get<std::string>() : std::string() } );
        }
        auto summary = wxString::FromUTF8( aResult.at( "findings" ).at( "summary" ).get<std::string>() );
        if( combined && plan.contains( "review_path" ) )
        {
            const auto& path = plan.at( "review_path" );
            if( !path.at( "pads" ).is_array() || path.at( "pads" ).size() != 2
                || !path.at( "segments" ).is_array() || path.at( "segments" ).size() > segments.size() )
                throw std::runtime_error( "invalid route review path" );
            aChecked.accent = ROUTE_ACCENT{ path.at( "net" ).get<std::string>(),
                    path.at( "pads" ).get<std::array<std::string, 2>>(),
                    path.at( "segments" ).get<std::vector<std::string>>() };
        }
        const bool throughVias = !combined && context.at( "target_kind" ) == "via";
        const bool checkContacts = throughVias || plan.value( "verify_contact_anchors", false );
        if( throughVias || plan.contains( "verify_retained_contacts" ) )
        {
            const auto opens = [&]( const char* key ){
                const auto& n = plan.at( key );
                if( !n.is_number_integer() || n < 0 || n > 64 ) throw std::runtime_error( "invalid open count" );
                return n.get<int>();
            };
            const auto& ids = throughVias ? context.at( "via_pair" ) : plan.at( "witness_ids" );
            if( combined || !checkContacts || plan.at( "net" ) != route.net || plan.at( "segments" ) != segments
                || !ids.is_array() || ids.size() != 2 || ids[0] == ids[1]
                || ( ids[0] != route.selection && ids[1] != route.selection )
                || opens( "source_opens" ) != opens( "remaining_opens" ) + 1
                || opens( "source_net_opens" ) != opens( "remaining_net_opens" ) + 1 )
                throw std::runtime_error( "the selected gap witness changed" );
            SELECTED_GAP_WITNESS witness{ ids.get<std::array<std::string, 2>>(), opens( "source_opens" ),
                                          opens( "source_net_opens" ), throughVias };
            if( throughVias )
            {
                const auto& raw = plan.at( "witness_ids" );
                const auto& resolved = plan.at( "resolved_via_ids" );
                if( !raw.is_array() || raw.size() != 2 || raw[0] == raw[1] || ids[0] >= ids[1]
                    || !resolved.is_array() || resolved.size() != 2 || resolved[0] == resolved[1]
                    || ids != plan.at( "via_pair" ) || context.at( "layer" ) != "B.Cu"
                    || context.at( "via_max_segments" ) != ROUTE::MAX_SEGMENTS || !route.IsBackViaPath()
                    || opens( "source_net_opens" ) != 1 || opens( "remaining_net_opens" ) != 0
                    || ( ids[0] != resolved[0] && ids[0] != resolved[1] )
                    || ( ids[1] != resolved[0] && ids[1] != resolved[1] ) )
                    throw std::runtime_error( "the checked route no longer joins the selected through vias on the back layer" );
                witness.endpoints = resolved.get<std::array<std::string, 2>>();
                witness.reportedItems = raw.get<std::array<std::string, 2>>();
            }
            else if( context.at( "target_kind" ) != "pad" || plan.at( "verify_retained_contacts" ) != true )
                throw std::runtime_error( "the selected pad witness changed" );
            aChecked.retainedContacts = std::move( witness );
        }
        if( route.planePreview )
        {
            const auto& proof = plan.at( "surface_copy" );
            if( proof.contains( "hold" ) )
                summary += wxS( "\n" ) + wxString::FromUTF8( proof.at( "hold" ).get<std::string>() );
            else if( aFresh.saveSurface && proof.at( "schema" ) == "copperpath.surface-copy/1" )
            {
                VerifySurfaceEvidence( m_job.ToStdString( wxConvUTF8 ), m_runtime.ToStdString( wxConvUTF8 ), aFresh, aChecked );
                route.checkedCopy = true;
            }
        }
        if( summary.empty() || !m_gate.Receive( m_ticket, aFresh.revision, route )
            || !m_routePreview( route, combined || checkContacts ? &aChecked : nullptr ) )
            throw std::runtime_error( "route preview no longer matches this canvas" );
        m_checked = std::move( aChecked );
        m_planVisible = true;
        m_target = wxString::FromUTF8( route.net );
        for( const auto& net : route.affectedNets )
        {
            if( !m_target.empty() ) m_target += wxS( ", " );
            m_target += wxString::FromUTF8( net );
        }
        m_details = WithIntentDetails( aDetails );
        const auto text = combined ? CombinedRouteText( route, m_command )
                                   : ROUTE_RESULT_TEXT{ wxString::Format( wxS( "Preview copper on %s" ), m_target ), wxS( "Apply copper" ), {} };
        if( route.planePreview )
            summary += route.checkedCopy
                    ? wxS( "\nSave the highlighted tracks in a new project. This board and its Undo history stay unchanged." )
                    : wxS( "\nNo copper applied. Review the path, then dismiss it to route manually in KiCad." );
        else
            m_thread->SetApplyLabel( m_turn, text.apply );
        m_thread->Reply( m_turn, text.heading,
                         WithIntent( summary + BridgeLocations( route ) ), m_details, RouteReviewActions( route ) );
        UpdateComposer();
    }

    CAPTURE             m_capture;
    PREVIEW             m_preview;
    APPLY               m_apply;
    ROUTE_APPLY         m_routeApply;
    ROUTE_PREVIEW       m_routePreview;
    CIRCUIT_APPLY       m_circuitApply;
    CIRCUIT_PREVIEW     m_circuitPreview;
    CIRCUIT_SAVE        m_circuitSave;
    FOCUS_PIN           m_focusPin;
    TRANSFER_APPLY      m_transferApply;
    TRANSFER_PREVIEW    m_transferPreview;
    FOCUS_FINDING       m_focusFinding;
    std::function<void()> m_clearMeasuredPath;
    std::function<bool()> m_widthShown;
    SELECT_FINDING_REFERENCE m_selectFindingReference;
    SCHEMATIC_PCB_GUIDANCE m_schematicPcbGuidance;
    std::function<bool( bool )> m_cleanSwitch;
    FIND_GAP_START      m_findGapStart;
    PAD_PROPERTIES      m_padProperties;
    PAD_VALUE           m_padValue;
    SHOW_PAD_VALUE      m_showValue;
    FOCUS_PAD           m_findPad;
    nlohmann::json      m_transferMechanics = nullptr;
    nlohmann::json      m_lastMechanics = nullptr;
    int                 m_transferIndex = 0, m_transferCount = 0, m_routeChoice = 0;
    wxCheckBox*         m_useAssistant = nullptr;
    wxChoice*           m_model = nullptr;
    wxButton*           m_indicator = nullptr;
    INDICATOR_INPUTS    m_indicatorInputs;
    struct FORM_LIMITS
    {
        INDICATOR_INPUTS inputs;
        std::string sheet;
    };
    std::optional<FORM_LIMITS> m_formLimits;
    struct INDICATOR_QUESTION
    {
        nlohmann::json confirmed;
        std::string sheet;
        bool NeedsSupply() const { return confirmed.contains( "max_ua" ); }
    };
    std::optional<INDICATOR_QUESTION> m_indicatorQuestion;
    std::string         m_assistantSheet;
    std::string         m_recheckSheet;
    CONVERSATION_VIEW::ID m_indicatorTurn = 0, m_currentQuestionTurn = 0;
    INSPECTION_DRAFT      m_inspectionDraft;
    CONVERSATION_VIEW::ID m_controlTurn = 0;
    CONVERSATION_VIEW::ID m_partialTurn = 0, m_afterPlacement = 0;
    std::optional<PULLUP_INPUTS> m_pullups;
    CONVERSATION_VIEW::ID m_localReadTurn = 0;
    CONVERSATION_VIEW::ID m_contactTurn = 0;
    nlohmann::json      m_localReadSelection = nullptr;
    std::string         m_localReadMessage;
    CONVERSATION_VIEW::ID m_netReadTurn = 0;
    struct PAD_READING
    {
        CONVERSATION_VIEW::ID turn;
        nlohmann::json identity;
        PAD_COMPARISON_TEXT text;
        std::filesystem::path job{};
        std::string hash{};
        std::string footprint{};
    };
    std::optional<SUPPLY_READING> m_supplyReading;
    wxString           m_zoneDestination;
    std::optional<PAD_READING> m_traceReading;
    std::optional<PAD_READING> m_padReading;
    std::optional<PCB_VALUE_CHANGE> m_expectedValue;
    CONVERSATION_VIEW::ID m_valueReviewTurn = 0, m_valueReadyTurn = 0;
    std::filesystem::path m_valueSourceJob;
    std::string m_valueSourceReceipt;
    bool m_inPadProperties = false;
    std::chrono::steady_clock::time_point m_nextPadCheck{};
    std::unique_ptr<PROJECT_COPY::FD> m_padHandoffJob;
    CONVERSATION_VIEW::ID m_padHandoffTurn = 0;
    std::optional<std::string> m_openingCopy;
    wxString m_openingGuidance;
    std::optional<nlohmann::json> m_gainBasis;
    std::chrono::steady_clock::time_point m_savedCopyDeadline{}, m_nextSavedCopyCheck{};
    std::chrono::steady_clock::time_point m_padHandoffDeadline{};
    CONVERSATION_VIEW::ID m_refusalTurn = 0;
    CONVERSATION_VIEW::ID m_resistorReadTurn = 0, m_electricalTurn = 0;
    std::optional<POWER_QUESTION> m_powerQuestion;
    CONVERSATION_VIEW::ID m_resistorFollowupTurn = 0;
    struct RESISTOR_READING
    {
        nlohmann::json link;
        std::string reference, sheet;
    };
    std::optional<RESISTOR_READING> m_resistorReading;
    std::optional<SCHEMATIC_PEER_PIN> m_shownSheetPin;
    std::function<std::string()> m_openedPin;
    std::vector<SCHEMATIC_PEER_PIN> m_peerLocations;
    std::vector<std::pair<std::filesystem::path, std::string>> m_peerReceipts;
    CONVERSATION_VIEW::ID m_checkedIndicatorTurn = 0;
    bool m_hasCheckedHandoff = false;
    bool m_turnHandoff = false;
    bool m_turnOrdinaryIndicator = false;
    nlohmann::json m_ordinaryIndicator = nullptr;
    std::string m_checkedIndicatorSheet;
    wxString            m_provider, m_understood, m_intentDetails, m_disclosure, m_profileDisclosure;
    std::string         m_privateKey, m_jobRequest, m_phase, m_previousNet;
    std::string         m_fabricationHash;
    CONVERSATION_VIEW::ID m_heldFabricationTurn = 0;
    CONVERSATION_VIEW::ID m_trackEffectTurn = 0;
    CONVERSATION_VIEW::ID m_pinLayoutTurn = 0;
    CONVERSATION_VIEW::ID m_limitTurn = 0;
    CONVERSATION_VIEW::ID m_toleranceTurn = 0;
    CONVERSATION_VIEW::ID m_partTrialTurn = 0;
    CONVERSATION_VIEW::ID m_fitTurn = 0;
    PART_FOLLOWUP m_fitReading;
    bool m_offerToleranceStudy = false;
    GAIN_FREQUENCY_CHOICE m_frequencyChoice;
    nlohmann::json m_gainReading;
    std::optional<POWER_READING> m_powerReading;
    std::optional<POWER_READING> m_outputPower;
    std::optional<POWER_COMPARISON> m_powerComparison;
    wxString m_trackAnswer;
    CONVERSATION_VIEW::ID m_rangeTurn = 0;
    std::string m_rangeQuestion;
    std::optional<FABRICATION_VIEWER::PACKAGE> m_savedFabrication;
    CONVERSATION_VIEW::ID m_savedFabricationTurn = 0, m_viewerTurn = 0;
    wxProcess*          m_viewerProcess = nullptr;
    long                m_viewerPid = 0;
    size_t              m_findingIndex = 0;
    std::optional<size_t> m_displayedFinding;
    std::optional<size_t> m_displayedGapStart;
    std::chrono::steady_clock::time_point m_keyExpires{};
    nlohmann::json      m_previous = nullptr, m_prepared = nullptr;
    nlohmann::json      m_netRead = nullptr, m_turnNetRead = nullptr;
    nlohmann::json      m_inspectSelection = nullptr;
    nlohmann::json      m_refusalLink = nullptr, m_turnRefusal = nullptr;
    nlohmann::json      m_requiredCopper = nlohmann::json::object();
    const wxString      m_fieldCommand;
    const bool          m_projectFootprints;
    bool                m_netReader = false;
    bool                m_layoutOnly = false;
    const bool          m_projectSymbols;
    REVIEW_GATE         m_gate;
    std::optional<CHECKED_PCB> m_checked;
    std::optional<PCB_CAPTURE> m_beforeApply;
    std::string         m_afterApply;
    REVIEW_GATE::TICKET m_ticket = 0;
    CONVERSATION_VIEW*  m_thread;
    CONVERSATION_VIEW::ID m_turn = 0, m_jobTurn = 0, m_appliedTurn = 0;
    std::function<void()> m_save;
    std::string         m_command, m_sheetQuestion, m_lastPart, m_lastLoad;
    std::optional<CONVERSATION_VIEW::ACTION> m_boardAction;
    std::optional<SUPPLY_PAD> m_trialPad, m_alignmentPad;
    CONVERSATION_VIEW::ID m_boardReading = 0;
    std::string         m_turnFootprintInput;
    nlohmann::json      m_lastSheet = nullptr, m_boardAdvice = nullptr;
    wxString            m_context, m_displayRequest, m_target, m_progress, m_details;
    wxString            m_appliedDetails, m_appliedMessage, m_retireTitle, m_retireMessage;
    std::filesystem::path m_savedProject;
    std::string          m_savedFolderIdentity;
    bool                 m_savedHandoffRequested = false;
    wxTextCtrl*         m_request;
    wxStaticText*       m_notice;
    wxButton*           m_inspect = nullptr;
    std::string         m_snapshotPad;
    wxButton*           m_options;
    wxButton*           m_finish = nullptr;
    wxButton*           m_send;
    wxButton*           m_stop;
    wxPanel*            m_moveControls;
    bool                m_readbackPending = false;
    bool                m_hasRouteSelection = false;
    bool                m_selectedVia = false;
    bool                m_routeScopeNotice = false;
    bool                m_hasResistor = false;
    bool                m_movableSchematicReference = false;
    bool                m_changedDocument = false;
    wxString            m_python, m_runtime, m_checker, m_session, m_job;
    wxProcess*          m_process = nullptr;
    std::chrono::steady_clock::time_point m_deadline, m_stopDeadline;
    long                m_pid = 0;
    unsigned int        m_readbackCount = 0;
    std::string         m_markingRequest;
    bool                m_pcbLabel = false;
    bool                m_enabled = false;
    bool                m_retired = false;
    bool                m_termSent = false;
    bool                m_stopRetried = false;
    bool                m_planVisible = false;
};
}
