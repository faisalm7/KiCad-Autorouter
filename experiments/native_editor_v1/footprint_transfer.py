"""Review the physical meaning of a verified single-root stock KiCad netlist."""
from __future__ import annotations

from collections import Counter
from itertools import islice
import json
from math import isqrt
from pathlib import Path
import re
import time

from autorouter import native_action, provenance, schematic_classes as fields, sexpr as sx
from experiments.native_editor_v1 import pcb_label_validation as validation


SCHEMA = 'copperpath.pcb-footprint-transfer/1'
OPERATION = 'pcb.footprint.transfer'
COMMAND = 'Review footprints'
CATEGORIES = ('additions', 'associations', 'substitutions', 'properties', 'net_changes', 'removals')
NIL_UUID = '00000000-0000-0000-0000-000000000000'
BLANK_MEMBER = Path('experiments/native_editor_v1/empty-board.kicad_pcb')
READER_IMAGES = {
    'python3.9': '6617e445c2156798c252e52a4ce965c0d7a2dfdce7106116bb4eddd2d63d9446',
    '_pcbnew.so': 'af5c7b33009c431f52230e45741a5dd05e57a4a5a25f2f7cb6fa0e3a66d5b6a2',
    'pcbnew.py': '6312906dd6c35ed19c60b263568542788ce81c8fd2810655b20f4ee9a19b13b1',
}


def single(node, name, default=''):
    row = sx.one(node, name)
    if row is None:
        return default
    if len(row) != 2 or not isinstance(row[1], str):
        raise ValueError(f'KiCad reported an ambiguous {name}.')
    return sx.unquote(row[1])


def sheet_parts(raw, document):
    from experiments.native_editor_v1 import schematic_indicator as indicator
    tree = indicator.fields._tree(raw, 'saved schematic', 'kicad_sch')
    _require_flat_source(tree)
    symbols = sx.children(tree, 'symbol')
    legacy = sx.one(tree, 'version') == ['version', '20250114'] and any(
        project[1:2] == ['""'] for part in symbols for block in sx.children(part, 'instances')
        for project in sx.children(block, 'project'))
    if legacy:
        closure = indicator.hierarchy._closure({document.name: raw}, document.name)
        items, libraries, _ = indicator.members(tree, inspect_junctions=True)
        parts, power = indicator._flat_inspection_parts(closure, items, libraries, document)
        return closure[1], parts, power
    _, instances, parts = indicator._sheet_components(raw, document)
    return instances, parts, set()


def has_power_flags(raw):
    return b'power:PWR_FLAG' in raw and any(
        single(row, 'lib_id') == 'power:PWR_FLAG'
        for row in sx.children(fields._tree(raw, 'saved schematic', 'kicad_sch'), 'symbol'))


def layout_parts(raw, document):
    """Physical inventory only. A virtual ERC flag never substitutes for a physical part."""
    from . import schematic_indicator as indicator
    if not has_power_flags(raw):
        return sheet_parts(raw, document)
    instances, parts, power = indicator._supply_parts(raw, document)
    if power != {'power:PWR_FLAG'} or not parts or any(not p['footprint'] for p in parts.values()):
        raise ValueError('Assign a footprint to every physical part before starting this board.')
    return instances, parts, power


def check_flagged_layout(board, raw, parts):
    """Verify physical identity and return the assembly inventory, excluding virtual flags."""
    from .fabrication_readback import _part_data
    _check_output_packages(board, parts)
    return _part_data(board, fields._tree(raw, 'saved schematic', 'kicad_sch'))


def value_conflict(ref, actual, expected, *, offer_comparison=False):
    """Show a short literal marking only. Never expand expressions or arbitrary annotations."""
    detail = ''
    if all(isinstance(v,str) and re.fullmatch(r'[\w.+%/µΩ-]{1,24}(?: 1%)?',v) for v in (actual,expected)):
        detail = f' (PCB “{actual}”, schematic “{expected}”)'
    if offer_comparison:
        return f'{ref} has different values{detail}. Compare the pin and check the part rating before updating.'
    if detail and one_percent_pair(actual, expected) and re.fullmatch(r'R[1-9][0-9]{0,5}',ref):
        return (f'{ref} has different values{detail}. Select a pad on {ref} in PCB Editor and '
                'compare it with the saved schematic. Check the part rating before updating.')
    return (f'{ref} has different values{detail}. Check the symbol and footprint before routing. '
            'This check made no edits.')


def _assignment_index(board, raw):
    schematic = sx.parse(raw.decode())
    values = {}
    for sym in sx.children(schematic, 'symbol'):
        uid = single(sym, 'uuid')
        if uid in values:
            raise ValueError('Check duplicate symbol identities in KiCad.')
        values[uid] = fields._properties(sym)['Value']
    packages = {}
    for fp in sx.children(board, 'footprint'):
        props = fields._properties(fp)
        ref = props['Reference']
        if ref in packages or not re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', ref):
            raise ValueError('Check the footprint references in KiCad.')
        packages[ref] = fp, props
    return schematic, values, packages


def check_reviewed_part(board, sheet, raw, parts, basis):
    """Check a recalled marking before displaying it. No gain or connectivity verdict."""
    _, values, packages = _assignment_index(board, raw)
    ref = basis['reference']
    model = parts[ref]
    fp, props = packages[ref]
    uid = model['units'][1]['uuid']
    if (model['ids'] or set(model['units']) != {1} or model['lib_id'] != 'Device:' + ref[0]
            or values[uid] != basis['value'] or props['Value'] != basis['value']
            or sx.unquote(fp[1]) != model['footprint'] or not _root_sheet_link(fp, sheet.name)
            or single(fp, 'path') != '/' + uid):
        raise ValueError('Review the saved component and PCB marking together.')


def link_advice(board, sheet, raw, *, confirmed_only=False, inventory=None):
    """Compare live package identities before suggesting routing. Never qualify an edit here."""
    unknown = ('I cannot match this layout to the saved schematic. Check the symbol links in KiCad '
               'before planning a route.')
    if confirmed_only:
        # A missing or unsupported comparison isn't evidence of a difference.
        # Independent native parity and census checks remain mandatory.
        unknown = ''
    try:
        _, parts, _ = layout_parts(raw, sheet)
        schematic, values, packages = _assignment_index(board, raw)
        if packages.keys() != parts.keys():
            return ('The open PCB and saved schematic list different components. '
                    'Compare their references in KiCad before routing.')
        links = []
        for ref in sorted(packages):
            fp, props = packages[ref]
            part = parts[ref]
            paths = {'/' + '/'.join((*part['ids'], u['uuid'])) for u in part['units'].values()}
            if single(fp, 'path') not in paths:
                links.append(ref)
                continue
            if sx.unquote(fp[1]) != part['footprint']:
                return f'{ref} uses a different footprint on the open PCB. Check the saved schematic assignment before routing.'
            for unit in part['units'].values():
                actual, expected = props['Value'], values[unit['uuid']]
                if actual != expected:
                    return value_conflict(ref,actual,expected)
        if links:
            names = ', '.join(links[:4]) + (f' and {len(links)-4} more' if len(links) > 4 else '')
            return (f'Check symbol links for {names}. The open board does not point to the matching saved symbols. '
                    'Ask “Review footprints” to check whether a link-only repair is possible before routing.')
        from .fabrication_readback import assembly_conflict
        return assembly_conflict(board, schematic, inventory=inventory)
    except (KeyError, TypeError, IndexError, ValueError, RecursionError, AttributeError):
        return unknown


def routing_conflict(board, board_name, files):
    """Early feedback only. Work from already-bound project bytes, never reopen an arbitrary sheet."""
    sheet = Path(board_name).with_suffix('.kicad_sch')
    if not files.get(sheet.name) or not sx.children(board,'footprint'):
        return ''
    return link_advice(board, sheet, files[sheet.name], confirmed_only=True)


def _section_identities(part):
    if part['alias'] or part['ids']:
        raise ValueError('Inspect multi-unit library aliases and hierarchical links in KiCad.')
    return {chr(64 + i): dict(path='/'+m['uuid'], pins=part['definition']['units'][i])
            for i, m in part['units'].items()}


def observations(netlist, staged_sheet, parts, instances, *, project_symbol_table=None, electrical_read=False):
    """Use the shared stock-source, UUID, unit, pin census and net membership checks first."""
    from autorouter import schematic_hierarchy as hierarchy
    tree = sx.parse(netlist.decode())
    nets, pins = hierarchy._netlist(tree, parts, instances, str(staged_sheet), '10.0.8',
                                      electrical_read=electrical_read)
    if project_symbol_table is not None:
        from . import project_symbols
        project_symbols.check_native_library(tree, project_symbol_table, (p['lib_id'] for p in parts.values()))
    result = {}
    for row in sx.children(sx.one(tree, 'components'), 'comp'):
        ref = single(row, 'ref')
        multiple = len(parts[ref]['units']) != 1
        if (multiple and not electrical_read) or parts[ref]['ids']:
            raise ValueError(f'{ref} needs multi-unit or hierarchical footprint transfer.')
        props = {}
        for entry in sx.children(sx.one(row, 'fields'), 'field'):
            name = single(entry, 'name')
            if not name or name in props or len(entry) > 3:
                raise ValueError(f'{ref} has an ambiguous schematic field.')
            props[name] = sx.unquote(entry[-1]) if isinstance(entry[-1], str) else ''
        props.pop('Footprint', None)
        properties = {single(x, 'name'): single(x, 'value') for x in sx.children(row, 'property')}
        result[ref] = dict(library=single(row, 'footprint'), value=single(row, 'value'),
                           path='/'+hierarchy._atoms(row, 'tstamps')[-1], fields=props, pads={},
                           filters=properties.get('ki_fp_filters', ''), sheet=staged_sheet.name)
        if multiple:
            result[ref]['read_units'] = _section_identities(parts[ref])
    for net in sx.children(sx.one(tree, 'nets'), 'net'):
        name = single(net, 'name')
        for node in sx.children(net, 'node'):
            ref, pin = single(node, 'ref'), single(node, 'pin')
            if (ref, pin) not in nets[name]:
                raise ValueError('The verified netlist changed during the pin check.')
            result[ref]['pads'][pin] = dict(net=name, function=single(node, 'pinfunction'), type=single(node, 'pintype'))
    if sum(len(part['pads']) for part in result.values()) != len(pins):
        raise ValueError('The schematic pin census changed during footprint review.')
    return result


def _output_packages(raw, sheet):
    """Flat multi-unit reader for Outputs and pad inspection. No transfer or placement."""
    from . import schematic_indicator as indicator
    tree = fields._tree(raw, 'saved schematic', 'kicad_sch')
    _require_flat_source(tree)
    if not any(single(item, 'unit') in ('2', '3') for item in sx.children(tree, 'symbol')):
        return None
    closure = indicator.hierarchy._closure({sheet.name: raw}, sheet.name, read_only_current_flat=True)
    items, libraries, _ = indicator.members(closure[0][sheet.name], inspect_junctions=True, electrical_read=True)
    parts, power = indicator._flat_inspection_parts(closure, items, libraries, sheet, electrical_read=True)
    return closure[1], parts, power


def _root_sheet_link(fp, sheet):
    return single(fp, 'sheetfile') in ('', sheet) and single(fp, 'sheetname') in ('', '/')


