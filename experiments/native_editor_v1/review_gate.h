// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <array>
#include <cstdint>
#include <optional>
#include <set>
#include <string>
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

inline bool IsPcbRouteRequest( std::string aRequest )
{
    for( char& c : aRequest )
        if( c >= 'A' && c <= 'Z' )
            c += 'a' - 'A';
    if( !aRequest.empty() && aRequest.back() == '.' )
        aRequest.pop_back();
    return aRequest == "finish gaps" || aRequest == "finish gaps on selected net"
           || aRequest == "finish gaps on the selected net";
}

struct ROUTE_SEGMENT
{
    std::string uuid, layer;
    std::array<int, 2> start, end;
    int width;
};

struct ROUTE
{
    std::string selection, net;
    std::vector<ROUTE_SEGMENT> segments;

    bool IsAdditiveCopper() const
    {
        if( selection.empty() || net.empty() || segments.empty() || segments.size() > 2 )
            return false;
        std::set<std::string> ids;
        for( const auto& s : segments )
        {
            if( s.uuid.size() != 36 || s.uuid == selection || !ids.insert( s.uuid ).second
                || ( s.layer != "F.Cu" && s.layer != "B.Cu" ) || s.width <= 0 || s.start == s.end )
                return false;
        }
        return true;
    }
};

using EDIT = std::variant<MOVE, ROUTE>;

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
        const bool eligible = move ? !routeRequest && move->selection == aNow.selection && move->IsSmallTranslation()
                                   : routeRequest && std::get<ROUTE>( aChecked ).selection == aNow.selection
                                     && std::get<ROUTE>( aChecked ).IsAdditiveCopper();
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
