"""Compare a native netlist with the specific DC indicator brief. Read-only."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from autorouter import provenance, schematic_classes as fields, schematic_hierarchy, sexpr


TERMINALS = {
    '/VIN+': {('J1', '1'), ('R1', '1')},
    '/LED_A': {('R1', '2'), ('D1', '2')},
    '/RETURN': {('D1', '1'), ('J1', '2')},
}
PARTS = {
    'J1': ('Connector_Generic:Conn_01x02', 'Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical'),
    'R1': ('Device:R', 'Resistor_SMD:R_0603_1608Metric'),
    'D1': ('Device:LED', 'LED_SMD:LED_0603_1608Metric'),
}

TEMPLATE_PROJECT = 'DC_Indicator'
TEMPLATE_ROOT = '08012c75-1d5b-5ff7-8c84-fe06c3113e2d'
TEMPLATE_MEMBER = Path('examples/indicator-design-block/Copperpath.kicad_blocks/DC_Indicator.kicad_block/DC_Indicator.kicad_sch')
REVIEWED_TEMPLATE = 'd7293b6b8043686b508d5eb3cfe03bd1b51dd30f0ee3a88491fc57a61f1454f6'


def _active_symbols(tree, project):
    """Select the active annotation for this read-only netlist comparison."""
    original_ref = {lib: ref for ref, (lib, _) in PARTS.items()}
    active = []
    for row in tree:
        if not isinstance(row, list) or row[0] != 'symbol':
            active.append(row)
            continue
        sources = sexpr.one(row, 'instances', [])
        if len(sources) < 3:
            active.append(row)
            continue
        # Stock design-block insertion keeps both the original library path and
        # the new project's annotation. The latter is verified by _symbols and
        # the native netlist. Accept only the reviewed template as the other path.
        ref = original_ref.get(fields._single(row, 'lib_id'))
        template = ['project', f'"{TEMPLATE_PROJECT}"',
                    ['path', f'"/{TEMPLATE_ROOT}"', ['reference', f'"{ref}"'], ['unit', '1']]]
        if ref is None or project == TEMPLATE_PROJECT or len(sources) != 3 or sources.count(template) != 1:
            raise ValueError('Cannot identify the source and active annotations of the indicator block.')
        current = [record for record in sources[1:] if record != template]
        active.append([['instances', *current] if field is sources else field for field in row])
    return active


def _page_anchors(tree):
    """Check anchor positions on the worked A5 sheet; full printed extents need separate review."""
    paper = sexpr.one(tree, 'paper')
    if paper not in (['paper', '"A5"'], ['paper', '"A5"', 'portrait']):
        raise ValueError('The first indicator block page check supports A5 sheets.')
    width, height = (148, 210) if 'portrait' in paper else (210, 148)
    points = []
    for symbol in sexpr.children(tree, 'symbol'):
        points.append((fields._properties(symbol)['Reference'], sexpr.one(symbol, 'at')))
    for kind in ('label', 'text'):
        for item in sexpr.children(tree, kind):
            points.append((kind, sexpr.one(item, 'at')))
    for wire in sexpr.children(tree, 'wire'):
        for point in sexpr.children(sexpr.one(wire, 'pts'), 'xy'):
            points.append(('wire end', point))
    outside = []
    for item, point in points:
        x, y = (sexpr.coordinate_units(value, 1_000_000) for value in point[1:3])
        if not (0 <= x <= width*1_000_000 and 0 <= y <= height*1_000_000):
            outside.append(dict(item=item, x_mm=x/1_000_000, y_mm=y/1_000_000))
    return dict(nominal_page_mm=[width, height], checked_positions=len(points), outside=outside)


def compare(sheet_path: Path, sheet: bytes, netlist: bytes):
    """Compare the caller's captured sheet and its freshly generated native netlist."""
    tree = fields._tree(sheet, 'indicator sheet', 'kicad_sch')
    if (not sheet_path.is_absolute() or sheet_path.suffix != '.kicad_sch'
            or sexpr.children(tree, 'sheet') or fields._single(tree, 'version') != '20260306'):
        raise ValueError('Expected one KiCad 10 root sheet for the indicator block.')
    uid = fields._uuid(fields._single(tree, 'uuid'))
    filename = sheet_path.name
    instances = [dict(file=filename, ids=(), names=())]
    components, power = schematic_hierarchy._symbols(
        {filename: _active_symbols(tree, sheet_path.stem)}, instances, {filename: {'/' + uid}}, uid, sheet_path.stem)
    identities = {ref: (part['lib_id'], part['footprint']) for ref, part in components.items()}
    if power or identities != PARTS:
        raise ValueError('The indicator requires the specified connector, resistor and LED with their reviewed footprints.')
    props = [fields._properties(part) for part in sexpr.children(tree, 'symbol')]
    by_ref = {p['Reference']: p for p in props}
    r, d = by_ref['R1'], by_ref['D1']
    if ((r.get('Value'), r.get('Tolerance'), r.get('Manufacturer Part Number'))
            != ('2.7k', '±1%', 'CRCW06032K70FKEA') or d.get('Manufacturer Part Number') != 'APT1608SURCK'):
        raise ValueError('The resistor value, tolerance or selected part numbers differ from the indicator brief.')
    export = fields._tree(netlist, 'fresh KiCad netlist', 'export')
    nets, terminals = schematic_hierarchy._netlist(export, components, instances, str(sheet_path), '10.0.8')
    def named(pins):
        return sorted(f'{ref}.{pin}' for ref, pin in pins)
    differences = [
        dict(net=name, expected=named(TERMINALS.get(name, set())), observed=named(nets.get(name, set())))
        for name in sorted(TERMINALS.keys() | nets.keys()) if TERMINALS.get(name) != nets.get(name)
    ]
    page = _page_anchors(tree)
    guidance = []
    if differences:
        guidance.append('Check the listed pin pairs. D1 pin 2 is the anode toward R1. Its cathode, pin 1, connects to J1 pin 2.')
    if page['outside']:
        guidance.append('Use View → Zoom to All Objects. Move the whole circuit inside the sheet border, save, and export a fresh netlist.')
    return dict(matches_brief=not differences and not page['outside'], connections_match=not differences,
                differences=differences, page=page, guidance=guidance, terminal_count=len(terminals),
                actual_nets={name: named(pins) for name, pins in sorted(nets.items())})


def main():
    parser = argparse.ArgumentParser(description='Reproduce the pin comparison for the published indicator block.')
    parser.add_argument('sheet', type=Path)
    parser.add_argument('netlist', type=Path)
    args = parser.parse_args()
    sheet = provenance.canonical(args.sheet.absolute())
    raw = provenance.read_bytes(sheet, 512*1024)
    # Only a native job can bind an edited sheet to a fresh export. Standalone
    # readback can establish the immutable published example's identity.
    if hashlib.sha256(raw).hexdigest() != REVIEWED_TEMPLATE:
        parser.error('This standalone comparison requires the published block. An edited sheet needs a fresh native check.')
    report = compare(sheet, raw, provenance.read_bytes(provenance.canonical(args.netlist.absolute()), 2*1024**2))
    if provenance.read_bytes(sheet, 512*1024) != raw:
        raise ValueError('The block changed during readback.')
    print(json.dumps(report, indent=2))
    return 0 if report['matches_brief'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
