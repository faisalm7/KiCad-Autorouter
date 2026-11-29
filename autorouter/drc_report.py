"""KiCad DRC report checks independent of tool installation and routing policy selection."""
import re


CRITICAL_CHECKS={'hole_clearance','hole_to_hole','hole_near_hole','starved_thermal','zones_intersect','padstack','items_not_allowed','through_hole_pad_without_hole','unconnected_items','shorting_items','clearance','track_width','via_diameter','annular_width','drill_out_of_range','copper_edge_clearance','invalid_outline','tracks_crossing'}
CRITICAL_CHECKS |= {'track_on_post_machined_layer'}

# KiCad 10 keys observed in pinned project settings / native default report.
KNOWN_CHECKS = CRITICAL_CHECKS | set('annular_width clearance connection_width copper_edge_clearance copper_sliver courtyards_overlap creepage diff_pair_gap_out_of_range diff_pair_uncoupled_length_too_long drill_out_of_range duplicate_footprints extra_footprint footprint footprint_filters_mismatch footprint_symbol_mismatch footprint_type_mismatch hole_clearance hole_near_hole hole_to_hole holes_co_located invalid_outline isolated_copper item_on_disabled_layer items_not_allowed length_out_of_range lib_footprint_issues lib_footprint_mismatch malformed_courtyard microvia_drill_out_of_range mirrored_text_on_front_layer missing_courtyard missing_footprint net_conflict nonmirrored_text_on_back_layer npth_inside_courtyard overlapping_pads padstack pth_inside_courtyard shorting_items silk_edge_clearance silk_over_copper silk_overlap skew_out_of_range solder_mask_bridge starved_thermal text_height text_thickness through_hole_pad_without_hole too_many_vias track_angle track_dangling track_segment_length track_width tracks_crossing unconnected_items unresolved_variable via_dangling zones_intersect track_not_centered_on_via tuning_profile_track_geometries'.split())

KNOWN_CHECKS.update({'text_on_edge_cuts', 'footprint_symbol_field_mismatch', 'missing_tuning_profile'})

# Finding types are not project-setting keys: KiCad's padstack_invalid has no
# editable severity. Keep parse_report's native summary schema unchanged so old
# evidence can be rechecked under this stricter application acceptance policy.
CRITICAL_FINDINGS = CRITICAL_CHECKS | {'padstack_invalid','text_on_edge_cuts','net_conflict','footprint_symbol_field_mismatch','missing_tuning_profile'}


def parse_report_data(data, board_name, expected_version):
    """Summarize the unchanged native sections after checking their identity and severities."""
    if (not isinstance(data, dict) or data.get('$schema') != 'https://schemas.kicad.org/drc.v1.json'
            or data.get('kicad_version') != expected_version or data.get('source') != board_name):
        raise ValueError('validator report identity/schema/version mismatch')
    for key in ('violations', 'unconnected_items', 'schematic_parity', 'ignored_checks', 'included_severities'):
        if not isinstance(data.get(key), list):
            raise ValueError('validator report missing ' + key)
    if set(data['included_severities']) != {'error', 'warning', 'exclusion'}:
        raise ValueError('validator omitted severities')
    for check in data['ignored_checks']:
        if not isinstance(check, dict) or not isinstance(check.get('key'), str) or check['key'] not in KNOWN_CHECKS:
            raise ValueError('malformed or unknown ignored check')
    if any(check['key'] in CRITICAL_CHECKS for check in data['ignored_checks']):
        raise ValueError('validator disabled required check')
    findings = data['violations'] + data['unconnected_items'] + data['schematic_parity']
    for row in findings:
        if (not isinstance(row, dict) or row.get('severity') not in ('error', 'warning', 'exclusion')
                or not isinstance(row.get('type'), str) or not isinstance(row.get('items'), list)):
            raise ValueError('invalid finding schema')
        if 'excluded' in row and type(row['excluded']) is not bool:
            raise ValueError('invalid finding exclusion flag')
    return {
        'opens': len(data['unconnected_items']),
        'blocking': sum(v['severity'] == 'error' for v in data['violations'] + data['schematic_parity']),
        'warnings': sum(v['severity'] == 'warning' for v in findings),
        'exclusions': sum(v['severity'] == 'exclusion' or v.get('excluded', False) for v in findings),
        'ignored_checks': data['ignored_checks'],
        'findings': findings,
    }


def check_parity_log(log, count):
    """The pinned CLI can skip parity, report an empty list, and still finish DRC."""
    if (b'Failed to fetch schematic netlist for parity tests.' in log
            or b'Schematic parity tests require a fully annotated schematic.' in log):
        raise ValueError('native schematic parity was skipped or unavailable')
    counts = re.findall(rb'^Found ([0-9]+) schematic parity issues\r?$', log, re.MULTILINE)
    if counts != [str(count).encode()]:
        raise ValueError('native schematic parity completion missing or differs from report')