def package_review_hint(board, sheet, raw):
    """Identify a read-only output review, never certify connections or offer an edit."""
    from . import fabrication_readback as assembly, schematic_check_worker as sch
    try:
        reading = _output_packages(raw, sheet)
    except (ValueError, KeyError, TypeError, IndexError, RecursionError, AttributeError):
        return None
    if not reading:
        return None
    _, parts, _ = reading
    split = sorted(ref for ref, part in parts.items() if len(part['units']) > 1)
    if not split or not all(re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', ref) for ref in parts):
        return None
    try:
        schematic = sx.parse(raw.decode())
        objects, placed = _board_by_ref(board)
        if len(objects) != len(placed) or placed.keys() != parts.keys():
            return False, 'Compare the footprint list with the saved schematic in KiCad before reviewing outputs.'
        values = {single(item, 'uuid'): fields._properties(item)['Value']
                  for item in sx.children(schematic, 'symbol')}
        for ref, part in parts.items():
            fp = placed[ref]
            units = part['units']
            value = fields._properties(fp)['Value']
            if not _root_sheet_link(fp, sheet.name):
                return False, f'Check the saved schematic sheet named by {ref} in KiCad.'
            if (single(fp, 'path') not in {'/'+u['uuid'] for u in units.values()}
                    or sx.unquote(fp[1]) != part['footprint']):
                return False, f'Check the symbol link and footprint assignment for {ref} in KiCad.'
            for member in units.values():
                expected = values[member['uuid']]
                if value != expected:
                    return False, value_conflict(ref, value, expected)
            pads = [sx.unquote(pad[1]) for pad in sx.children(fp, 'pad')]
            if len(set(pads)) != len(pads) or set(pads) != part['definition']['pins']:
                return False, f'Compare {ref} pad numbers with its schematic pins in KiCad.'
            if len(units) > 1:
                expected = _section_identities(part)
                rows = sx.one(fp, 'units')
                if not rows or sch._board_unit_pins(rows) != {k: v['pins'] for k, v in expected.items()}:
                    return False, f'Check which pins belong to each section of {ref} in KiCad.'
        assembly._part_data(board, schematic)
    except assembly._AssemblyConflict as error:
        return False, str(error)
    except (ValueError, KeyError, TypeError, IndexError, RecursionError, AttributeError):
        return False, 'Check package sections and assembly fields against the saved schematic in KiCad.'
    ref = split[0]
    return True, (f'The {len(parts[ref]["units"])} schematic sections of {ref} share one footprint. '
                  'The section pin numbers match the PCB.')


class PinLabelConflict(ValueError):
    def __init__(self, reference, pad):
        self.reference, self.pad = reference, pad
        super().__init__(f'Check the pin label for {reference} pad {pad} before creating files.')


def _check_output_packages(board, parts):
    """Require all sheet units and their PCB identities, including every pin label."""
    from . import schematic_check_worker as sch
    linked = sch._inspection_links(board, parts)
    differences, footprints = census(board, linked)
    _require_output_census(parts, differences, footprints)
    return linked


def _require_output_census(parts, differences, footprints):
    if any(differences[k] for k in CATEGORIES):
        raise ValueError('The PCB and schematic package links, values, fields or pins differ. '
                         'Review Update PCB from Schematic in KiCad before creating files.')
    for ref, fp in footprints.items():
        if not _root_sheet_link(fp, parts[ref]['sheet']):
            raise ValueError(f'Check the schematic sheet linked to {ref} before creating files.')
        for pad in sx.children(fp, 'pad'):
            pin = sx.unquote(pad[1])
            if single(pad, 'pinfunction') != parts[ref]['pads'][pin]['function']:
                raise PinLabelConflict(ref, pin)


def _require_flat_source(tree):
    """Do not let the single-root reader open child files or apply variant overrides."""
    from . import pcb_route_worker
    if any(row and row[0] in ('sheet', 'variant', 'variants', 'rule_area')
           for row in pcb_route_worker._walk(tree)):
        raise native_action.SelectionRefusal(
            'This comparison needs one sheet without variants or assembly rule areas. Review the whole project in KiCad.')


def _assembly_issue(ref, footprint):
    flags = sx.one(footprint, 'attr', [])[1:]
    if 'board_only' in flags or 'dnp' in flags:
        issue = 'PCB-only' if 'board_only' in flags else 'do not populate'
        return f'{ref} is marked {issue} on the PCB. Verify the assembly and schematic link before identifying a driver.'


def _checked_contacts(parts, existing, ref, pin, net):
    """Require the whole peer group, including declarations and fitted state."""
    from . import schematic_check_worker as sch
    saved_net = parts[ref]['pads'][pin]['net']
    if not all(re.fullmatch(r'[A-Za-z0-9_./+~-]{1,64}', n) for n in (net, saved_net)):
        raise ValueError('Review the selected net names in KiCad.')
    live = {(r, sx.unquote(p[1])): p for r, fp in existing.items()
            for p in sx.children(fp, 'pad') if single(p, 'net') == net}
    saved = {(r, n): p for r, part in parts.items() for n, p in part['pads'].items()
             if p['net'] == saved_net}
    if any(not re.fullmatch(r'[A-Za-z0-9_+-]{1,16}', n) or not sch._literal_pin(parts[r]['pads'], n)
           for r, n in saved):
        raise ValueError('Check pin numbering in the saved schematic.')
    label = f'{ref}.{pin}'
    if net != saved_net or live.keys() != saved.keys():
        reason = (f'PCB {net} · saved sheet {saved_net}' if net != saved_net
                  else f'{net} has different pins on the PCB and saved sheet')
        return None, f'{label} · {reason}.\nDriver unknown. Resolve the pad assignments before relying on the schematic.'
    for (r, n), node in saved.items():
        p = live[r, n]
        if issue := _assembly_issue(r, existing[r]):
            return None, issue
        if (single(p, 'pintype') != node['type'] or single(p, 'pinfunction') != node['function']
                or sx.children(existing[r], 'net_tie_pad_groups')):
            return None, f'Check {r}.{n} in KiCad. Its pin details differ or its footprint bridges nets. Driver unknown.'
    if any(node['type'] not in sch.DRIVER_TYPES or node.get('marked_open') for node in saved.values()):
        return None, f'{label} · Check the electrical types and no-connect markings in KiCad.'
    return saved, ''


def _board_pin_roles(board, parts, existing, selected, subject, sheet, targets, offer_pad, supply_nets):
    """Explain one named or selected pin, or the checked supplies of a package."""
    from . import component_review, schematic_check_worker as sch
    if selected is not None:
        pad = compare_selected_pad(board, parts, *selected)
        ref, pin = pad['reference'], pad['number']
        if subject is not None:
            if subject != ('selected', 'supplies'):
                raise ValueError('Choose a named part or the selected one.')
            pin = 'supplies'
    else:
        name, pin = subject
        match = [r for r in parts if r.upper() == name]
        if len(match) != 1:
            return f'No matching {name} on this board and saved sheet. Check the reference on the canvas.'
        ref, = match

    footprint = existing[ref]
    pads = {sx.unquote(p[1]): p for p in sx.children(footprint, 'pad')}
    nodes = parts[ref]['pads']
    symbols = {single(s, 'uuid'): s for s in sx.children(sheet, 'symbol')}
    kinds = {r: single(sym, 'lib_id') for r, part in parts.items()
             if (sym := symbols.get(part['path'][1:])) and not sx.one(sym, 'lib_name')}
    # ERC often locates a hidden power symbol. Never equate its displayed
    # value with a net without checking the actual library and connections.
    links = {}
    if targets:
        sch._supply_findings(Path(parts[ref]['sheet']), sheet, targets, parts, kinds, links=links)

    def undriven(net, group):
        return any(rail == net and set(members) == set(group) for rail, members in links.values())

    def different_values(group):
        return any(fields._properties(existing[r]).get('Value') != parts[r]['value'] for r, _ in group)

    if pin != 'supplies':
        if pin not in pads or not sch._literal_pin(nodes, pin):
            return f'Check {ref} and pin {pin}. No unique pad and schematic pin match that number.'
        net = single(pads[pin], 'net')
        group, issue = _checked_contacts(parts, existing, ref, pin, net)
        if issue:
            return issue
        title = f'{ref}.{pin} · {net} · saved schematic\nMatching pins on the open PCB · {len(group)}'
        if different_values(group):
            title += '\nComponent values differ. Verify the fitted parts.'
        if undriven(net, group):
            title += '\nKiCad reports an undriven power input here. Check the source and return together.'
        answer = sch._driver_answer(title, net, parts, from_board=True)[0]
        if selected is None:
            offer_pad(ref, pads[pin])
        return answer

    if issue := _assembly_issue(ref, footprint):
        return issue
    power_types = ('power_in', 'power_in+no_connect')
    inputs = sorted(n for n, node in nodes.items() if node['type'] in power_types)
    board_inputs = {n for n, pad in pads.items() if single(pad, 'pintype') in power_types}
    if difference := set(inputs) ^ board_inputs:
        number = sorted(difference)[0]
        label = f'{ref}.{number}' if re.fullmatch(r'[A-Za-z0-9_+-]{1,16}', number) else ref
        return (f'{label} · The open PCB and saved sheet disagree about this power input. '
                'Driver unknown. Compare the pad and schematic pin types in KiCad.')
    if not inputs:
        return f'{ref} has no declared power inputs. Choose a pad and ask “What drives this pin?”'
    if len(inputs) > 16:
        return f'{ref} has {len(inputs)} power inputs. Select one pad and ask “What drives this pin?”'
    warnings = component_review.shared_power_on_sheet({ref: parts[ref]})
    lines, choices, seen = [], [], set()
    for number in inputs:
        if number not in pads or not sch._literal_pin(nodes, number):
            return f'Check the power pin assignments for {ref} in KiCad.'
        net = single(pads[number], 'net')
        if net in seen:
            continue
        seen.add(net)
        group, issue = _checked_contacts(parts, existing, ref, number, net)
        if issue:
            return issue
        if different_values(group):
            return f'{ref}.{number} · Component values differ on {net}. Check the fitted parts before tracing power.'
        pins = [n for n in inputs if nodes[n]['net'] == net]
        title = ', '.join(f'{ref}.{n}' for n in pins) + ' · ' + net
        direct, connectors, _ = sch.supply_contacts(net, ref, parts, kinds)
        if direct:
            title += ' · declared power output ' + ', '.join(direct)
        if connectors:
            title += ' · connector ' + ', '.join(connectors)
        fault = undriven(net, group)
        if fault:
            title += ' · KiCad reports no drive'
        elif not direct:
            title += ' · no power output declared'
        lines.append(title)
        choices.append((not fault, number))
    summary = '\n'.join(lines)
    if len(summary.encode()) > 420:
        return f'{ref} · {len(inputs)} power inputs across {len(lines)} nets. Select one and ask “What drives this pin?”'
    if warnings:
        summary += '\n' + next(iter(warnings.values()))
    offer_pad(ref, pads[min(choices)[1]])
    # Publish the group only after every supply contact agrees. No text
    # parsing, inferred voltage names or requirement for a selectable pad.
    if supply_nets is not None:
        supply_nets.update(seen)
    return (f'{ref} · power inputs on the open PCB and saved sheet\n' + summary
            + '\nVerify the source and return against the wiring diagram. Voltage and continuity are unverified.')


def _open_board_comparison(board, parts, sheet, *, navigation=None, affected=None, driver=None, subject=None,
                           targets=(), supply_nets=None, pinout=None):
    """Explain the first actionable difference. No layout or update authority."""
    from . import fabrication_readback, pcb_route_worker, schematic_check_worker as sch, signal_links
    if (not parts or single(board, 'version') != '20260206' or sx.children(board, 'variants')
            or sx.children(board, 'variant') or any(not p['pads'] for p in parts.values())):
        raise ValueError('A complete flat package inventory is required.')
    identity = signal_links._contact_identity(board, 'uuid', 'tstamp')
    codes = pcb_route_worker._net_codes(board)
    for fp in sx.children(board, 'footprint'):
        identity(fp)
        if sx.children(fp, 'variant') or sx.children(fp, 'variants'):
            raise ValueError('Check assembly variants in KiCad.')
        for pad in sx.children(fp, 'pad'):
            identity(pad)
            # The current census reads the literal label, never a numeric net code.
            if (not pad[1].startswith('"') or not sx.unquote(pad[1])
                    or pcb_route_worker._net_assignment(pad, codes)[0] != single(pad, 'net')):
                raise ValueError('Ambiguous PCB pad or net label.')
    linked = sch._inspection_links(board, parts)
    delta, existing = census(board, linked)
    refs = set(existing) | set(parts)
    if (any(not re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', ref) for ref in refs)
            or len({ref.casefold() for ref in refs}) != len(refs)):
        raise ValueError('Check the reference designators.')
    missing = []
    for key, title in (('additions', 'Only on the schematic'), ('removals', 'Only on the PCB')):
        if group := delta[key]:
            missing.append(title + ' · ' + ', '.join(group[:4]) + (' …' if len(group) > 4 else ''))
    if missing:
        return '\n'.join(missing + ['Review footprints and references before comparing pins.'])
    # Never attribute a schematic value or a pin group by reference alone.
    if len({p['path'] for p in linked.values()}) != len(linked):
        raise ValueError('Repeated symbol link.')
    for ref, part in sorted(linked.items()):
        fp = existing[ref]
        if single(fp, 'path') != part['path'] or not _root_sheet_link(fp, part['sheet']):
            return f'{ref} has a different symbol link. Check its schematic association before comparing pins.'
        if sx.unquote(fp[1]) != part['library']:
            return f'{ref} has a different footprint. Verify its package and pin numbering before updating.'

    if pinout is not None:
        # Require the same identity and whole-document census as alignment.
        # A named comparison has no selected object or edit authority.
        reference, numbers, result = pinout
        if reference not in existing or any('read_units' in part for part in parts.values()):
            return 'Check the reference and symbol units in KiCad before comparing pins.'
        fp = existing[reference]
        if _assembly_issue(reference,fp) or sx.children(fp,'net_tie_pad_groups'):
            return f'Check the assembly flags and any pin bridges on {reference}.'
        lands = {sx.unquote(p[1]):p for p in sx.children(fp,'pad')}
        symbol = linked[reference]
        if (lands.keys()!=symbol['pads'].keys() or not numbers<=lands.keys()
                or fields._properties(fp).get('Value')!=symbol['value']):
            return f'Check the value and pad numbers on {reference}.'
        result['assignment_changes'] = bool(delta['net_changes'])
        result['labels'] = {}
        for n in sorted(numbers):
            pin = symbol['pads'][n]
            if (single(lands[n],'pinfunction')!=pin['function'] or single(lands[n],'pintype')!=pin['type']
                    or pin.get('marked_open') or 'no_connect' in pin['type']):
                continue
            result['labels'][n] = pin['net'],single(lands[n],'uuid')

    def offer_pad(ref, pad):
        # The UI gets one physical identity from the checked design, never
        # an address parsed out of a finding. Comparing it is a new read.
        if navigation is None or any('read_units' in p for p in parts.values()):
            return False
        number = sx.unquote(pad[1])
        net = single(pad, 'net')
        if (not net or not re.fullmatch(r'[A-Z]{1,6}[1-9][0-9]{0,5}', ref)
                or not re.fullmatch(r'[1-9][0-9]{0,5}', number)
                or not parts[ref]['pads'].get(number, {}).get('net')):
            return False
        try:
            checked = compare_selected_pad(board, parts, single(pad, 'uuid'), net)
        except ValueError:
            # A role-specific net reader may be narrower than the census.
            return False
        if checked['reference'] != ref or checked['number'] != number:
            raise ValueError('The pad inspection no longer agrees with the board census.')
        if affected is not None and not affected.intersection((checked['footprint_id'], checked['pad_id'])):
            return False
        navigation['compare_pad'] = dict(reference=ref, number=number, uuid=checked['pad_id'])
        return True

    if driver is not None or subject is not None:
        if any('read_units' in part for part in parts.values()):
            return 'Check the pin in Schematic Editor. This driver check needs single-unit packages.'
        return _board_pin_roles(board, parts, existing, driver, subject, sheet, targets, offer_pad, supply_nets)
    if delta['net_changes']:
        count = sch._count(len(delta['net_changes']), 'pad assignment')
        impact = sch._assignment_impact(linked, existing, live_pcb=True)
        if not impact:
            impact = 'Check missing, extra or unassigned pads in KiCad before updating.'
        example = delta['net_changes'][0]
        # Project text must not become instructions in the conversation.
        if re.fullmatch(r'[A-Za-z0-9]+ pin [A-Za-z0-9_+-]{1,16}: PCB [A-Za-z0-9_./+-]{1,48} → schematic [A-Za-z0-9_./+-]{1,48}', example):
            impact = example.replace(' → schematic ', ' · saved sheet ') + '\n' + impact
            if len(delta['net_changes']) == 1 and navigation is not None:
                for ref, fp in existing.items():
                    for pad in sx.children(fp, 'pad'):
                        pin = parts[ref]['pads'].get(sx.unquote(pad[1]))
                        if pin and pin['net'] != single(pad, 'net'):
                            offer_pad(ref, pad)
        return f'Check {count}\n{impact}'
    for ref, fp in sorted(existing.items()):
        props, part = fields._properties(fp), parts[ref]
        if props.get('Value') != part['value']:
            first = next((p for p in sx.children(fp, 'pad') if sx.unquote(p[1]) == '1'), None)
            return value_conflict(ref, props.get('Value'), part['value'],
                                  offer_comparison=first is not None and offer_pad(ref, first))
        for key, expected in part['fields'].items():
            if props.get(key) != expected:
                field = key if key in ('Datasheet', 'Description', 'Tolerance', 'MPN', 'Manufacturer') else 'component field'
                return f'{ref} · {field} differs. Review the symbol and footprint properties before updating.'
        for pad in sx.children(fp, 'pad'):
            number = sx.unquote(pad[1])
            expected = part['pads'][number]
            if single(pad, 'pinfunction') != expected['function'] or single(pad, 'pintype') != expected['type']:
                label = f'{ref}.{number}' if re.fullmatch('[A-Za-z0-9_+-]{1,16}',number) else ref
                return f'{label} · pin name or electrical type differs. Select the pad and use Compare pin.'
    _require_output_census(parts, delta, existing)
    try:
        fabrication_readback._part_data(board, sheet)
    except fabrication_readback._AssemblyConflict as error:
        return str(error)
    pins = sum(len(p['pads']) for p in parts.values())
    return (f'{sch._count(len(existing), "footprint")} checked. Links, packages and values agree.\n'
            f'Matching pad assignments · {pins}.')


def inspect_alignment(job, inputs, board_name, board, cli, current, evidence_pins, *, navigation=None,
                      affected=None, driver=None, subject=None, supply_nets=None, pinout=None):
    """Read one current PCB against one saved stock schematic and its fresh ERC."""
    from autorouter import schematic_hierarchy
    from . import schematic_check_worker as sch
    name = Path(board_name).with_suffix('.kicad_sch').name
    raw = inputs.get(name)
    if not raw:
        raise native_action.SelectionRefusal('Save the matching schematic beside this PCB and reopen the project.')
    # Resolve the complete instance and UUID inventory in memory first.
    closure = schematic_hierarchy._closure({name: raw}, name, read_only_current_flat=True,
                                           generated_diagnosis=True)
    sheet = closure[0][name]
    _require_flat_source(sheet)
    erc = {}
    flagged = has_power_flags(raw)
    # A board question uses the same private pinned reports as order review.
    # Only explicit pad inspections carry top-level handoff fields.
    parts = read_parts(job/'schematic', inputs, board_name, cli, current, source_erc=erc,
                       evidence_pins=evidence_pins, inspect_pad=not flagged, for_layout=flagged)
    roles = driver is not None or subject is not None
    counts, report = sch.describe_erc(erc, pane=True) if pinout is not None else sch.describe_erc(erc)
    if any(row['key'] == 'multiple_net_names' for row in erc['ignored_checks']) or any(
            v['type'] == 'multiple_net_names' for page in erc['sheets'] for v in page['violations']):
        reading = 'Check conflicting net names and the ERC setting in KiCad. Pin comparison unavailable.'
    elif roles and flagged:
        reading = 'Review this net in Schematic Editor. Power flags declare drive to KiCad but cannot supply power.'
    else:
        targets = []
        if roles and counts['error']:
            from . import fabrication
            targets = fabrication.diagnostic_power_pins(erc, counts, name, raw)
        reading = _open_board_comparison(board, parts, sheet, navigation=navigation if not flagged else None,
                                         affected=affected, driver=driver, subject=subject, targets=targets,
                                         supply_nets=supply_nets, pinout=pinout)
    if pinout is not None:
        return reading,report
    facts = reading + '\nSheet ERC · ' + report['summary']
    if affected is not None or roles:
        return facts
    return 'Open PCB and saved schematic\n' + facts + '\nCheck routing and board rules separately.'


def read_parts(folder, project_files, board_name, cli, current, *, source_erc=None, fabrication_footprints=None,
               evidence_pins=None, output_board=None, inspect_pad=False, for_layout=False):
    from experiments.native_editor_v1 import schematic_check_worker as sch, schematic_indicator as indicator
    sheet = Path(board_name).with_suffix('.kicad_sch')
    raw = project_files[sheet.name]
    package_read = None
    flagged_output = False
    if for_layout:
        if (source_erc is None or inspect_pad or output_board is not None or fabrication_footprints is not None):
            raise ValueError('Board review requires a new electrical check on the saved sheet.')
    elif inspect_pad:
        if source_erc is None or evidence_pins is None or output_board is not None or fabrication_footprints is not None:
            raise ValueError('Compare pads with a fresh saved schematic, netlist and ERC.')
        package_read = _output_packages(raw, sheet)
    elif output_board is not None and fabrication_footprints is None:
        if source_erc is None:
            raise ValueError('Outputs requires a current electrical check.')
        flagged_output = has_power_flags(raw)
        if flagged_output:
            if evidence_pins is None:
                raise ValueError('Check the installed KiCad power library before exporting this board.')
        else:
            package_read = _output_packages(raw, sheet)
    inventory = layout_parts if for_layout or flagged_output else sheet_parts
    instances, parts, power = package_read or inventory(raw, sheet)
    tools = sch.signed_tools(cli)
    library_pins = indicator._inspection_power_pins(cli, power)
    if evidence_pins is not None:
        support = cli.parents[1]/'SharedSupport'
        stock_symbols = {}
        table, _ = validation.shipped_library_files(
            support, 'sym-lib-table', {part['lib_id'] for part in parts.values()}, symbol_pins=stock_symbols)
        evidence_pins.update({support/name: (validation.LIBRARY_LIMIT, pin) for name, pin in stock_symbols.items()})
        evidence_pins[support/'template/sym-lib-table'] = (128*1024, sch.digest(table))
        evidence_pins.update(library_pins)

    def check():
        if current() is False or any(provenance.file_digest(p, limit)[0] != pin for p, (limit,pin) in library_pins.items()):
            raise ValueError('The source project or its power symbols changed during footprint review.')

    def read(path, report, read_erc=None):
        table = fabrication_footprints[1].get('sym-lib-table') if fabrication_footprints else None
        result = observations(report, path, parts, instances, project_symbol_table=table,
                              electrical_read=package_read is not None)
        if read_erc is not None:
            root_id = single(sx.parse(raw.decode()), 'uuid')
            erc = sch.field.read_erc(path, read_erc(), '/' + root_id)
            sch._complete_erc(erc)
            source_erc.update(erc)
        if package_read is not None and output_board is not None:
            _check_output_packages(fields._tree(output_board, 'output board', 'kicad_pcb'), result)
        if flagged_output:
            check_flagged_layout(fields._tree(output_board, 'output board', 'kicad_pcb'), raw, result)
        return result

    result = sch._native(folder, project_files, raw, None, check, cli=cli, installed_profile=True,
                         sheet_name=sheet.name, read_source_netlist=read, allow_source_erc=source_erc is not None,
                         fabrication_footprints=fabrication_footprints)
    if sch.tool_identity(cli) != tools:
        raise ValueError('The stock schematic checker changed.')
    if evidence_pins is not None:
        for kind, expected in result['source']['sha256'].items():
            name = {'netlist': 'source-netlist.net', 'erc': 'source-erc.json'}[kind]
            evidence_pins[folder/name] = (sch.OUTPUT_LIMIT, expected)
    check()
    return result['source']['observation']


def inspect_saved_pad(board, parts, selected_id, net, source, board_name):
    """Resolve physical link and pin owner separately. Never rewrite a PCB link."""
    if not any('read_units' in part for part in parts.values()):
        return compare_selected_pad(board, parts, selected_id, net)
    from . import fabrication_readback
    sheet = Path(board_name).with_suffix('.kicad_sch')
    schematic = fields._tree(source[sheet.name], 'saved schematic', 'kicad_sch')
    saved = fields._tree(source[board_name], 'saved PCB', 'kicad_pcb')
    def verified(tree):
        linked = _check_output_packages(tree, parts)
        fabrication_readback._part_data(tree, schematic)
        return compare_selected_pad(tree, linked, selected_id, net)
    reading = verified(board)
    if reading != verified(saved) or reading['pcb'] != reading['schematic']:
        raise ValueError('The selected pad or package changed. Compare this pad again from the saved project.')
    ref = reading['reference']
    sections = parts[ref].get('read_units')
    if sections:
        owners = [name for name, member in sections.items() if reading['number'] in member['pins']]
        if len(owners) != 1:
            raise ValueError(f'Check which section of {ref} owns this pin in KiCad.')
        name, = owners
        member = sections[name]
        symbol, = (s for s in sx.children(schematic, 'symbol') if '/' + single(s, 'uuid') == member['path'])
        project = sx.one(sx.one(symbol, 'instances'), 'project')
        if sx.unquote(project[1]) != sheet.stem or single(symbol,'unit') != str(ord(name)-64):
            raise ValueError(f'Check the project and section of {ref} in the saved schematic.')
        reading.update(section=ord(name)-64, section_path=member['path'])
    return reading


def compare_selected_pad(board, parts, selected_id, net):
    """Read the selected PCB pad and its one matching saved symbol pin from a checked stock netlist."""
    from . import pcb_route_worker as route

    # The standard local net reader rejects duplicate object identities, ambiguous
    # net tables and a changed selection. Its measurement never edits the board.
    route.inspect_net(board, selected_id, net)
    footprints = sx.children(board, 'footprint')
    matches = [(fp, pad) for fp in footprints for pad in sx.children(fp, 'pad')
               if single(pad, 'uuid') == selected_id]
    if len(matches) != 1:
        raise ValueError('Select one component pad to compare it with the saved schematic.')
    owner, pad = matches[0]
    footprint_id = single(owner, 'uuid')
    if (not validation.UUID.fullmatch(footprint_id)
            or sum(1 for row in route._walk(board) if len(row) == 2 and row[0] == 'uuid'
                   and isinstance(row[1], str) and sx.unquote(row[1]) == footprint_id) != 1):
        raise ValueError('The selected pad has no uniquely identified PCB footprint. Select its component in KiCad.')
    properties = fields._properties(owner)
    reference = properties.get('Reference', '')
    symbol = parts.get(reference)
    path = single(owner, 'path')
    if (not reference or not symbol or path != symbol['path'] or not path.startswith('/')
            or not validation.UUID.fullmatch(path[1:])
            or sum(part['path'] == path for part in parts.values()) != 1
            or sum(single(fp, 'path') == path for fp in footprints) != 1
            or sum(fields._properties(fp).get('Reference', '').casefold() == reference.casefold()
                   for fp in footprints) != 1):
        raise ValueError('The PCB footprint and saved schematic symbol have no unique matching link. Review their association in KiCad.')
    if not _root_sheet_link(owner, symbol['sheet']):
        raise ValueError('The PCB footprint identifies a different schematic sheet. Review the component association in KiCad.')
    number = sx.unquote(pad[1])
    if (not number or sum(sx.unquote(p[1]) == number for p in sx.children(owner, 'pad')) != 1
            or number not in symbol['pads']):
        raise ValueError('This pad number has no unique matching schematic pin. Review the footprint and symbol pin numbers in KiCad.')
    pin = symbol['pads'][number]
    live = dict(value=properties.get('Value', ''), footprint=sx.unquote(owner[1]), net=net,
                electrical_type=single(pad, 'pintype'), pin_name=single(pad, 'pinfunction'))
    saved = dict(value=symbol['value'], footprint=symbol['library'], net=pin['net'],
                 electrical_type=pin['type'], pin_name=pin['function'])
    fields_to_show = [(reference, 64), (number, 32), (symbol['sheet'], 255)]
    fields_to_show.extend((value, 256) for value in (*live.values(), *saved.values()))
    if any(len(value.encode('utf-8')) > limit or (value and not value.isprintable())
           for value, limit in fields_to_show):
        raise ValueError('One of the selected pad or schematic fields cannot be shown faithfully. Inspect it in KiCad.')
    return dict(reference=reference, number=number, pad_id=selected_id, footprint_id=footprint_id,
                symbol_path=path, sheet=symbol['sheet'], pcb=live, schematic=saved)


def _passive_board_witness(board, reading, observed, library):
    """Recognize two real terminals and one literal, visible front fabrication field."""
    from . import pcb_route_worker as route
    fp, = (fp for fp in sx.children(board, 'footprint') if single(fp, 'uuid') == reading['footprint_id'])
    props = fields._properties(fp)
    if (sx.unquote(fp[1]) != observed['library'] or single(fp, 'path') != observed['path']
            or single(fp, 'sheetfile') != observed['sheet'] or single(fp, 'sheetname') not in ('', '/')
            or props.get('Reference') != reading['reference'] or props.get('Value') != reading['pcb']['value']
            or single(fp, 'layer') != 'F.Cu' or sx.one(fp, 'attr') != ['attr', 'smd']
            or sx.one(fp, 'locked') is not None or 'locked' in fp or sx.children(fp, 'variant')
            or sx.children(fp, 'private_layers') or sx.children(fp, 'group') or sx.children(fp, 'net_tie_pad_groups')
            or sx.children(board, 'variants')
            or any(row[1] in ('value','reference') for row in sx.children(fp, 'fp_text'))):
        return None
    # A part number or rating can bind a nominal value on either side of
    # the comparison. An unrelated literal change cannot update that contract.
    if (not _generic_passive_fields(props, library, pcb=True)
            or props.get('Effective tolerance') != observed['fields'].get('Effective tolerance')):
        return None
    field, = (row for row in sx.children(fp, 'property') if sx.unquote(row[1]) == 'Value')
    # Modern KiCad fields are visible by default. Admit the ordinary explicit size and stroke
    # form with no hide, lock, knockout, cached outline, substitution or explicit font face.
    if (single(board, 'version') != '20260206' or field[2] != '"' + props['Value'] + '"'
            or sorted(row[0] for row in field[3:] if isinstance(row, list)) != ['at','effects','layer','uuid']
            or len(field) != 7 or single(field, 'layer') != 'F.Fab'):
        return None
    at, effects = sx.one(field, 'at'), sx.one(field, 'effects')
    font = sx.one(effects, 'font')
    size, thickness = sx.one(font or [], 'size'), sx.one(font or [], 'thickness')
    if (len(at) not in (3, 4) or len(effects) != 2 or not font or len(font) != 3
            or not size or len(size) != 3 or not thickness or len(thickness) != 2
            or not all(0 < sx.coordinate_units(v, 1000000) <= 5000000 for v in (*size[1:], thickness[1]))):
        return None
    for v in at[1:]:
        sx.coordinate_units(v, 1000000)
    layers = sx.one(board, 'layers')
    if not layers or [x for x in layers[1:] if isinstance(x, list) and (x[0] == '35' or '"F.Fab"' in x)] != [['35','"F.Fab"','user']]:
        return None
    uuids = Counter()
    for row in route._walk(board):
        if row[0] == 'uuid' and len(row) == 2:
            uuids[sx.unquote(row[1]).lower()] += 1
        # A dependent text on another artwork layer could also change when the field changes.
        # Ordinary references and model lookup paths have no dependency on the Value field.
        for index, atom in enumerate(row[1:], 1):
            if not isinstance(atom, str):
                continue
            # The native lexer decodes octal/hex bytes. Text unescaping can turn
            # "{dollar}{VALUE}" into a variable, and the PCB text parser expands legacy %V.
            if ('{dollar}' in atom or '{brace}' in atom
                    or row[0] in ('gr_text', 'fp_text') and '%V' in atom
                    or '\\' in atom and re.search(r'\\(?:x[0-9A-Fa-f]|[0-7])', atom)):
                return None
            if '${' not in atom and '@{' not in atom:
                continue
            if row[0] == 'fp_text' and index == 2 and row[1:3] == ['user','"${REFERENCE}"']:
                continue
            if row[0] == 'model' and index == 1 and re.fullmatch(r'"\$\{KICAD10_3DMODEL_DIR\}/[A-Za-z0-9_./+-]+"', atom):
                continue
            return None
    codes = route._net_codes(board)
    pads, geometry = {}, {}
    for pad in sx.children(fp, 'pad'):
        number = sx.unquote(pad[1])
        net, _ = route._net_assignment(pad, codes)
        if (number not in ('1','2') or number in pads or pad[2] != 'smd'
                or pad[3] not in ('rect', 'roundrect', 'circle', 'oval')
                or sx.children(pad, 'padstack') or sx.children(pad, 'primitives')
                or sx.one(pad, 'layers') is None or '"F.Cu"' not in sx.one(pad, 'layers')[1:]
                or observed['pads'].get(number) != dict(net=net, type='passive', function='')
                or not net or len(net.encode()) > 96 or not net.isprintable()
                or single(pad, 'pintype') != 'passive' or single(pad, 'pinfunction')):
            return None
        pads[number] = dict(number=number, id=single(pad, 'uuid'), net=net)
        geometry[number] = [v for v in pad if not isinstance(v, list) or v[0] != 'net']
    if set(pads) != {'1','2'} or pads['1']['net'] == pads['2']['net'] or pads[reading['number']]['id'] != reading['pad_id']:
        return None
    field_id = single(field, 'uuid')
    ids = [reading['footprint_id'],field_id,pads['1']['id'],pads['2']['id']]
    if (len(set(ids)) != 4 or any(not validation.UUID.fullmatch(uid) or uid != uid.lower()
                                  or uid == NIL_UUID or uuids[uid] != 1 for uid in ids)
            or any(sx.unquote(atom).lower() in ids for group in sx.children(board, 'group') + sx.children(fp, 'group')
                   for members in sx.children(group, 'members') for atom in members[1:])):
        return None
    return dict(library_id=library, field_id=field_id, pads=[pads['1'],pads['2']]), field[3:], geometry


def capacitor_markings(old, new):
    from .component_review import picofarads
    return (len(new) <= len(old) and all(re.fullmatch(r'[0-9]{1,8}(?:\.[0-9]{1,5})?[pnu]F?', value)
                                         and picofarads(value) is not None for value in (old, new)))


def _generic_passive_fields(props, library, *, pcb=False):
    allowed = {'Value','Reference','Footprint','Datasheet','Description','Effective tolerance'}
    if pcb:
        allowed.update({'ki_fp_filters','KiLib_Generator'})
    # Stock resistors can carry the legacy empty datasheet marker and
    # the symbol's generic description. Other text needs explicit review.
    resistor = library == 'Device:R'
    return (not (props.keys() - allowed)
            and props.get('Datasheet', '') in (('', '~') if resistor else ('',))
            and props.get('Description', '') in (('', 'Resistor') if resistor else ('',)))


def _plain_component(reading, observations, symbol, props):
    """Don't offer a value-only update for a specified part or an unverified filter requirement."""
    if (any(reading[key] != 0 for key in ('errors', 'warnings', 'exclusions'))
            or any(sx.one(symbol, k) != [k, v] for k, v in (('dnp','no'), ('in_bom','yes'), ('on_board','yes')))
            or sx.children(symbol, 'variant')
            or props.keys() - {'Value','Reference','Footprint','Datasheet','Description','Effective tolerance'}
            or props.get('Datasheet') or props.get('Description')):
        return False
    observed = observations[reading['reference']]['fields']
    if (observed.keys() - {'Datasheet','Description','Effective tolerance'}
            or observed.get('Datasheet') or observed.get('Description')
            or props.get('Effective tolerance') != observed.get('Effective tolerance')):
        return False
    return True


def _within_sheet_limits(reading, observations, models, placed, definitions, symbol, props, boards, library):
    """Recheck a loaded divider as a whole, including the parts that are not being edited."""
    from . import filtered_sheet
    notes = [sx.unquote(item[1]) for item in placed.values() if item[0] == 'text']
    constrained = ('Effective tolerance' in props or any(
        note.startswith(('Input divider and low-pass filter', 'Required gain ', 'Operating tolerances:'))
        for note in notes))
    if library == 'Device:R' and not constrained:
        # The existing sensor repair may retain its original ERC findings.
        # It must never copy a bare marking onto a specified or excluded part.
        expected = observations[reading['reference']]['fields']
        return (not notes and not sx.children(symbol, 'variant')
                and all(sx.one(symbol,k) == [k,v] for k,v in (('dnp','no'),('in_bom','yes'),('on_board','yes')))
                and _generic_passive_fields(props, library)
                and expected.keys() <= {'Description','Datasheet'} and _generic_passive_fields(expected, library))
    if not _plain_component(reading, observations, symbol, props):
        return False
    if not constrained:
        return not notes
    attenuator = any(n.startswith(filtered_sheet.pad.TITLE) for n in notes)
    if attenuator:
        if (library != 'Device:R' or not filtered_sheet.indicator._CHANGE.fullmatch(
                f"Change {reading['reference']} from {reading['pcb']['value']} to {reading['schematic']['value']}")
                or reading['pcb']['value'].isdigit()):
            return False
        _, refs, choice = filtered_sheet.pad_revision(notes, placed, observations, models, definitions)
        missed = choice.missed
    else:
        brief = filtered_sheet._operating_brief(notes)
        refs, _, (_, _, _, missed) = filtered_sheet.evaluate_limits(brief, observations, models, definitions, placed)
    ref = reading['reference']
    if missed or ref not in refs:
        return False
    expected = {**observations, ref: dict(observations[ref], value=reading['pcb']['value'])}
    for board in boards:
        if attenuator:
            _check_output_packages(board, expected)
            if any(sx.one(fp, 'attr') not in (['attr','smd'], ['attr','through_hole'])
                   for fp in sx.children(board, 'footprint')):
                return False
            continue
        differences, _ = census(board, expected)
        if any(differences[key] for key in CATEGORIES):
            return False
    return True


# Only standard unpolarized chip bodies. Library comparison is mandatory
# before previewing an additional package. No footprint is ever substituted.
CHIP_BODIES = ('0402_1005Metric', '0603_1608Metric', '0805_2012Metric', '1206_3216Metric')
CAPACITOR_BODIES = frozenset('Capacitor_SMD:C_' + name for name in CHIP_BODIES)
RESISTOR_BODIES = frozenset('Resistor_SMD:R_' + name for name in CHIP_BODIES)


def one_percent_pair(old, new):
    """Preserve an exact printed tolerance. Never infer it from a nominal or a part number."""
    from . import component_review, schematic_indicator as indicator
    if not all(isinstance(v,str) and re.fullmatch(indicator._MARKING + r' 1%', v) for v in (old, new)):
        return False
    a, b = (component_review._ohms(v[:-3]) for v in (old, new))
    return bool(a and b and a != b and len(new) <= len(old))


def _paired_value_matches(raw, observations, reading, layouts):
    """After replacing only this one literal, every saved and live assignment must agree."""
    from .pcb_label_action import passive_value_candidate
    for layout in layouts:
        projected = passive_value_candidate(sx.dump(layout).encode(), reading)
        bom, notes = check_flagged_layout(sx.parse(projected.decode()), raw, observations)
        if set(bom) != set(observations) or any(notes.values()):
            return False
    return True


def qualify_passive_value(reading, board, observations, source, board_name, *, sheet_model=None):
    """Extend only a stock comparison with complete evidence. Uncertainty leaves its original reading."""
    old, new = reading['pcb'], reading['schematic']
    if (reading.get('schema') != 'copperpath.pad-schematic/1' or old['value'] == new['value']
            or len(new['value']) > len(old['value'])
            or {k:v for k,v in old.items() if k != 'value'} != {k:v for k,v in new.items() if k != 'value'}):
        return
    footprint = new['footprint']
    if not isinstance(footprint, str):
        return
    annotated = one_percent_pair(old['value'], new['value'])
    if ((annotated or footprint != 'Resistor_SMD:R_0603_1608Metric')
            and any(reading.get(key) != 0 for key in ('errors','warnings','exclusions'))):
        return
    if annotated or footprint not in ('Resistor_SMD:R_0603_1608Metric','Capacitor_SMD:C_0603_1608Metric'):
        disabled = reading.get('disabled_erc')
        if (not isinstance(disabled, list) or not all(isinstance(k, str) for k in disabled)
                or {'lib_symbol_issues', 'lib_symbol_mismatch'}.intersection(disabled)):
            return
    if footprint in CAPACITOR_BODIES:
        library = 'Device:C'
        if not capacitor_markings(old['value'], new['value']):
            return
    elif footprint in RESISTOR_BODIES:
        library = 'Device:R'
        mark = r'[0-9]{1,8}(?:[RrKkM][0-9]{0,5}|\.[0-9]{1,5}[RrKkM]?)?'
        if not annotated and not all(re.fullmatch(mark, value) for value in (old['value'],new['value'])):
            return
    else:
        return
    if not re.fullmatch(library[-1] + r'[1-9][0-9]{0,5}', reading['reference']):
        return
    try:
        sheet = Path(board_name).with_suffix('.kicad_sch')
        if reading['sheet'] != sheet.name or 'sym-lib-table' in source or 'fp-lib-table' in source:
            return
        raw = source[sheet.name]
        if has_power_flags(raw) and not annotated:
            return
        models = sheet_model if sheet_model is not None else layout_parts(raw, sheet)[1]
        model = models[reading['reference']]
        if (model['lib_id'] != library or model['alias'] or model['ids'] or set(model['units']) != {1}
                or model['definition']['units'] != {1:{'1','2'}} or model['footprint'] != new['footprint']
                or '/' + model['units'][1]['uuid'] != reading['symbol_path']):
            return
        from . import schematic_indicator as indicator
        sheet_tree = sx.parse(raw.decode())
        if sx.children(sheet_tree, 'variant') or sx.children(sheet_tree, 'variants'):
            return
        if sx.children(sheet_tree, 'text_box') and 'Effective tolerance' in observations[reading['reference']]['fields']:
            return
        placed, definitions, _ = indicator.members(sheet_tree, inspect_junctions=True)
        # The pinned native parser turns "~" into the empty pin name only before 20250318.
        unnamed = ('""','"~"') if single(sheet_tree, 'version') == '20250114' else ('""',)
        symbol = placed[model['units'][1]['uuid']]
        props = fields._properties(symbol)
        if (single(symbol, 'lib_id') != library or model['units'][1]['uuid'] == NIL_UUID or single(sheet_tree,'uuid') == NIL_UUID
                or props.get('Value') != new['value'] or props.get('Reference') != reading['reference']
                or props.get('Footprint') != new['footprint']
                or any(single(pin, 'uuid') == NIL_UUID for pin in sx.children(symbol, 'pin'))
                or not all(pin[1:3] == ['passive','line'] and sx.one(pin, 'name')[1] in unnamed
                           and not sx.children(pin, 'alternate')
                           for unit in sx.children(definitions[library], 'symbol') for pin in sx.children(unit, 'pin'))):
            return
        observed = observations[reading['reference']]
        if set(observed['pads']) != {'1','2'}:
            return
        original = sx.parse(source[Path(board_name).name].decode())
        if not _within_sheet_limits(reading, observations, models, placed, definitions,
                                    symbol, props, (original, board), library):
            return
        # Independently rebind the original saved link; an unrelated title edit is allowed.
        original_read = compare_selected_pad(original, observations, reading['pad_id'], old['net'])
        if any(original_read[k] != reading[k] for k in original_read):
            return
        witness = _passive_board_witness(board, reading, observed, library)
        if witness is not None and witness == _passive_board_witness(original, reading, observed, library):
            if annotated:
                proposed = dict(reading, schema='copperpath.pad-schematic/2', value_correction=witness[0])
                if ('Effective tolerance' in props or not _paired_value_matches(
                        raw, observations, proposed, (original, board))):
                    return
            reading.update(schema='copperpath.pad-schematic/2', value_correction=witness[0])
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, ArithmeticError):
        # This optional structural witness has no effect on a successfully authenticated pad reading.
        return


def census(board, parts, *, routing_locators=frozenset()):
    # Only the router passes identities, after capturing and comparing
    # the actual hole geometry. Ordinary footprint transfer stays strict.
    remaining = set(routing_locators)
    rows = {kind: [] for kind in (*CATEGORIES, 'retained_labels')}
    existing = {}
    expected_paths = {part['path']: ref for ref, part in parts.items()}
    for fp in sx.children(board, 'footprint'):
        props = fields._properties(fp)
        ref = props.get('Reference')
        if not ref or ref in existing:
            raise ValueError('Two PCB footprints have the same reference or a reference is missing.')
        existing[ref] = fp
        if ref not in parts:
            rows['removals'].append(ref)
            continue
        p = parts[ref]
        if sx.unquote(fp[1]) != p['library']:
            rows['substitutions'].append(f"{ref}: {sx.unquote(fp[1])} → {p['library']}")
        for key, val in {'Value': p['value'], **p['fields']}.items():
            old = props.get(key)
            if old != val:
                rows['properties'].append(f"{ref} {key}: {old!r} → {val!r}")
        for key in sorted(props.keys()-p['fields'].keys()-{'Reference','Value','ki_fp_filters'}):
            rows['retained_labels'].append(f"{ref} PCB-only field {key}: {props[key]!r}")
        # A link repair leaves board-only information intact. Explicitly disclose
        # legacy display labels. The electrical type, pad number and net must agree.
        ids = set()
        for pad in sx.children(fp, 'pad'):
            pin = sx.unquote(pad[1])
            if remaining and pad[1:3] == ['""', 'np_thru_hole'] and single(pad,'uuid') in remaining:
                if any(sx.children(pad, key) for key in ('net','pinfunction','pintype')):
                    raise ValueError(f'Check the unexpected electrical assignment on a mechanical hole in {ref}.')
                remaining.remove(single(pad,'uuid'))
                continue
            if pin in ids:
                raise ValueError(f'{ref} has multiple pads numbered {pin}. Review those terminals in KiCad.')
            ids.add(pin)
            assignment = sx.one(pad, 'net')
            net = sx.unquote(assignment[-1]) if assignment else ''
            want = p['pads'].get(pin, {}).get('net')
            if want is not None:
                native=p['pads'][pin]
                if single(pad,'pintype')!=native['type']:
                    rows['properties'].append(f"{ref} pad {pin} electrical type: {single(pad,'pintype')} → {native['type']}")
                if single(pad,'pinfunction')!=native['function']:
                    rows['retained_labels'].append(f"{ref} pad {pin} label {single(pad,'pinfunction')!r}; current exporter {native['function']!r}")
            if net != want:
                rows['net_changes'].append(f'{ref} pin {pin}: PCB {net or "(unassigned)"} → schematic {want or "(absent)"}')
        for pin in sorted(p['pads'].keys()-ids):
            rows['net_changes'].append(f'{ref} pin {pin}: PCB pad missing')
        path = single(fp, 'path')
        if path != p['path']:
            if path in expected_paths:
                rows['properties'].append(f'{ref}: existing link belongs to {expected_paths[path]}')
            rows['associations'].append(dict(reference=ref, uuid=single(fp,'uuid'), before=path, path=p['path']))
    if remaining:
        raise ValueError('Check which component owns each mechanical hole before routing.')
    rows['additions'] = sorted(parts.keys()-existing.keys())
    return rows, existing


def summary(rows):
    titles = ('Add footprints', 'Repair symbol links', 'Substitute footprints', 'Change properties', 'Change pad nets', 'Remove footprints')
    lines = []
    for kind, title in zip(CATEGORIES,titles):
        values = [f"{x['reference']}: {x['before'] or '(missing)'} → {x['path']}" if isinstance(x,dict) else x for x in rows[kind]]
        lines.append(f"{title} ({len(values)})" + ('\n  ' + '\n  '.join(values) if values else ''))
    if rows.get('retained_labels'):
        lines.append('Retained board fields and pad labels\n  '+'\n  '.join(rows['retained_labels']))
    return '\n'.join(lines)


def _layout_edges(board):
    shapes = [v for v in board[1:] if isinstance(v, list) and v and v[0] in ('gr_line','gr_rect','gr_arc')]
    if any(single(v, 'layer') != 'Edge.Cuts' for v in shapes):
        raise ValueError('Use a perimeter without arcs or line drawings on other layers for this placement.')
    return shapes


def _check_layout_shapes(board):
    for kind, description in (('group','grouped objects'), ('generated','generated objects'),
                              ('arc','curved tracks'), ('gr_poly','polygons'),
                              ('gr_circle','circles'), ('gr_curve','curves')):
        items = sx.children(board, kind)
        if items:
            layer = single(items[0],'layer')
            location = f' on {layer}' if layer and layer.isprintable() and len(layer) <= 32 else ''
            raise ValueError(f'Auto-place cannot yet preserve {description}{location} in this layout. '
                             'Keep the existing design and use Update PCB from Schematic in KiCad.')


def _addition_bounds(board):
    from . import footprint_placement as place, pcb_multi_route as multi
    if '${KICAD9_3DMODEL_DIR}' in sx.dump(board):
        raise ValueError('The project uses legacy 3D references. Update PCB from Schematic in KiCad '
                         'to keep the existing model paths safe when adding parts.')
    _check_layout_shapes(board)
    if single(board, 'version') != '20260206' or sx.children(board,'net'):
        raise ValueError('Adding parts needs the current KiCad 10 board format with named nets.')
    tracks = sx.children(board,'segment')
    vias = sx.children(board,'via')
    if tracks or vias:
        layers = place._protected_layers(board)
        if len(tracks) + len(vias) > place.MAX_COPPER:
            raise ValueError('Adding parts supports up to 256 straight tracks and through vias combined.')
        multi._check_retained_items(board, layers, tracks, vias)
        for item in tracks + vias:
            place._copper(item, {}, layers)
    return list(place._bounds(multi._straight_outline(_layout_edges(board), 0, corner_board=board).outer))


def placement_input(board, refs):
    """Form hints only. All assignments and dimensions are checked anew on the capture."""
    objects, placed = _board_by_ref(board)
    if not objects:
        return dict(mode='prepare', pins=refs)
    if (len(objects) == len(placed) and placed.keys() < refs.keys() and len(refs) <= 16
            and len(refs) - len(placed) <= 8):
        try:
            outline = _addition_bounds(board)
        except ValueError:
            # Keep the normal comparison available so the worker can explain
            # the unsupported feature with the actual schematic in hand.
            return dict(mode='available', pins=refs)
        return dict(mode='extend', pins=refs, kept=sorted(placed), outline=outline)
    return dict(mode='available', pins=refs)


def admissible(rows, existing, *, board=None, parts=None):
    if any(rows[k] for k in ('substitutions','properties','net_changes','removals')):
        raise ValueError('Review the differences between the schematic and board in KiCad before transferring.\n'+summary(rows))
    old=[a['reference'] for a in rows['associations'] if a['before']]
    if old:
        raise ValueError('A footprint already names a different schematic symbol: '+', '.join(old)+'. Review that link explicitly in KiCad.\n'+summary(rows))
    if rows['additions'] and existing:
        if (board is None or parts is None or rows['associations'] or len(parts) > 16
                or len(rows['additions']) > 8):
            raise ValueError('Add up to eight new parts on a linked board with up to sixteen total. '
                             'Resolve any missing symbol links in KiCad first.\n'+summary(rows))
        _addition_bounds(board)
        original = {pin['net'] for ref in existing for pin in parts[ref]['pads'].values()}
        for item in sx.children(board, 'segment') + sx.children(board, 'via'):
            if single(item, 'net') not in original:
                label = 'track' if item[0] == 'segment' else 'via'
                raise ValueError(f'A {label} has no matching net on the linked pads. Check the PCB nets in KiCad '
                                 'before adding parts. All existing copper stays in place.')
        from . import footprint_placement
        if any(not parts[ref]['pads'] for ref in rows['additions']):
            raise ValueError('Check the pin assignments. Every added part needs connected pads.')
        return footprint_placement.extension_nets(existing, (
            (ref, pin['net']) for ref, part in parts.items() for pin in part['pads'].values()))
    if not rows['additions'] and not rows['associations']:
        raise ValueError('The footprints, pad connections and symbol links already agree. Select a pad to review its routing.')
    return []


def _new_connections(names, parts):
    """Show the exact endpoints, including multi-pad nets, before applying the layout."""
    pins = {name: [] for name in names}
    for ref, part in sorted(parts.items()):
        for pin, assignment in sorted(part['pads'].items()):
            if assignment['net'] in pins:
                pins[assignment['net']].append(f'{ref}.{pin}')
    return '\n'.join(f'  {name} · {", ".join(ends)}' for name, ends in pins.items())


def _named_pad_tree(tree, part):
    tree = sx.clone(tree)
    pads = sx.children(tree,'pad')
    numbers = [sx.unquote(pad[1]) for pad in pads]
    if Counter(numbers) != Counter(list(part['pads'])) or any(len(p)<4 or p[2] not in ('smd','thru_hole') for p in pads):
        raise ValueError('The assigned stock footprint does not have exactly one ordinary copper pad for every schematic pin.')
    for pad, number in zip(pads,numbers):
        if sx.one(pad, 'net') is not None:
            raise ValueError('A library pad unexpectedly has a net assignment.')
        pad.append(['net', json.dumps(part['pads'][number]['net'], ensure_ascii=False)])
    return tree


def library_part(part, template):
    """Preserve additional fields supplied by this exact, verified footprint."""
    library_fields = {key: value for key, value in fields._properties(template).items()
                      if key not in ('Reference', 'Value', 'ki_fp_filters')}
    return dict(part, fields={**library_fields, **part['fields']})


def association_candidate(board, rows):
    after = sx.clone(board)
    _, objects = _board_by_ref(after)
    for entry in rows['associations']:
        fp = objects[entry['reference']]
        path = sx.one(fp, 'path')
        replacement = ['path', json.dumps(entry['path'])]
        if path is None:
            fp.append(replacement)
        else:
            path[:] = replacement
    return after


def _board_by_ref(board):
    objects = sx.children(board,'footprint')
    return objects, {fields._properties(fp)['Reference']:fp for fp in objects}


def _retained_part(fp):
    """Compare complete records without changing the captured or registered PCB."""
    if single(fp, 'layer') != 'B.Cu':
        return fp
    # KiCad 10 writes flipped zero coordinates as 0 and reorders silk lines.
    # Only compare these equivalent representations on a fixed back part.
    copy = sx.clone(fp)
    lines = []
    for row in copy[2:]:
        if isinstance(row, list) and row[0] in ('property','pad','fp_text'):
            at = sx.one(row, 'at')
            if at:
                for i in range(1,min(3,len(at))):
                    if at[i] == '-0.0':
                        at[i] = '0'
        if isinstance(row, list) and row[0] == 'fp_line' and single(row, 'layer') == 'B.SilkS':
            lines.append(sx.dump(row))
            row[:] = ['fp_line']
    return copy, Counter(lines)


def _existing_positions(saved, board, existing):
    """Keep both the registered board and its live footprint anchors in scope."""
    from . import pcb_route_worker as route
    if saved is None:
        raise ValueError('Reopen the saved board before adding parts.')
    original = route.pcb._tree(saved)
    objects, old = _board_by_ref(original)
    _addition_bounds(original)
    # Bounds and pad centres alone miss removed cutouts, changed drill
    # geometry and unlocked fields. Compare whole registered objects.
    def edges(tree):
        # KiCad sorts drawings when saving. Preserve multiplicity and every
        # field (including identity) independently of that storage order.
        return Counter(map(sx.dump, _layout_edges(tree)))
    if (len(old) != len(objects) or old.keys() != existing.keys() or edges(original) != edges(board)
            or any(_retained_part(old[k]) != _retained_part(existing[k]) for k in old)):
        raise ValueError('The existing parts, pads or edges differ from the saved board. '
                         'Review those changes and reopen a saved copy first.')
    def tracks(tree):
        return Counter(map(sx.dump, sx.children(tree,'segment') + sx.children(tree,'via')))
    if (tracks(original) != tracks(board) or sx.one(original,'layers') != sx.one(board,'layers')
            or sx.one(sx.one(original,'setup',[]),'stackup') != sx.one(sx.one(board,'setup',[]),'stackup')):
        raise ValueError('Tracks, through vias or layer settings have changed. Review and save those changes before adding parts.')
    return {ref:{sx.unquote(p[1]):list(route._pad_position(fp,p,both_faces=True)) for p in sx.children(fp,'pad')}
            for ref,fp in existing.items()}


def stock_instances(folder, cli, parts, poses, libraries, current):
    """Load private copies of the verified .kicad_mod payloads using the stock offline reader."""
    from autorouter import runner
    from experiments.native_editor_v1.validation_sandbox import with_read_denials
    folder.mkdir(mode=0o700)
    inputs, config = folder/'inputs',folder/'config'
    inputs.mkdir(mode=0o700)
    config.mkdir(mode=0o700)
    (config/'10.0').mkdir(mode=0o700)
    python = cli.parents[1]/'Frameworks/Python.framework/Versions/3.9/bin/python3.9'
    # The validator is the signed, unmodified copy in the installed edition.
    swig = python.parents[1]/'lib/python3.9/site-packages'
    pins = {p:provenance.file_digest(p,128*1024**2)[0] for p in (python,swig/'_pcbnew.so',swig/'pcbnew.py')}
    if {p.name:h for p,h in pins.items()} != READER_IMAGES:
        raise ValueError(validation.TOOL_CHANGED)
    packets = {}
    for ref,part in parts.items():
        lib, name = part['library'].split(':')
        target = inputs/(lib+'.pretty')/(name+'.kicad_mod')
        if not target.parent.exists():
            target.parent.mkdir(mode=0o700)
        raw = libraries[part['library']]
        if target.exists():
            if provenance.read_bytes(target,validation.LIBRARY_LIMIT) != raw:
                raise ValueError('Two parts resolve to inconsistent footprint libraries.')
        else:
            validation._new(target,raw)
        packets[ref] = dict(**part,pose=poses[ref])
    validation._new(inputs/'instances.json', json.dumps(packets,allow_nan=False).encode())
    options, policy = with_read_denials(validation.SANDBOX)
    argv = ['/usr/bin/sandbox-exec','-D','PHASE='+str(folder),'-D','INPUT='+str(inputs),
            '-D','CONFIG='+str(config),*options,'-p',policy,str(python),'-I','-B',str(Path(__file__).with_name('library_instances.py'))]
    env = dict(HOME=str(folder),TMPDIR=str(folder),PATH='/usr/bin:/bin',LC_ALL='C',KICAD_CONFIG_HOME=str(config),
               KICAD_CACHE_HOME=str(folder/'cache'),KICAD_DOCUMENTS_HOME=str(folder/'documents'))
    receipt = runner.run(argv,cwd=folder,log=folder/'library.log',timeout=12,env=env,
                         max_log_bytes=64*1024,max_group_rss_bytes=768*1024**2,max_workdir_bytes=16*1024**2)
    validation._new(folder/'reader.json',json.dumps(dict(process=receipt,images={p.name:h for p,h in pins.items()})).encode())
    if (receipt['status'] != 'success' or not receipt['cleanup_complete'] or current() is False
            or any(provenance.file_digest(p,128*1024**2)[0]!=h for p,h in pins.items())):
        raise ValueError('The stock footprint reader could not finish safely. The PCB has not changed.')
    tree = sx.parse(provenance.read_bytes(folder/'instances.kicad_pcb',512*1024).decode())
    expected = {ref: library_part(part, sx.parse(libraries[part['library']].decode()))
                for ref, part in parts.items()}
    differences, objects = census(tree,expected)
    if any(differences[k] for k in CATEGORIES) or differences['retained_labels'] or len(objects)!=len(parts):
        raise ValueError('The stock footprint instances do not match every reviewed schematic field, pin and net.')
    return objects


def _pad_measurement(constraint, pads):
    """Centre-to-centre distance in board units. Only squared integers decide compliance."""
    from . import pcb_route_worker as route
    a, b = constraint['a'], constraint['b']
    try:
        x, y = pads[a[0]][a[1]]
        u, v = pads[b[0]][b[1]]
    except KeyError as error:
        raise ValueError('A pad needed for a distance limit is missing in the proposed PCB.') from error
    squared = (x-u)**2 + (y-v)**2
    limit = constraint['max_nm']
    # Report to the nearest board unit. Binary float rounded two half-micron
    # ties in opposite directions. A rounded length never decides acceptance.
    mm, nm = divmod((isqrt(4 * squared) + 1) // 2, 1_000_000)
    rounded = f'{mm}.' + f'{nm:06d}'.rstrip('0').ljust(3, '0')
    return squared, f"{'.'.join(a)} to {'.'.join(b)} · {rounded} mm apart (limit {route._mm(limit)} mm)"


def _measured_limits(constraints, planned, pads):
    """Report requested limits only after measuring the stock footprint instances."""
    if len(planned) != len(constraints):
        raise ValueError('The placement result does not include every requested pad distance.')
    lines = []
    for constraint, expected in zip(constraints, planned, strict=True):
        squared, label = _pad_measurement(constraint, pads)
        if squared != expected or squared > constraint['max_nm']**2:
            a, b = constraint['a'], constraint['b']
            raise ValueError(f"Review {'.'.join(a)} and {'.'.join(b)}. The measured pad distance differs from the plan or exceeds the limit.")
        lines.append(label)
    return lines


def _reference_box(field, pose):
    """Estimate space for centered, stock front lettering, in board coordinates."""
    from . import footprint_placement as place, pcb_label_action as labels
    effects = sx.one(field, 'effects', [])
    font = sx.one(effects, 'font', [])
    size = sx.one(font, 'size', [])
    text = sx.unquote(field[2])
    if (not text.isascii() or not text.strip() or len(size) != 3
            or any(v[0] not in ('size', 'thickness') for v in font[1:])):
        return None
    try:
        x, y, angle = place._point(field, 'at', angle=True)
        w, h = (labels._units(v) for v in size[1:])
        pen = labels._units(single(font, 'thickness', '0'))
    except ValueError:
        # Optional spacing requires cardinal, measurable stock fields. Leave
        # anything else in the library position for normal native review.
        return None
    if min(w, h, pen) <= 0:
        return None
    # Size the search in font units, never resize the actual lettering.
    rx, ry = (len(text)*w + pen + 1)//2, h
    # KiCad stores the field's centre relative to the package, but its
    # angle on the board. Do all obstruction checks in board space.
    if angle % 180:
        rx, ry = ry, rx
    cx, cy = place._translated((x, y), pose)
    return cx-rx, cy-ry, cx+rx, cy+ry


def _beside_new_part(fp, field, pose, material, occupied, envelopes, silk_rule):
    """Estimate space for a new reference. Only KiCad can clear the warning."""
    from . import footprint_placement as place, pcb_label_action as labels
    text = sx.unquote(field[2])
    if text not in envelopes or type(silk_rule) not in (int, float):
        return None
    try:
        clearance = labels._units(str(silk_rule))
        box = _reference_box(field, pose)
        if clearance < 0 or not box:
            return None
        x, y, _ = place._point(field, 'at', angle=True)
        others = [b for ref, b in envelopes.items() if ref != text]
        dx, dy = labels._fit_beside_part(fp, field, box, material, clearance,
                                           occupied=others + occupied, envelope=envelopes[text], rotation=pose[2])
    except native_action.SelectionRefusal:
        return None
    occupied.append((box[0]+dx, box[1]+dy, box[2]+dx, box[3]+dy))
    u, v = place._rotate((dx, dy), -pose[2])
    return x+u, y+v


def _movable_reference(fp, field):
    from . import footprint_placement as place
    effects = sx.one(field, 'effects', [])
    return (single(fp, 'layer') == 'F.Cu' and single(field, 'layer') == 'F.SilkS'
            and not any(place._locked(obj) for obj in (field, fp)) and not sx.children(fp, 'group')
            and all('hide' not in obj and sx.one(obj, 'hide') in (None, ['hide', 'no']) for obj in (field, effects))
            and not sx.children(effects, 'justify') and not sx.children(sx.one(effects, 'font', []), 'face')
            and sx.unquote(field[2]).isalnum())


def _new_rectangle(board, additions):
    parts = sx.children(board, 'footprint')
    edges = _layout_edges(board)
    return (len(edges) == 1 and edges[0][0] == 'gr_rect' and not sx.children(board, 'group')
            and len(parts) == len(additions)
            and {single(fp, 'uuid') for fp in parts} == {item['uuid'] for item in additions})


def _first_references(board, additions, placement, silk_rule):
    """Fit new references that cover a neighbour's pad or package envelope.

    This geometric estimate is only for the initial proposal. No finding is
    invented or removed. All proposed lettering still goes through KiCad.
    """
    from . import footprint_placement as place, pcb_route_worker as route, pcb_multi_route
    parts = sx.children(board, 'footprint')
    edges = _layout_edges(board)
    if not _new_rectangle(board, additions) or any(sx.children(board, k) for k in ('segment', 'arc', 'via')):
        return []
    pads = placement['pads_nm']
    fields, boxes = {}, {}
    for fp in parts:
        refs = [f for f in sx.children(fp, 'property') if f[1] == '"Reference"']
        if len(refs) != 1 or not _movable_reference(fp, refs[0]):
            return []
        field, = refs
        ref = sx.unquote(field[2])
        pose = place._point(fp, 'at', angle=True)
        box = _reference_box(field, pose)
        if not box or ref in fields or ref not in pads:
            return []
        fields[ref] = fp, field, pose
        boxes[ref] = box
    envelopes = placement['envelopes_nm']
    direct, crowded = [], []
    for ref, box in boxes.items():
        left, top, right, bottom = box
        if any(left <= x <= right and top <= y <= bottom
               for other, pins in pads.items() if other != ref for x, y in pins.values()):
            direct.append(ref)
        elif any(other != ref and not place._separated(box, body, 0) for other, body in envelopes.items()):
            # Ink can run into the edge of a neighbour without covering its
            # pad centre. Mere contact of estimated bounds is not a reason to move.
            crowded.append(ref)
    material = None
    changes = []
    # Give the original pad conflicts first choice. Never displace a field twice.
    for ref in direct + sorted(crowded):
        fp, field, pose = fields[ref]
        if material is None:
            material = pcb_multi_route._straight_outline(edges, 0, corner_board=board)
        occupied = [box for key, box in boxes.items() if key != ref]
        target = _beside_new_part(fp, field, pose, material, occupied, envelopes, silk_rule)
        if target is not None:
            boxes[ref] = occupied[-1]
            sx.one(field,'at')[1:3] = [route._mm(n) for n in target]
            x, y = place._translated(target, pose)
            changes.append(f'{ref} at ({route._mm(x)}, {route._mm(y)}) mm')
    return changes


def _value_position(ref, box, outline, envelopes, silk, occupied, gap):
    from . import footprint_placement as place

    def centre(rect):
        return tuple((rect[i]+rect[i+2])//2 for i in range(2))

    def distance(p, q):
        return sum((a-b)**2 for a,b in zip(p,q))

    body = envelopes[ref]
    bounds = place._bounds([body[:2], body[2:], silk[:2], silk[2:]])
    start = centre(box)
    choices = []

    def consider(axis, shift):
        proposal = tuple(n + shift[i%2] for i,n in enumerate(box))
        target = centre(proposal)
        span = distance(target, centre(body))
        if (distance(target, start) > (10*place.NM)**2 or not place._contains(outline, proposal, gap)
                or any(distance(target, centre(b)) <= span for k,b in envelopes.items() if k != ref)):
            return []
        blocked = [b for b in occupied if not place._separated(proposal, b, gap)]
        if not blocked:
            choices.append((box[axis+2]-box[axis], span, distance(target, start), target, proposal))
        return blocked

    blocked_sides = []
    # Prefer lettering parallel to the side of its owner. Try the centre
    # and both ends, clamped along the side at the board edge.
    for axis in (0, 1):
        cross = 1-axis
        for near, far, sign in ((0,2,-1), (2,0,1)):
            for at in (centre(body)[cross], body[cross], body[cross+2]):
                shift = [0,0]
                shift[axis] = bounds[axis+near] - box[axis+far] + sign*gap
                shift[cross] = min(outline[cross+2]-gap-box[cross+2],
                                   max(outline[cross]+gap-box[cross], at-start[cross]))
                blocked = consider(axis, shift)
                if blocked:
                    blocked_sides.append((axis, near, far, sign, shift, blocked))
    if not choices:
        # Only when every adjacent position failed, move just beyond the
        # obstructing edges. Each step clears at least one obstacle for
        # good along this ray. Keep the original travel and ownership tests.
        for axis, near, far, sign, shift, blocked in blocked_sides:
            for _ in range(len(occupied)):
                edge = (max if sign > 0 else min)(b[axis+near] for b in blocked)
                shift[axis] = edge - box[axis+far] + sign*gap
                blocked = consider(axis, shift)
                if not blocked:
                    break
    return min(choices)[-2:] if choices else None


def _first_values(board, additions, placement, outline):
    """Fit new F.Fab values near their owners. Never edit an inherited field.

    Estimated text boxes guide the proposal. The printed references are
    separate obstacles because both layers are visible in the normal editor.
    """
    from . import footprint_placement as place, pcb_route_worker as route
    if not _new_rectangle(board, additions) or sx.children(board, 'segment') or sx.children(board, 'via'):
        return [], []
    envelopes = placement['envelopes_nm']
    fields, boxes, references = {}, {}, {}
    for fp in sx.children(board, 'footprint'):
        props = sx.children(fp, 'property')
        refs = [p for p in props if p[1] == '"Reference"']
        values = [p for p in props if p[1] == '"Value"']
        if len(refs) != 1 or len(values) != 1 or not _movable_reference(fp, refs[0]):
            return [], []
        ref, field = sx.unquote(refs[0][2]), values[0]
        if (ref in fields or ref not in envelopes or single(field, 'layer') != 'F.Fab'
                or place._locked(field) or not re.fullmatch(r'[A-Za-z0-9 .%+/_-]{1,32}', sx.unquote(field[2]))
                or any('hide' in obj or sx.one(obj, 'hide') not in (None, ['hide', 'no'])
                       for obj in (field, sx.one(field, 'effects', [])))
                or sx.children(sx.one(field, 'effects', []), 'justify')):
            return [], []
        pose = place._point(fp, 'at', angle=True)
        references[ref] = _reference_box(refs[0], pose)
        boxes[ref] = _reference_box(field, pose)
        if not boxes[ref] or not references[ref]:
            return [], []
        fields[ref] = field, pose

    gap = 200_000
    def obstacles(ref):
        occupied = list(references.values()) + [b for k,b in boxes.items() if k != ref]
        return occupied + [b for k,b in envelopes.items() if k != ref]

    # One refinement lets an earlier label use space another freed. Always
    # bound travel from the library position, independent of random UUIDs.
    original = boxes.copy()
    affected = sorted(ref for ref, box in boxes.items() if not place._contains(outline, box, gap)
                      or any(not place._separated(box, b, gap) for b in obstacles(ref)))
    positions = {}
    for _ in range(2):
        for ref in affected:
            target_box = _value_position(ref, original[ref], outline, envelopes,
                                         references[ref], obstacles(ref), gap)
            if target_box is not None:
                positions[ref], boxes[ref] = target_box
    moved = []
    for ref, target in sorted(positions.items()):
        field, pose = fields[ref]
        relative = place._rotate((target[0]-pose[0],target[1]-pose[1]), -pose[2])
        sx.one(field, 'at')[1:3] = [route._mm(n) for n in relative]
        moved.append(f'{ref} at ({route._mm(target[0])}, {route._mm(target[1])}) mm')
    return moved, [ref for ref in affected if ref not in positions]


def _legend_alternative(board, additions, report, *, envelopes=None, silk_rule=None):
    """One checked alternative for newly added references with identified conflicts."""
    from . import footprint_placement as place, pcb_route_worker as route
    if not additions or not report['warnings'] or report['font_diagnostics']:
        return None
    proposed = sx.clone(board)
    parts = sx.children(proposed, 'footprint')
    # Never use the first-board policy to rearrange existing user labels.
    if (len(parts) != len(additions) or sx.children(board, 'group')
            or {single(fp, 'uuid') for fp in parts} != {a['uuid'] for a in additions}):
        return None
    pads = {single(pad, 'uuid') for fp in parts for pad in sx.children(fp, 'pad')}
    references = {single(f, 'uuid') for fp in parts for f in sx.children(fp, 'property')
                  if f[1] == '"Reference"' and single(f, 'layer') == 'F.SilkS'} - {''}
    offsets, resolved = [], []
    edges = _layout_edges(board)
    targets = {'silk_over_copper': pads,
               'silk_edge_clearance': {single(v, 'uuid') for v in edges},
               'silk_overlap': {single(v, 'uuid') for part in parts for v in sx.children(part, 'fp_line')
                                if single(v, 'layer') == 'F.SilkS'}}
    occupied = []
    material = None
    for fp in parts:
        fields = [f for f in sx.children(fp, 'property') if f[1] == '"Reference"']
        if len(fields) != 1:
            continue
        field, = fields
        uid = single(field, 'uuid')
        # Two newly placed labels can collide. Move one of them first,
        # count the conflict once, then require its actual disappearance.
        issues = [row for row in report['violations'] if row not in resolved
                  and any(i['uuid'] == uid for i in row['items'])]
        def known_peer(row):
            peers = [i['uuid'] for i in row['items'] if i['uuid'] != uid]
            return len(peers) == 1 and (peers[0] in targets[row['type']]
                    or row['type'] == 'silk_overlap' and peers[0] in references)
        if not issues or any(row['type'] not in targets or row['severity'] != 'warning'
                             or row.get('excluded') or len(row['items']) != 2
                             or not known_peer(row) for row in issues):
            continue
        if not _movable_reference(fp, field):
            continue
        x, y, _ = place._point(field, 'at', angle=True)
        if not 0 < x*x + y*y <= (5 * place.NM)**2:
            continue
        pose = place._point(fp, 'at', angle=True)
        target = (-x, -y)
        if any(row['type'] != 'silk_over_copper' for row in issues):
            if not edges or not envelopes:
                continue
            if material is None:
                from .pcb_multi_route import _straight_outline
                material = _straight_outline(edges, 0, corner_board=board)
            target = _beside_new_part(fp, field, pose, material, occupied, envelopes, silk_rule)
            if target is None:
                continue
        new = place._translated(target, pose)
        sx.one(field, 'at')[1:3] = [route._mm(n) for n in target]
        offsets.append(f'{sx.unquote(field[2])} at ({route._mm(new[0])}, {route._mm(new[1])}) mm')
        resolved.extend(issues)
    if not offsets:
        return None
    return (sx.dump(proposed)+'\n').encode(), offsets, resolved


def _legend_improved(first, second, resolved):
    """Only exact removal of the targeted warnings counts as an improvement."""
    # A fresh, standalone DRC of the adjusted layout. Keep the original
    # blank-board proof: KiCad creates a new transient PCB id at every load.
    for key, value in first.items():
        if key == 'shipped_libraries_sha256':
            # The populated board additionally resolves the stock footprints.
            if value.items() <= second[key].items():
                continue
        elif key in ('source', 'candidate') or second.get(key) == value:
            continue
        raise ValueError('The first-board source checks changed. Inspect the board again.')
    original = first['candidate']['normalized']
    rest = original['violations'].copy()
    for row in resolved:
        rest.remove(row)
    expected = dict(original, violations=rest, warnings=original['warnings'] - len(resolved))
    return bool(resolved) and second['source']['normalized'] == expected


def _first_layout_areas(saved, board):
    from . import footprint_placement as place, pcb_multi_route as routing
    # A present, removed or edited saved area must never silently change
    # the first layout. Treat B.Cu exclusions conservatively for through pins.
    areas = sx.children(board, 'zone')
    if saved is not None:
        original = routing.route.pcb._tree(saved)
        routing._keep_original_areas(original, board)
    elif areas or sx.children(board, 'gr_arc'):
        raise ValueError('Save the board with its rule areas and rounded corners before requesting a layout.')
    via_areas = place._via_only_areas(board)
    if via_areas and routing._verified_stack(original, {'20260206'}) != routing._verified_stack(board, {'20260206'}):
        raise ValueError('The enabled copper layers changed. Review the via-only areas in KiCad and save first.')
    if areas and not via_areas:
        routing._track_areas(board, None)
    for area in areas:
        if single(area, 'uuid') in via_areas:
            continue
        policy = sx.one(area, 'keepout')
        if any(sx.one(policy, field) != [field, 'not_allowed'] for field in ('tracks', 'pads', 'footprints')):
            raise ValueError('Auto-place supports via-only areas or areas excluding tracks, pads and footprints '
                             'together. Keep these rules and place the parts in KiCad.')
    return len(areas) - len(via_areas)


def _stock_assignments(support, additions, library_pins, libraries, *, budget=None):
    """Resolve each stock file once. Compare each symbol's own pin set, even for shared packages."""
    table, resolve = validation.shipped_library_resolver(support, 'fp-lib-table')
    library_pins[support/'template/fp-lib-table'] = validation._digest(table)
    for ref, part in additions.items():
        key = part['library']
        if key not in libraries:
            try:
                _, path = resolve(key)
            except validation.UnresolvedStockFootprint as error:
                raise validation.UnresolvedStockFootprint(error.identifier, [ref]) from error
            limit = validation.LIBRARY_LIMIT if budget is None else min(validation.LIBRARY_LIMIT, budget)
            if limit <= 0:
                raise ValueError('Stock footprint read budget exhausted.')
            raw = provenance.read_bytes(path, limit)
            if budget is not None:
                budget -= len(raw)
            library_pins[path] = validation._digest(raw)
            libraries[key] = raw
        yield ref, part, sx.parse(libraries[key].decode())


def _layout_templates(support, additions, library_pins):
    libraries, templates = {}, {}
    for ref, part, template in _stock_assignments(support, additions, library_pins, libraries):
        try:
            templates[ref] = _named_pad_tree(template, part)
        except ValueError as error:
            raise native_action.SelectionRefusal(
                f'{ref} has {len(part["pads"])} schematic pins, {len(sx.children(template, "pad"))} footprint pads. '
                'Check the footprint in Schematic Editor. Each pin needs one matching copper pad.') from error
    return libraries, templates


def stock_pad_review(parts, support, evidence_pins):
    """A stock package check for the open drawing, without creating a PCB or choosing a substitute."""
    from . import footprint_placement as place
    if (not 1 <= len(parts) <= place.MAX_FIRST_LAYOUT
            or any(not p['pads'] or p.get('read_units') or not p['library'] for p in parts.values())
            or sum(len(p['pads']) for p in parts.values()) > place.FIRST_PAD_BUDGET):
        return None
    pins = {}
    try:
        for ref, part, template in _stock_assignments(support, parts, pins, {}, budget=validation.LIBRARY_SET_LIMIT):
            pads = sx.children(template, 'pad')
            numbers = [sx.unquote(pad[1]) for pad in pads]
            # Mechanical holes, exposed pads with repeated numbers and net ties
            # require different evidence. Never present them as a wrong part.
            if (not numbers or len(set(numbers)) != len(numbers) or sx.children(template, 'net_tie_pad_groups')
                    or any(not re.fullmatch('[A-Za-z0-9_+-]{1,16}', number) for number in numbers)
                    or any(p[2] not in ('smd','thru_hole') or sx.one(p,'net') is not None for p in pads)):
                return None
            expected = set(part['pads'])
            missing = sorted(expected.difference(numbers))
            extra = sorted(set(numbers) - expected)
            if missing or extra:
                def tags(label, values):
                    return label + ' ' + ', '.join(values[:4]) + (' …' if len(values) > 4 else '')
                evidence = []
                if missing:
                    evidence.append(tags('no pad for pin', missing))
                if extra:
                    evidence.append(tags('no pin for pad', extra))
                label = part['library']
                library = label if re.fullmatch('[A-Za-z0-9_+.:()-]{1,128}', label) else 'assigned stock footprint'
                title = f'{ref} · ' + ' · '.join(evidence)
                note = (f'Copperpath · {ref} · {library}\n{title}\n'
                        'Check the part number and datasheet in Assign Footprints. A deliberate spare pad '
                        'needs separate review. Copperpath requires one copper pad for each symbol pin.')
                targets = [(ref, n) for n in (missing or sorted(expected))[:2]]
                review = title + '. Review Assign Footprints.', note, targets
                break
        else:
            review = (f'Stock pad numbers match for {len(parts)} ' + ('part.' if len(parts)==1 else 'parts.'),
                      'Copperpath compared pin numbers with the assigned KiCad stock footprints. '
                      'Check the physical package and manufacturer pinout before placement.', [])
    except (ValueError, OSError, LookupError, TypeError, RecursionError):
        # This optional hint cannot replace the verified ERC or claim any match.
        return None
    evidence_pins.update({path:(validation.LIBRARY_LIMIT, digest) for path, digest in pins.items()})
    return review


def _shared_pair(refs, assignments):
    """One exact pair on the same net. A rail with two returns is still ambiguous."""
    a, b = refs
    for ref in (a, b):
        if ref not in assignments or sum(key.upper() == ref for key in assignments) != 1:
            return {'question': f'Check the exact reference for {ref}. I need one matching component.'}
    by_net = {}
    for number, net in assignments[b].items():
        if net:
            by_net.setdefault(net, []).append(number)
    matches = (([a, number], [b, other]) for number, net in assignments[a].items()
               for other in by_net.get(net, ()))
    pairs = list(islice(matches, 2))
    if not pairs:
        return {'question': f'{a} and {b} have no shared net. Check the references or specify two numbered pads.'}
    if not all(re.fullmatch(r'[0-9]{1,9}', pad) for pair in pairs for _, pad in pair):
        return {'question': 'This pair needs named pads. Choose the exact pads in KiCad.'}
    if len(pairs) != 1:
        choices = ' or '.join('.'.join(x) + ' to ' + '.'.join(y) for x, y in pairs[:2])
        return {'question': f'Which two pads? More than one pair shares a net. Examples include {choices}.'}
    left, right = pairs[0]
    return dict(a=left, b=right)


def connected_pad_limit(request, assignments):
    pair = _shared_pair(request['refs'], assignments)
    if 'question' in pair:
        return pair
    return dict(request['task'], pad_limit=dict(pair, max_nm=request['max_nm']), revise_limit=False)


def _board_assignments(board, refs):
    """Use the open board's actual net assignments, including unsaved changes."""
    from . import pcb_route_worker as route
    codes = route._net_codes(board)
    assignments = {}
    for fp in sx.children(board, 'footprint'):
        ref = route._footprint_reference(fp)
        if not ref and sx.children(fp, 'pad'):
            raise native_action.SelectionRefusal('Resolve missing or repeated references before comparing pads.')
        if not ref or ref.upper() not in refs:
            continue
        if not ref.isascii() or ref.upper() in assignments or sx.children(fp, 'net_tie_pad_groups'):
            raise native_action.SelectionRefusal('Check repeated references or net ties in KiCad first.')
        pads = assignments[ref.upper()] = {}
        for pad in sx.children(fp, 'pad'):
            number = sx.unquote(pad[1])
            net, _ = route._net_assignment(pad, codes)
            if not number and not net:
                continue
            if not number or number in pads:
                raise native_action.SelectionRefusal('Choose two parts with unique pad numbers.')
            pads[number] = net
    return assignments


def check_connected_spacing(board, request):
    from . import signal_links
    if not request['check']:
        raise ValueError('Only an explicit question may measure a placement.')
    limit = connected_pad_limit(request, _board_assignments(board, request['refs']))
    if 'question' in limit:
        return 'clarification', limit['question'], []
    summary, facts = signal_links.check_pad_distances(board, [limit['pad_limit']])
    return 'answered', 'Open PCB · same net · pad centres\n' + summary, facts


def compare_paths(board, request, *, locations=None):
    """Resolve only omitted pad numbers. A named endpoint is never substituted."""
    from . import signal_links
    if 'question' in request:
        return 'clarification', request['question']
    refs = {ref for path in request['paths'] for ref, number in path if number is None}
    assignments = _board_assignments(board, refs) if refs else {}
    pairs = []
    for a, b in request['paths']:
        if a[1] is None:
            pair = _shared_pair((a[0], b[0]), assignments)
            if 'question' in pair:
                return 'clarification', pair['question']
        else:
            pair = dict(a=list(a), b=list(b))
        pairs.append(pair)
    try:
        return signal_links.compare_paths(board, pairs, request['max_nm'], locations=locations)
    except signal_links.EndpointQuestion as error:
        return 'clarification', str(error)


def first_layout_advice(job, files, name, captured, cli, current, evidence_pins, *, assignments=None):
    """Inspect transfer inputs only. The actual placement must check them again with the user's mechanics."""
    from . import fabrication, footprint_placement as place, pcb_route_worker as route, schematic_check_worker as sch
    board = route._standard_board(captured)
    saved = files[name]
    validation.check_captured_artwork(saved, captured)
    original = fields._tree(saved, 'saved PCB', 'kicad_pcb')
    if any(sx.children(tree, kind) for tree in (original, board) for kind in ('footprint', 'segment', 'via', 'arc')):
        raise native_action.SelectionRefusal(
            'The first layout needs an empty board. Check saved and unsaved parts and copper in KiCad.')
    sheet = Path(name).with_suffix('.kicad_sch').name
    if not files.get(sheet):
        raise native_action.SelectionRefusal('Save the matching schematic beside the board and reopen the project.')
    erc = {}
    parts = read_parts(job/'schematic', files, name, cli, current, source_erc=erc,
                       evidence_pins=evidence_pins, for_layout=True)
    counts, report = sch.describe_erc(erc, pane=True)
    result = 'Saved schematic · ' + report['summary']
    if counts['error']:
        targets = fabrication.diagnostic_power_pins(erc, counts, sheet, files[sheet])
        if targets:
            pin = targets[0]
            reason = f'Check the power source for {pin["reference"]} pin {pin["number"]}.'
        else:
            rule = next(v['type'] for page in erc['sheets'] for v in page['violations']
                        if v['severity'] == 'error' and not v.get('excluded'))
            reason = 'Check ' + rule.replace('_', ' ') + '.' if re.fullmatch('[a-z_0-9]{1,64}', rule) else ''
        return result + '\n' + reason + ' Review ERC in Schematic Editor, save and check again.', False
    if not 1 <= len(parts) <= place.MAX_FIRST_LAYOUT:
        return result + f'\nFound {len(parts)} parts. A first layout supports 1 to {place.MAX_FIRST_LAYOUT}. Check the sheet in KiCad.', False
    changes, existing = census(board, parts)
    admissible(changes, existing, board=board, parts=parts)
    _check_layout_shapes(board)
    _first_layout_areas(saved, board)
    perimeter = _layout_edges(board)
    pins = {}
    try:
        _, templates = _layout_templates(cli.parents[1]/'SharedSupport', parts, pins)
    except native_action.SelectionRefusal as problem:
        return result + '\n' + str(problem), False
    finally:
        evidence_pins.update({path:(validation.LIBRARY_LIMIT, digest) for path, digest in pins.items()})
    fixed = []
    nets = Counter()
    for ref, fp in templates.items():
        try:
            place._read_shape(fp, anchor=True)
        except ValueError:
            return result + f'\nCheck {ref} in KiCad. Its footprint geometry is outside Auto-place support.', False
        pads = parts[ref]['pads']
        if len(pads) > place.MAX_SAMPLED_PADS:
            fixed.append(ref)
        nets.update(pad['net'] for pad in pads.values())
    current()
    if sum(nets.values()) > place.FIRST_PAD_BUDGET:
        return result + f'\nThis layout exceeds the limit of {place.FIRST_PAD_BUDGET} pads. Place the parts in KiCad.', False
    if assignments is not None:
        assignments.update({ref: {n: pad['net'] for n, pad in part['pads'].items()}
                            for ref, part in parts.items()})
    physical = ' · '.join(sch._count(n, noun) for n, noun in (
        (len(parts), 'footprint'), (sum(nets.values()), 'mapped pad'), (len(nets), 'net')))
    if counts['warning'] or counts['exclusion']:
        result += '\nReview the findings in Schematic Editor.'
    if fixed:
        result += '\nSet fixed positions for ' + ', '.join(sorted(fixed)) + '.'
    if len(parts) - len(fixed) > place.MAX_MOVABLE:
        result += f'\nChoose at most {place.MAX_MOVABLE} parts to move.'
    if assignments is not None:
        return result, True
    outline = 'review the outline' if perimeter else 'set the board size'
    return (physical + '\n' + result + f'\nNext, choose Auto-place to {outline}, fixed parts and movement area. '
            'Fit and routing still need a preview.'), True


def prepare(job, files, name, captured, request, cli, current, *, saved=None):
    from experiments.native_editor_v1 import footprint_placement, pcb_route_worker as route
    from experiments.native_editor_v1 import schematic_check_worker as schematic
    from autorouter import schematic_hierarchy
    import uuid
    started = time.monotonic()
    context=request['context']
    board = route._standard_board(captured)
    before=(sx.dump(board)+'\n').encode()
    source_erc = {}
    first = not sx.children(board,'footprint')
    sheet = Path(name).with_suffix('.kicad_sch')
    flagged = first and has_power_flags(files[sheet.name])
    evidence_pins = {}
    if flagged:
        original = fields._tree(saved, 'saved PCB', 'kicad_pcb') if saved is not None else None
        if not original or any(sx.children(original, k) for k in ('footprint', 'segment', 'via', 'arc')):
            raise ValueError('Start with a new board. Check the original footprints and copper before placing.')
    parts=read_parts(job/'schematic',files,name,cli,current,source_erc=source_erc,
                     **(dict(for_layout=True, evidence_pins=evidence_pins) if flagged else {}))
    rows,existing=census(board,parts)
    extension=admissible(rows,existing,board=board,parts=parts)
    after=association_candidate(board,rows)
    delta=dict(schema=SCHEMA,source_sha256=validation._digest(captured),additions=[],
               associations=[{k:v for k,v in a.items() if k!='before'} for a in rows['associations']],
               placements=[],outline=None,nets=extension)
    placement=None
    measurements=[]
    corners_checked=[]
    choices=[]
    pick=0
    library_pins={}
    mechanics=context.get('mechanics')
    if rows['additions']:
        if not isinstance(mechanics,dict):
            raise ValueError('Set the board outline, fixed interfaces and movement region before placing footprints.')
        _check_layout_shapes(board)
        if not existing and (sx.children(board,'segment') or sx.children(board,'via')):
            raise ValueError('This board has copper without parts. Review it in KiCad before placing footprints.')
        area_count = _first_layout_areas(saved, board)
        edges = _layout_edges(board)
        if edges:
            ids = [single(row, 'uuid') for row in edges]
            if len(set(ids)) != len(edges) or any(not validation.UUID.fullmatch(uid)
                                                  or not uuid.UUID(uid).int for uid in ids):
                raise ValueError('The board edges need unique KiCad identities.')
        support=cli.parents[1]/'SharedSupport'
        additions = {ref:parts[ref] for ref in rows['additions']}
        pad_positions = _existing_positions(saved, board, existing) if existing else {}
        libraries, templates = _layout_templates(support, additions, library_pins)
        choices=footprint_placement.solve_placement(templates,mechanics,board=board,limit=3)
        pick=context.get('alternative',0)
        if type(pick) is not int or not 0 <= pick < len(choices):
            raise ValueError('The requested placement alternative is unavailable. Review the first layout.')
        placement=choices[pick]
        grouped = placement.pop("group_search", False)
        sampled = placement.pop("sampled", False)
        footprints=stock_instances(job/'footprints',cli,additions,placement['poses'],libraries,current)
        for ref,fp in sorted(footprints.items()):
            pose=placement['poses'][ref]
            point=sx.one(fp,'at')
            if [sx.coordinate_units(p,1_000_000) for p in point[1:3]]!=pose['at_nm'] or (float(point[3]) if len(point)==4 else 0)%360!=pose['rotation_deg']%360:
                raise ValueError(f'The stock footprint transform differs at {ref}.')
            actual={sx.unquote(p[1]):list(route._pad_position(fp,p,both_faces=True)) for p in sx.children(fp,'pad')}
            if actual!=placement['pads_nm'][ref]:
                raise ValueError(f'The stock pad locations for {ref} differ from the placement calculation.')
            pad_positions[ref] = actual
            after.append(fp)
            delta['additions'].append(dict(reference=ref,uuid=single(fp,'uuid'),library=parts[ref]['library'],
                                          path=parts[ref]['path'],at_iu=pose['at_nm'],angle_deg=pose['rotation_deg']))
        measurements = _measured_limits(mechanics['distances'], placement['distances_squared_nm2'], pad_positions)
        corners_checked = footprint_placement.stock_corner_review(
            existing, footprints, placement['envelopes_nm'], mechanics['clearance_nm'])
        corners=mechanics['outline_nm']
        mm=lambda n: route._mm(n)
        if not edges:
            after.append(['gr_rect',['start',mm(corners[0]),mm(corners[1])],['end',mm(corners[2]),mm(corners[3])],
                          ['stroke',['width','0.05'],['type','solid']],['fill','no'],['layer','"Edge.Cuts"'],
                          ['uuid','"'+str(uuid.uuid4())+'"']])
            delta['outline']=dict(min_iu=corners[:2],max_iu=corners[2:])
        if not existing:
            delta['nets']=sorted({p['net'] for part in parts.values() for p in part['pads'].values()})
    elif mechanics:
        raise ValueError('Symbol-link repair leaves existing parts in place. Remove the placement request first.')
    project=validation._json(files[Path(name).with_suffix('.kicad_pro').name])
    legend = []
    legend_note = ''
    value_offsets, crowded = [], []
    reference_base = after
    if placement and not existing:
        rules = project['board']['design_settings'].get('rules')
        rule = rules.get('min_silk_clearance', 0) if isinstance(rules, dict) else None
        if delta['outline']:
            legend = _first_references(after, delta['additions'], placement, rule)
            if legend:
                legend_note = ('Moved new printed references clear of nearby footprints using estimated text bounds. '
                               'Stock text and component positions unchanged.\n' + '\n'.join(legend))
            if not legend:
                # A later silk correction must start from the same library
                # offsets. Never let two passes accumulate field travel.
                after = sx.clone(reference_base)
            value_offsets, crowded = _first_values(after, delta['additions'], placement, mechanics['outline_nm'])
    candidate=(sx.dump(after)+'\n').encode()
    checked_rows,_=census(after,parts)
    if any(checked_rows[k] for k in CATEGORIES):
        raise ValueError('The proposed board still differs from the schematic.\n'+summary(checked_rows))
    _, symbols, _ = (layout_parts if flagged else sheet_parts)(files[sheet.name], sheet)
    if flagged:
        check_flagged_layout(after, files[sheet.name], parts)
    four = bool(rows['additions'] and existing and (sx.children(board,'segment') or sx.children(board,'via'))
                and len(footprint_placement._protected_layers(board)) == 4)
    nets,pins,extra=schematic_hierarchy._board(after,symbols,four_layer_addition=four)
    want={(ref,pin):p['net'] for ref,s in parts.items() for pin,p in s['pads'].items()}
    if extra or pins!=set(want) or {pin:net for net,group in nets.items() for pin in group}!=want:
        raise ValueError('The completed footprint geometry does not reproduce all schematic pin assignments.')
    missing=tuple(f"Missing footprint {ref} ({parts[ref]['value']})" for ref in rows['additions'])
    counts, sheet_findings = schematic.describe_erc(source_erc)
    count = len(delta['additions'])
    route_hold = ''
    if count:
        from . import pcb_multi_route
        route_hold = pcb_multi_route.placement_route_hold(
            nets, (single(item, 'net') for tag in ('segment', 'via') for item in sx.children(after, tag)))
    trial_eligible = (placement and first and count and not route_hold and not counts['error']
                      and not any(key.endswith('.kicad_dru') for key in files))
    prepared = None

    def after_source(_source):
        nonlocal prepared
        # If source checks have already closed the legend window, the second
        # DRC can outlast the trial window. Spend the same allowance once, in
        # the same lane. Keep the estimate private until the candidate passes.
        now = time.monotonic()
        if started + 12 <= now <= started + 20 - 1.5:
            prepared = pcb_multi_route._placement_trial(
                candidate, project, current, deadline=now + 1.5, more_layouts=len(choices) > 1)
        return candidate

    staged = after_source if trial_eligible and b'render_cache' not in before else candidate
    native=validation.observe_pcb_reports(job,files,name,before,staged,cli=cli,current=current,
                                          missing_source_footprints=missing)
    for role in validation.report_roles(native):
        result=role['candidate']['normalized']
        validation._check_policy(result,project)
        if result['schematic_parity'] or any(row['severity']=='error' for row in result['violations']):
            raise ValueError('KiCad refused the proposed placement.\n'+validation._details(result))
    # One optional proposal under the existing editor deadline. No alternate
    # when cached artwork requires a separate independent rendering check.
    if placement and not existing and not legend and 'protected_artwork' not in native and time.monotonic() - started < 12:
        alt = _legend_alternative(reference_base, delta['additions'], native['candidate']['normalized'],
                                  envelopes=placement['envelopes_nm'], silk_rule=rule)
        if alt is not None:
            raw, offsets, resolved = alt
            alternative_values, alternative_crowded = [], []
            if delta['outline']:
                alternative = sx.parse(raw.decode())
                alternative_values, alternative_crowded = _first_values(
                    alternative, delta['additions'], placement, mechanics['outline_nm'])
                raw = (sx.dump(alternative)+'\n').encode()
            trial = job/'reference-layout'
            trial.mkdir(mode=0o700)
            checked = validation.observe_pcb_reports(
                trial, files, name, raw, raw, cli=cli, current=current, source_only=True, wall_seconds=12)
            if ('protected_artwork' in checked or native['source']['board_sha256'] != validation._digest(before)
                    or checked['source']['board_sha256'] != validation._digest(raw)):
                raise ValueError('The layout changed during the first-board review.')
            if _legend_improved(native, checked, resolved):
                validation._check_policy(checked['source']['normalized'], project)
                native = dict(checked, source=native['source'], candidate=checked['source'])
                candidate, legend = raw, offsets
                value_offsets, crowded = alternative_values, alternative_crowded
                legend_note = ('KiCad flagged the initial printed references. '
                               'Repositioned the printed references listed below. '
                               'All parts stay on the front.\n' + '\n'.join(legend))
            else:
                legend_note = 'An alternate reference layout did not clear the warnings cleanly. Review the original positions.'
    delta['candidate_sha256']=validation._digest(candidate)
    if count:
        title = f'Proposed layout adds {count} footprint{"s" if count != 1 else ""}'
        title += ' and the board outline.' if delta['outline'] else '. All existing board edges stay in place.'
        if existing:
            if extension:
                title += (f' Adds {len(extension)} new net{"s" if len(extension) != 1 else ""} between new parts. '
                          f'Kept all {len(existing)} existing placements and their pad assignments.')
            else:
                title += f' Placing {", ".join(rows["additions"])} on existing nets. Kept {len(existing)} existing placements.'
            tracks = len(sx.children(board, 'segment'))
            if tracks:
                title += f' Protected {tracks} existing track{"s" if tracks != 1 else ""}.'
                inner = sum(single(t,'layer') not in ('F.Cu','B.Cu') for t in sx.children(board,'segment'))
                if inner:
                    title += f' Kept the new parts clear of {inner} inner-layer track{"s" if inner != 1 else ""}.'
            holes = len(sx.children(board, 'via'))
            if holes:
                title += f' Kept {holes} through via{"s" if holes != 1 else ""} and their drill sizes.'
        if area_count:
            title += f' Kept parts clear of {area_count} board keepout{"s" if area_count != 1 else ""} on either face.'
        via_count = len(sx.children(board, 'zone')) - area_count
        if via_count:
            title += f' Preserved {via_count} via-only area{"s" if via_count != 1 else ""}. Parts may overlap them.'
    else:
        refs = ', '.join(a['reference'] for a in delta['associations'])
        title = f'Proposed symbol-link repair for {refs}. All copper and component positions stay in place.'
    if len(measurements) == 1 and len(measurements[0]) <= 96:
        title += f'\nPad centres · {measurements[0]}.'
    elif measurements:
        title += f' {len(measurements)} pad distance limit{"s" if len(measurements) != 1 else ""} met.'
    if legend:
        title += ' Repositioned printed references: ' + ', '.join(row.split()[0] for row in legend) + '.'
    if value_offsets:
        title += f' Adjusted {len(value_offsets)} value label{"s" if len(value_offsets) != 1 else ""} on F.Fab.'
    if crowded:
        names = ', '.join(crowded)
        title += (f' Check value spacing for {names} on F.Fab.' if len(names) <= 32
                  else ' Check value spacing on F.Fab.')
    report = validation.review_findings(native)
    opens, warnings = report['opens'], report['warnings']
    title += f' {opens} connection{"s" if opens != 1 else ""} to route.' if opens else ' KiCad reports no open connections.'
    if warnings:
        title += f' {warnings} warning{"s" if warnings != 1 else ""} to review.'
    if counts['error']:
        count = counts['error']
        title += f' The saved schematic has {count} ERC error{"s" if count != 1 else ""}.'
    if route_hold:
        title += ' ' + route_hold
    details=summary(rows)
    if trial_eligible and opens:
        trial, reasoning = pcb_multi_route.placement_paths(
            candidate, project, native, current, deadline=min(started + 20, time.monotonic() + 1.5),
            more_layouts=len(choices) > 1, prepared=prepared)
        title += '\n' + trial
        details = reasoning + '\n\n' + details
    if extension:
        details += '\n\nNew connections between added parts\n' + _new_connections(extension, parts)
    if placement and sx.children(board, 'gr_arc'):
        details += '\nRounded corners preserved. New parts stay inside the lines joining each bend’s endpoints.'
    if legend_note:
        details += '\n\n' + legend_note
    if value_offsets:
        details += ('\n\nFront fabrication drawing · estimated label spacing\n'
                    'Check the value positions on F.Fab before assembly.\n'
                    + '\n'.join(value_offsets))
    if crowded:
        details += '\nReview these value labels in KiCad. No clear nearby position found for ' + ', '.join(crowded) + '.'
    if placement and checked_rows['retained_labels']:
        details += '\nRetained stock footprint metadata\n  ' + '\n  '.join(checked_rows['retained_labels'])
    if placement:
        def point(coords):
            return f'({mm(coords[0])}, {mm(coords[1])})'
        if grouped:
            title += ' Review the close spacing.'
            details += ('\nNo layout fit the first grid. Copperpath tried nearby positions around the constrained parts '
                        'and ranked a limited sample by estimated wiring span. Check routing room and assembly access.')
        elif sampled:
            title += ' Review the sampled layout.'
            details += ('\nCopperpath compared a limited set of layouts by estimated wiring span. '
                        'Check routing room, assembly access and labels before applying. Other layouts may fit better.')
        region = mechanics['region_nm']
        details += (f'\n\nReviewed mechanics (millimetres)\nBoard {point(corners[:2])} to {point(corners[2:])}'
                    f'\nMovable parts stay inside {point(region[:2])} to {point(region[2:])}'
                    f'\nMinimum placement clearance {mm(mechanics["clearance_nm"])} mm')
        for ref, pose in placement['poses'].items():
            fixed = mechanics['fixed'].get(ref)
            if fixed:
                details += f'\n{ref} fixed · pad {fixed["pad"]} at {point(fixed["at_nm"])}'
            else:
                details += f'\n{ref} proposed origin {point(pose["at_nm"])}'
            details += f' · {pose["rotation_deg"]}° front'
        if corners_checked:
            details += '\n' + '\n'.join(corners_checked)
        if measurements:
            details += '\nPad centres · straight-line distance, not routed length\n' + '\n'.join(measurements)
    for label, role in [('Stock KiCad', native)] + ([('Stored artwork outlines', native['protected_artwork'])]
                                                  if 'protected_artwork' in native else []):
        source, proposed = (role[key]['normalized'] for key in ('source', 'candidate'))
        def findings(report):
            return Counter((section, validation._canonical(row)) for section in validation.SECTIONS
                           for row in report[section])
        old, new = findings(source), findings(proposed)
        groups = [(title, [(section, json.loads(raw)) for section, raw in counts.elements()])
                  for title, counts in [('Inherited from the source', old & new),
                                        ('Introduced by this proposal', new - old),
                                        ('Resolved by this proposal', old - new)]]
        details += f'\n\n{label} · {proposed["opens"]} connections remaining · {proposed["exclusions"]} exclusions\n'
        details += validation._details(proposed, groups=groups)
    details += ('\n\nElectrical checks on the original saved schematic\n' + sheet_findings['summary']
                + '\n' + sheet_findings['details'])
    if (any(provenance.file_digest(p, limit)[0] != h for p, (limit, h) in evidence_pins.items())
            or any(provenance.file_digest(p,validation.LIBRARY_LIMIT)[0]!=h for p,h in library_pins.items()) or current() is False):
        raise ValueError('The project or a footprint library changed before the preview was ready.')
    return dict(before=before,candidate=candidate,plan=delta,native=native,
                findings=dict(summary=title,details=details),change_categories=rows,placement=placement,
                placement_count=len(choices),placement_index=pick,placement_route_hold=route_hold)


def checked_context(data):
    """A handoff carries inert conversation only, with no worker command or credential slot."""
    if (type(data) is not dict or set(data) != {'history','draft','requirements'}
            or type(data['draft']) is not str or len(data['draft'].encode())>8192
            or type(data['requirements']) is not dict or type(data['history']) is not list
            or len(data['history'])>64 or len(json.dumps(data,ensure_ascii=False).encode())>192*1024):
        raise ValueError('The earlier conversation cannot be carried safely. The schematic is preserved.')
    for row in data['history']:
        if (type(row) is not dict or set(row)!={'request','context','title','body','details'}
                or not all(type(v) is str for v in row.values())):
            raise ValueError('The saved conversation contains an unsupported entry.')
    limits=data['requirements']
    if limits and (set(limits)!={'min_mv','max_mv','max_ua'}
                   or any(type(v) is not int or not 0<v<=10_000_000 for v in limits.values())
                   or limits['min_mv']>limits['max_mv']):
        raise ValueError('The previous electrical requirements could not be identified.')
    return data


def original_notices(sheet, source):
    """Keep notices beside a first board. Refuse unknown project dependencies."""
    import os
    allowed={'LICENSE','LICENSE.md','LICENSE.txt','README','README.md','README.txt'}
    notices={}
    with os.scandir(sheet.parent) as entries:
        for entry in entries:
            if entry.name in source or entry.name=='.DS_Store':
                continue
            if entry.name not in allowed or not entry.is_file(follow_symlinks=False):
                raise ValueError(f'This project includes {entry.name[:90]}. Review its dependencies in KiCad before creating the PCB.')
            notices[entry.name]=provenance.read_bytes(Path(entry.path),512*1024)
    return notices


def origin_current(session, expected=None):
    """A first-board review stays tied to the exact saved sheet whose footprints it transfers."""
    import os
    origin=session/'footprint-origin.json'
    if not os.path.lexists(origin):
        return expected is None
    if expected is not None and provenance.file_digest(origin,8192)[0] != expected:
        return False
    from experiments.native_editor_v1 import installed_worker as worker
    stored=json.loads(provenance.read_bytes(origin,8192),object_pairs_hook=provenance._strict_object)
    sheet=provenance.canonical(Path(stored['sheet']))
    data=worker.schematic_files(sheet)
    return (sheet.suffix=='.kicad_sch' and {n:validation._digest(b) for n,b in data.items()}==stored['files']
            and {n:validation._digest(b) for n,b in original_notices(sheet,data).items()}==stored['notices'])


def applied_route_anchor(job, config, request, saved, captured):
    """Recover the newly installed pad identities after a verified native first-board commit."""
    import os
    import re
    from experiments.native_editor_v1 import pcb_route_worker as route
    session=job.parents[1]
    marker=session/'applied-footprints.json'
    if not config.get('origin_sha256') or not os.path.lexists(marker):
        return None, lambda: True
    from experiments.native_editor_v1.installed_worker import private_dir
    raw=provenance.read_bytes(marker,8192)
    receipt=json.loads(raw,object_pairs_hook=provenance._strict_object)
    ctx=request['context']
    if (set(receipt)!={'schema','job','result_sha256','snapshot_sha256','saved_sha256','instance'}
            or receipt['schema']!=1 or not re.fullmatch(r'[0-9a-f]{32}',receipt['job'])
            or receipt['saved_sha256']!=config['saved_sha256'] or receipt['instance']!=ctx['instance']
            or saved!=provenance.read_bytes(Path(__file__).resolve().parents[2]/BLANK_MEMBER,32*1024)):
        raise ValueError('The placed pad identities no longer match this first-board session.')
    folder=job.parent/receipt['job']
    private_dir(folder)
    original=provenance.read_bytes(folder/'applied.kicad_pcb',512*1024)
    checked=provenance.read_bytes(folder/'checked-result.json',2*1024**2)
    result=json.loads(checked,object_pairs_hook=provenance._strict_object)
    plan=result['plan']
    if (validation._digest(original)!=receipt['snapshot_sha256'] or validation._digest(checked)!=receipt['result_sha256']
            or result['request']['context']['operation']!=OPERATION or plan['schema']!=SCHEMA
            or result['status']!='checked' or not plan['additions'] or plan['placements'] or plan['associations']
            or result['request']['context']['instance']!=ctx['instance']
            or result['request']['context']['saved_sha256']!=config['saved_sha256']):
        raise ValueError('The first-board placement proof changed. Reopen a separately saved checked project.')
    basis=route._standard_board(original)
    live=route._standard_board(captured)
    # These are native serializations from the same live editor. Preserve every non-track
    # byte of parsed content. Only subsequent straight copper is admitted as an addition.
    def without_segments(tree):
        return [item for item in tree if not isinstance(item,list) or item[0]!='segment']
    if without_segments(basis)!=without_segments(live) or sx.children(basis,'segment'):
        raise ValueError('The placed parts or board changed. Save the working project separately and reopen it before routing.')
    def current():
        return (provenance.read_bytes(marker,8192)==raw
                and provenance.file_digest(folder/'applied.kicad_pcb',512*1024)[0]==receipt['snapshot_sha256']
                and provenance.file_digest(folder/'checked-result.json',2*1024**2)[0]==receipt['result_sha256'])
    return (sx.dump(basis)+'\n').encode(),current
