// SPDX-License-Identifier: GPL-3.0-or-later
#include "pcb_move_review.h"

#include <cassert>

using namespace COPPERPATH_NATIVE;

int main()
{
    const wxString decimal = wxNumberFormatter::GetDecimalSeparator();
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
