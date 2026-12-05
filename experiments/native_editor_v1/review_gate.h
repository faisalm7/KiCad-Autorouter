// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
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
inline std::string Sha256Hex( const std::string& aBytes )
{
#if defined( __APPLE__ )
    if( aBytes.size() > 2 * 1024 * 1024 )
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
    return {};
#endif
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
};

inline constexpr char PCB_NET_INSPECTION[] = "Inspect the selected net";

inline std::string PcbCommandName( std::string aRequest )
{
    for( char& c : aRequest )
        if( c >= 'A' && c <= 'Z' )
            c += 'a' - 'A';
    if( !aRequest.empty() && aRequest.back() == '.' )
        aRequest.pop_back();
    return aRequest;
}

inline bool IsPcbRouteRequest( const std::string& request )
{
    const auto name = PcbCommandName( request );
    return name == "finish gaps" || name == "finish gaps on selected net" || name == "finish gaps on the selected net";
}

inline bool IsPcbNetInspectionRequest( const std::string& request )
{
    if( request.size() > 128 ) return false;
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
    std::string_view phrase( words );
    if( !phrase.empty() && ( phrase.back() == '.' || phrase.back() == '?' || phrase.back() == '!' ) )
        phrase.remove_suffix( 1 );
    if( phrase.starts_with( "can you " ) ) phrase.remove_prefix( 8 );
    else if( phrase.starts_with( "could you " ) ) phrase.remove_prefix( 10 );
    if( phrase.starts_with( "please " ) ) phrase.remove_prefix( 7 );
    // Match the whole request. Additional clauses, named nets and edits need their own review.
    for( std::string_view fixed : { "net details", "selected net details", "show net details",
                                    "show selected net details", "show details for the selected net", "show details for this net",
                                    "what is on the selected net", "what is on this net", "what's on this net",
                                    "which pads are on the selected net", "which pads are on this net" } )
        if( phrase == fixed ) return true;
    for( std::string_view verb : { "inspect ", "describe ", "show " } )
        if( phrase.starts_with( verb ) )
        {
            const auto target = phrase.substr( verb.size() );
            return target == "selected net" || target == "the selected net" || target == "this net";
        }
    return false;
}

inline bool IsFootprintTransferRequest( const std::string& request )
{
    return PcbCommandName( request ) == "review footprints";
}

struct ROUTE_SEGMENT
{
    std::string uuid, layer;
    std::array<int, 2> start, end;
    int width;
};

struct ROUTE
{
    static constexpr std::size_t MAX_SEGMENTS = 5;
    std::string selection, net;
    std::vector<ROUTE_SEGMENT> segments;

    bool IsAdditiveCopper() const
    {
        if( selection.empty() || net.empty() || segments.empty() || segments.size() > MAX_SEGMENTS )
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
};

inline bool IsIndicatorRequest( const std::string& request )
{
    return request.rfind( "Indicator ", 0 ) == 0;
}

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

using EDIT = std::variant<MOVE, ROUTE, INDICATOR, FOOTPRINT_TRANSFER>;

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
        const bool indicatorRequest = IsIndicatorRequest( aNow.request );
        const bool footprintRequest = IsFootprintTransferRequest( aNow.request );
        const bool eligible = ( move && !routeRequest && !indicatorRequest && !footprintRequest && aNow.request != PCB_NET_INSPECTION
                                && move->selection == aNow.selection && move->IsSmallTranslation() )
                              || ( route && routeRequest && route->selection == aNow.selection && route->IsAdditiveCopper() )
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

    std::optional<EDIT> ApproveEdit( const REVISION& aNow )
    {
        std::optional<EDIT> result;

        if( m_capture && *m_capture == aNow && m_checked )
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
