"""Read-only cross-probe from a copper snapshot to KiCad's saved schematic netlist.

No class, electrical or routing authority. Freeze the source once when opening
the snapshot. Recheck its evidence and the current pad membership on each use.
"""
from collections import Counter, defaultdict
from typing import NamedTuple, Optional
import uuid
from pathlib import Path
import os
import re

from autorouter import provenance, schematic_hierarchy as hierarchy, sexpr as sx
from . import pcb_label_validation as validation, schematic_check_worker as check

single = hierarchy.flat._single
UNAVAILABLE = 'Saved schematic comparison unavailable. Check the sheets in KiCad.'
LIMIT = 4 * 1024**2


def check_member(name, *, drawing=False):
    allowed = r'[A-Za-z0-9_. +-]' if drawing else r'[A-Za-z0-9_. -]'
    if not re.fullmatch(r'(?:sch/)?[A-Za-z0-9_]' + allowed + r'{0,90}\.kicad_sch', name):
        raise ValueError('Use ordinary local child sheets beside the project or in sch/.')
    return hierarchy._relative(name)


def _capture(sheet, raw, *, copper_snapshot=False, root_only=False):
    """No directory traversal, variable expansion, library lookup or link following."""
    if len(raw) > check.OUTPUT_LIMIT or '/' in str(check_member(sheet.name)):
        raise ValueError(UNAVAILABLE)
    sheets, trees = {sheet.name: raw}, {}
    names = {sheet.name.casefold()}
    versions = ('20250114','20250610','20260306')
    while len(trees) < len(sheets):
        name = next(k for k in sheets if k not in trees)
        tree = sx.parse(sheets[name].decode())
        if copper_snapshot and not trees and sx.one(tree,'version')==['version','20231120']:
            # KiCad 8, one sheet. Only freeze() may expose the detached
            # terminal report. It is not a project or assembly index.
            if sx.children(tree,'sheet'):
                raise ValueError(UNAVAILABLE)
            versions = ('20231120',)
        elif copper_snapshot and not trees and sx.one(tree,'version')==['version','20211123']:
            if sx.children(tree,'sheet'):
                raise ValueError(UNAVAILABLE)
            versions = ('20211123',)
        elif copper_snapshot and not trees and sx.one(tree,'version')==['version','20230121']:
            versions = ('20230121',)  # Read-only export. Never mix generations in this hierarchy.
        if (tree[:1] != ['kicad_sch'] or single(tree, 'version') not in versions
                or sx.children(tree, 'variant')):
            raise ValueError(UNAVAILABLE)
        trees[name] = tree
        if root_only and sx.children(tree, 'sheet'):
            raise ValueError(UNAVAILABLE)
        for row in sx.children(tree, 'sheet'):
            fields = hierarchy.flat._properties(row)
            if any(''.join(k.casefold().split()) in ('sheetname', 'sheetfile')
                   and k not in ('Sheetname', 'Sheetfile') for k in fields):
                raise ValueError(UNAVAILABLE)
            child = str(Path(name).parent / check_member(fields['Sheetfile']))
            check_member(child)
            if child in sheets:
                continue
            target = sheet.parent/child
            if (len(sheets) >= hierarchy.MAX_FILES or child.casefold() in names
                    or os.path.lexists(target.with_name('~' + target.name + '.lck'))):
                raise ValueError(UNAVAILABLE)
            sheets[child] = provenance.read_bytes(target, check.SHEET_LIMIT)
            if sum(map(len, sheets.values())) > LIMIT:
                raise ValueError(UNAVAILABLE)
            names.add(child.casefold())
    return sheets, hierarchy._instance_index(trees, sheet.name)


# KiCad's export resolves inherited sheet flags. A text field called DNP
# is not a flag. Restrict comparisons to an unambiguous default assembly.
_ASSEMBLY = ('dnp', 'exclude_from_bom', 'exclude_from_pos_files', 'exclude_from_board')


def _export_flags(comp):
    flags = set()
    for row in sx.children(comp, 'property'):
        name = single(row, 'name')
        if name.casefold() not in _ASSEMBLY:
            continue
        if name not in _ASSEMBLY or len(row) != 2 or name in flags:
            raise ValueError('Ambiguous assembly property.')
        flags.add(name)
    if sx.children(comp, 'variant') or 'exclude_from_board' in flags:
        raise ValueError('Check the effective assembly variant.')
    return sorted(flags)


def _order_fields(item, *, exported, evidence=None):
    """Compare literal saved field text locally. Never interpret or repeat a supplier code."""
    from .fabrication_readback import _ASSEMBLY_NAMES
    values, mpn = {}, {}
    try:
        fields = sx.one(item, 'fields', []) if exported else item
        for row in sx.children(fields, 'field' if exported else 'property'):
            key = single(row, 'name') if exported else sx.unquote(row[1])
            if re.fullmatch(r'BOM-[A-Za-z0-9_-]{1,32}', key, re.I | re.ASCII):
                name = key.upper()
            else:
                canonical = key.strip().casefold()
                name = _ASSEMBLY_NAMES.get(canonical)
                if name and key != key.strip():
                    return None
            if not name:
                continue
            if name in values or len(values)+len(mpn) >= 32:
                return None
            if exported and len(row) not in (2,3):
                return None
            value = '' if exported and len(row) == 2 else sx.unquote(row[2])
            if not value.isprintable() or len(value) > 256 or '${' in value:
                return None
            fingerprint = check.digest(value.encode()) if value else ''
            if name == 'MPN':
                if canonical in mpn:
                    return None
                mpn[canonical] = (key,fingerprint)
            else:
                values[name] = fingerprint
        if len(mpn)>1:
            # Never promote alternate columns to one verified order code.
            # Distinguish literal empty cells from different populated values
            # and bind even the empty headings for the snapshot recheck.
            if evidence is not None:
                populated = [pin for _,pin in mpn.values() if pin]
                stamp = check.digest(check._json([sorted(mpn.values()),sorted(values.items())]))
                evidence['mpn_columns'] = dict(digest=stamp, filled=len(populated),
                                               conflict=len(set(populated))>1)
            return None
        if mpn:
            values['MPN'] = next(iter(mpn.values()))[1]
        return {key:value for key,value in values.items() if value}
    except (ValueError, TypeError, IndexError, AttributeError):
        return None


def _order_evidence(item, *, exported):
    evidence = {}
    evidence['order_fields'] = _order_fields(item, exported=exported, evidence=evidence)
    return evidence


def _assembly_source(comp, path, *, unassigned=False):
    try:
        description = single(comp, 'description') if sx.one(comp, 'description') else ''
        return dict(path=path, package=None if unassigned else single(comp, 'footprint'), value=single(comp, 'value'),
                    flags=_export_flags(comp), description=check.digest(description.encode()),
                    **_order_evidence(comp, exported=True))
    except (ValueError, TypeError, KeyError, IndexError):
        return None


def _assembly_fields(fp):
    if sx.children(fp, 'variant') or sx.children(fp, 'dnp'):
        return None
    attrs = sx.one(fp, 'attr', [])[1:]
    allowed = {'smd', 'through_hole', 'allow_missing_courtyard', 'allow_soldermask_bridges', *_ASSEMBLY[:3]}
    if any(type(a) != str or a not in allowed for a in attrs) or len(set(attrs)) != len(attrs):
        return None
    props, aliases = {}, []
    for field in sx.children(fp, 'property'):
        key = sx.unquote(field[1])
        if key in ('Value', 'Description'):
            if key in props:
                return None
            props[key] = sx.unquote(field[2])
        elif key.casefold() == 'description':
            aliases.append(check.digest(sx.unquote(field[2]).encode()))
    return dict(path=single(fp, 'path') if sx.one(fp, 'path') else '', package=sx.unquote(fp[1]),
                value=props.get('Value'), flags=sorted(set(attrs).intersection(_ASSEMBLY)), aliases=aliases,
                description=check.digest(props.get('Description','').encode()),
                **_order_evidence(fp, exported=False))


def _resistor_impact(index, tree, baseline, ref, source, board):
    """Compare two literal resistor marks at the same hypothetical drop, never the installed current."""
    from . import component_review as parts, pcb_route_worker as route
    try:
        if (ref not in index.get('marked_resistors', ()) or source.get('fit_review')
                or any({'dnp','exclude_from_bom'}.intersection(data['flags']) for data in (source,board))
                or not isinstance(board['value'],str)):
            return ''
        sheet_r, _ = parts._marked_resistance(source['value'])
        pcb_r, _ = parts._marked_resistance(board['value'])
        ends = {pin:name for name,rows in index['nets'].items() for label,pin in rows if label==ref}
        if set(ends)!={'1','2'} or len(set(ends.values()))!=2:
            return ''
        names = set(ends.values())
        roots = _root_comparison(index, tree, baseline)
        def land_map(pcb):
            fp, = [f for f in sx.children(pcb,'footprint') if route._footprint_reference(f)==ref]
            if (not _pin_package(fp,index['components'][ref]) or _uncertain_fit(fp)
                    or len(sx.children(fp,'pad'))!=2
                    or any(single(p,'pintype')!='passive' for p in sx.children(fp,'pad'))):
                raise ValueError
            return _member_sets(pcb,names,index['components'],root_paths=roots)
        actual = land_map(tree)
        if actual != land_map(baseline):
            return ''
        links = []
        for pin in ('1','2'):
            net = ends[pin]
            if (set(actual[net])!=set(map(tuple,index['nets'][net])) or len(actual[net])<2
                    or any(key in index['unresolved'] for key,_ in actual[net])):
                return ''
            peers = sorted(f'{key}.{number}' for key,number in actual[net] if key!=ref)
            extra = f' +{len(peers)-2} more' if len(peers)>2 else ''
            links.append(f'{ref}.{pin} shares a net with '+', '.join(peers[:2])+extra)
        if sheet_r==pcb_r:
            change = 'Same nominal resistance. Compare tolerance, ratings and part numbers.'
        else:
            # I = V/R. The user has supplied neither the actual drop nor the fitted part.
            ratio = sheet_r/pcb_r
            factor = f'{float(ratio):.5g}'
            change = ('Different nominal resistances.' if factor=='1' else
                      f'At equal nonzero voltage across {ref}, the PCB value implies about {factor}× '
                      'the schematic current (nominal).')
        return ('. '.join(links)+'. '+change+
                ' Assignments only. Continuity, fitted parts and operating current unverified.')
    except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError):
        return ''  # Keep the original mismatch and order hold visible.


def assembly_review(index, tree, baseline, *, missing_paths=None, assembly_views=None):
    """Assembly discrepancies for the saved default variant only. Never a release or parity check."""
    from . import pcb_route_worker as route
    exported = index.get('assembly')
    if not exported:
        return '', []
    def inventory(board):
        if sx.children(board, 'variant') or sx.children(board, 'variants'):
            raise ValueError
        result, seen, anonymous = {}, set(), {}
        identities = None
        graphic_labels = _graphic_labels(board)
        for fp in sx.children(board, 'footprint'):
            ref = route._footprint_reference(fp)
            if ref and ref.casefold() in graphic_labels:
                if identities is None:
                    identities = _identities(board)
                graphic = _board_graphic(board, fp, ref, identities)
                if ref in exported or ref in index.get('unresolved', ()):
                    raise ValueError
                anonymous[graphic] = None
                continue
            if ref == 'REF**':
                if identities is None:
                    identities = _identities(board)
                hole = _anonymous_hole(fp, identities)
                if not hole or hole[0] in anonymous:
                    raise ValueError
                anonymous[hole[0]] = _assembly_fields(fp)
                continue
            if ref is None or (ref and ref.casefold() in seen):
                raise ValueError
            seen.add(ref.casefold())
            if ref in exported:
                result[ref] = (single(fp, 'uuid'), _assembly_fields(fp))
            elif not ref:
                uid = single(fp, 'uuid')
                if uid in anonymous:
                    raise ValueError
                anonymous[uid] = _assembly_fields(fp)
        return result, anonymous
    try:
        # Only the field inventory can use a view with excluded artwork.
        # Resistor connectivity below must still inspect both complete boards.
        parts, prior = assembly_views or (tree, baseline)
        actual, anonymous = inventory(parts)
        if (actual, anonymous) != inventory(prior):
            return 'Assembly data changed. Reopen the saved snapshot before comparing parts.', []
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return 'Check the assembly variant and footprint fields in KiCad.', []

    conflicts, fields, partial, positions, symbol_only, values = [], [], [], [], [], []
    impact = ''
    unlinked = []
    ordering, columns = defaultdict(list), defaultdict(list)
    for ref in sorted(exported):
        source = exported[ref]
        _, board = actual.get(ref, (None, None))
        if not source or not board or any(source[k] != board[k] for k in ('path','package')):
            if source and board and source['path'] and not board['path']:
                unlinked.append(ref)
            partial.append(ref)
            continue
        left, right = source.get('order_fields'), board.get('order_fields')
        if left is None or right is None:
            a, b = source.get('mpn_columns'), board.get('mpn_columns')
            if any(row and row['conflict'] for row in (a,b)):
                columns['conflict'].append(ref)
            elif a and b and a == b:
                group = ('empty', 'single', 'repeated')[min(a['filled'], 2)]
                columns[group].append(ref)
            else:
                ordering[None].append(ref)
        else:
            for key in sorted(left.keys() | right.keys()):
                if left.get(key) != right.get(key):
                    ordering[key].append(ref)
        if source['value'] != board['value']:
            partial.append(ref)
            # Literal fields can disagree even when two spellings are electrically
            # equivalent. Never infer a corrected value or trust a mismatched part.
            def display(value):
                return value if (isinstance(value, str) and value.isprintable()
                                 and 0 < len(value) <= 48 and value.strip()) else '(inspect in KiCad)'
            if not values:
                impact = _resistor_impact(index, tree, baseline, ref, source, board)
            values.append(f"{ref} value · schematic {display(source['value'])} · PCB {display(board['value'])}.")
            # Population disagreements remain important even on a value mismatch.
        left, right = source['flags'], board['flags']
        for key, yes, no in [('dnp', 'do not populate', 'no DNP flag'),
                             ('exclude_from_bom', 'excluded from BOM', 'no BOM exclusion')]:
            if (key in left) != (key in right):
                conflicts.append((ref, f'{ref} · schematic {yes if key in left else no} · PCB {yes if key in right else no}.'))
        if 'exclude_from_pos_files' in right and 'dnp' not in left and 'exclude_from_bom' not in left:
            positions.append(ref)
        if source['description'] != board['description']:
            fields.append(ref + (' (check the separate, similarly named field too)' if board['aliases'] else ''))
        if 'exclude_from_pos_files' in left and 'exclude_from_pos_files' not in right:
            symbol_only.append(ref)
    rows = values[:4]
    headline = ''
    if values:
        headline = values[0] + ' Confirm the intended value before ordering.'
        if impact:
            rows.insert(1, impact)
            headline += ' See the affected connections in Details.'
        if len(values) > 4:
            rows.append(f'{len(values)-4} more value differences.')
        rows.append('Compare the schematic parts list with the PCB placement file. '
                    'Confirm the intended values before updating either design.')
    if columns:
        for key, label in [('conflict','Conflicting manufacturer part numbers'),
                           ('empty','All manufacturer part number fields blank on both sides'),
                           ('single','One matching manufacturer part number, alternate fields blank'),
                           ('repeated','Same manufacturer part number repeated in matching fields')]:
            if key in columns:
                refs = columns[key]
                rows.append(f'{label} ({len(refs)}) · '+', '.join(refs[:6])+(' …' if len(refs)>6 else ''))
        rows.append('Assembly fields unverified. Copperpath’s standard BOM.csv excludes manufacturer part numbers. '
                    'Confirm the intended column in your purchasing list. Check the actual parts before ordering.')
        if not headline:
            if 'conflict' in columns:
                headline = f"{columns['conflict'][0]} has conflicting manufacturer part numbers. Check both editors."
            else:
                count = sum(len(v) for v in columns.values())
                headline = f'{count} part{"s" if count!=1 else ""} with multiple manufacturer part number fields. Check the purchasing list.'
    if ordering:
        for key, refs in list(ordering.items())[:8]:
            label = f'{key} differs' if key else 'Assembly fields unverified'
            rows.append(label + ' · ' + ', '.join(refs[:10]) + (f' and {len(refs)-10} more.' if len(refs)>10 else '.'))
        if len(ordering)>8:
            rows.append(f'Check {len(ordering)-8} additional assembly fields in KiCad.')
        if not headline:
            headline = 'Check assembly fields before ordering. See Details.'
    if conflicts:
        rows.extend(line for _, line in conflicts[:6])
        refs = sorted({ref for ref, _ in conflicts})
        headline += (' ' if headline else '') + 'Review assembly flags on ' + ', '.join(refs[:4]) + (
            ' and more.' if len(refs)>4 else '.')
        if len(conflicts)>6:
            rows.append(f'{len(conflicts)-6} further assembly differences.')
        rows.append('Confirm the intended build in both editors before exporting the parts list and placement file.')
    if fields:
        rows.append('Description differs · ' + ', '.join(fields[:6]) + (' …' if len(fields)>6 else '.'))
    if positions:
        rows.append('PCB position file exclusions without schematic DNP or BOM exclusions · '
                    + ', '.join(positions[:6]) + (' …' if len(positions)>6 else '. This can be intentional.'))
    if symbol_only:
        rows.append('Position exclusion only on the schematic · ' + ', '.join(symbol_only[:6]) + '.')
    unnamed = sum(item is not None and not {'exclude_from_pos_files', 'dnp'}.intersection(item['flags'])
                  for item in anonymous.values())
    if unnamed:
        rows.append(f'{unnamed} unnamed footprints may produce blank references in the placement file. Check the CSV.')
    if unlinked:
        if missing_paths is not None:
            missing_paths.extend(unlinked)
        issue = (f'{len(unlinked)} footprints have no schematic path' if len(unlinked)>1
                 else f'{unlinked[0]} has no schematic path')
        prompt = issue+'. Ask “Check schematic links”.'
        rows.append(prompt)
        if not headline:
            headline = prompt
    if partial:
        noun = 'reference' if len(partial) == 1 else 'references'
        rows.append(f'Assembly comparison incomplete for {len(partial)} {noun}. Check ' + ', '.join(partial[:4]) + '.')
    if rows:
        rows.append('Default assembly only. Compared fields on matching references, paths and packages. Check project ownership separately.')
    return headline, rows


def position_review(index, tree, baseline):
    """Explain the board-side filter. No external position file is read or approved here."""
    from .fabrication_readback import _position_targets
    try:
        expected, exclusions = _position_targets(baseline)
        if (expected, exclusions) != _position_targets(tree):
            return 'The position list changed. Reopen the saved PCB before comparing parts.', []
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
        why = str(error) if isinstance(error, ValueError) else 'Check the footprint fields in KiCad.'
        return 'Position list unavailable. ' + why, []
    if not expected and not exclusions:
        return 'This PCB has no footprints to place.', []
    top = sum(row[-1] == 'top' for row in expected.values())
    omitted = sum(map(len, exclusions.values()))
    heading = f'{len(expected)} eligible · {top} top, {len(expected)-top} bottom. {omitted} omitted.'
    rows = ['Board settings only. This predicts the default SMD list. No file was opened or generated.']
    for reason, refs in exclusions.items():
        rows.append(f"{reason[0].upper()+reason[1:]} ({len(refs)}) · {', '.join(refs)}")
    uncertain = exclusions.get('no SMD footprint flag', [])
    if uncertain:
        heading += ' Check the mounting type on ' + ', '.join(uncertain[:3]) + (', and others.' if len(uncertain)>3 else '.')
    if expected:
        rows.append('Included references · ' + ', '.join(sorted(expected)))
    if index and index.get('assembly'):
        warning, details = assembly_review(index, tree, baseline)
        if warning:
            heading += ' ' + warning
        rows.extend(details)
    else:
        rows.append('Schematic assembly flags and BOM membership are unverified.')
    rows.append('Review through-hole and mixed packages separately with the assembler. '
                'Verify pin 1, pickup centres and rotations before ordering.')
    return heading, rows


def _linked_setting(index, pins, calculated, trees, net, controller):
    """One local follow-up only. Refusal preserves the original wiring findings."""
    from . import wire_review as wire
    try:
        report = wire.switch_setting(index, calculated, pins, trees, controller)
        if report['title'] != net:
            raise ValueError
        return report['note'], ['Output setting · '+controller, *report['note'].splitlines(), *report['rows']]
    except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError):
        return (f'{controller} setting unverified. Check the feedback network.',
                [f'Open the source schematic and check {controller} assignment, divider, return and other drivers.'])


def _inspect_marked_pin(index, tree, baseline, key, number, targets=None):
    """A suggested location is not a selection. Check both boards before naming it."""
    from . import pcb_route_worker as route
    if (tree is None or baseline is None or not index.get('marked_power',{}).get(key)
            or not re.fullmatch(r'[A-Z]{1,6}[0-9]{1,6}',key) or not re.fullmatch(r'[1-9][0-9]{0,4}',number)):
        return []
    try:
        fp, = [f for f in sx.children(tree,'footprint') if route._footprint_reference(f)==key]
        pad, = [p for p in sx.children(fp,'pad') if sx.unquote(p[1])==number]
        net,_ = route._net_assignment(pad,route._net_codes(tree))
        if net and pad[2] in ('smd','thru_hole'):
            rows = marked_pad_review(index,tree,baseline,net,single(pad,'uuid'))
            if rows and targets is not None:
                # marked_pad_review verifies the whole package against both boards.
                # Offer the complete drawing point or no button at all.
                group, = [g for g in index['marked_power'][key]['groups'] if number in g['pins']]
                numbers = group['pins']
                lands = {sx.unquote(p[1]):p for p in sx.children(fp,'pad')}
                codes = route._net_codes(tree)
                if (1 <= len(numbers) <= 8 and len(set(numbers)) == len(numbers)
                        and all(re.fullmatch(r'[1-9][0-9]{0,4}',n)
                                and lands[n][2] in ('smd','thru_hole')
                                and route._net_assignment(lands[n],codes)[0] for n in numbers)):
                    targets.extend(dict(reference=key,number=n,uuid=single(lands[n],'uuid').lower())
                                   for n in [number,*(i for i in numbers if i!=number)])
            return rows
    except (ValueError, LookupError, AttributeError, TypeError, RecursionError):
        pass
    return []


def _power_markers(trees):
    from .wire_review import global_power_input
    if len(trees)!=1:
        return set()
    (filename,root), = trees.items()
    names = set()
    try:
        path = '/'+single(root,'uuid')
        libraries = defaultdict(list)
        for lib in sx.children(sx.one(root,'lib_symbols'),'symbol'):
            libraries[sx.unquote(lib[1])].append(lib)
        for item in sx.children(root,'symbol'):
            key = single(item,'lib_id')
            if not key.startswith('power:') or sx.one(item,'lib_name'):
                continue
            lib, = libraries[key]
            name = global_power_input(item,lib,Path(filename).stem,path)
            if name:
                names.add(name)
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return set()
    return names


def _supply_questions(nets, pins, parts, roles, trees, *, first_inputs=None):
    """Identify power inputs with only passive or input peers. No inference from net names."""
    rows = []
    markers = _power_markers(trees)
    for net,ends in sorted(nets.items()):
        if net not in markers and not any(pins[r][n][2]=='power_in' for r,n in ends):
            continue
        if not 1 <= len(ends) <= 64 or len(net)>80 or not net.isprintable():
            continue
        # Require positive agreement on every peer. An unresolved, alternate,
        # excluded or otherwise ambiguous driver is not an absent driver.
        if not all(roles(r).get(n,('',''))[1] in ('power_in','passive','input') for r,n in ends):
            continue
        contacts = [(r,n) for r,n in ends if roles(r)[n][1]=='power_in']
        inputs = [f'{r}.{n}' for r,n in contacts]
        plugs = [f'{r}.{n}' for r,n in ends if roles(r)[n][1]=='passive'
                 and parts[r][0].partition(':')[0] in ('Connector','Connector_Generic','Connector_Generic_MountingPin')]
        if not inputs and not plugs:
            continue
        if (first_inputs is not None and not rows and 1 <= len(contacts) <= 4
                and len({r for r,n in contacts}) == 1):
            # The canvas action belongs only to the first visible finding.
            # Preserve typed identities, never parse the displayed net name.
            ref = contacts[0][0]
            first_inputs.append((net, ref, [n for r,n in contacts], roles(ref)))
        def show(items):
            return ', '.join(items[:4])+(' …' if len(items)>4 else '')
        contact = 'power input '+show(inputs) if inputs else 'matching power symbol name'
        rows.append(f'{net} · {contact}. No output type among these exported pins.'
                    + (f' Check external wiring at {show(plugs)}.' if plugs else ' Trace the feed or return in KiCad.'))
    if not rows:
        return []
    if len(rows)>8:
        rows = rows[:8]+[f'{len(rows)-8} further groups. Review the whole schematic in KiCad.']
    return rows+['Physical pins only. A power flag, series part or external source can change the interpretation. '
                 'Run ERC and verify actual wiring before declaring drive.']


def _unbound_contacts(index, parts, pins, trees, pages, filename, *, roles=None):
    """Only one complete drawing with uniformly blank ownership, never a PCB link."""
    if (not parts or len(trees)!=1 or len(pages)!=1 or not set(parts)==set(pins)==set(index['unresolved'])
            or index['project_issues']!={r:'' for r in parts}):
        return False
    members = {r:dict(path='/'+row[2],file=filename,sheet='/') for r,row in parts.items()}
    if not _unique_page_links(trees,pages,members):
        return False
    try:
        _drawing_contacts(trees[filename],{r:v[0] for r,v in parts.items()},parts,pins,roles=roles)
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return False
    return True


def _unbound_power(index, parts, pins, trees, pages, filename, origin):
    """Blank ownership across one complete drawing. Never infer a matching PCB from its references."""
    warning = 'Check schematic links before comparing the PCB. Saved project names are missing or different.'
    result = warning,[origin,'Open the original project in KiCad. Check symbol ownership, then run ERC.']
    if not _unbound_contacts(index,parts,pins,trees,pages,filename):
        return result
    contacts = {r:{n:(label,kind) for n,(_,label,kind) in entry.items()} for r,entry in pins.items()}
    questions = _supply_questions(index['nets'],pins,parts,contacts.__getitem__,trees)
    if not questions:
        return result
    return ('Drawing only · project names are blank. Check schematic links before comparing the PCB.\n'
            +questions[0]+'\nSee Details and run ERC in KiCad.',
            [origin,'No PCB match, assembly check or confirmed project ownership.',*questions])


def _power_overview(index, parts, pins, trees, origin, *, tree=None, baseline=None, attention=None,
                    targets=None, first_review=False, first_inputs=None):
    """First-pass review of saved pin declarations. No net name supplies an electrical role."""
    from . import component_review as components, wire_review as wire
    roles = wire._verified_roles(index,parts,pins,trees)
    opens, open_outputs, common, drivers, unknown = [], [], [], defaultdict(list), []
    reviewed = partial = 0
    location = []
    alternates_left = 8
    for key,contacts in sorted(pins.items()):
        if not any(kind.removesuffix('+no_connect') in ('power_in','power_out')
                   for _,_,kind in contacts.values()):
            continue
        checked = roles(key) if key not in index['unresolved'] else {}
        # An explicitly selected function can qualify a marked input for a
        # warning. It never turns the package into a verified source.
        local_only = False
        if not checked and key in parts and key not in index['unresolved'] and alternates_left and any(
                kind=='power_in+no_connect' for _,_,kind in contacts.values()):
            alternates_left -= 1
            checked = wire._verified_roles(index,parts,pins,trees,supply_ref=key)(key)
            local_only = True
        if not checked:
            unknown.append(key)
            continue
        reviewed += 1
        partial += int(local_only)
        comp = index['components'][key]
        required = components.supply_requirements(parts[key],comp,checked)
        page = comp['sheet'] if comp['sheet']!='/' else 'Root'
        marked = defaultdict(list)
        for n,(label,kind) in sorted(checked.items()):
            net = contacts[n][0]
            if kind=='power_in+no_connect' or kind=='passive+no_connect' and n in required:
                marked[net].append((n,label))
            elif kind=='power_out+no_connect':
                open_outputs.append((None, f'{key}.{n} {label} · power output exported as unconnected · {page}',
                                ['This can be intentional. Check the pin function and intended load.']))
            elif kind=='power_out' and not local_only:
                drivers[net].append((key,n))
        for group in marked.values():
            if not opens:
                number = group[0][0]
                location = _inspect_marked_pin(index,tree,baseline,key,number,targets)
                if location:
                    first_pad = f'{key}.{number}'
            labels = ', '.join(f'{key}.{n} {label}' for n,label in group)
            advice = list(dict.fromkeys(required[n] for n,_ in group if n in required))
            opens.append((key, f'{labels} · exported as unconnected · {page}', advice))
        notes = components.shared_power_pins((key,n,contacts[n][0],name,kind)
                                              for n,(name,kind) in checked.items())
        common.extend((key,f'{text} · {page}',[]) for text in notes.values())
    shared = []
    for net,outputs in sorted(drivers.items()):
        if len(outputs)>1:
            names = ', '.join(f'{r}.{n}' for r,n in outputs)
            shared.append((None, f'{net} · multiple declared power outputs · {names}',
                           ['Check driver sharing and operating modes. Pin types do not prove contention.']))
    findings = opens + common + shared + open_outputs
    sources = _supply_questions(index['nets'],pins,parts,roles,trees,
                                first_inputs=first_inputs if not findings else None)
    if sources and attention is not None:
        attention.add('trace_source')
    untyped = sum(kind.removesuffix('+no_connect')=='unspecified'
                  for contacts in pins.values() for _,_,kind in contacts.values())
    total = reviewed + len(unknown)
    # The export includes unresolved parts such as multi-unit packages.
    population = len(set(index['components']).union(index['unresolved']))
    coverage = (f'Exported power pins · {total} of {population} parts. '
                f'{reviewed} reviewed.')
    if partial:
        coverage += f' Driver checks skipped on {partial}.'
    if unknown:
        coverage += ' Unverified · '+', '.join(unknown[:4])+(' …' if len(unknown)>4 else '')+'.'
    if untyped:
        coverage += f' {untyped} contacts lack a declared electrical type.'
    if findings:
        if attention is not None:
            attention.add('power')
        key,first,_ = findings[0]
        brief = f'{len(findings)} power {"finding" if len(findings)==1 else "findings"} · saved schematic\n{first}'
        if targets and not first_review:
            try:
                _review_assembly(index, tree, baseline, trees)
            except _AssemblyChanged as error:
                targets.clear()
                brief += f'\n{error} {_RECHECK}'
            else:
                brief += '\nSelect the marked pad to inspect its PCB label.' if len(targets)==1 else (
                    f'\nStep through {len(targets)} pads at this drawing point. Check each PCB label.')
        elif location and not targets:
            brief += f'\nTry “Find pad {first_pad}”. See Details for the PCB labels.'
        elif not targets and key and re.fullmatch(r'[A-Z]{1,6}[0-9]{1,6}',key):
            brief += f'\nAsk “What powers {key}?” to inspect the connections.'
    elif sources:
        brief = ('' if first_review else 'Check the supply wiring · saved schematic\n') + sources[0]
    else:
        brief = 'No flagged pattern among reviewed pins.' if reviewed else 'No power pins verified.'
        brief += ' Saved schematic only.'
    brief += '\n' + coverage + ' Run ERC in KiCad.'
    rows = [origin, coverage, 'Checks exported no-connect power pins, selected supply and return name pairs on one net, '
            'and multiple declared power outputs. An open pin may be intentional. Verify each source and return.']
    for _,note,explanation in findings:
        rows.extend((note,*explanation))
    rows.extend(sources)
    if location:
        rows.extend(['Matched PCB pads · opening and current capture',*location])
    if unknown:
        rows.append('Check symbol, fit and pin details in KiCad · '+', '.join(unknown))
    if (any(len(row)>700 or not row.isprintable() for row in rows)
            or sum(len(row.encode()) for row in rows)>24000 or len(brief.encode())>850):
        if attention is not None:
            attention.add('power_hidden')
        return 'The power review is too large for one reply. Run ERC and inspect individual parts.', [origin,coverage]
    return brief,rows


def _grouped_pad(board, fp, pads):
    """FindSnapshotPad cannot select a grouped package or pad."""
    targets = {single(pad, 'uuid').casefold() for pad in pads}
    targets.add(single(fp, 'uuid').casefold())
    return any(hierarchy.flat._uuid(member).casefold() in targets
               for container in (board, fp) for group in sx.children(container, 'group')
               for member in hierarchy._atoms(group, 'members'))


def _supply_locations(index, tree, baseline, lead):
    """Locate a displayed input on a single linked package. Never certify its source."""
    from . import pcb_route_worker as route
    net, ref, numbers, roles = lead
    if (not re.fullmatch(r'[A-Z]{1,6}[0-9]{1,6}', ref)
            or set(index['assembly'][ref]['flags']) - {'exclude_from_pos_files'}
            or not 1 <= len(numbers) <= 4 or len(set(numbers)) != len(numbers)
            or any(not re.fullmatch(r'[1-9][0-9]{0,4}', n) or roles[n][1] != 'power_in' for n in numbers)):
        return []
    expected = {n:name for name,ends in index['nets'].items() for r,n in ends if r == ref}
    if any(expected[n] != net for n in numbers):
        return []
    seen = None
    for board in (tree, baseline):
        labels, _ = saved_endpoint_labels(index, board, {ref:roles})
        if labels[ref] != expected:
            return []
        fp, = [f for f in sx.children(board, 'footprint') if route._footprint_reference(f) == ref]
        # Inspect board membership separately, even when the footprint bodies match.
        pads = {sx.unquote(row[1]):row for row in sx.children(fp, 'pad')}
        if _grouped_pad(board, fp, (pads[n] for n in numbers)):
            return []
        current = _footprint_body(board, fp)
        if seen is not None and current != seen:
            return []
        seen = current
    if any(pads[n][2] not in ('smd','thru_hole') for n in numbers):
        return []
    return [dict(reference=ref,number=n,uuid=single(pads[n], 'uuid').lower()) for n in numbers]


class _AssemblyChanged(ValueError):
    """Both inventories were checked. A difference must survive any fallback."""

    @classmethod
    def compare(cls, current, original):
        now, saved = current[0], original[0]
        # Both footprints must have unique identities and the same checked
        # schematic path before naming a specific field. Never quote its text.
        fields = (('value','value'), ('package','footprint'), ('flags','assembly options'),
                  ('description','description'), ('aliases','description fields'),
                  ('order_fields','ordering fields'))
        changed = sorted(ref for ref in now if now[ref] != saved[ref])
        difference = 'board-only artwork'
        if changed:
            ref = changed[0]
            difference = 'component data'
            if re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', ref) and sum(
                    key.casefold() == ref.casefold() for key in now) == 1:
                uid, actual = now[ref]
                prior, initial = saved[ref]
                field = ('footprint identity' if uid != prior else
                         next((label for k,label in fields if actual.get(k) != initial.get(k)), 'assembly data'))
                difference = ref + ' ' + field
        return cls(f'Changed since opening · {difference}.')


_RECHECK = 'Review the edit. Undo it if unintended, or reopen the updated saved project.'


def _review_assembly(index, tree, baseline, trees, *, ordering=None, mounting=None):
    """Share the pinned sheet proof, never a filtered board, with read-only pin checks."""
    if trees and tree and baseline and len(trees) == 1 and index.get('sheets') == 1:
        try:
            (name, root), = trees.items()
            views, drawings, expected, notes = _assembly_pair(
                index, tree, baseline, _ordering_root(index, name, root), mounting=mounting)
            if ordering is not None and _orderable_references(expected):
                ordering.update(notes, references=sorted(expected))
            return views, drawings
        except _AssemblyChanged:
            raise
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
            pass
    # An unsupported ordering field or fit override must not remove a
    # previously visible discrepancy. No drawing exemption on this path.
    if tree and baseline:
        def footprints(board):
            return ([sx.children(board, k) for k in ('variant', 'variants')],
                    [_footprint_body(board, fp) for fp in sx.children(board, 'footprint')])
        try:
            if footprints(tree) == footprints(baseline):
                return None, None
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
            pass
        raise _AssemblyChanged('Cannot match the current footprints to the opening snapshot.')
    return None, None


class _PartReview(NamedTuple):
    """Read-only dependencies of one finding. No project, job or edit authority survives this turn."""
    primary: tuple
    other: Optional[tuple]
    questions: tuple


def _part_review(index, tree, baseline, contact, targets, ordering):
    """Follow a matched part, never the wording of an answer or a guessed rail/return pair."""
    from . import fabrication
    net, ref, numbers, roles = contact
    questions = []
    if ref in ordering.get('references', ()):
        status, rows = fabrication.part_order_fields(ordering, ref)
        if status == 'answered':
            questions.extend(['Default BOM · ' + rows[0], *rows[1:]])
    if not questions:
        questions.append(f'{ref} · ordering identity unconfirmed. Check the assembly variant.')
    questions.append(f'Before changing {ref}, verify the fitted part, input limits and external wiring.')
    # Follow at most one other, unambiguous power-input group. It need
    # not be a return, even if its net is called GND. Exclude no-connects.
    groups = defaultdict(list)
    for label, ends in index['nets'].items():
        for part, number in ends:
            if part == ref and label != net and roles.get(number, ('', ''))[1] == 'power_in':
                groups[label].append(number)
    other = None
    if len(groups) == 1:
        label, pins = next(iter(groups.items()))
        if (re.fullmatch(r'[A-Za-z0-9_./+~-]{1,40}', label)
                and not set(numbers).intersection(pins)):
            try:
                pads = _supply_locations(index, tree, baseline, (label, ref, pins, roles))
            except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
                pads = []
            if pads:
                other = label, pads
    if groups and not other:
        questions.append(f'Check the other inputs on {ref} separately. Only the first net was matched for review.')
    return _PartReview((net, targets), other, tuple(questions))


def _first_review(index, tree, baseline, power, attention, functions, *, navigation=None, power_targets=None,
                  sheets=None, first_inputs=None, input_leads=None):
    """Choose one starting action. Keep independent findings and coverage in Details."""
    # KiCad can give several marked contacts one export label but give them
    # distinct pad labels. Keep the difference, never recommend joining them.
    marked = {net for net, terminals in index['nets'].items() if terminals and
              all(functions[r,n][1].endswith('+no_connect') for r,n in terminals)}
    changed, mounting, ordering = None, [], {}
    try:
        views, drawings = _review_assembly(index, tree, baseline, sheets[0] if sheets else None,
                                           mounting=mounting, ordering=ordering)
    except _AssemblyChanged as error:
        views = drawings = None
        changed = str(error)
    face, exchanges = [], []
    pins, pin_rows = project_pins(index, tree, baseline, attention=attention, marked=marked,
                                  face_review=face, exchanges=exchanges, functions=functions, drawings=drawings,
                                  mounting=mounting)
    missing = []
    order, parts = assembly_review(index, tree, baseline, missing_paths=missing, assembly_views=views)
    # An absent path changes the next investigation. Reuse this capture and
    # its parsed sheets, without guessing identity or choosing one land.
    lead = None
    if missing and sheets:
        trees, pages = sheets
        try:
            labels, examples = _unlinked_labels(index, trees, pages, tree, baseline, missing)
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
            parts.append('Unlinked labels could not be compared. Check the saved part and pad assignments in KiCad.')
        else:
            if examples:
                lead = examples[0].replace('\n',' · ')
                extra = [line for item in labels for line in item.splitlines()]
                if sum(len(line.encode()) for line in extra)<=6000 and all(len(line)<=700 for line in extra):
                    parts.extend(extra)
                else:
                    parts.append('For the full set of examples, ask “Check schematic links”.')
    unknown = sorted(set(index['unresolved']) | set(index['project_issues']))
    if not index.get('assembly'):
        order = 'No saved assembly information. Check the build variant in KiCad.'
    power_title, power_rows = power
    first_pins = 'pins' in attention or (pins and not pin_rows)
    # Keep gaps in the comparison visible even when another finding takes
    # precedence. No positive finding grants authority for a different check.
    notes = ['Opening snapshot · reopen after changes. No live schematic, ERC, DRC or copper continuity check.']
    if pins:
        if pins not in pin_rows:
            notes.append(pins)
    else:
        notes.append('No split or joined groups found among compared labels. Verify pin ownership separately.')
    notes.extend(pin_rows)
    notes.extend(face)
    notes.extend(line for line in power_title.splitlines() if line not in power_rows)
    notes.extend(power_rows)
    if unknown:
        notes.append('Unconfirmed schematic ownership · '+', '.join(unknown[:6])+(' …' if len(unknown)>6 else '.'))
    notes.append(order or ('See assembly details below.' if parts else 'No mismatch reported for compared assembly fields.'))
    notes.extend(parts)
    # Only the verified, unchanged pair may supply a parts question. Reuse
    # its observations; don't infer a shopping list from PCB labels.
    sourcing = ''
    if ordering and not unknown and not changed:
        refs = ordering['references']
        fields = ordering.get('assembly_fields', {})
        gaps = _group_ordering(refs, fields)
        if gaps:
            count = sum(map(len, gaps.values()))
            sourcing = f'Ordering fields to review · {count} of {len(refs)} BOM entries.'
            rows = [row for issue, names in gaps.items() for row in _ordering_gaps(issue, names)]
            notes.extend([sourcing, *(rows if len(rows) <= 6 else ['Ask “Check BOM sourcing” for the breakdown.']),
                          'Default BOM, recognized fields only. Check custom columns and assembly options.'])
    notes.append('Confirm footprint links, variants, ratings and actual sources before changing or ordering parts.')
    mechanical = 'mounting_only' in attention
    power_issue = attention.intersection({'power', 'trace_source'})
    focused = False
    if changed:
        attention.add('pin_coverage_hold')
        headline = [changed, _RECHECK]
        notes.insert(1, changed)
    elif mechanical:
        attention.add('pin_coverage_hold')
        if power_issue:
            headline = ['Start with the supply pins', *power_title.splitlines()[:3],
                        'Check the excluded mounting holes before synchronizing.']
        else:
            headline = ['Check the mounting holes', _mounting_note(mounting),
                        'Confirm they belong only on the PCB before synchronizing.']
    elif first_pins:
        attention.add('pin_coverage_hold')
        headline = ['Start with the pin assignments', pins]
        if exchanges:
            report, pair = exchanges[0]
            headline = report.splitlines()[:3]
            notes[1:1] = report.splitlines()
            if navigation is not None:
                navigation.extend(pair)
        elif pin_rows and pin_rows[0] != pins:
            headline.append(pin_rows[0])
        if face:
            headline.append(face[0])
        headline.append('Compare the pins in KiCad before updating the PCB.')
    elif power_issue:
        headline = ['Start with the supply pins', *power_title.splitlines()[:3]]
        if power_targets and 'power_hidden' not in attention:
            headline.append('Select the marked pad to inspect its PCB label.' if len(power_targets)==1 else
                            f'Step through {len(power_targets)} pads at this drawing point. Check each PCB label.')
        elif (first_inputs and navigation is not None and views and not unknown
              and not attention.intersection({'power_hidden', 'incomplete'})):
            try:
                targets = _supply_locations(index, tree, baseline, first_inputs[0])
            except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
                targets = []
            if targets:
                navigation.extend(targets)
                if input_leads is not None:
                    review = _part_review(index, tree, baseline, first_inputs[0], targets, ordering)
                    input_leads.append(review)
                    focused = True
                    # Coverage, exceptions and other supplies stay in the full findings.
                    headline = [*power_title.splitlines(), review.questions[0]]
                label = targets[0]['reference'] + '.' + targets[0]['number']
                headline.append(f'Select {label} to inspect the input on the PCB.' if len(targets) == 1 else
                                f'Select {label} to start stepping through the input pads.')
    elif order:
        headline = ['Start with the parts list', order]
    elif unknown or pins or parts:
        if pins:
            headline = ['Start with the board inventory', pins, 'Compare the listed items with the schematic.']
        elif unknown:
            headline = ['Some schematic identities are unconfirmed.', 'Ask “Check schematic links” before updating the PCB.']
        else:
            headline = ['Start with the parts list', 'Check the assembly details before ordering.']
    else:
        headline = ['Next, run KiCad ERC and DRC with schematic parity.', power_title.splitlines()[0]]
    if sourcing and not (power_issue or order or lead or (first_pins and not mechanical)):
        headline.append(sourcing + ' See findings.')
    if lead:
        if len(lead)<=350 and len(('\n'.join(headline)+lead).encode())<840:
            headline.append('Missing schematic link · compared by reference only. '+lead)
        else:
            headline.append('Missing schematic links. See the comparison by reference in findings.')
    if not focused:
        headline.append('Saved snapshot · see findings for pin, power and parts coverage.')
    if first_pins and not mechanical and power_issue:
        headline.insert(-1, 'Also check the supply wiring.')
    if 'incomplete' in attention:
        headline.insert(-1, 'Unnumbered pads remain unchecked.')
    if (any(len(line)>700 or not line.isprintable() for line in notes)
            or sum(len(line.encode()) for line in notes)>32000 or len('\n'.join(headline).encode())>1100):
        attention.add('power_hidden')
        return ('This review is too large to show together. Check pin assignments, power and parts separately.',
                [notes[0], 'Run KiCad DRC with parity. Ask “Check power connections” and “Check parts before ordering”.'])
    return '\n'.join(headline), notes


def _contact_symbols(root, parts, roles, *, counts=None):
    """The pin map alone cannot distinguish a duplicate placed pin or a variant."""
    if sx.children(root,'variant') or sx.children(root,'variants'):
        raise ValueError
    if counts is None:
        counts = _identities(root)
    result = {}
    for ref, expected in roles.items():
        stamp = parts[ref][2]
        symbol, = [s for s in sx.children(root,'symbol') if single(s,'uuid') == stamp]
        pins = sx.children(symbol,'pin')
        if (sx.children(symbol,'variant') or sx.children(symbol,'variants')
                or sorted(sx.unquote(p[1]) for p in pins) != sorted(expected)):
            raise ValueError
        for item in (symbol, *pins):
            key = hierarchy.flat._uuid(single(item,'uuid')).casefold()
            if counts[key] != 1 or not uuid.UUID(key).int:
                raise ValueError
        result[ref] = symbol
    return result


def _described_capacitor(index, parts, root, symbol, ref):
    """Literal declaration for the read-only distance display, never a verified part model."""
    library, value, _ = parts[ref]
    definition, = [s for s in sx.children(sx.one(root,'lib_symbols'),'symbol') if sx.unquote(s[1]) == library]
    placed = hierarchy.flat._properties(symbol)
    default = hierarchy.flat._properties(definition)
    label = placed['Description']
    if (default['Reference'] != 'C' or placed['Reference'] != ref
            or not re.fullmatch(r'(?:(?:unpolarized|non-polarized|ceramic) )?capacitor',label,re.I|re.ASCII)
            or default['Description'] != label or check.digest(label.encode()) != index['assembly'][ref]['description']
            or default['Value'] != value or placed['Value'] != value
            or default['Footprint'] != placed['Footprint']
            or any(sx.children(definition,key) for key in ('extends','variant','variants'))):
        raise ValueError


def _selected_contacts(index, parts, pins, trees, boards, ref, number, net, ordering, endpoints):
    """Find comparable contact pairs. Never guess which end supplies power."""
    from . import fabrication, native_intent, pcb_route_worker as route, wire_review as wire
    if index['sheets'] != 1 or pins[ref][number][2] != 'power_in':
        return '', []
    verify = wire._verified_roles(index,parts,pins,trees,supply_ref=ref,verify_fit=True)
    device = verify(ref)
    name,kind = device[number]
    if kind != 'power_in' or name not in ('VDD','VCC','VDDIO',*route.ANALOG_RETURNS):
        return '', []
    names = (route.ANALOG_RETURNS[name],) if name in route.ANALOG_RETURNS else ('VSS','GND')
    returns = [n for n,(label,k) in device.items() if label in names and k == 'power_in']
    if not returns or any(k != 'power_in' for label,k in device.values() if label in names):
        return '', []
    other, = {pins[ref][n][0] for n in returns}
    if net == other or any(not v or not v.isprintable() or len(v)>80 for v in (net,other)):
        return '', []
    # The export supplies candidates, never the verdict. Verify every numbered
    # contact on each named part in both captures, including non-power contacts.
    peers = {r for r,n in index['nets'][net] if r != ref}
    if len(peers)>64:
        return '', []
    root, = trees.values()
    counts = _identities(root)

    def check_part(key, contacts):
        _contact_symbols(root,parts,{key:contacts},counts=counts)
        prior = None
        for board in boards:
            read,_ = endpoints(board)
            fp, = [f for f in sx.children(board,'footprint') if route._footprint_reference(f)==key]
            body = _footprint_body(board,fp)
            if (not _pin_package(fp,index['components'][key]) or sx.children(fp,'variants')
                    or (prior is not None and prior!=body)
                    or read(key,contacts)!={n:row[0] for n,row in pins[key].items()}):
                raise ValueError
            # The netlist may suffix a pin function with its number. Require
            # literal marks on the physical terminals we show as Pin_N.
            if key!=ref:
                for pad in sx.children(fp,'pad'):
                    label,kind = contacts[sx.unquote(pad[1])]
                    if kind=='passive' and single(pad,'pinfunction')!=label:
                        raise ValueError
            prior = body

    pairs = {}
    for key in sorted(peers):
        if (not re.fullmatch(r'[A-Za-z]{1,12}[1-9][0-9]{0,7}',key)
                or not 2 <= len(pins[key]) <= 64 or index['assembly'][key]['flags']):
            continue
        ends = [sorted(n for n,values in pins[key].items() if values[0]==v) for v in (net,other)]
        if any(len(group)!=1 for group in ends):
            continue
        a,b = (group[0] for group in ends)
        if any(pins[key][n][2]!='passive' or pins[key][n][1] not in (f'Pin_{n}',f'Pin_{n}_{n}') for n in (a,b)):
            continue
        contacts = verify(key)
        if (any(contacts.get(n)!=(f'Pin_{n}','passive') for n in (a,b))
                or any(not re.fullmatch(r'[1-9][0-9]{0,4}',n) or role!=(f'Pin_{n}','passive')
                       for n,role in contacts.items() if role[1]!='no_connect')):
            continue
        try:
            check_part(key,contacts)
        except (ValueError, LookupError, TypeError, AttributeError):
            continue
        pairs[key] = a,b
    if not pairs or len(pairs)>12 or index['assembly'][ref]['flags']:
        return '', []
    check_part(ref,device)
    # The user can ask for details by reference. Untrusted field contents
    # never become a command, a source direction, or an ordering identity.
    cards, rows, follow = [], [], []
    for key,(a,b) in pairs.items():
        cards.append(f'{key}.{a} / {key}.{b}')
        row = f'{key}.{a} · {net}   /   {key}.{b} · {other}'
        if key in ordering.get('references',()):
            status, fields = fabrication.part_order_fields(ordering,key)
            if status=='answered':
                row += '   ·   ' + fields[0].removeprefix(key+' · ')
                question = f'Check sourcing for {key}'
                if native_intent.snapshot_order_subject(question)==key.upper():
                    follow.append(question)
        rows.append(row)
    if follow:
        rows.append(f'Recognized fields only. For a part record, ask “{follow[0]}”.')
    line = 'Supply / return contacts · ' + ', '.join(cards[:3])
    if len(cards)>3:
        line += f' (+{len(cards)-3} in findings)'
    mirrors = [(x,y) for x,(a,b) in pairs.items() for y,other_pair in pairs.items()
               if x<y and (b,a)==other_pair]
    if mirrors:
        x,y = mirrors[0]
        line += f'\nPin order differs on {x} and {y}. Check wiring.'
        rows.insert(0,'The same two net labels have reversed pin numbers on '+
                    ', '.join(f'{x} and {y}' for x,y in mirrors[:3])+
                    (' and other pairs.' if len(mirrors)>3 else '.')+
                    ' Check mating pinouts. Physical orientation and intended use are unknown.')
    elif len(set(pairs.values()))>1:
        rows.insert(0,'Supply and return pin numbers vary. Check each mating pinout separately.')
    rows.insert(0,'Numbered passive pairs · matching net labels in the saved schematic export and current PCB. '
                  'Run ERC and verify external wiring. Continuity and source direction unverified.')
    return line,rows


def _selected_bypass(index, parts, pins, trees, tree, baseline, ref, number, net, target, locations, endpoints):
    """After the source trace, compare just the proposed pair on the live board and saved sheet."""
    from . import pcb_route_worker as route, wire_review as wire
    try:
        if pins[ref][number][2]!='power_in' or index['sheets']!=1:
            return '', []
        verified = wire._verified_roles(index,parts,pins,trees,supply_ref=ref,verify_fit=True)
        role,kind = verified(ref)[number]
        if kind!='power_in' or role not in ('VDD','VCC',*route.ANALOG_RETURNS):
            return '', []
        codes = route._net_codes(tree)
        pads = [(fp,p,route._footprint_reference(fp)+'.'+sx.unquote(p[1]))
                for fp in sx.children(tree,'footprint') for p in sx.children(fp,'pad')
                if route._net_assignment(p,codes)[0]==net]
        if not 1<=len(pads)<=256:
            return '', []
        pair = []
        details = route._supply_pair(tree,pads,codes,target,net,explain=True,pairing=pair)
        if not pair:
            return '', details
        (ret,other,cap,leg,peer,supply_pm,return_pm,span), = pair
        if (pins[ref][ret][0]!=other or {leg,peer}!={'1','2'} or set(pins[cap])!={'1','2'}
                or pins[cap][leg][0]!=net or pins[cap][peer][0]!=other):
            raise ValueError
        roles = {ref: verified(ref), cap: verified(cap)}
        if any(roles[cap][n] not in (('~','passive'),('','passive')) for n in ('1','2')):
            raise ValueError
        root, = trees.values()
        symbols = _contact_symbols(root, parts, roles)
        described = cap not in index['capacitors']
        if described:
            # Some catalogue symbols have value-based names. Do not add them
            # to the shared capacitor index or grant calculation authority.
            _described_capacitor(index, parts, root, symbols[cap], cap)
        elif index['capacitors'][cap] != [pins[cap][n][0] for n in ('1','2')]:
            raise ValueError
        # Other parts can share the return plane, including unnumbered thermal bores.
        # Compare these endpoints only. Never announce whole-net parity or continuity.
        previous = None
        grouped = False
        for board in (tree,baseline):
            if sx.children(board,'variants'):
                raise ValueError
            read,holes = endpoints(board)
            keys = {}
            for key, ends in ((ref,(number,ret)), (cap,(leg,peer))):
                fp, = [f for f in sx.children(board,'footprint') if route._footprint_reference(f)==key]
                if sx.one(fp,'net_tie_pad_groups') or sx.children(fp,'variants') or index['assembly'][key]['flags']:
                    raise ValueError
                labels = read(key,roles[key],capacitor=(key==cap))
                if described and key == cap and _assembly_fields(fp)['description'] != index['assembly'][cap]['description']:
                    raise ValueError
                if key == cap:
                    grouped |= _grouped_pad(board, fp, (p for p in sx.children(fp,'pad') if sx.unquote(p[1]) == leg))
                if [labels[n] for n in ends]!=[net,other]:
                    raise ValueError
                keys[key] = (single(fp,'uuid'),{sx.unquote(p[1]):single(p,'uuid') for p in sx.children(fp,'pad')})
            if previous is not None and (keys,holes[other])!=previous:
                raise ValueError
            previous = keys,holes[other]
        scope = f'{ref}.{number}, {ref}.{ret} and {cap} · four pad assignments match the saved sheet.'
        if described:
            scope += ' Part type from matching project descriptions. Verify the fitted device and its intended use.'
        if holes[other]:
            scope += f' {holes[other]} unnumbered hole{"s" if holes[other]!=1 else ""} on {other} outside this comparison.'
            owners = {route._footprint_reference(f) for f in sx.children(tree,'footprint')
                      for pad in sx.children(f,'pad') if not sx.unquote(pad[1])
                      and route._net_assignment(pad,codes)[0]==other}
            if len(owners)==1:
                scope += _hole_location(tree,baseline,next(iter(owners)),other,holes[other])
        if grouped:
            scope += ' This pad is grouped. Inspect its location manually.'
        elif locations is not None and re.fullmatch(r'C[0-9]{1,6}',cap):
            locations.append(dict(reference=cap,number=leg,uuid=keys[cap][1][leg]))
        summary = (f'Current PCB · {cap} pad centres to {ref}.{number} and {ref}.{ret}\n'
                   f'Supply {route._span_mm(supply_pm)} · return {route._span_mm(return_pm)}. Distances only.')
        if span:
            summary += f'\nSupply tracks {route._span_mm(span[0])} · {span[1]} via transitions. Vertical travel excluded.'
        return summary, [scope, 'Current PCB geometry only. Other parts and connections unchecked.', *details]
    except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError, RecursionError):
        return ('', ['Bypass pairing unverified. Check the supply, return, values and pad links in both editors.'])


def _saved_width_review(baseline, project, cancelled, *, review=None, current=None, next_pads=None):
    """Use only the saved board and its own global floor. No inference from net names."""
    import json
    from decimal import Decimal
    from . import pcb_route_worker as route
    from autorouter import netclass
    try:
        settings = json.loads(project, object_pairs_hook=provenance._strict_object, parse_float=Decimal)
        value = settings['board']['design_settings']['rules']['min_track_width']
        if isinstance(value, Decimal):
            if not value.is_finite() or Decimal(str(float(value))) != value:
                raise ValueError
            value = float(value)
        floor = netclass._millimetres_to_nm(value, allow_zero=True)
        if floor > 2_000_000_000:
            raise ValueError
    except (KeyError, TypeError, ValueError, ArithmeticError, RecursionError):
        floor = None
    try:
        widths = route.board_widths(baseline, floor, cancelled) if floor else None
        if widths is None:
            reason = ('Saved track width limit unavailable. Check Constraints in Board Setup.' if floor is None else
                      'Board Setup has no positive minimum track width. Confirm shop limits before ordering.')
            notes = [reason, *route.drawn_width_summary(baseline, cancelled).splitlines()]
        else:
            notes = ['Saved PCB · Board Setup minimum only. Check custom rules and clearances with KiCad DRC.',
                     *widths.summary.splitlines()]
    except (ValueError, LookupError, TypeError, ArithmeticError):
        if cancelled():
            raise
        return '', ['Could not measure every saved track. Check widths with KiCad DRC.']
    # Follow leads, never a sentence in a generated answer. The first
    # contact and its peer IDs have already matched both PCB captures.
    # Only the saved board owns the minimum comparison. Reuse a measurement
    # within this turn when a second tool points to exactly the same net.
    measured = {}
    input_note = ''
    if review:
        evidence, minima = [], []
        for i, task in enumerate((review.primary, review.other)):
            if not task or cancelled():
                break
            current()
            name, targets = task
            try:
                reading = route.inspect_net(baseline, targets[0]['uuid'], name,
                                            related_endpoints=[t['uuid'] for t in targets[1:]])
            except (ValueError, LookupError, TypeError, ArithmeticError):
                evidence.append('Other input copper unavailable. Check it in KiCad.' if i else
                                'Input copper unavailable. Select the input pad and inspect its net in KiCad.')
            else:
                measured[name] = reading, {t['uuid'] for t in targets}
                if i:
                    evidence.append(f'Other power input · {name}. Confirm its purpose separately.')
                lead, rows = _input_copper(reading, targets, floor)
                if lead:
                    minima.append((name, min(row['width_nm'] for row in reading['widths'])))
                if not i:
                    input_note = lead
                evidence.extend(rows)
            current()
        if next_pads is not None and review.other and len(measured) == 2:
            next_pads.extend(review.other[1])
        if len(minima) == 2:
            # Show both comparisons only when both labels are complete and legible.
            if all(re.fullmatch(r'[A-Za-z0-9_./+~-]{1,24}', label) for label, _ in minima):
                input_note = 'Narrowest saved tracks · ' + ' · '.join(
                    f'{label} {route._mm(value)} mm' for label, value in minima)
                if not floor:
                    input_note += '\nNo width comparison. Confirm the Board Setup minimum.'
        notes[:0] = [*evidence, *review.questions,
                     'Check the feed and return in KiCad. Width alone cannot verify continuity or current capacity.']
    if widths is None or not widths.below or cancelled():
        return input_note, notes
    lead = (f'Saved copper · {route._mm(widths.narrowest_nm)} mm is below the '
            f'{route._mm(floor)} mm project minimum. Check widths in DRC.')
    # Follow one confirmed contact to determine the scale of the issue.
    # Equal minima may have different locations. Do not attribute the board
    # locator to this net or return a selection from a saved UUID.
    try:
        match = route.narrow_contact(baseline, widths.narrowest_nm)
        if match and re.fullmatch(r'[A-Za-z0-9_./+~-]{1,24}', match[1]):
            uid, name, side = match
            if name in measured and uid in measured[name][1]:
                net = measured[name][0]
            else:
                net = route.inspect_net(baseline, uid, name)
            if any(row['layer'] == side and row['width_nm'] == widths.narrowest_nm for row in net['widths']):
                below = sum(row['count'] for row in net['widths'] if row['width_nm'] < floor)
                total = net['segments'] + net['arcs']
                notes.append(f'One affected net · {name} · {below} of {total} sections below minimum. '
                             f'Check its {net["pads"]} assigned pads before changing copper.')
    except (ValueError, LookupError, TypeError, ArithmeticError):
        notes.append('Net detail unavailable. Use the measured track location in PCB Editor.')
    return lead, notes


def _input_copper(reading, targets, floor):
    """A saved net label is a scope for inspection, not evidence of drive."""
    from . import pcb_route_worker as route
    pins = ', '.join(t['reference']+'.'+t['number'] for t in targets)
    counts = (f"Saved PCB · {pins} · {reading['pads']} pads, {reading['segments']} segments, "
              f"{reading['arcs']} arcs, {reading['vias']} vias on this net label.")
    widths = reading['widths']
    if not widths:
        return '', [counts, 'No drawn tracks on this label. Check zones and actual connections in KiCad.']
    minimum = min(row['width_nm'] for row in widths)
    locations = sorted({row['layer'] for row in widths if row['width_nm'] == minimum})
    span = f"Input net minimum drawn width · {route._mm(minimum)} mm on {', '.join(locations)}."
    if floor:
        below = sum(row['count'] for row in widths if row['width_nm'] < floor)
        span += f' Sections below the Board Setup minimum · {below}.'
    follow = f"Saved input net at {pins} · narrowest track {route._mm(minimum)} mm. See findings."
    return follow, [counts, span]


def first_checks(index, sheets, staged, export, baseline, tree, project, locations, current, cancelled):
    """Plan one read-only review. Keep independent domains useful if a join is unsupported."""
    candidates, leads = [], []
    combined = snapshot_supply(sheets, staged, export, baseline, tree, None, '', '', 'first',
                               candidates, None, True, input_leads=leads)
    if combined is None:
        current()
        # Only an authenticated opening index may support an independent
        # parts check. Failure to read the actual evidence is fatal upstream.
        summary = 'Power and pin review incomplete. Verify schematic links in KiCad.'
        facts = ['Saved project only. No ERC, DRC or copper connectivity check.']
        if index.get('assembly') and index.get('sheets') == 1 and staged.name in sheets:
            title, rows = order_review(index, tree, baseline, saved_sheet=(staged.name, sheets[staged.name]))
            facts.extend(['Separate parts review', *title.splitlines(), *rows])
            summary += ' See findings for the separate parts review.'
    else:
        summary, facts = combined
        locations.extend(candidates)
    current()
    # Prefer keeping the existing coverage over starting an investigation
    # whose findings would displace it. Each headline has its own byte limit.
    room = 32000 - sum(len(line.encode()) for line in facts)
    review = (leads[0] if len(leads) == 1 and combined and candidates
              and leads[0].primary[1] == candidates and room >= 3200 else None)
    second = []
    issue, copper = _saved_width_review(baseline, project, cancelled, review=review, current=current,
                                        next_pads=second)
    current()
    title, rows = _merge_opening(summary, facts, issue, copper)
    # The first action still starts on the original finding. Only offer the
    # second group if both inspections and their visible evidence survived.
    # A label such as GND never identifies a return path by itself.
    if second and not cancelled() and rows == copper + facts:
        pads = candidates + second
        step = 'Next pad also visits ' + ', '.join(p['reference']+'.'+p['number'] for p in second)
        step += f' on {review.other[0]}.'
        expanded = title + '\n' + step
        if (len(expanded.encode()) <= 1100 and len(pads) <= 8
                and len({p['reference'] for p in pads}) == 1
                and len({p['number'] for p in pads}) == len({p['uuid'] for p in pads}) == len(pads)):
            locations.extend(second)
            title = expanded
    return title, rows


def _merge_opening(summary, facts, issue, copper):
    """Keep both warnings. Never abbreviate a reference, measurement or electrical condition."""
    room = 32000 - sum(len(row.encode()) for row in facts)
    heading = issue + '\n' + summary if issue else summary
    if len(heading.encode()) > 1100:
        copper = [issue, *copper] if issue else copper
        heading = summary
    if sum(len(row.encode()) for row in copper) <= room and len(heading.encode()) <= 1100:
        return heading, copper + facts
    if room >= 0 and len(heading.encode()) <= 1100:
        if issue and heading != summary:
            return heading, facts
        if not issue:
            return summary, facts
        if len(issue.encode()) <= room:
            return summary, [issue, *facts]
    # Even the short alert will not fit. Keep the original electrical
    # headline and state explicitly which detailed checks need reopening.
    note = 'Full findings exceed the pane limit. Check power, pin assignments and parts separately.'
    return summary, [note, *copper]


def snapshot_supply(sheets, staged, raw, baseline, tree, net, target, subject, operation, locations=None, confirmed=None,
                    allow_partial=False, *, input_leads=None):
    """One local question using the pinned opening export. Never rebind by reference alone."""
    from . import pcb_route_worker as route, wire_review as wire
    origin = 'Saved schematic at opening. Reopen after changes. No live sheet, ERC or electrical verification.'
    unavailable = 'Reopen the complete saved project to refresh the schematic export.'
    try:
        trees = {name:sx.parse(data.decode()) for name,data in sheets.items()}
        closure = hierarchy._instance_index(trees, staged.name)
        # Wiring roles can come from a shared sheet. Keep the stricter
        # calculation identities separate even when both use the same export.
        functions, wiring, calculated = {}, {}, {}
        overview = operation in ('overview', 'first')
        use_wiring = operation == 'supplies' or overview
        parts = wiring if use_wiring else calculated
        index = _index(staged, raw, closure, export_pins=functions,
                       role_sources=wiring if use_wiring else None, export_parts=calculated,
                       mark_power=overview and tree is not None)
        pins = defaultdict(dict)
        for name,ends in index['nets'].items():
            for key,number in ends:
                pins[key][number] = (name,*functions[key,number])
        if not _unique_page_links(trees, closure[1], index['components']):
            if overview and not (subject or target or net) and not index['components'] and index['project_issues']:
                return _unbound_power(index,calculated,pins,trees,closure[1],staged.name,origin)
            return None if allow_partial and operation == 'first' else (unavailable, [origin])
        if overview:
            if subject or target or net:
                raise ValueError
            attention = set()
            targets = [] if locations is not None else None
            first_inputs = [] if locations is not None and operation == 'first' else None
            power = _power_overview(index, parts, pins, trees, origin, tree=tree, baseline=baseline,
                                    attention=attention, targets=targets, first_review=operation=='first',
                                    first_inputs=first_inputs)
            navigation, follow = [], []
            answer = (_first_review(index, tree, baseline, power, attention, functions, navigation=navigation,
                                    power_targets=targets, sheets=(trees,closure[1]), first_inputs=first_inputs,
                                    input_leads=follow if input_leads is not None else None)
                      if operation=='first' else power)
            if locations is not None and 'power_hidden' not in attention:
                if navigation:
                    locations.extend(navigation)
                    if first_inputs and input_leads is not None and 'pin_coverage_hold' not in attention:
                        name, ref, numbers, _ = first_inputs[0]
                        if [(t['reference'], t['number']) for t in navigation] == [(ref, n) for n in numbers]:
                            input_leads.extend(task for task in follow if task.primary == (name, navigation))
                elif targets and 'pin_coverage_hold' not in attention:
                    locations.extend(targets)
            return answer
    except (ValueError, LookupError, AttributeError, TypeError, RecursionError):
        return None if allow_partial and operation == 'first' else (unavailable, [origin])

    if subject == 'selected':
        try:
            roots = _root_comparison(index, tree, baseline)
            drawings, ordering = None, {}
            if operation == 'supplies':
                _, drawings = _review_assembly(index, tree, baseline, trees, ordering=ordering)
            actual = _member_sets(tree, {net}, index['components'], root_paths=roots, drawings=drawings)[net]
            if (actual != _member_sets(baseline, {net}, index['components'], root_paths=roots, drawings=drawings)[net]
                    or set(actual)!=set(map(tuple,index['nets'][net]))):
                raise ValueError
            (ref,number), = [k for k,(_,ids) in actual.items() if target in ids]
            declared = index['assembly'][ref]
            selected_body = None
            for board in (tree, baseline):
                fp, = [f for f in sx.children(board,'footprint') if route._footprint_reference(f)==ref]
                # Independent of assembly proof. A second change to a drawing
                # must never hide a changed selected pad or pin function.
                if operation == 'supplies':
                    current = _footprint_body(board, fp)
                    if selected_body is not None and selected_body != current:
                        raise ValueError
                    selected_body = current
                observed = _assembly_fields(fp)
                if (not observed or not declared or _uncertain_fit(fp) or declared.get('fit_review')
                        or sx.children(board,'variant') or sx.children(board,'variants')
                        or not _pin_package(fp,index['components'][ref])
                        or any(observed[k]!=declared[k] for k in ('value','package','flags','path'))):
                    raise ValueError
            subject_note = f'From pad {ref}.{number} · tracing saved connections.'
        except _AssemblyChanged as error:
            return (f'{error}\nCannot verify the linked pad. {_RECHECK}',
                    [origin, 'The current assembly could not be confirmed. No part inferred.'])
        except (ValueError, LookupError, TypeError, AttributeError):
            example = 'Check startup on U5' if operation=='startup' else 'What powers U5?'
            return (f'Select a linked pad or name the schematic part directly, for example “{example}”',
                    [origin,'No part inferred. Ask “Check schematic links” to inspect the project.'])
    else:
        ref = subject
        subject_note = 'By schematic reference only. No PCB match assumed.'
    if ref not in index['components'] or ref in index['unresolved']:
        return f'Cannot identify {ref} uniquely. Check its reference and saved project.', [origin]
    if ref not in parts:
        if not use_wiring:
            return (f'{ref} is on the schematic. No estimate verified. Check the project instance and fitted part. '
                    f'Try “What powers {ref}?” for wiring only.',
                    [origin, subject_note, 'A calculation needs one project entry, matching sheet paths and a verified populated symbol.'])
        return f'Cannot verify a populated symbol for {ref}. Check the saved value, footprint and fitting options.', [origin, subject_note]
    traces = {}
    try:
        if operation=='startup':
            groups = wire._saved_startup(index, parts, pins, trees, ref)
        elif operation=='supplies':
            groups = wire._saved_power(index, parts, pins, trees, ref, traces=traces)
        elif operation=='setting':
            groups = wire._saved_component(index, pins, ('divider',ref), divider_source=(parts,trees))
        else:
            raise ValueError
    except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError) as error:
        detail = str(error) if isinstance(error,ValueError) and str(error).isprintable() and len(str(error))<250 else ''
        summary = f'Check {ref} on the saved schematic. No estimate verified.'
        if operation=='startup' and detail:
            summary += '\n'+detail
        return (summary, [origin, subject_note, detail or unavailable])
    rows = [origin, subject_note]
    for group in groups:
        rows.extend([group['title'], *group['note'].splitlines(), *group['rows']])
    if sum(len(v.encode()) for v in rows)>24000:
        return f'Open the saved schematic to inspect all of {ref}. Too many contacts for one answer.', [origin]
    summary = f'{ref} · saved schematic at opening. '+subject_note
    if operation=='startup':
        summary += '\n'+groups[0]['note']+'\nSee Details for timing limits. Boot behavior unverified.'
    elif operation=='setting':
        summary += '\n'+'\n'.join(groups[0]['note'].splitlines()[1:])
    else:
        summary += '\n'+' · '.join(g['title'] for g in groups[:4])
        if len(groups)>4:
            summary += f' and {len(groups)-4} more'
        # Only follow an unambiguous switch path. A rail name or the
        # displayed prose is never an instruction to run another operation.
        order = sorted(traces,key=lambda rail: subject=='selected' and rail!=net)
        for rail in order[:2]:
            summary += '\n'+traces[rail][0]
        if len(traces)==1:
            rail,(_,controller) = next(iter(traces.items()))
            if controller:
                note,extra = _linked_setting(index, pins, calculated, trees, rail, controller)
                if sum(len(v.encode()) for v in rows+extra)<=24000:
                    summary += '\n'+note
                    rows.extend(extra)
                else:
                    summary += f'\nAsk about {controller} separately for the complete setting check.'
        warnings = list(dict.fromkeys(w for group in groups for w in group.get('checks', ())))
        if warnings:
            summary += '\n' + warnings[0]
            if len(warnings)>1:
                summary += f' (+{len(warnings)-1} in Details)'
        if subject=='selected':
            focus = []
            inventories = {}
            def endpoints(board):
                if id(board) not in inventories:
                    inventories[id(board)] = _endpoint_reader(index,board)
                return inventories[id(board)]
            next_line,geometry = _selected_bypass(index, parts, pins, trees, tree, baseline, ref, number, net, target, focus, endpoints)
            extra = [line for row in geometry for line in row.splitlines()]
            if (all(line.isprintable() and len(line)<=700 for line in extra)
                    and sum(len(row.encode()) for row in rows+extra)<=24000):
                rows.extend(extra)
                if next_line:
                    summary += '\n'+next_line
                    if locations is not None:
                        locations.extend(focus)
            if pins[ref][number][2] == 'power_in':
                try:
                    line, cards = _selected_contacts(index, parts, pins, trees, (tree,baseline),
                                                     ref, number, net, ordering, endpoints)
                except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
                    line, cards = '', []
                if (line and len((summary+line).encode())<=980
                        and all(v.isprintable() and len(v)<=700 for v in cards)
                        and sum(len(v.encode()) for v in rows+cards)<=24000):
                    rows[2:2] = cards
                    summary += '\n'+line
                # Only exact label matches on the selected net in both PCBs
                # and the frozen export. Do not infer a source or fitted parts.
                peers = sorted(f'{r}.{n}' for r,n in actual if r != ref)
                if peers:
                    line = f'Other pad labels on {net} · ' + ', '.join(peers[:12])
                    if len(peers) > 12:
                        line += f' … ({len(peers)} total)'
                    line += '. Check wiring and assembly separately.'
                    if (line.isprintable() and len(line) <= 700 and
                            sum(len(v.encode()) for v in rows) + len(line.encode()) <= 24000):
                        rows.insert(2,line)
        summary += '\nShow findings for pins and checks. Actual drive unverified.'
    if confirmed is not None:
        # Bind only the question's subject, never another part mentioned in the answer.
        confirmed.append(subject)
    return summary, rows


def _unlinked_differences(ref, part, declared, fields, numbers, expected, assigned, index):
    """Compare literal records under one reference, never assign an owner to a pad."""
    def text(value):
        if not value:
            return '(empty)'
        return value if len(value)<=128 and value.isprintable() and '${' not in value else '(inspect in KiCad)'

    rows = []
    for key,label in (('value','Value'),('package','Footprint')):
        if fields[key] != declared[key]:
            rows.append(f'{ref} · {label} on PCB · {text(fields[key])}\n'
                        f'On schematic · {text(declared[key])}')
    # Prioritize conflicting labels on repeated lands and on assigned pads.
    # A terminal may be absent from the export. That is different from a
    # declared pin with a different net name, or a no-connect marker.
    choices = []
    pins = set(part['pins'])
    unassigned = []
    marked = set(index.get('export_no_connect',{}).get(ref,()))
    for pin in pins & numbers:
        key = ref,pin
        lands = assigned.get(key,())
        labels = Counter(row[2] for row in lands)
        sheet = expected.get(key)
        if not lands or not sheet or set(labels)=={sheet}:
            continue
        if len(lands)==1 and set(labels)=={''} and pin in marked and len(index['nets'][sheet])==1:
            unassigned.append(pin)
            continue
        choices.append((len(labels)==1, not any(labels), pin not in marked, -len(lands), pin, sheet, labels))
    differences = []
    for _,_,_,_,pin,sheet,labels in sorted(choices)[:5]:
        def group(label):
            n = labels[label]
            return f'{n} PCB pad' + ('s' if n>1 else '') + (' on '+text(label) if label else ' unassigned')
        land = ', '.join(group(name) for name in sorted(labels)[:3])
        if len(labels)>3:
            land += f' and {len(labels)-3} other labels'
        count = len(index['nets'][sheet])
        members = 'one pin' if count==1 else f'{count} pins'
        mark = ' KiCad export marks this pin no-connect.' if pin in marked else ''
        differences.append(f'{ref}.{text(pin)} · {land}.{mark} Sheet label · {text(sheet)} ({members} in export).')
    if len(choices)>5:
        differences.append(f'Check {len(choices)-5} more label differences on {ref} in KiCad.')
    if unassigned:
        shown = ', '.join(text(num) for num in sorted(unassigned)[:8])
        rows.append(f'{ref} · no PCB net and marked no-connect in the export · '+shown+
                    (f' and {len(unassigned)-8} more' if len(unassigned)>8 else ''))
    if '' in numbers:
        rows.append(f'{ref} · Unnumbered pads or holes are outside the pin comparison.')
    for absent,side in ((numbers-pins-{''},'PCB'),(pins-numbers,'schematic')):
        if absent:
            shown = ', '.join(text(num) for num in sorted(absent)[:6])
            rows.append(f'{ref} · {side} only · {shown}' + (' …' if len(absent)>6 else ''))
    return differences + rows


def _unlinked_labels(index, trees, pages, tree, baseline, missing):
    """Inspection leads only. Do not create, repair or return a footprint identity."""
    from . import pcb_route_worker as route
    if (not index or index.get('unresolved') or not index.get('assembly')
            or index.get('sheets') != len(pages) or not _unique_page_links(trees,pages,index['components'])):
        raise ValueError
    actual, _, assigned, ambiguous, _ = _checked_inventory(tree,baseline)
    if actual is None or ambiguous:
        raise ValueError

    def footprints(board):
        if sx.children(board,'variant') or sx.children(board,'variants'):
            raise ValueError
        return {route._footprint_reference(fp):fp for fp in sx.children(board,'footprint')}

    current, saved = footprints(tree), footprints(baseline)
    expected, live = _assignments(index, assigned)
    # A moved terminal disqualifies both groups, including their unchanged peers.
    suspect = set()
    for pin in expected.keys() | live.keys():
        if live.get(pin) != {expected.get(pin)}:
            suspect.add(expected.get(pin))
            suspect.update(live.get(pin, ()))
    groups = defaultdict(list)
    examples = []
    shown = 0
    agreed = 0
    for ref in missing:
        fp = current[ref]
        part = index['components'].get(ref)
        declared = index['assembly'].get(ref)
        fields = _assembly_fields(fp)
        if (not fields or fields!=_assembly_fields(saved[ref])
                or _uncertain_fit(fp)!=_uncertain_fit(saved[ref])):
            raise ValueError
        comparable = (part and declared and not declared.get('fit_review') and not _uncertain_fit(fp)
                      and declared['path']==part['path'] and declared['package']==part['footprint'])
        if not comparable:
            reason = 'Check reference and assembly variant'
        elif fields['flags'] or declared['flags']:
            reason = 'Check population or output exclusions'
        elif (not fields['value']
              or fields['value']!=declared['value'] or fields['package']!=declared['package']
              or fields['package']!=part['footprint']):
            reason = 'Check package or value'
        elif (not part['pins'] or not _pin_package(fp,part) or not _pin_package(saved[ref],part)
              or any(not expected.get((ref,pin)) or expected[ref,pin] in suspect for pin in part['pins'])):
            reason = 'Check numbered pads and net assignments'
        elif any(sx.one(fp,k) and single(fp,k)!=part[key] for k,key in (('sheetfile','file'),('sheetname','sheet'))):
            reason = 'Check the saved page name and file'
        else:
            reason = 'Compare by hand on '+part['sheet']
            agreed += 1
        groups[reason].append(ref)
        if shown<3 and ref in actual and comparable and not fields['flags'] and not declared['flags']:
            differences = _unlinked_differences(ref, part, declared, fields, actual[ref][1],
                                                 expected, assigned, index)
            if differences:
                examples.extend(differences)
                shown += 1
    rows = [f'{agreed} of {len(missing)} share reference, value, package, numbered pads and named pin groups. '
            'No schematic identity verified.']
    for reason,refs in sorted(groups.items())[:12]:
        more = f' and {len(refs)-6} more' if len(refs)>6 else ''
        rows.append(f'{reason} · {len(refs)} · '+', '.join(sorted(refs)[:6])+more)
    if len(groups)>12:
        rows.append('More groups omitted. Inspect all sheets in KiCad.')
    if examples:
        rows.extend(examples)
        rows.append('Examples from up to three references. A name alone cannot establish a connection, no-connect '
                    'mark or intended wiring. Confirm the symbol, footprint and pin numbers before updating.')
    return rows, examples


def sheet_review(sources, root_name, tree, baseline, *, index=None):
    """Diagnose literal project tags and page names. No link repair or connectivity authority."""
    from . import pcb_route_worker as route

    def anchors(board):
        # A session holds an opening PCB and a KiCad capture. The latter
        # cannot inherit a link from an earlier version of the footprint.
        counts = _identities(board)
        rows, refs, seen, holes = {}, set(), set(), {}
        for fp in sx.children(board,'footprint'):
            ref = route._footprint_reference(fp)
            if ref == 'REF**':
                # Anonymous board holes cannot participate in a reference join.
                # Require identical records, including their pad and geometry.
                hole = _anonymous_hole(fp, counts)
                if not hole or hole in holes:
                    raise ValueError
                holes[hole] = fp
                continue
            if not ref or not re.fullmatch(r'[a-zA-Z]{1,8}[a-zA-Z0-9_-]{0,31}',ref):
                raise ValueError
            uid = hierarchy.flat._uuid(single(fp,'uuid')).casefold()
            if ref.casefold() in refs or counts[uid]!=1 or not uuid.UUID(uid).int:
                raise ValueError
            refs.add(ref.casefold())
            path = single(fp,'path') if sx.one(fp,'path') else ''
            if path and path.casefold() in seen:
                raise ValueError
            seen.add(path.casefold())
            rows[ref] = (uid, path, single(fp,'sheetfile') if sx.one(fp,'sheetfile') else '',
                         single(fp,'sheetname') if sx.one(fp,'sheetname') else '')
        return rows, holes

    def describe(refs):
        shown = []
        for ref in sorted(refs):
            if sum(len(r)+2 for r in shown)+len(ref)>320:
                break
            shown.append(ref)
        extra = len(refs)-len(shown)
        return ', '.join(shown) + (f' and {extra} more' if extra else '')

    def literal(text):
        return text if text.isprintable() and 0<len(text)<=80 else '(check in KiCad)'

    try:
        original, holes = anchors(baseline)
        if not original or (original, holes)!=anchors(tree):
            return 'PCB links changed. Reopen the saved snapshot before comparing sheets.', []
        trees = {name:sx.parse(data.decode()) for name,data in sources.items()}
        _, pages, _, root, project = hierarchy._instance_index(trees,root_name)
        by_path = {row['ids']:row for row in pages}
        if len(by_path)!=len(pages):
            raise ValueError
        symbols = {(name,single(item,'uuid')):item for name,page in trees.items()
                   for item in sx.children(page,'symbol')}
        members, skipped, groups, shared = {}, [], defaultdict(set), set()
        for ref,(_,path,filename,title) in original.items():
            try:
                levels = path.split('/')
                if len(levels)<2 or levels[0]:
                    raise ValueError
                page = by_path[tuple(levels[1:-1])]
                target = '/'+''.join(name+'/' for name in page['names'])
                item = symbols[page['file'],levels[-1]]
                # Only the literal tag on the selected full path is of interest.
                # Other projects on this shared drawing are not evidence for it.
                address = '/'+root+path.rsplit('/',1)[0]
                matches = []
                projects = sx.children(sx.one(item,'instances'),'project')
                for block in projects:
                    tag = sx.unquote(block[1])
                    rows = hierarchy._instance_paths(['symbol',['instances',block]],tag,('reference','unit'))
                    if address in rows:
                        matches.append((tag,rows[address]))
                (owner, binding), = matches
                if (binding!=dict(reference=ref,unit=single(item,'unit')) or filename!=page['file']
                        or not title or not re.fullmatch(r'[1-9][0-9]*',binding['unit'])):
                    raise ValueError
                members[ref] = dict(file=filename,path=path,sheet=target)
                if len(projects)>1:
                    shared.add(ref)
                if owner!=project:
                    groups['project',owner,project].add(ref)
                if title!=target:
                    groups['page',title,target].add(ref)
            except (ValueError, LookupError, TypeError, AttributeError):
                skipped.append(ref)
        missing = [ref for ref,(_,path,_,_) in original.items() if not path]
        if not _unique_page_links(trees,pages,members) and (members or not missing):
            raise ValueError
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return ('Sheet comparison unavailable. Check the saved footprint and symbol links in KiCad.',
                ['Match each footprint to a unique reference and a saved schematic instance.'])

    affected = set().union(*groups.values())
    details = [f'{len(members)} of {len(original)} footprint paths compared across {len(pages)} saved sheet instances.',
               'Opening snapshot only. Reopen after changes. Only unique symbol links qualify. Wiring and electrical behavior unchecked.']
    for (kind,observed,expected), refs in sorted(groups.items())[:10]:
        if kind=='page':
            issue = f'PCB “{literal(observed)}” · sheet “{literal(expected)}”'
        else:
            tag = f'“{literal(observed)}”' if observed else 'blank'
            issue = f'Symbol project {tag} · open project “{literal(expected)}”'
        details.append(f'{issue} · {len(refs)} · {describe(refs)}')
    if len(groups)>10:
        details.append(f'Check {len(groups)-10} further groups in KiCad.')
    if shared:
        details.append(f'{len(shared)} with multiple project entries · {describe(shared)}. '
                       'Only the current instance path was compared. Some part calculations require a single project entry.')
    examples = []
    if missing:
        try:
            labels, examples = _unlinked_labels(index, trees, pages, tree, baseline, missing)
            details.extend(labels)
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
            details.append('Label comparison unavailable. Reopen the complete saved project and check pad assignments.')
        details.append('Before synchronizing, save a copy. Compare parts and their pins in both editors. '
                       'Review KiCad’s proposed replacements on the copy before applying any changes.')
    unresolved = set(skipped).difference(missing)
    if unresolved:
        details.append('Path or reference unresolved · '+describe(unresolved))
    if affected:
        counts = []
        for kind,topic in (('project','project tag'),('page','page name')):
            count = sum(len(refs) for key,refs in groups.items() if key[0]==kind)
            if count:
                counts.append(f"{count} {topic}" + ("s" if count!=1 else ""))
        noun = "footprint needs" if len(affected)==1 else "distinct footprints need"
        headline = f'{len(affected)} {noun} review · '+', '.join(counts)+'.'
        details.append('A part can have both issues. Check the original project and renamed sheets before updating the PCB.')
    else:
        headline = 'No different project tag or page name found on the compared footprint links.'
    if missing:
        count = len(missing)
        issue = (f'{count} footprints have no schematic path' if count>1 else f'{missing[0]} has no schematic path')
        details.insert(0, issue+(' · '+describe(missing) if count>1 else '.'))
        if examples:
            headline = (issue+'. Compared by reference only.\n'+examples[0]
                        +'\nCheck the part and pad assignments before updating the PCB.'
                        + (' '+headline if affected else ''))
        else:
            headline = issue+'. Check links before updating the PCB.' + (' '+headline if members else '')
    if unresolved:
        count = len(unresolved)
        headline += f' {count} ' + ('link' if count==1 else 'links') + ' unchecked.'
    if shared:
        count = len(shared)
        headline += f' {count} ' + ('symbol has' if count==1 else 'symbols have') + ' multiple project entries. See Details.'
    if holes:
        amount = '1 unassigned mounting hole' if len(holes)==1 else f'{len(holes)} unassigned mounting holes'
        headline += f' {amount} counted separately.'
        details.insert(0, f'{len(original)+len(holes)} footprints total · {amount} marked REF**. '
                          'No net or schematic path. Check their purpose before synchronizing.')
    return headline, details


def _excluded_drawing(tree, fp, ref, ids):
    """Require a complete padless polygon drawing, including any local group."""
    if _order_fields(fp, exported=False) != {}:
        raise ValueError(UNAVAILABLE)
    for key in ('tags', 'descr'):
        if sx.children(fp, key):
            single(fp, key)
    group = sx.one(fp, 'group')
    if group:
        polygons = {single(row, 'uuid') for row in sx.children(fp, 'fp_poly')}
        gid = hierarchy.flat._uuid(single(group, 'uuid')).casefold()
        members = hierarchy._atoms(group, 'members')
        if (len(group) != 4 or group[1] != '""' or ids[gid] != 1 or not uuid.UUID(gid).int
                or len(members) != len(polygons) or set(members) != polygons):
            raise ValueError(UNAVAILABLE)
    mark = [v for v in fp if not (isinstance(v, list) and v[0] in ('tags', 'descr', 'group'))]
    key = _board_graphic(tree, mark, ref, ids)
    return key, _footprint_body(tree, fp)


def _footprint_body(tree, fp):
    """Only KiCad's exact, leading export header may differ between the captures."""
    body = fp[2:]
    if sx.children(fp, 'version'):
        headers = [sx.one(tree, k) for k in ('version', 'generator', 'generator_version')]
        if not all(headers) or body[:3] != headers:
            raise ValueError(UNAVAILABLE)
        body = body[3:]
    return fp[1], body


def _mounting_note(refs):
    names = ', '.join(refs[:6]) + (' …' if len(refs) > 6 else '')
    return f'{names} · unplated, no net, excluded from BOM and positions. Outside the schematic export.'


def _ordering_hole(fp, ids):
    """Corroborate the actual pad and exclusions, never infer from a reference prefix."""
    pads = sx.children(fp, 'pad')
    return (len(pads) == 1 and pads[0][1:4] == ['""', 'np_thru_hole', 'circle']
            and len(pads[0]) == 9 and len(sx.children(fp, 'attr')) == 1
            and all(isinstance(v, list) and v and v[0] in {
                'version', 'generator', 'generator_version', 'layer', 'at', 'uuid', 'tags', 'descr',
                'property', 'attr', 'fp_text', 'fp_circle', 'pad', 'embedded_fonts', 'locked',
                'duplicate_pad_numbers_are_jumpers'} for v in fp[2:])
            and _order_fields(fp, exported=False) == {}
            and _anonymous_hole(fp, ids, export_mark=True) is not None)


def _ordering_board(tree, index, reserved, *, classify_holes=False):
    """Read-only BOM view. Excluded polygon lettering can have repeated labels.

    Never pass this filtered view to pin, routing, placement or output checks.
    """
    from . import pcb_route_worker as route
    view, drawings, linked, holes = [], {}, {}, {}
    ids = _identities(tree)
    if sx.children(tree, 'variants') or sx.children(tree, 'variant'):
        raise ValueError(UNAVAILABLE)
    for fp in tree:
        if not isinstance(fp, list) or fp[0] != 'footprint':
            view.append(fp)
            continue
        ref = route._footprint_reference(fp)
        uid = hierarchy.flat._uuid(single(fp, 'uuid')).casefold()
        if (not ref or ids[uid] != 1 or not uuid.UUID(uid).int or _uncertain_fit(fp)
                or sx.children(fp, 'variants') or sx.children(fp, 'variant')):
            raise ValueError(UNAVAILABLE)
        if (classify_holes and ref.casefold() not in reserved
                and re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', ref) and _ordering_hole(fp, ids)):
            if ref.casefold() in holes:
                raise ValueError(UNAVAILABLE)
            holes[ref.casefold()] = ref, _footprint_body(tree, fp)
            continue
        if 'board_only' not in sx.one(fp, 'attr', [])[1:]:
            actual = _assembly_fields(fp)
            if (not actual or ref in linked or ref not in index['components']
                    or actual['path'] != index['components'][ref]['path']
                    or actual['order_fields'] is None):
                raise ValueError(UNAVAILABLE)
            linked[ref] = uid, actual
            view.append(fp)
            continue
        if ref.casefold() in reserved:
            raise ValueError(UNAVAILABLE)
        drawings[uid] = _excluded_drawing(tree, fp, ref, ids)
    if holes and any(route._footprint_reference(fp).casefold() in holes
                     for fp in sx.children(tree, 'footprint') if 'board_only' in sx.one(fp, 'attr', [])[1:]):
        raise ValueError(UNAVAILABLE)
    if set(linked) != set(index['assembly']):
        raise ValueError(UNAVAILABLE)
    return view, (linked, drawings), holes


def _ordering_sheet(index, name, raw):
    """Bind the active flat sheet to the frozen netlist, including sheet-only BOM entries."""
    if not raw or check.digest(raw) != index['files'][name]:
        raise ValueError(UNAVAILABLE)
    return _ordering_root(index, name, sx.parse(raw.decode()))


def _ordering_root(index, name, tree):
    if (index['sheets'] != 1
            or index['unresolved'] or set(index['components']) != set(index['assembly'])):
        raise ValueError(UNAVAILABLE)
    if not _verified_root_paths(tree, name, index['components']):
        raise ValueError(UNAVAILABLE)
    ids = _identities(tree)
    root = '/' + hierarchy.flat._uuid(single(tree, 'uuid'))
    if ids[root[1:].casefold()] != 1 or not uuid.UUID(root[1:]).int:
        raise ValueError(UNAVAILABLE)
    project = Path(name).stem
    seen, placed, view = set(), set(), []
    definitions = sx.children(sx.one(tree, 'lib_symbols'), 'symbol')
    for symbol in tree:
        if not isinstance(symbol, list) or symbol[0] != 'symbol':
            view.append(symbol)
            continue
        bindings = _snapshot_bindings(symbol, project, root)
        ref = hierarchy._ref(bindings[root]['reference'])
        props = hierarchy.flat._properties(symbol)
        uid = hierarchy.flat._uuid(single(symbol, 'uuid')).casefold()
        if (set(bindings) != {root} or props['Reference'] != ref or ref.casefold() in seen
                or ids[uid] != 1 or not uuid.UUID(uid).int or sx.children(symbol, 'variants')
                or _uncertain_fit(symbol) or _order_fields(symbol, exported=False) is None):
            raise ValueError(UNAVAILABLE)
        seen.add(ref.casefold())
        if ref.startswith('#'):
            lib = single(symbol, 'lib_id')
            definition, = [d for d in definitions if sx.unquote(d[1]) == lib]
            if not sx.one(definition, 'power') or props.get('Footprint'):
                raise ValueError(UNAVAILABLE)
        elif single(symbol, 'on_board') == 'yes':
            source = index['assembly'][ref]
            if (not source or source.get('fit_review') or source['path'] != '/' + single(symbol, 'uuid')
                    or source['path'] != index['components'][ref]['path']
                    or source['value'] != props['Value'] or source['package'] != props['Footprint']
                    or source['order_fields'] != _order_fields(symbol, exported=False)
                    or ('dnp' in source['flags']) != (single(symbol, 'dnp') == 'yes')
                    or ('exclude_from_bom' in source['flags']) != (single(symbol, 'in_bom') == 'no')):
                raise ValueError(UNAVAILABLE)
            placed.add(ref)
        groups = sx.one(symbol, 'instances')
        active, = [block for block in sx.children(groups, 'project') if sx.unquote(block[1]) == project]
        view.append([['instances', active] if item is groups else item for item in symbol])
    if placed != set(index['assembly']):
        raise ValueError(UNAVAILABLE)
    return view, seen


def _assembly_pair(index, tree, baseline, root, *, mounting=None):
    from . import fabrication_readback
    sheet, reserved = root
    actual, current, holes = _ordering_board(tree, index, reserved, classify_holes=mounting is not None)
    saved, original, prior = _ordering_board(baseline, index, reserved, classify_holes=mounting is not None)
    if holes != prior:
        raise _AssemblyChanged('Changed since opening · mounting hole data.')
    if current != original:
        raise _AssemblyChanged.compare(current, original)
    # Apply the same root, variant and part checks to both entry points.
    expected, notes = fabrication_readback._part_data(actual, sheet)
    if mounting is not None:
        mounting.extend(sorted(ref for ref, body in holes.values()))
    return (actual, saved), current[1] or None, expected, notes


def _orderable_references(refs):
    return bool(refs) and all(re.fullmatch(r'[A-Za-z]{1,12}[0-9]{1,8}', r) for r in refs)


def _group_ordering(refs, fields):
    from . import fabrication
    gaps = defaultdict(list)
    for ref in refs:
        issue = fabrication._order_gap(fields.get(ref, {}))
        if issue:
            gaps[issue].append(ref)
    return gaps


def _ordering_gaps(issue, names):
    """Pack only exact runs within one finding. Never imply an absent reference."""
    def key(name):
        prefix, digits = re.fullmatch(r'([A-Za-z]+)([0-9]+)', name).groups()
        return prefix, len(digits) if digits.startswith('0') else 0, int(digits)

    runs = []
    for name in sorted(names, key=key):
        prefix, padding, n = key(name)
        if runs and (prefix, padding, n - 1) == key(runs[-1][-1]):
            runs[-1].append(name)
        else:
            runs.append([name])
    entries = []
    for run in runs:
        if len(run) > 4:
            entries.append((run[0] + '–' + run[-1], len(run)))
        else:
            entries.extend((name, 1) for name in run)
    for start in range(0, min(len(entries), 40), 10):
        yield issue + ' · ' + ', '.join(text for text, _ in entries[start:start+10])
    if len(entries) > 40:
        omitted = sum(n for _, n in entries[40:])
        yield f'{omitted} more. Check the complete list in KiCad.'


def _snapshot_ordering(index, tree, baseline, saved_sheet, subject=None):
    from . import fabrication
    mounting = []
    views, drawings, expected, notes = _assembly_pair(
        index, tree, baseline, _ordering_sheet(index, *saved_sheet), mounting=mounting)
    exclusions = [_mounting_note(mounting)] if mounting else []
    refs = sorted(expected)
    if not _orderable_references(refs):
        raise ValueError(UNAVAILABLE)
    offboard = sorted(set(refs).intersection(notes['excluded_from_board']))
    fields = notes.get('assembly_fields', {})
    absent = sum('MPN' not in fields.get(r, {}) for r in refs)
    headline = f'PCB + schematic · {absent} of {len(refs)} BOM entries lack a recognized manufacturer part number.'
    if subject and subject != 'all':
        status, lines = fabrication.part_order_fields(dict(notes, references=refs), subject)
        if status == 'answered':
            location = 'Schematic only' if subject.casefold() in {r.casefold() for r in offboard} else 'Linked PCB part'
            lines.insert(1, location + ' · recognized fields only. Check custom columns in KiCad.')
        # Keep the project-wide assembly and pin warnings below, but avoid
        # burying a single part in the missing field list for every other part.
        return views, drawings, lines[0], [*lines[1:], headline, *exclusions, 'For the full list, ask “Check BOM sourcing”.']
    gaps = _group_ordering(refs, fields)
    pcb_only = [r for r in refs if fields.get(r, {}).get('MPN', {}).get('source') == 'PCB only']
    rows = [f'Default BOM · {len(refs) - len(offboard)} on board · {len(offboard)} schematic only.']
    rows.extend(exclusions)
    if pcb_only:
        rows.append(f'Part number on PCB only · {len(pcb_only)}' + fabrication._example_refs(pcb_only)
                    + '. Check the schematic parts list separately.')
    if offboard:
        rows.append('Schematic only · check whether to order' + fabrication._example_refs(offboard) + '.')
    if drawings:
        rows.append(f'{len(drawings)} board-only drawings excluded from BOM and positions.')
    from autorouter.native_action import ordering_fields_question
    for ref in [*next(iter(gaps.values()), []), *refs]:
        prompt = f'Check sourcing for {ref}'
        if ordering_fields_question(prompt) == ref.upper():
            rows.append(f'For one part, ask “{prompt}”.')
            break
    for issue, names in gaps.items():
        rows.extend(_ordering_gaps(issue, names))
    rows.append('Recognized fields only. Check other column names in KiCad. Vendor IDs alone do not confirm a manufacturer number.')
    return views, drawings, headline, rows


def order_review(index, tree, baseline, *, saved_sheet=None, subject=None):
    """Read the saved project's ordering risks without approving a part or an order."""
    if not index or not index.get('assembly'):
        return UNAVAILABLE, ['Reopen a saved project with the matching schematic.']
    scope, coverage, views, drawings = '', [], None, None
    changed = None
    if saved_sheet and index.get('sheets') == 1:
        try:
            views, drawings, scope, coverage = _snapshot_ordering(index, tree, baseline, saved_sheet, subject)
        except _AssemblyChanged as error:
            changed = str(error)
            coverage = ['Full BOM field count unavailable. ' + changed]
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
            coverage = ['Full BOM field count unavailable. Check the active project, part links and assembly options in KiCad.']
    if subject and not scope:
        coverage = ['Ordering fields unavailable for this request. Verify a single saved root sheet and its PCB links.']
    headline, rows = assembly_review(index, tree, baseline, assembly_views=views)
    if changed:
        # Keep any independent pin and population findings visible below.
        rows = [*coverage, *([headline] if headline else []), *rows]
        headline = changed + '\nOrdering check paused. ' + _RECHECK
        coverage = []
    if headline and not rows:
        if coverage and not scope:
            headline = 'BOM count unavailable. ' + headline
        return headline, [*coverage, 'Reopen the saved project and check the build variant in KiCad.']
    pin_issue, pins = project_pins(index, tree, baseline, drawings=drawings)
    unknown = sorted(index['unresolved'])
    if unknown:
        more = f' and {len(unknown)-6} more' if len(unknown) > 6 else ''
        rows.insert(0, 'Unconfirmed schematic ownership · ' + ', '.join(unknown[:6]) + more + '.')
    if scope:
        headline = (headline + ' ' if headline else '') + scope
    elif coverage and not headline:
        headline = 'Full BOM field count unavailable. Choose Show findings to check project links and assembly options.'
    if not headline:
        headline = ('Check the assembly differences and incomplete comparisons in Details.' if rows
                    else 'No difference found in the matched default assembly fields.')
    if pin_issue and pin_issue not in pins:
        rows.append(pin_issue)
    if (unknown or pin_issue or pins) and 'Choose Show findings' not in headline:
        if not headline.endswith(('.', '?', '!')):
            headline += '.'
        headline += ' Choose Show findings to review project links.'
    return headline, [
        'Project-wide · saved snapshot. Reopen after changes. Unsaved source edits are outside this check.',
        *coverage, *rows, *pins,
        'Verify the intended build, package and manufacturer part numbers before ordering. '
        'Supplier data, availability and electrical suitability are unverified.'
    ]


def _root_table(tree):
    """KiCad 6 saved one instance table on the root, without a project name.

    Bind all rows to one physical drawing before accepting a pin census. The
    table cannot substitute for project ownership in edits or output checks.
    """
    if (sx.children(tree,'sheet') or sx.children(tree,'variant')
            or sx.one(tree,'sheet_instances') != ['sheet_instances',['path','"/"',['page','"1"']]]):
        raise ValueError(UNAVAILABLE)
    rows = sx.one(tree,'symbol_instances')
    symbols = sx.children(tree,'symbol')
    if not rows or not symbols or len(rows) != len(symbols)+1:
        raise ValueError(UNAVAILABLE)
    by_path = {}
    for row in rows[1:]:
        if (not isinstance(row,list) or len(row)!=6 or row[0]!='path'
                or not isinstance(row[1],str) or sx.unquote(row[1]) in by_path):
            raise ValueError(UNAVAILABLE)
        by_path[sx.unquote(row[1])] = row
    ids, refs, bindings = _identities(tree), set(), {}
    for symbol in symbols:
        uid = hierarchy.flat._uuid(single(symbol,'uuid'))
        row = by_path.get('/'+uid)
        if (not row or ids[uid.casefold()] != 1 or not uuid.UUID(uid).int
                or any(sx.children(symbol,k) for k in ('instances','variant','lib_name','convert','body_style'))
                or single(symbol,'unit') != '1' or single(row,'unit') != '1'):
            raise ValueError(UNAVAILABLE)
        props = hierarchy.flat._properties(symbol)
        ref = single(row,'reference')
        if (not ref or ref.casefold() in refs or props.get('Reference') != ref
                or props.get('Value') != single(row,'value')
                or props.get('Footprint','') != single(row,'footprint')):
            raise ValueError(UNAVAILABLE)
        refs.add(ref.casefold())
        if ref.startswith('#'):
            if not single(symbol,'lib_id').startswith('power:') or single(row,'footprint'):
                raise ValueError(UNAVAILABLE)
            continue
        if (not single(row,'footprint') or single(symbol,'on_board')!='yes'
                or any(sx.children(pin,'alternate') for pin in sx.children(symbol,'pin'))):
            raise ValueError(UNAVAILABLE)
        bindings[uid] = (ref,single(row,'value'),single(row,'footprint'))
    if not bindings:
        raise ValueError(UNAVAILABLE)
    return bindings


def _snapshot_bindings(symbol, project, instance):
    """Keep a different project's annotations isolated from this PCB snapshot."""
    rows, unnamed = hierarchy._read_symbol_paths(symbol, project, instance)
    # The board needs a named, exact project and unit. A drawing trace alone
    # can display a pin when only the complete instance path matches.
    if unnamed or not project or rows[instance]['unit'] != '1' or single(symbol, 'unit') != '1':
        raise ValueError(UNAVAILABLE)
    return rows


def _schematic_part(comp, symbol, project, paths, instance, ref):
    """Nominal calculations can use a unique sheet-local source, never establish PCB ownership."""
    try:
        entry, = sx.children(sx.one(symbol, 'instances'), 'project')
        owner = sx.unquote(entry[1])
        if owner not in ('', project):
            return None
        rows = hierarchy._instance_paths(symbol, owner, ('reference', 'unit'))
        if (set(rows) != paths or rows[instance] != {'reference':ref, 'unit':'1'}):
            return None
        return _populated_part(comp, symbol, ref)
    except (ValueError, KeyError, TypeError, IndexError):
        return None


def _populated_part(comp, symbol, ref, *, legacy_label=False):
    """Check exported fields after the caller has bound the exact project and instance."""
    try:
        if (single(symbol, 'unit') != '1' or single(symbol, 'on_board') != 'yes'
                or {'dnp', 'exclude_from_bom'}.intersection(_export_flags(comp))
                or not (legacy_label and not sx.children(symbol,'dnp') or single(symbol, 'dnp')=='no')
                or single(symbol, 'in_bom') != 'yes'):
            return None
        library = sx.one(comp, 'libsource')
        part = single(library, 'part')
        value = single(comp, 'value')
        if single(symbol, 'lib_id') != single(library, 'lib') + ':' + part:
            return None
        for name, expected in [('Reference',ref), ('Value',value)]:
            prop, = [row for row in sx.children(symbol, 'property')
                     if sx.unquote(row[1]).casefold() == name.casefold()]
            if sx.unquote(prop[2]) != expected:
                return None
        return part, value
    except (ValueError, KeyError, TypeError, IndexError):
        return None


def _part_fields(node, *, exported):
    """Read a bounded set of literal fields. MFR alone has no standard part-number meaning."""
    aliases = {'lcsc':'LCSC', 'lcsc part':'LCSC', 'lcsc part #':'LCSC',
               'mpn':'MPN', 'manufacturer part number':'MPN', 'manufacturer_part_number':'MPN',
               'mfr. part #':'MPN', 'manufacturer':'Maker', 'manufacturer_name':'Maker',
               'mfr':'MFR', 'jlc_dnf':'JLC_DNF'}
    rows = sx.children(sx.one(node, 'fields', []) if exported else node, 'field' if exported else 'property')
    data = {}
    seen = set()
    for row in rows:
        key = single(row,'name') if exported else sx.unquote(row[1])
        name = aliases.get(key.strip().casefold())
        if not name:
            continue
        if key != key.strip() or key.casefold() in seen or (exported and len(row) not in (2,3)):
            raise ValueError(UNAVAILABLE)
        seen.add(key.casefold())
        if exported and len(row) == 2:
            continue
        value = sx.unquote(row[2])
        if not value:
            continue
        if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./ +,#()&-]{0,79}', value)
                or value != value.strip() or data.setdefault(name, value) != value
                or name == 'LCSC' and not re.fullmatch(r'C[1-9][0-9]{0,11}',value)):
            raise ValueError(UNAVAILABLE)
    return data


def population_field(name):
    return name.strip().casefold() in {'jlc_dnf','dnf','dnp','dnil','not fitted','do not populate'}


def _uncertain_fit(node, *, exported=False):
    """Nonempty custom fit fields are ambiguous, never reinterpret them as KiCad flags."""
    fields = sx.one(node, 'fields', []) if exported else node
    for row in sx.children(fields, 'field' if exported else 'property'):
        name = single(row, 'name') if exported else sx.unquote(row[1])
        if population_field(name):
            if len(row) != 2 and (type(row[2]) is not str or sx.unquote(row[2])):
                return True
    return False


def _verified_order(comp, symbol):
    try:
        fields = _part_fields(comp, exported=True)
        if (fields == _part_fields(symbol, exported=False)
                and hierarchy.flat._properties(symbol)['Footprint'] == single(comp,'footprint')):
            return fields
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        pass
    return None


def parts_review(index, records):
    """Cross-check purchasing identities within the saved design. No catalog or cross-vendor inference."""
    identities = defaultdict(list)
    held, skipped, unkeyed = [], [], []
    compared = set()
    for ref, part in sorted(index['assembly'].items()):
        if part and {'dnp','exclude_from_bom'}.intersection(part['flags']):
            skipped.append(ref)
            continue
        fields = records.get(ref)
        if (not part or part.get('fit_review') or ref not in index['components'] or fields is None or 'JLC_DNF' in fields
                or not all(0 < len(x) <= 128 and x.isprintable() and '${' not in x
                           for x in (part['package'],part['value'],index['components'][ref]['sheet']))):
            held.append(ref)
            continue
        if 'LCSC' in fields:
            identities['supplier','LCSC',fields['LCSC']].append(ref)
        if 'Maker' in fields and 'MPN' in fields:
            identities['manufacturer',fields['Maker'],fields['MPN']].append(ref)
        elif 'LCSC' not in fields:
            unkeyed.append(ref)

    issues = []
    for key, refs in sorted(identities.items()):
        if len(refs) < 2:
            continue
        compared.update(refs)
        def values(ref):
            part, fields = index['assembly'][ref], records[ref]
            return dict(Value=part['value'], Footprint=part['package'], **fields)
        rows = {ref:values(ref) for ref in refs}
        def choices(*names):
            return {entry[k] for entry in rows.values() for k in names if k in entry}
        changed = [k for k in ('Value','Footprint','Maker','MPN') if len(choices(k))>1]
        ambiguous = bool(choices('MFR')) and len(choices('MPN','MFR'))>1
        if not changed and not ambiguous:
            continue
        labels = changed.copy()
        if ambiguous:
            labels.extend(k for k in ('MPN','MFR') if k not in labels)
        lines = []
        for ref, entry in rows.items():
            fact = ' · '.join(f'{k} {entry[k]}' for k in labels if k in entry)
            if fact:
                lines.append(f"{ref} · {index['components'][ref]['sheet']} · {fact}")
        warnings = []
        if changed:
            warnings.append('Different saved fields · ' + ', '.join(changed))
        if ambiguous:
            warnings.append('Check MFR against the part number. MFR may mean manufacturer.')
        if len(lines) > 30:
            lines = [*lines[:30],f'{len(lines)-30} more entries. Review the full BOM in KiCad.']
        elif len(lines) < len(refs):
            lines.append(f'{len(refs)-len(lines)} others omit these fields.')
        common = [rows[refs[0]][k] for k in ('Value','Footprint') if k not in changed]
        heading = ' · '.join([f'{len(refs)} parts', *common])
        issues.append(dict(title=' · '.join(key[1:]), note='\n'.join([heading, *warnings]),
                           checks=warnings, rows=lines, joined=False))
    if len(issues)>24:
        raise ValueError('Over 24 groups need review. Export the full BOM in KiCad to compare the assignments.')
    def listed(terms):
        return ', '.join(terms[:12]) + (f' and {len(terms)-12} more' if len(terms)>12 else '')
    limits = [f'{len(compared)} of {len(index["assembly"])} exported references share an order code.']
    singletons = len(index['assembly']) - len(compared) - len(held) - len(skipped) - len(unkeyed)
    if singletons:
        limits.append(f'No repeated code for {singletons} references.')
    for label, terms in [('Unverified fields or identity',held), ('DNP or excluded from BOM',skipped),
                         ('No scoped order code',unkeyed)]:
        if terms:
            limits.append(label + ' · ' + listed(terms))
    limits.append('Compare the supplier, package and ratings with the intended part before ordering.')
    issues.append(dict(title='Scope of this check', note='Saved values, footprints and part fields',
                       rows=limits, joined=False))
    return issues


def _export_sheets(staged, raw, instances):
    """Check the staged root and the complete census before reading any design findings."""
    doc = sx.parse(raw.decode())
    design = sx.one(doc, 'design')
    if (doc[:1] != ['export'] or single(doc, 'version') != 'E' or single(design, 'source') != str(staged)
            or single(design, 'tool') != 'Eeschema 10.0.8' or sx.one(doc, 'variants') != ['variants']):
        raise ValueError(UNAVAILABLE)

    def path(items):
        return '/' + ''.join(item + '/' for item in items)

    by_id = {path(i['ids']): (path(i['names']), i['file']) for i in instances}
    observed = [(single(s, 'tstamps'), single(s, 'name')) for s in sx.children(design, 'sheet')]
    if (len(observed) != len(by_id) or len(by_id) != len(instances)
            or sorted(observed) != sorted((k, v[0]) for k, v in by_id.items())):
        raise ValueError(UNAVAILABLE)
    return doc, by_id


def _index(staged, raw, closure, *, drawing=False, setting=None, drawing_contacts=None, export_pins=None,
           export_stamps=None, export_parts=None, order_records=None, role_sources=None, snapshot=False, mark_power=False, passive_only=False,
           comparison_units=None, drawing_links=None):
    """Follow one-unit symbols by sheet instance and UUID, never by label alone."""
    trees, instances, paths, root_id, project = closure
    doc, by_id = _export_sheets(staged, raw, instances)
    table = None
    if sx.one(trees[staged.name],'version') == ['version','20211123']:
        if not snapshot or len(trees)!=1 or len(instances)!=1:
            raise ValueError(UNAVAILABLE)
        table = _root_table(trees[staged.name])
    definitions = {}
    for filename, tree in trees.items():
        for symbol in sx.children(tree, 'symbol'):
            key = filename, hierarchy.flat._uuid(single(symbol, 'uuid'))
            if key in definitions:
                raise ValueError(UNAVAILABLE)
            definitions[key] = symbol

    components, folded, owners, unresolved = {}, set(), set(), []
    drawing_pins, missing_footprints = {}, set()
    packages, package_pins = {}, defaultdict(dict)
    two_pin_symbols = set()
    assembly, cap_symbols, kinds = {}, set(), {}
    oscillators = set()
    crystal_parts = {}
    trace_parts, marks, trace_pins = {}, {}, defaultdict(dict)
    plain_resistors = set()
    project_issues, observations, terminals_by_part = {}, {}, defaultdict(dict)
    for comp in sx.children(sx.one(doc, 'components'), 'comp'):
        ref = hierarchy._ref(single(comp, 'ref'))
        if ref.casefold() in folded:
            raise ValueError(UNAVAILABLE)
        folded.add(ref.casefold())
        stamps = hierarchy._atoms(comp, 'tstamps')
        assembly[ref] = None
        # Only explicit pin questions examine these records. A
        # partially placed multi-unit package can also have a single stamp.
        if comparison_units is not None and (ref in comparison_units or len(stamps)>1):
            comparison_units[ref] = comp
        if len(stamps) != 1:
            if snapshot and 2 <= len(stamps) <= 26:
                packages[ref] = comp
            unresolved.append(ref)
            continue  # An unverified package with multiple symbol units cannot corroborate a net.
        stamp, = stamps
        link = sx.one(comp, 'sheetpath')
        ids = single(link, 'tstamps')
        name, filename = by_id[ids]
        symbol = definitions[filename, stamp]
        unassigned = (passive_only or comparison_units is not None) and not sx.children(comp, 'footprint')
        if unassigned and comparison_units is not None and hierarchy.flat._properties(symbol).get('Footprint'):
            raise ValueError(UNAVAILABLE)
        if single(link, 'names') == name:
            if export_stamps is not None:
                export_stamps[ref] = stamp
            assembly[ref] = _assembly_source(comp, ids + stamp, unassigned=unassigned)
            if assembly[ref] and (_uncertain_fit(symbol) or _uncertain_fit(comp, exported=True)):
                assembly[ref]['fit_review'] = True
        if table is not None:
            if (ids != '/' or name != '/' or single(link,'names') != '/'
                    or table.get(stamp) != (ref,single(comp,'value'),single(comp,'footprint'))):
                raise ValueError(UNAVAILABLE)
            pins = [hierarchy._pin(sx.unquote(row[1])) for row in sx.children(symbol,'pin')]
            if not pins or len(set(pins))!=len(pins):
                raise ValueError(UNAVAILABLE)
            if (assembly[ref] and not assembly[ref].get('fit_review')
                    and _populated_part(comp, symbol, ref, legacy_label=True)):
                # KiCad 6 has no DNP field. Only use its literal label and
                # pin assignment here, never treat that as a fitted part.
                trace_parts[ref] = single(symbol,'lib_id'), single(comp,'value'), stamp
            components[ref] = dict(path='/'+stamp, sheet='/', file=filename, pins=sorted(pins),
                                   footprint=single(comp,'footprint'))
            continue
        observed = _schematic_part(comp, symbol, project, paths[filename], '/' + root_id + ids[:-1], ref)
        if observed and single(link, 'names') == name:
            if export_parts is not None:
                export_parts[ref] = (single(symbol, 'lib_id'), observed[1], stamp)
            if order_records is not None:
                order_records[ref] = _verified_order(comp, symbol)
            if snapshot:
                crystal_parts[ref] = comp, symbol
            # Record absence only on an exact root symbol/export match. This
            # also covers a blank project association for drawing advice,
            # without adding such an item to the physical components.
            if (drawing_contacts is not None and not sx.children(comp, 'footprint')
                    and hierarchy.flat._properties(symbol).get('Footprint') == ''):
                missing_footprints.add(ref)
            observations[ref] = observed
            kinds[ref] = single(symbol, 'lib_id')
            if snapshot and kinds[ref] == 'Device:Crystal_GND24':
                oscillators.add(ref)
            if single(symbol, 'lib_id') == 'Device:C' or re.match(r'Capacitors?\b', observed[0], re.I):
                cap_symbols.add(ref)
        try:
            bindings = _snapshot_bindings(symbol, project, '/' + root_id + ids[:-1])
        except ValueError:
            unresolved.append(ref)
            # The terminal list remains useful. A foreign or empty project
            # name never establishes the saved symbol's ownership.
            groups = sx.children(symbol, 'instances')
            if len(groups) == 1:
                projects = sx.children(groups[0], 'project')
                if len(projects) == 1 and len(projects[0]) >= 2 and type(projects[0][1]) is str:
                    owner = sx.unquote(projects[0][1])
                    if owner != project and re.fullmatch(r'[a-zA-Z0-9_ .-]{0,64}', owner):
                        project_issues[ref] = owner
            continue
        if (ids + stamp in owners or single(link, 'names') != name or set(bindings) != paths[filename]
                or bindings['/' + root_id + ids[:-1]]['reference'] != ref):
            raise ValueError(UNAVAILABLE)
        owners.add(ids + stamp)
        if snapshot and assembly[ref] and not assembly[ref].get('fit_review'):
            # A reused drawing has ONE displayed Reference. The already checked
            # instance selects the actual ref. Only let an explicitly listed
            # sibling supply the displayed spelling for this read-only trace.
            try:
                props = hierarchy.flat._properties(symbol)
                printed = props['Reference']
                if (single(link,'names') == name and len(sx.children(sx.one(symbol,'instances'),'project')) == 1
                        and sum(v == {'reference':printed,'unit':'1'} for v in bindings.values()) == 1
                        and props['Footprint'] == single(comp,'footprint')
                        and _populated_part(comp, symbol, printed)):
                    trace_parts[ref] = single(symbol,'lib_id'), single(comp,'value'), stamp
            except (ValueError, LookupError, TypeError):
                pass
        # A shared page may also carry another project's annotation. The exact
        # named instance above and the literal displayed value must both agree.
        # These marks never enter trace_parts or authorize simulation or edits.
        if ((snapshot or mark_power) and assembly[ref] and not assembly[ref].get('fit_review')
                and re.fullmatch(r'R[0-9]{1,8}',ref)
                and _populated_part(comp,symbol,ref)
                and single(symbol,'lib_id') in {'Device:R','Device:R_US','Device:R_Small','Device:R_Small_US'}):
            marks[ref] = single(symbol,'lib_id'), single(comp,'value'), stamp
            # A literal mark can be compared even if a custom tolerance or
            # assembly field prevents corroborating a user's load assumptions.
            try:
                fields = hierarchy.flat._properties(symbol)
                if (fields.get('Value') == single(comp,'value')
                        and not set(fields) - {'Reference','Value','Datasheet','Description','Footprint'}):
                    plain_resistors.add(ref)
            except (ValueError, KeyError, TypeError, IndexError):
                pass
        if role_sources is not None and _populated_part(comp, symbol, ref):
            # _snapshot_bindings selected exactly this project, even on a
            # shared sheet. No authority for feedback or order calculations.
            role_sources[ref] = (single(symbol,'lib_id'), single(comp,'value'), stamp)
        pins = [sx.unquote(row[1]) for row in sx.children(symbol, 'pin')]
        if drawing:
            # An unassigned part can still explain a circuit. Never supply a
            # synthetic package or allow one to establish PCB correspondence.
            if len(set(pins)) == len(pins) and pins:
                drawing_pins[ref] = set(pins)
            if not sx.children(comp,'footprint'):
                unresolved.append(ref)
                continue
        if sorted(pins) == ['1','2']:
            two_pin_symbols.add(ref)
        components[ref] = dict(path=ids + stamp, sheet=name, file=filename,
                               footprint=None if unassigned else single(comp, 'footprint'), pins=sorted(set(pins)))

    nets, seen = {}, set()
    no_connect = defaultdict(list)
    for net in sx.children(sx.one(doc, 'nets'), 'net'):
        label = single(net, 'name')
        if not label or label in nets or not label.isprintable() or len(label) > 200:
            raise ValueError(UNAVAILABLE)
        terminals = []
        for node in sx.children(net, 'node'):
            ref, pin = hierarchy._ref(single(node, 'ref')), hierarchy._pin(single(node, 'pin'))
            if (ref, pin) in seen or (ref not in components and ref not in unresolved):
                raise ValueError(UNAVAILABLE)
            seen.add((ref, pin))
            terminals.append([ref, pin])
            # Keep the export's explicit electrical flag, never infer it
            # from a generated name, one-pin group or missing PCB label.
            if (snapshot or mark_power) and sx.one(node,'pintype') and single(node,'pintype').endswith('+no_connect'):
                no_connect[ref].append(pin)
            if export_pins is not None:
                export_pins[ref,pin] = (single(node, 'pinfunction') if sx.one(node,'pinfunction') else '',
                                        single(node,'pintype'))
            if ref in packages:
                try:
                    fn = single(node,'pinfunction') if sx.one(node,'pinfunction') else ''
                    package_pins[ref][pin] = label, fn, single(node,'pintype')
                except ValueError:
                    packages.pop(ref)
            if ref in trace_parts or ref in marks:
                try:
                    fn = single(node,'pinfunction') if sx.one(node,'pinfunction') else ''
                    trace_pins[ref][pin] = label, fn, single(node,'pintype')
                except ValueError:
                    trace_parts.pop(ref, None)
                    marks.pop(ref, None)
            if ref in observations:
                try:
                    fn = single(node, 'pinfunction') if sx.one(node, 'pinfunction') else ''
                    terminals_by_part[ref][pin] = (label, fn, single(node, 'pintype'))
                except ValueError:
                    observations.pop(ref)
        if not terminals:
            raise ValueError(UNAVAILABLE)
        nets[label] = sorted(terminals)
    if table is not None:
        if (unresolved or len(components)!=len(table)
                or not _unique_root_links(trees[staged.name], staged.name, components)
                or seen != {(r,p) for r,c in components.items() for p in c['pins']}):
            raise ValueError(UNAVAILABLE)
        result = dict(nets=nets, components=components, sheets=1, unresolved=[],
                      project_issues={}, older_root_only=True, flat_table=True)
        _resistor_ends(result, assembly, trace_parts, trace_pins, trees)
        return result
    if passive_only:
        # Allow a question before assigning packages. Return a drawing-specific
        # view, with no root_paths or PCB/assembly correspondence authority.
        return dict(nets=nets, components=components, assembly=assembly,
                    complete_drawing=(len(instances)==1 and not unresolved and not project_issues
                                      and _verified_root_paths(trees[staged.name], staged.name, components)))
    from .component_review import feedback_notes, TWO_PIN_PASSIVES
    before_packages = comparison_units is not None and any(c['footprint'] is None for c in components.values())
    if before_packages:
        # Pin questions on a new drawing use the complete native netlist, never
        # a partial assignment or a substitute PCB/package identity.
        if (len(instances)!=1 or unresolved or project_issues or set(observations)!=set(assembly)
                or not _verified_root_paths(trees[staged.name], staged.name, components)):
            raise ValueError(UNAVAILABLE)
        _drawing_contacts(trees[staged.name], kinds, observations, terminals_by_part)
    feedback = feedback_notes(observations, terminals_by_part, nets)
    rails = defaultdict(list)
    for ref, pins in terminals_by_part.items():
        if ref in observations and '3' in pins and '9' in pins and pins['9'][0] in feedback:
            rails[pins['3'][0]].append(pins['9'][0])
    # Keep only explicit capacitor symbols or capacitor-labelled library parts
    # with two independently exported passive pins. An SI value alone is ambiguous.
    capacitors = {}
    for ref in sorted(cap_symbols.intersection(observations)):
        pins = terminals_by_part[ref]
        if (ref in components and assembly[ref] and set(pins) == {'1', '2'}
                and re.fullmatch(r'C[0-9]{1,8}', ref)
                and all(row[2] == 'passive' for row in pins.values())):
            capacitors[ref] = [pins[n][0] for n in ('1', '2')]
    from .component_review import type_c_input, TYPE_C_RECEPTACLES, power_stage, buck_divider
    trusted = {r: kinds[r] for r in observations
               if r in components and assembly[r] and not assembly[r].get('fit_review')}
    values = {r: observations[r][1] for r in trusted}
    dividers = {}
    for ref in trusted:
        try:
            case = buck_divider(ref, trusted, values, terminals_by_part, nets)
        except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
            continue
        if case:
            node = case['feedback']
            dividers[node] = case
            rails[case['output']].append(node)
            rails[case['switch']].append(node)
    type_c, regulators = {}, {}
    limited = set()
    for ref, kind in trusted.items():
        if kind in TYPE_C_RECEPTACLES:
            if len(type_c) >= 8:
                limited.add('type_c')
                continue
            case = type_c_input(ref, trusted, values, terminals_by_part, nets)
            if case:
                type_c[ref] = case
        if kind.startswith('Regulator_Linear:'):
            if len(regulators) >= 8:
                limited.add('regulators')
                continue
            case = power_stage(ref, trusted, assembly, terminals_by_part, nets)
            if case:
                regulators[ref] = case
    if drawing:
        from .component_review import adjustment_review
        assigned = {r:kinds[r] for r in observations if r in drawing_pins
                    and set(terminals_by_part[r]) == drawing_pins[r]}
        markings = {r:observations[r][1] for r in assigned}
        if drawing_contacts is not None:
            # For an open sheet before footprint assignment. No board identity,
            # partial census, substitutions or fabricated package information.
            if len(trees) != 1 or set(observations) != set(assembly) or not unresolved:
                raise ValueError(UNAVAILABLE)
            drawing_contacts.update(_drawing_contacts(trees[staged.name], kinds, observations, terminals_by_part))
            for ref in missing_footprints:
                drawing_contacts[ref]['empty_footprint'] = True
        for ref, kind in assigned.items():
            if kind.startswith('Regulator_Linear:') and ref not in regulators:
                target_v = setting[1] if setting and ref.upper() == setting[0] else None
                case = adjustment_review(ref, assigned, markings, terminals_by_part, nets, target_v=target_v)
                if case:
                    if len(regulators) >= 8:
                        limited.add('regulators')
                        break
                    regulators[ref] = case
    # A component is a boundary, never an implicit short. Keep the exported
    # pin order so the same question works from either side of the part.
    two_pin = {}
    for ref, kind in trusted.items():
        pins = terminals_by_part[ref]
        # Keep drawing-only links out of every solver and general passive graph.
        polarized = drawing_links is not None and kind == 'Device:C_Polarized'
        if ((kind in TWO_PIN_PASSIVES or polarized)
                and ref in two_pin_symbols and set(pins) == {'1','2'}
                and all(fn in ('', '~') and role == 'passive' for _,fn,role in pins.values())
                and pins['1'][0] != pins['2'][0]):
            target = drawing_links if polarized else two_pin
            target[ref] = [pins['1'][0], pins['2'][0]]
    if before_packages:
        return dict(nets=nets, components=components, assembly=assembly, unresolved=[],
                    two_pin=two_pin, drawing_only=True)
    root_paths = (len(instances) == 1 and not unresolved
                  and _verified_root_paths(trees[staged.name], staged.name, components))
    index = dict(nets=nets, components=components, sheets=len(instances), unresolved=unresolved,
                root_paths=root_paths, dividers=dividers, two_pin=two_pin,
                feedback=feedback, rails=dict(rails), assembly=assembly, capacitors=capacitors,
                project_issues=project_issues, type_c=type_c, regulators=regulators, limited=sorted(limited))
    if no_connect:
        index['export_no_connect'] = dict(no_connect)
    if drawing and root_paths:
        from .wire_review import _verified_roles
        from .component_review import usb_sections
        devices = [ref for ref in trusted if {'USB_DP','USB_DM'} <= {item[1] for item in terminals_by_part[ref].values()}]
        if devices:
            part_map = {r:(kinds[r],values[r],components[r]['path'].split('/')[-1]) for r in trusted}
            roles = _verified_roles(index, part_map, terminals_by_part, trees, verify_fit=True)
            if len(devices)>8:
                index['limited'].append('usb_data')
            for ref in devices[:8]:
                try:
                    case = usb_sections(ref, trusted, values, terminals_by_part, nets, roles)
                    if case:
                        index.setdefault('usb_data', {})[ref] = case
                except (ValueError, LookupError, TypeError, AttributeError):
                    continue
    if trace_parts or marks:
        try:
            branches = {}
            if _unique_page_links(trees, instances, components):
                if marks:
                    from .wire_review import _verified_roles
                    fitted = _verified_roles(index, marks, trace_pins, trees, verify_fit=True)
                    resistors = [ref for ref in marks if set(fitted(ref))=={'1','2'}
                                 and all(name in ('','~') and role=='passive' for name,role in fitted(ref).values())]
                    if resistors:
                        index['marked_resistors'] = sorted(resistors)
                        if plain_resistors.intersection(resistors):
                            index['plain_resistors'] = sorted(plain_resistors.intersection(resistors))
                if trace_parts:
                    branches = _input_branches(index, trace_parts, trace_pins, trees)
                    _resistor_ends(index, assembly, trace_parts, trace_pins, trees)
        except (ValueError, TypeError, LookupError, AttributeError):
            branches = {}  # Keep the independent pad census available.
        if branches:
            index['input_branches'] = branches
    # Read only the captured sheet and its embedded pins. A project library
    # outside this snapshot cannot establish part availability or edit authority.
    # A separate part with an unresolved project label cannot establish
    # board parity. It need not hide a trace whose every terminal has an
    # unambiguous verified instance on this one sheet.
    if ((snapshot or mark_power) and len(instances)==1 and b'power_in+no_connect' in raw
            and project_issues=={r:'' for r in unresolved}
            and _verified_root_paths(trees[staged.name],staged.name,components)):
        from .wire_review import _marked_groups
        marks = {}
        try:
            part_map = {r:(kinds[r],values[r],components[r]['path'].split('/')[-1]) for r in trusted}
            _marked_groups(staged,closure,index,part_map,terminals_by_part,report=marks)
            if marks:
                index['marked_power'] = marks
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
            pass  # Optional reading only. Preserve the original net comparison.
    buses = [r for r in trusted if kinds[r]=='Interface_CAN_LIN:SN65HVD230']
    if (snapshot and len(instances)==1 and 0<len(buses)<=8
            and _verified_root_paths(trees[staged.name],staged.name,components)):
        from .component_review import can_termination
        from .wire_review import _verified_roles
        part_map = {r:(kinds[r],values[r],components[r]['path'].split('/')[-1]) for r in trusted}
        roles = _verified_roles(index,part_map,terminals_by_part,trees)
        for ref in buses:
            try:
                case = can_termination(ref,trusted,assembly,terminals_by_part,nets,roles)
                if case and all(_linked_value(crystal_parts[key][1],False,passive=False)==assembly[key]['value']
                                for key in case['refs']):
                    index.setdefault('can_links',{})[ref] = case
            except (ValueError, LookupError, TypeError, AttributeError):
                continue
    if root_paths and snapshot:
        from .component_review import matrix_setting
        from .wire_review import _verified_roles
        drivers = [r for r in trusted if values[r] == 'IS31FL3729-QFLS4']
        if 0 < len(drivers) <= 8:
            part_map = {r:(kinds[r], values[r], components[r]['path'].split('/')[-1]) for r in trusted}
            roles = _verified_roles(index, part_map, terminals_by_part, trees)
            for ref in drivers:
                try:
                    order = assembly[ref]['order_fields']
                    if not order or order.get('MPN') != check.digest(b'IS31FL3729-QFLS4-TR'):
                        continue
                    case = matrix_setting(ref, trusted, assembly, terminals_by_part, nets, roles)
                    if case:
                        for key in case['refs']:
                            symbol = crystal_parts[key][1]
                            if (_linked_value(symbol,False,passive=False) != assembly[key]['value']
                                    or _order_fields(symbol,exported=False) != assembly[key]['order_fields']):
                                raise ValueError
                        index.setdefault('current_settings', {})[ref] = case
                except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                    continue
    if packages and len(packages)<=16 and sum(map(len,package_pins.values()))<=256:
        _section_links(index, closure, packages, package_pins)
    if root_paths and oscillators:
        from .wire_review import _verified_roles
        from .component_review import crystal_load
        parts = {r: (kinds[r], values[r], components[r]['path'].split('/')[-1]) for r in trusted}
        roles = _verified_roles(index, parts, terminals_by_part, trees)
        orders = {r:_verified_order(*crystal_parts[r]) for r in trusted}
        for ref in sorted(oscillators):
            signals = []
            try:
                answer = crystal_load(ref, parts, terminals_by_part, nets, roles, orders.get(ref), layout=signals)
            except (ValueError, LookupError, TypeError, ArithmeticError):
                continue  # Unrecognized circuit. Keep the ordinary pin census.
            index.setdefault('crystals', []).append(dict(answer=answer, signals=signals,
                                                        common=terminals_by_part[ref]['2'][0],
                                                        binding=crystal_binding(index, signals, roles, orders)))
    return index


def resistor_ends_for(index, parts, pins, roles, ref, *, unnamed=False):
    """Validated orientations of one two-terminal resistor. Never join the two nets."""
    lib,value,_ = parts[ref]
    if (lib not in {'Device:R','Device:R_US','Device:R_Small','Device:R_Small_US'}
            or not re.fullmatch(r'[a-zA-Z]+[0-9]{1,6}',ref)
            or not re.fullmatch(r'[a-zA-Z0-9 .+µΩ/-]{1,32}',value) or value.strip()!=value):
        return
    verified = roles(ref)
    if (set(verified) != {'1','2'} or any(kind!='passive' or label not in (('~','') if unnamed else ('~',))
                                         for label,kind in verified.values())):
        return
    for near,end in (('1','2'),('2','1')):
        name,other = pins[ref][near][0],pins[ref][end][0]
        if (other==name or len(other)>80 or not 2 <= len(index['nets'][name]) <= 6
                or not 2 <= len(index['nets'][other]) <= 128):
            continue
        yield name, dict(resistor=ref, near=near, end=end, other=other, value=value)


def _resistor_ends(index, assembly, parts, pins, trees):
    """One verified two-pin resistor on a small signal net, with a separate far net."""
    from .wire_review import _verified_roles
    if not parts:
        return
    roles = _verified_roles(dict(index, assembly=assembly), parts, pins, trees)
    candidates = {}
    for ref in parts:
        for name,item in resistor_ends_for(index,parts,pins,roles,ref):
            candidates[name] = item if name not in candidates else None
            if len(candidates)>128:
                return
    matches = {name:item for name,item in candidates.items() if item}
    if matches:
        index['resistor_ends'] = matches


def _input_branches(index, parts, pins, trees):
    """Find a resistor boundary leading to exactly one input and one capacitor.
    Preserve the far net as a separate node. No source/load or return assumption.
    """
    from .wire_review import _verified_roles
    roles = _verified_roles(index, parts, pins, trees)
    nets = index['nets']
    def passive(ref, kind):
        return (parts[ref][0] == kind and set(pins[ref]) == {'1','2'}
                and all(roles(ref).get(n) == ('~','passive') for n in ('1','2'))
                and pins[ref]['1'][0] != pins[ref]['2'][0])
    result = {}
    for far, contacts in nets.items():
        if len(contacts) != 3 or len({r for r,_ in contacts}) != 3 or len(far)>96:
            continue
        if any(r not in parts or not re.fullmatch(r'[a-zA-Z]+[0-9]{1,6}',r) or len(n)>6 for r,n in contacts):
            continue
        resistor = [(r,n) for r,n in contacts if passive(r,'Device:R')]
        capacitor = [(r,n) for r,n in contacts if passive(r,'Device:C')]
        if len(resistor)!=1 or len(capacitor)!=1:
            continue
        (r,p), = resistor
        (c,q), = capacitor
        (u,t), = [(k,n) for k,n in contacts if k not in (r,c)]
        label, kind = roles(u).get(t, ('',''))
        near = str(3-int(p))
        source = pins[r][near][0]
        if (kind != 'input' or not re.fullmatch(r'[a-zA-Z0-9_+/-]{1,24}',label)
                or pins[c][str(3-int(q))][0]==source or not 2<=len(nets[source])<=6
                or any(key in (c,u) for key,_ in nets[source])
                or any(not re.fullmatch(r'[a-zA-Z0-9 .+µΩ/-]{1,32}',parts[key][1])
                       or parts[key][1].strip()!=parts[key][1] for key in (r,c,u))):
            continue
        # Show only a single unambiguous continuation on a small starting net.
        case = dict(other=far, resistor=r, near=near, end=p, capacitor=c, branch=q,
                    target=u, number=t, label=label, values={k:parts[k][1] for k in (r,c,u)})
        result[source] = case if source not in result else None
        if len(result)>64:
            return {}
    return {name:case for name,case in result.items() if case}


def _drawing_contacts(tree, kinds, observations, terminals, *, roles=None):
    """Require a full agreement of embedded, placed and exported single-unit contacts."""
    if any(sx.children(tree, key) for key in ('variant', 'sheet', 'no_connect')):
        raise ValueError(UNAVAILABLE)
    embedded = {}
    for lib in sx.children(sx.one(tree, 'lib_symbols'), 'symbol'):
        key = sx.unquote(lib[1])
        if key in embedded:
            raise ValueError(UNAVAILABLE)
        embedded[key] = lib
    parts = {}
    for symbol in sx.children(tree, 'symbol'):
        ref = hierarchy.flat._properties(symbol)['Reference']
        key = single(symbol, 'lib_id')
        if ref.startswith('#') and key.startswith('power:') and sx.one(embedded[key], 'power'):
            continue
        if (ref in parts or ref not in observations or kinds.get(ref) != key or sx.one(symbol, 'lib_name')
                or sx.one(symbol, 'body_style') not in (None,['body_style','1'])
                or any(sx.one(pin, 'alternate') for pin in sx.children(symbol,'pin'))):
            raise ValueError(UNAVAILABLE)
        if roles is not None and (sx.children(symbol,'variant') or sx.children(symbol,'convert')):
            raise ValueError(UNAVAILABLE)
        units = hierarchy._definition(embedded[key], drawing_only=True)['units']
        contacts = terminals[ref]
        placed = [sx.unquote(row[1]) for row in sx.children(symbol, 'pin')]
        if units != {1:set(contacts)} or sorted(placed) != sorted(contacts):
            raise ValueError(UNAVAILABLE)
        for unit in sx.children(embedded[key], 'symbol'):
            for pin in sx.children(unit, 'pin'):
                number = sx.unquote(sx.one(pin, 'number')[1])
                name = sx.unquote(sx.one(pin, 'name')[1])
                _, function, kind = contacts[number]
                if roles is not None:
                    if not name.isprintable() or len(name)>64 or number in roles.setdefault(ref,{}):
                        raise ValueError(UNAVAILABLE)
                    roles[ref][number] = name,kind
                if pin[1] != kind or function not in (name, name + '_' + number) and not (
                        name in ('', '~') and not function):
                    raise ValueError(UNAVAILABLE)
        parts[ref] = dict(library=key, value=observations[ref][1], pads={
            pin:dict(net=net, function=fn, type=kind) for pin,(net,fn,kind) in contacts.items()})
    if set(parts) != set(observations):
        raise ValueError(UNAVAILABLE)
    return parts


def _import_table(sheet, raw):
    """Read only one level of KiCad 6 sheet records. Never pass these paths to a CAD tool."""
    if len(raw)>LIMIT or '/' in str(check_member(sheet.name)):
        raise ValueError(UNAVAILABLE)
    root = sx.parse(raw.decode())
    pages = sx.children(root,'sheet')
    if (root[:1]!=['kicad_sch'] or single(root,'version')!='20211123' or sx.children(root,'symbol')
            or sx.children(root,'variant') or not 0<len(pages)<hierarchy.MAX_FILES):
        raise ValueError(UNAVAILABLE)
    def identifier(item):
        value = hierarchy.flat._uuid(single(item,'uuid'))
        if uuid.UUID(value).int==0:
            raise ValueError(UNAVAILABLE)
        return value
    used = {sheet.name.casefold()}
    paths, symbols, pins = {}, {}, {}
    remaining = LIMIT-len(raw)
    ids = _identities(root)
    for page in pages:
        fields = hierarchy.flat._properties(page)
        name, filename = fields['Sheet name'], fields['Sheet file']
        if (not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_. -]{0,62}',name)
                or not re.fullmatch(r'(?:\[[0-9]{1,4}\] )?[A-Za-z0-9_][A-Za-z0-9_. -]{0,89}\.kicad_sch', filename)
                or filename.casefold() in used or name.casefold() in used or sx.children(page,'instances')
                or any(k.replace(' ','').lower() in ('sheetname','sheetfile')
                       and k not in ('Sheet name','Sheet file') for k in fields)):
            raise ValueError(UNAVAILABLE)
        used.update((name.casefold(),filename.casefold()))
        target = sheet.parent/hierarchy._relative(filename)
        if remaining<=0 or os.path.lexists(target.with_name('~'+target.name+'.lck')):
            raise ValueError(UNAVAILABLE)
        body = provenance.read_bytes(target,min(remaining,check.SHEET_LIMIT))
        remaining -= len(body)
        pins[target] = check.digest(body)
        tree = sx.parse(body.decode())
        if (tree[:1]!=['kicad_sch'] or single(tree,'version')!='20211123'
                or sx.children(tree,'sheet') or sx.children(tree,'variant')):
            raise ValueError(UNAVAILABLE)
        ids.update(_identities(tree))
        prefix = '/'+identifier(page)
        paths[prefix] = name
        for item in sx.children(tree,'symbol'):
            symbols[prefix+'/'+identifier(item)] = (name,filename,tree,item)
    pages = sx.children(sx.one(root,'sheet_instances'),'path')
    if (any(v!=1 for v in ids.values()) or len(pages)!=len(paths)+1
            or {sx.unquote(row[1]) for row in pages} != {'/',*paths}):
        raise ValueError(UNAVAILABLE)
    # Only the root instance table defines project paths. Child files may also
    # contain stale standalone annotations. Never merge their relative entries.
    groups = defaultdict(list)
    for row in sx.children(sx.one(root,'symbol_instances'),'path'):
        path = sx.unquote(row[1])
        ref = single(row,'reference')
        groups[ref.upper()].append((path,row,*symbols.pop(path)))
    if symbols:
        raise ValueError(UNAVAILABLE)
    packages = {}
    for ref,items in groups.items():
        if re.fullmatch(r'[A-Z]{1,6}[0-9]{1,6}',ref):
            try:
                packages[ref] = _import_package(ref,items)
            except (LookupError,ValueError,TypeError,AttributeError):
                continue  # Omit uncertain mappings, never claim a complete census.
    if not packages:
        raise ValueError(UNAVAILABLE)
    return packages,pins


def _import_package(ref, items):
    (_,_,name,filename,tree,first) = items[0]
    key = single(first,'lib_id')
    symbol, = [s for s in sx.children(sx.one(tree,'lib_symbols'),'symbol') if sx.unquote(s[1])==key]
    definition = hierarchy._definition(symbol,drawing_only=True,imported_common_style=True)
    pinset, units = definition['pins'], definition['units']
    if definition['power'] or len(pinset)>512 or len(items)!=len(units):
        raise ValueError(UNAVAILABLE)
    paths = {}
    package = single(items[0][1],'footprint')
    if not package:
        raise ValueError(UNAVAILABLE)
    for path,row,_,_,page,item in items:
        fields = hierarchy.flat._properties(item)
        unit = single(item,'unit')
        numbers = [sx.unquote(pin[1]) for pin in sx.children(item,'pin')]
        if (page is not tree or single(row,'unit')!=unit or unit in paths or str(int(unit))!=unit
                or int(unit) not in units or fields['Reference'].upper()!=ref or single(row,'reference')!=fields['Reference']
                or single(item,'lib_id')!=key or any(sx.children(item,k) for k in
                    ('convert','lib_name','variant','body_style','instances')) or single(item,'on_board')!='yes'
                or single(row,'footprint')!=package or fields.get('Footprint','') not in ('',package)
                or len(numbers)!=len(pinset) or set(numbers)!=pinset):
            raise ValueError(UNAVAILABLE)
        paths[unit] = path
    labels = defaultdict(list)
    for section in sx.children(symbol,'symbol'):
        for contact in sx.children(section,'pin'):
            row = sx.one(contact,'name')
            if row:
                labels[sx.unquote(sx.one(contact,'number')[1])].append(sx.unquote(row[1]))
    # A drawn name is a hint for the operator, never a wire or electrical rating.
    drawn = {k:v[0] for k,v in labels.items() if len(v)==1 and v[0]!=k
             and re.fullmatch(r'[A-Za-z0-9_+./ ()~-]{1,48}',v[0])}
    return dict(sheet='/'+name+'/',file=filename,footprint=package,paths=paths,labels=drawn,
                pins={number:str(unit) for unit,members in units.items() for number in members})


def _import_landmarks(board, *, original):
    """Independent package and pad identities. Do not use a net label as an identity."""
    from . import pcb_route_worker as route
    version,key,other = ('20211014','tstamp','uuid') if original else ('20260206','uuid','tstamp')
    if (board[:1]!=['kicad_pcb'] or single(board,'version')!=version
            or sx.children(board,'variant') or sx.children(board,'variants')):
        raise ValueError(UNAVAILABLE)
    identity = _contact_identity(board,key,other)
    parts = {}
    codes = route._net_codes(board)
    paths = Counter(single(fp,'path') for fp in sx.children(board,'footprint') if sx.one(fp,'path'))
    for fp in sx.children(board,'footprint'):
        pads = sx.children(fp,'pad')
        labels = [sx.unquote(row[2]) for row in sx.children(fp,'fp_text') if row[1]=='reference']
        names = route._inspection_references(fp)
        if not pads and not labels and not names:
            continue
        if (names if original else labels):
            raise ValueError(UNAVAILABLE)
        ref, = labels if original else names
        if ref.upper() in parts:
            raise ValueError(UNAVAILABLE)
        parts[ref.upper()] = None
        if (not pads or not sx.one(fp,'path') or sx.children(fp,'net_tie_pad_groups')
                or paths[single(fp,'path')]!=1 or sx.children(fp,'variant') or sx.children(fp,'variants')):
            continue
        lands = {sx.unquote(p[1]): (identity(p),route._net_assignment(p,codes)[0]) for p in pads}
        if len(lands)==len(pads) and all(re.fullmatch(r'[A-Za-z0-9_+\-]{1,32}',n) for n in lands):
            parts[ref.upper()] = (fp,identity(fp),single(fp,'path'),sx.unquote(fp[1]),lands)
    return parts, paths


def imported_contacts(packages, board, baseline, *, selected=None, net=None):
    """Report the record difference, even if a contact is called Reserved. This is not a netlist."""
    limits = 'Opening records only. Reopen to refresh. Connectivity, ERC and package suitability unverified.'
    try:
        then, before_paths = _import_landmarks(baseline,original=True)
        now, after_paths = _import_landmarks(board,original=False)
        if selected and not (net and net.isascii() and net.isprintable() and len(net)<=96):
            raise ValueError(UNAVAILABLE)
        linked, findings, located, held = 0, [], None, []
        for ref,part in packages.items():
            a,b = then.get(ref),now.get(ref)
            # More than one footprint may claim different units of one part.
            # Count all paths, including artwork and otherwise ineligible owners.
            paths = part['paths'].values()
            if (not a or not b or a[1:4]!=b[1:4] or a[2] not in paths
                    or any(sum(c[path] for path in paths)!=1 for c in (before_paths,after_paths))
                    or a[3]!=part['footprint'] or not _older_sheet_labels(a[0],part,True)
                    or not _older_sheet_labels(b[0],part,False)
                    or {k:v[0] for k,v in a[4].items()}!={k:v[0] for k,v in b[4].items()}):
                held.append(ref)
                continue
            linked += 1
            pins, pads = part['pins'], b[4]
            prefix = ref+' on '+part['sheet']
            missing = sorted(pins.keys()-pads.keys())
            extra = sorted(pads.keys()-pins.keys())
            gap = []
            def drawn(pin):
                name = part['labels'].get(pin)
                return f'{pin} ({name})' if name else pin
            if missing:
                label = 'symbol pin without a numbered pad' if len(missing)==1 else 'symbol pins without numbered pads'
                gap.append(f'{len(missing)} {label} · '+', '.join(map(drawn,missing[:6]))+(' …' if len(missing)>6 else ''))
            if extra:
                label = 'pad without a symbol pin' if len(extra)==1 else 'pads without symbol pins'
                gap.append(f'{len(extra)} {label} · '+', '.join(extra[:6])+(' …' if len(extra)>6 else ''))
            detail = ' · '.join(gap)
            if detail:
                findings.append(f'{prefix} · {detail}')
            if selected:
                for number,(uid,actual) in pads.items():
                    if uid==selected and net and a[4][number][1]==actual==net and number in pins:
                        located = f'{ref}.{drawn(number)} · {part["sheet"]} unit {pins[number]} · PCB {net}.'
                        if detail:
                            located += ' Check '+detail+'.'
        if not linked or selected and not located:
            raise ValueError(UNAVAILABLE)
        headline = located or (findings[0] if findings else f'Compared numbered contacts on {linked} linked packages. No discrepancy found in this subset.')
        rows = [f'KiCad 6 · {linked} linked packages only. Other references are outside this comparison.',
                *findings, 'Check the symbol and package drawing before changing pad numbers. A reserved contact may have no land.',limits]
        if held:
            rows.insert(1,'Package link or pad identity unconfirmed · '+', '.join(held[:10])+(' …' if len(held)>10 else ''))
        return headline.rstrip('.')+'. '+limits,rows
    except (ValueError,LookupError,TypeError,AttributeError,RecursionError):
        return 'Package link unverified. Reopen the snapshot and check sheet paths and pad identities.',[limits]


def _terminal_marking(item, package, *, exported=False):
    """Keep literal part identities local, rejecting shadow fields and conflicting copies."""
    result = None
    fields = ('Reference','Value','Footprint','PROD_ID')
    for parent, tag in ([(item,'property'),(sx.one(item,'fields',[]),'field')] if exported else [(item,'property')]):
        seen = set()
        for row in sx.children(parent,tag):
            key = single(row,'name') if exported else sx.unquote(row[1])
            if key.strip().casefold() not in {k.casefold() for k in fields}:
                continue
            if key not in fields or key in seen or (exported and key in ('Reference','Value')):
                raise ValueError
            seen.add(key)
            value = single(row,'value') if exported and tag=='property' else sx.unquote(row[2])
            if key == 'Footprint' and value != package:
                raise ValueError
            if key == 'PROD_ID':
                if not value or value.strip()!=value or not value.isprintable() or '${' in value:
                    raise ValueError
                pin = check.digest(value.encode())
                if result is not None and result!=pin:
                    raise ValueError
                result = pin
    return result


def _export_annotation(symbol, root_id, ref):
    """One unit under exactly one root, including case variants of the UUID."""
    matches = [row for proj in sx.children(sx.one(symbol,'instances'),'project')
               for row in sx.children(proj,'path') if sx.unquote(row[1]).casefold()=='/'+root_id.casefold()]
    return (len(matches)==1 and sx.unquote(matches[0][1])=='/'+root_id
            and single(matches[0],'reference')==ref and single(matches[0],'unit')=='1')


def _terminal_export(staged, raw, closure):
    """Observe literal exported contacts without granting ownership to a foreign annotation."""
    roles = {}
    index = _index(staged, raw, closure, snapshot=True, export_pins=roles)
    root = closure[0][staged.name]
    if (len(closure[0]) != 1 or len(closure[1]) != 1 or sx.children(root,'sheet')
            or single(root,'version') != '20231120' or sx.children(root,'variant')):
        raise ValueError(UNAVAILABLE)
    ids = _identities(root)
    if ids[closure[3].casefold()]!=1 or not uuid.UUID(closure[3]).int:
        raise ValueError(UNAVAILABLE)
    symbols = {single(obj,'uuid'):obj for obj in sx.children(root,'symbol')}
    doc, _ = _export_sheets(staged, raw, closure[1])
    pins = defaultdict(dict)
    for name, terminals in index['nets'].items():
        for ref, n in terminals:
            fn, kind = roles[ref,n]
            pins[ref][n] = [name, fn.removesuffix('_'+n), kind]
    parts, differences, paths = {}, [], set()
    for comp in sx.children(sx.one(doc,'components'),'comp'):
        ref = single(comp,'ref')
        record = index['assembly'].get(ref)
        if not record or ref not in pins:
            continue
        stamp, = hierarchy._atoms(comp,'tstamps')
        if (stamp in paths or not uuid.UUID(stamp).int or ids[stamp.casefold()] != 1
                or record['path'] != '/'+stamp):
            raise ValueError(UNAVAILABLE)
        paths.add(stamp)
        symbol = symbols[stamp]
        fields = hierarchy.flat._properties(symbol)
        displayed = hierarchy._ref(fields['Reference'])
        if displayed != ref:
            differences.append([displayed,ref])
        # A displayed reference alone is never a lookup key. Require a
        # unique matching root instance even for a drawing-only equation.
        marking = _terminal_marking(comp,record['package'],exported=True)
        usable = (_export_annotation(symbol,closure[3],ref)
                  and _terminal_marking(symbol,record['package'])==marking
                  and not record['flags'] and not record.get('fit_review') and record['order_fields'] is not None
                  and not sx.children(symbol,'lib_name') and not sx.children(symbol,'variant')
                  and fields.get('Footprint') == record['package'] and _populated_part(comp,symbol,displayed)
                  and sorted(sx.unquote(p[1]) for p in sx.children(symbol,'pin'))==sorted(pins[ref])
                  and not any(sx.children(p,'alternate') for p in sx.children(symbol,'pin')))
        parts[ref] = dict(path='/'+stamp, package=record['package'], value=record['value'],
                          order_fields=record['order_fields'], marking=marking, pins=pins[ref],
                          kind=single(symbol,'lib_id') if usable else '')
    return dict(parts=parts, nets=index['nets'], filename=staged.name, differences=differences,
                unresolved=sorted(index['unresolved']), count=len(index['assembly']))


def terminal_cautions(view):
    count = len(view['unresolved'])
    lead = (f'Check project links · {count} of {view["count"]} exported parts lack a verified project link.'
            if count else 'Saved contacts only. Project links and assembly are not verified.')
    rows = [f'Drawing label {a} · exported as {b}.' for a,b in view['differences'][:6]]
    return [lead, *rows, 'Check annotation in a copy before updating the PCB. No changes made.']


def _contact_inventory(board):
    from . import pcb_route_worker as route
    refs, paths, count = Counter(), Counter(), Counter()
    for fp in sx.children(board,'footprint'):
        ref = route._footprint_reference(fp).casefold()
        refs[ref] += 1
        if sx.one(fp,'path'):
            paths[single(fp,'path').casefold()] += 1
        count.update((ref,sx.unquote(p[1])) for p in sx.children(fp,'pad'))
    return refs,paths,count,_identities(board)


def _contact_match(view, board, net, inventory):
    """Direct pad census. Match the whole group, including other branches, on each read."""
    from . import pcb_route_worker as route
    contacts = route._net_sheet_links(board, net)
    if (not contacts or set(contacts) != set(map(tuple,view['nets'][net]))
            or sx.children(board,'variant')):
        raise ValueError
    refs,paths,count,ids = inventory
    for (ref,n), (owner,uid,path,page,file) in contacts.items():
        item = view['parts'][ref]
        if (refs[ref.casefold()] != 1 or paths[path.casefold()] != 1 or path != item['path']
                or count[ref.casefold(),n]!=1 or file != view['filename'] or page not in ('Root','/')
                or ids[owner.casefold()] != 1 or ids[uid.casefold()] != 1
                or item['pins'][n][0] != net):
            raise ValueError
    return contacts


def _divider_match(view, case, board, baseline, inventories):
    return _matched_branch(view,case,((board,inventories[0]),(baseline,inventories[1])))


def _matched_branch(view, case, snapshots):
    """For each required board check the whole group. Also bind contacts across PCB captures."""
    from . import pcb_route_worker as route
    if not snapshots or any(not tree for tree, _ in snapshots):
        raise ValueError
    refs = (case['controller'],case['top'],case['bottom'])
    if len(view['nets'][case['rail']]) < 2:
        raise ValueError
    if case['nominal'] is not None:
        # A disconnected sense resistor or one tied to a different rail
        # cannot establish the boosted output. Trace SW -> anode -> cathode.
        switch = view['parts'][case['controller']]['pins']['1'][0]
        # A conflicting driver, unresolved terminal or deliberate open
        # makes this comparison ambiguous even with a correctly wired FB.
        for net in (switch,case['rail']):
            for ref, number in view['nets'][net]:
                if view['parts'][ref]['pins'][number][2] not in ('input','power_in','passive'):
                    raise ValueError
        diode, = [ref for ref,n in view['nets'][switch]
                  if re.fullmatch('D[0-9]+',ref) and view['parts'][ref]['kind']
                  and sorted(view['parts'][ref]['pins'].values()) ==
                      sorted([[switch,'A','passive'],[case['rail'],'K','passive']])]
        refs += (diode,)
    names = {label for ref in refs for label,fn,role in view['parts'][ref]['pins'].values()}
    if len(names)>10:
        raise ValueError
    for name in names:
        first, *rest = [_contact_match(view,tree,name,inventory) for tree,inventory in snapshots]
        if any(contacts != first for contacts in rest):
            raise ValueError
    for tree,_ in snapshots:
        by_ref = {route._footprint_reference(fp):fp for fp in sx.children(tree,'footprint')}
        codes = route._net_codes(tree)
        for ref in refs:
            item, fp = view['parts'][ref], by_ref[ref]
            fields = _assembly_fields(fp)
            pads = sx.children(fp,'pad')
            if (not item['kind'] or not fields or fields['flags'] or _uncertain_fit(fp)
                    or _terminal_marking(fp,item['package']) != item.get('marking')
                    or sx.children(fp,'net_tie_pad_groups')
                    or any(item[k]!=fields[k] for k in ('path','package','value','order_fields'))
                    or sorted(sx.unquote(pad[1]) for pad in pads)!=sorted(item['pins'])):
                raise ValueError
            for pad in pads:
                number = sx.unquote(pad[1])
                name,fn,kind = item['pins'][number]
                actual = single(pad,'pinfunction') if sx.one(pad,'pinfunction') else ''
                if (not name or route._net_assignment(pad,codes)[0]!=name
                        or 'no_connect' in kind or kind!=single(pad,'pintype')
                        or actual not in (fn,fn+'_'+number)):
                    raise ValueError


def saved_feedback_trial(view, board, question):
    """One saved board, unlike the opening and current snapshots in the PCB editor."""
    from .component_review import feedback_pair, feedback_trial
    caution, *notes = terminal_cautions(view)
    op, ref = question[:2]
    if op not in ('setpoint','divider','resistor_trial') or not board:
        raise ValueError('A saved board and one feedback question are required.')
    parts = view['parts']
    # A displayed alias must never select a different exported instance.
    if ref not in parts or any(before.casefold() == ref.casefold() for before, _ in view['differences']):
        aliases = [f'Drawing label {a} · exported as {b}.' for a,b in view['differences']
                   if a.casefold()==ref.casefold()]
        return dict(title='No calculation',note='Check the exported reference and the drawing label before comparing this part.',
                    rows=aliases[:6] or ['Look up the reference in the saved pin list.'], checks=[caution],joined=False)
    candidates = []
    for net in {label for label,_,_ in parts[ref]['pins'].values()}:
        try:
            case = feedback_pair(view['nets'][net],parts)
        except (ValueError,LookupError,TypeError,ArithmeticError):
            continue
        subjects = (case['top'],case['bottom']) if op == 'resistor_trial' else (case['controller'],)
        if ref in subjects:
            candidates.append(case)
    if len(candidates)!=1:
        raise ValueError('Check the exported reference, feedback pin and both divider branches.')
    case, = candidates
    device, top, bottom = case['controller'], case['top'], case['bottom']
    if (case['nominal'] is None or parts[device]['package'] != 'SparkFun-Semiconductor-Standard:SOT23-5'
            or any(parts[device]['order_fields'].values())):
        raise ValueError('Check the controller marking, ordering code, package and feedback reference.')
    try:
        _matched_branch(view, case, ((board,_contact_inventory(board)),))
    except (ValueError,LookupError,TypeError,AttributeError):
        raise ValueError('The feedback branch could not be matched to the saved PCB. Check pad assignments and values.') from None
    title = f'{device}.{case["sense"]} · {top} {parts[top]["value"]} above, {bottom} {parts[bottom]["value"]} below'
    if not 0 < case['nominal'] < 29:
        raise ValueError('Check the 29 V ceiling and switch stress in the AP3012 data sheet.')
    lines = [f'As drawn · {float(case["nominal"]):.4f} V ideal at 1.25 V feedback.']
    if op != 'divider':
        change = dict(target=question[2]) if op=='setpoint' else dict(replacement=(ref,question[2]))
        intro, trials = feedback_trial(case,parts,**change)
        if any(not 0 < v < 29 for v,_ in trials):
            raise ValueError('No comparison. Check the 29 V ceiling and switch stress in the AP3012 data sheet.')
        lines.extend([intro, *(description for _,description in trials)])
    notes.extend([f'{case["rail"]} → {top} → {case["node"]} → {bottom} → {case["ground"]}.',
                  f'Diodes AP3012 DS44577 pp. 1–2 · 1.25 V × (1 + {top}/{bottom}).',
                  'Only saved pad assignments checked. Verify input below output, enable, tolerance, load, switch stress and stability.',
                  'The feedback limits on p. 4 assume 5 V input, 24 V output and 30 mA. No range inferred here.'])
    return dict(title=title,note='\n'.join(lines),rows=notes,
                checks=[caution,'Not a regulation or assembly check. No design changes.'],joined=False)


def terminal_overview(view, board, baseline):
    """Offer one addressable next question only after the whole proposed branch checks out."""
    from .component_review import feedback_pair
    notes = terminal_cautions(view)
    lead = notes[:2]
    candidates = [(r,n,net) for r,item in view['parts'].items() for n,(net,fn,kind) in item['pins'].items()
                  if fn in ('FB','VFB') and kind=='input' and re.fullmatch(r'[A-Z][A-Z0-9]{0,6}[0-9]+',r)
                  and re.fullmatch('[1-9][0-9]{0,3}',n)]
    if len(candidates)==1:
        ref, number, net = candidates[0]
        try:
            case = feedback_pair(view['nets'][net],view['parts'])
            _divider_match(view,case,board,baseline,(_contact_inventory(board),_contact_inventory(baseline)))
        except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError):
            pass
        else:
            lead.append(f'For the feedback divider, ask “What connects to {ref}.{number}?”')
    return '\n'.join(lead), [*notes,'Saved KiCad 8 contacts only. Select one pad and ask “Check pin assignments”.']


def terminal_review(view, board, baseline, net, *, setting=False, selected=None):
    """Select the next check from actual evidence. Stop at the last verified claim."""
    from .component_review import feedback_pair
    warning, *notes = terminal_cautions(view)
    try:
        inventories = _contact_inventory(board), _contact_inventory(baseline)
        contacts = _contact_match(view,board,net,inventories[0])
        if contacts != _contact_match(view,baseline,net,inventories[1]):
            raise ValueError
        if selected is not None:
            picked, = [k for k,entry in contacts.items() if entry[1]==selected]
    except (ValueError, LookupError, TypeError, AttributeError):
        return ['Check this net’s pad numbers and footprint paths against the KiCad export.',warning,*notes]
    terminals = view['nets'][net]
    inventory = ', '.join(f'{r}.{n}' for r,n in terminals[:8])
    census = f'{len(terminals)} pad assignments match the export · {inventory}'+(' …' if len(terminals)>8 else '.')
    if selected is not None:
        census = f'{picked[0]}.{picked[1]} · saved root sheet. '+census
    parts = view['parts']
    try:
        case = feedback_pair(terminals,parts)
        _divider_match(view,case,board,baseline,inventories)
    except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError):
        if not setting:
            return [census+' '+warning,*notes,'Matching assignments do not prove copper continuity.']
        return ['Select the feedback pin with two verified resistors. Check part values, links and any other branches. '+warning,
                census,*notes]
    ref, a, b = case['controller'], case['top'], case['bottom']
    if not setting:
        return [census+f'\n{a} and {b} form a divider. Ask “What sets this voltage?”\n'+warning,
                *notes,'Matching assignments do not prove copper continuity.']
    target = case['nominal']
    factor = f"{float(case['factor']):.5g}"
    lead = (f'Ideal divider setting · {float(target):.4f} V at 1.25 V feedback.' if target is not None
            else f'Passive ratio only · the upper node is {factor} × the feedback voltage. Reference unknown.')
    lead += f"\n{ref}.{case['sense']} · {a} {parts[a]['value']} above, {b} {parts[b]['value']} below."
    if target is not None:
        lead += ' Actual voltage depends on operating conditions.'
    rows = [census, f"From {case['rail']} through {a} to {net}, then {b} to {case['ground']}.",
            f'With negligible input current, 1 + {a}/{b} = {factor}.']
    if target is not None:
        rows.extend(['AP3012 · Diodes DS44577 Rev 2-2 pp. 1–2. The feedback limits on p. 4 use 5 V input, 24 V output and 30 mA.',
                     'No guaranteed range here. Check tolerances, feedback bias and operating conditions.'])
    return [lead+'\n'+warning, *notes, *rows,
            'Conditional on the marked parts and pin assignments. No check of continuity, regulation or load capacity.']


def editor_locks(board):
    """Require the supervised PCB's own project and board locks, no open sheet."""
    from .installed_entry import _pcb_locks
    from autorouter.native_action import SelectionRefusal
    try:
        return _pcb_locks(board)
    except (OSError, ValueError, RecursionError, TypeError):
        raise SelectionRefusal('Cannot verify the PCB and project locks. Keep your edits. '
                               'Close any other editor for this project before checking the saved design.') from None


def freeze(session, board, files, cli, child_pins, *, check_turn=None):
    """Freeze an opening snapshot or a single root export inside a local read job.

    A direct editor turn pins only its root. Never discover additional
    sheets, use the older import fallback or reuse another turn's evidence.
    """
    sheet = board.with_suffix('.kicad_sch')
    project = board.with_suffix('.kicad_pro').name
    direct = check_turn is not None
    if direct:
        check_turn()
        if 'fp-lib-table' in files or 'sym-lib-table' in files:
            raise ValueError('Use Inspect copper snapshot for projects with local library tables.')
    try:
        source, closure = _capture(sheet, files[sheet.name], copper_snapshot=not direct, root_only=direct)
    except (ValueError, LookupError, TypeError, OSError, RecursionError):
        if direct:
            raise ValueError('This check needs one current saved sheet. Use Inspect copper snapshot for a hierarchy or older project.') from None
        # An older hierarchy can still expose missing package contacts. This
        # tagged inventory is never supplied as a KiCad signal observation.
        try:
            packages,pins = _import_table(sheet,files[sheet.name])
            if any(provenance.file_digest(path,check.SHEET_LIMIT)[0]!=pin
                   or os.path.lexists(path.with_name('~'+path.name+'.lck')) for path,pin in pins.items()):
                return None
            raw = check._json(dict(imported_packages=packages,files={k:check.digest(v) for k,v in files.items()},
                                   child_sheets={path.name:pin for path,pin in pins.items()},evidence={}))
            if len(raw)>check.OUTPUT_LIMIT:
                return None
        except (ValueError,LookupError,TypeError,OSError,AttributeError,RecursionError):
            return None
        child_pins.update(pins)
        check._write_new(session/'signal-links.json',raw)
        return check.digest(raw)

    def current():
        if direct:
            check_turn()
            if editor_locks(board) != locks:
                raise ValueError('The saved project locks changed.')
        for name, raw in inputs.items():
            if (provenance.read_bytes(board.parent/name, check.OUTPUT_LIMIT if name == sheet.name else check.SHEET_LIMIT) != raw
                    or (not (direct and name == project)
                        and os.path.lexists((board.parent/name).with_name('~' + Path(name).name + '.lck')))):
                raise ValueError('A saved sheet changed. Reopen the snapshot.')
        if validation.tool_identity(cli) != tools:
            raise ValueError('The native checker changed. Reopen Copperpath.')

    child_pins.update({board.parent/k: check.digest(raw) for k, raw in source.items() if k != sheet.name})
    if direct:
        locks = editor_locks(board)
    tools = validation.tool_identity(cli)
    inputs = {project: files[project], **source}
    if direct:
        current()
    artifacts = {}
    def observe(path, raw):
        try:
            if single(closure[0][sheet.name],'version')=='20231120':
                return dict(terminal_export=_terminal_export(path,raw,closure))
            return _index(path, raw, closure, snapshot=True)
        except (ValueError, LookupError, TypeError, RecursionError):
            return None
    result = check._native(session/'signals', {k:v for k,v in inputs.items() if k != sheet.name},
                           source[sheet.name], None, current, cli=cli, installed_profile=True,
                           sheet_name=sheet.name, read_source_netlist=observe, source_artifacts=artifacts,
                           signal_origin=board.parent)['source']['observation']
    current()
    if result is None:
        return None
    if single(closure[0][sheet.name],'version')=='20230121':
        root_links = {r:c for r,c in result['components'].items() if c['sheet']=='/'}
        complete = _unique_page_links(closure[0], closure[1], result['components'])
        if not complete and (not root_links or not _unique_root_links(closure[0][sheet.name],sheet.name,root_links)):
            return None
        # Do not offer assembly, setting, edit or paired-board evidence.
        result = {k:result[k] for k in ('nets','components','unresolved','project_issues','sheets','input_branches','resistor_ends')
                  if k in result and (complete or k not in ('input_branches','resistor_ends'))}
        result['older_contact_paths' if complete else 'older_root_only'] = True
    result.update(files={k:check.digest(v) for k,v in files.items()},
                  evidence={**artifacts, **{'source/' + k:check.digest(v) for k,v in inputs.items()}})
    raw = check._json(result)
    if len(raw) > check.OUTPUT_LIMIT and result.pop('plain_resistors', None):
        raw = check._json(result)
    if len(raw) > check.OUTPUT_LIMIT and result.pop('marked_resistors', None):
        raw = check._json(result)
    if len(raw) > check.OUTPUT_LIMIT and result.pop('package_sections', None):
        raw = check._json(result)
    if len(raw) > check.OUTPUT_LIMIT and result.pop('marked_power', None):
        raw = check._json(result)
    if len(raw) > check.OUTPUT_LIMIT and result.pop('resistor_ends', None):
        raw = check._json(result)
    if len(raw) > check.OUTPUT_LIMIT and result.pop('input_branches', None):
        raw = check._json(result)
    if len(raw) > check.OUTPUT_LIMIT:
        return None
    check._write_new(session/'signal-links.json', raw)
    return check.digest(raw)


class AmbiguousPad(ValueError):
    pass


def _unlinked_artwork(fp, identities, repeated):
    """Bound a pin-census exception to anonymous silk/fab drawings only."""
    marks = {'property', 'fp_line', 'fp_circle'}
    if (not isinstance(fp[1], str) or not sx.unquote(fp[1]) or sx.children(fp, 'pad')
            or any(not isinstance(item, list) or not item or item[0] not in marks | {'at','layer','uuid','embedded_fonts'}
            for item in fp[2:]) or single(fp, 'layer') not in ('F.Cu','B.Cu')):
        return False
    for item in [fp] + [row for row in fp[2:] if row[0] in marks]:
        uid = hierarchy.flat._uuid(single(item, 'uuid')).casefold()
        if not uuid.UUID(uid).int:
            return False
        if item is not fp and single(item, 'layer') not in ('F.SilkS','B.SilkS','F.Fab','B.Fab'):
            return False
        if item[0] == 'property' and (len(item) < 3 or item[2] != '""'):
            return False
        if identities[uid] != 1:
            # Pasted drawings can repeat identical, empty, hidden metadata.
            # Count every occurrence. A collision with any other kind of item
            # still blocks the pin census, even on a different net.
            if (item[0] != 'property' or sx.unquote(item[1]) not in ('Datasheet', 'Description')
                    or single(item, 'hide') != 'yes' or (repeated[uid] and repeated[uid][0] != item)):
                return False
            repeated[uid].append(item)
    return any(row[0] in ('fp_line', 'fp_circle') for row in fp[2:])


def _identities(tree):
    from . import pcb_route_worker as route
    return Counter(sx.unquote(row[1]).casefold() for row in route._walk(tree)
                   if len(row) == 2 and row[0] == 'uuid' and isinstance(row[1], str))


def _graphic_labels(tree):
    """Only repeated placeholders need an exception. Preserve single unannotated parts."""
    from . import pcb_route_worker as route
    refs = (route._footprint_reference(fp) for fp in sx.children(tree, 'footprint'))
    counts = Counter(ref.casefold() for ref in refs if ref)
    return {ref for ref, count in counts.items() if count > 1 and ref != 'ref**'
            and re.fullmatch(r'[a-z]{1,8}\*{2,3}', ref)}


def _board_graphic(tree, fp, ref, identities, *, export_mark=False, unlinked_silk=False):
    """Only for read-only pin and assembly counts. Mask artwork still needs review."""
    if (len(fp) < 2 or not isinstance(fp[1], str) or not sx.unquote(fp[1])
            or sx.children(fp, 'pad') or sx.children(fp, 'path')):
        raise ValueError(UNAVAILABLE)
    layers = set()
    items = fp[2:]
    if sx.children(fp,'version'):
        headers = [sx.one(tree,k) for k in ('version','generator','generator_version')]
        if not all(headers) or items[:3] != headers:
            raise ValueError(UNAVAILABLE)
        items = items[3:]
    expected = ['attr','exclude_from_pos_files','exclude_from_bom']
    if unlinked_silk:
        # Some excluded drawings lack the board_only flag. Keep these in the
        # read-only problem list, never as evidence for a terminal match.
        expected.append('allow_missing_courtyard')
        for key in ('descr', 'tags'):
            if sx.children(fp, key):
                single(fp, key)
        items = [v for v in items if not (isinstance(v, list) and v and v[0] in ('descr', 'tags'))]
    elif not export_mark:
        expected.insert(1, 'board_only')
    if (sx.one(fp,'attr') != expected
            or single(fp,'layer') not in ('F.Cu','B.Cu') or not sx.children(fp,'fp_poly')
            or any(not isinstance(v,list) or not v or (v[0] not in
                   ('layer','uuid','property','at','locked','embedded_fonts','attr','fp_poly')
                   and v != ['duplicate_pad_numbers_are_jumpers','no']) for v in items)):
        raise ValueError(UNAVAILABLE)
    for item in [fp, *sx.children(fp,'property'), *sx.children(fp,'fp_poly')]:
        uid = hierarchy.flat._uuid(single(item,'uuid')).casefold()
        if not uuid.UUID(uid).int or identities[uid] != 1:
            raise ValueError(UNAVAILABLE)
        if item is not fp:
            layer = single(item,'layer')
            if unlinked_silk and (layer not in ('F.SilkS','B.SilkS','F.Fab','B.Fab')
                                  or item[0] == 'fp_poly' and layer not in ('F.SilkS','B.SilkS')):
                raise ValueError(UNAVAILABLE)
            if layer not in ('F.SilkS','B.SilkS','F.Fab','B.Fab','F.Mask','B.Mask') or sx.one(item,'net'):
                raise ValueError(UNAVAILABLE)
            if item[0] == 'fp_poly':
                layers.add(layer)
    return single(fp,'uuid'), ref, tuple(sorted(layers))


def _anonymous_hole(fp, identities, *, export_mark=False):
    """Count an unassigned board hole separately. Never match it to a schematic pin."""
    pads = sx.children(fp, 'pad')
    if (len(pads) != 1 or sx.one(fp, 'attr') != ['attr','exclude_from_pos_files','exclude_from_bom']
            or any(sx.one(fp,k) is not None for k in ('path','sheetfile','sheetname','net_tie_pad_groups','zone'))
            or not sx.unquote(fp[1]).startswith('MountingHole:MountingHole_')):
        return None
    pad = pads[0]
    plated = pad[1:4] == ['"1"', 'thru_hole', 'circle']
    # The saved netlist census may also encounter an unnumbered,
    # unassigned round mechanical hole. Keep the live path strict.
    mechanical = (export_mark and pad[1:4] == ['""', 'np_thru_hole', 'circle']
                  and {v[0] for v in pad[4:]} == {'uuid','at','size','drill','layers'}
                  and sx.one(pad,'size') == ['size',single(pad,'drill'),single(pad,'drill')])
    if (not (plated or mechanical) or sx.one(pad,'layers') != ['layers','"*.Cu"','"*.Mask"']
            or any(sx.one(pad,k) is not None for k in ('net','pinfunction','pintype','padstack'))
            or len(sx.one(pad, 'drill', [])) != 2 or sx.coordinate_units(single(pad, 'drill'), 10**6) <= 0):
        return None
    ids = tuple(hierarchy.flat._uuid(single(row, 'uuid')).casefold() for row in (fp,pad))
    if any(identities[uid] != 1 or not uuid.UUID(uid).int for uid in ids):
        raise ValueError(UNAVAILABLE)
    return ids


def _verified_root_paths(root, filename, components):
    """Only an unambiguous one-sheet export may be compared without redundant sheet labels."""
    if not components or sx.children(root, 'sheet') or sx.children(root, 'variant'):
        return False
    return _unique_root_links(root,filename,components)


def _unique_root_links(root, filename, components):
    """Count all UUIDs on the page, including wires and pins of unrelated symbols."""
    identities = _identities(root)
    for entry in components.values():
        path = entry['path']
        if (entry['sheet'] != '/' or entry['file'] != filename or not re.fullmatch(r'/[0-9a-fA-F-]{36}', path)
                or identities[path[1:].casefold()] != 1 or not uuid.UUID(path[1:]).int):
            return False
    return len({e['path'].casefold() for e in components.values()}) == len(components)


def _unique_page_links(trees, instances, components):
    """Augment the netlist's project and unit checks with per-drawing UUID ownership."""
    if not components:
        return False
    counts = {file:_identities(tree) for file,tree in trees.items()}
    def unique(file, uid):
        return counts[file][uid.casefold()] == 1 and bool(uuid.UUID(uid).int)

    pages = {row['ids']:row for row in instances}
    if len(pages) != len(instances) or () not in pages:
        return False
    for path, row in pages.items():
        # A shared page has one drawing but several physical placements.
        if path and not unique(pages[path[:-1]]['file'], path[-1]):
            return False
        if not unique(row['file'], single(trees[row['file']], 'uuid')):
            return False
    for part in components.values():
        path = part['path'].split('/')
        row = pages.get(tuple(path[1:-1]))
        if (path[0] or not row or part['file'] != row['file']
                or part['sheet'] != '/' + ''.join(name+'/' for name in row['names'])
                or not unique(row['file'],path[-1])):
            return False
    return len({c['path'].casefold() for c in components.values()}) == len(components)


def _root_comparison(index, tree, baseline):
    # No missing-label exception for a partial export or a single stripped footprint.
    if not index.get('root_paths') or index['sheets'] != 1 or index['unresolved']:
        return False
    for board in (tree, baseline):
        if (sx.one(board,'version') != ['version','20260206'] or sx.children(board,'variant')
                or any(sx.children(fp,'sheetfile') or sx.children(fp,'sheetname')
                       for fp in sx.children(board,'footprint'))):
            return False
    return True


def _root_package(fp, component):
    return component['sheet'] == '/' and _pin_package(fp, component)


def _pin_package(fp, component):
    return ('board_only' not in sx.one(fp, 'attr', [])
            and not sx.children(fp, 'variant') and not sx.children(fp, 'net_tie_pad_groups')
            and {sx.unquote(p[1]) for p in sx.children(fp,'pad') if sx.unquote(p[1])}
            == set(component['pins']))


def _member_sets(tree, names, components, *, root_paths=False, drawings=None):
    """Every land of a shared pin must have one assignment on one linked footprint."""
    from . import pcb_route_worker as route
    codes = route._net_codes(tree)
    identities = _identities(tree)
    paths = Counter(single(fp, 'path').casefold() for fp in sx.children(tree, 'footprint')
                    if sx.one(fp, 'path'))
    pads, refs, owners = defaultdict(list), set(), {}
    repeated = defaultdict(list)
    graphic_labels = _graphic_labels(tree)
    checked_drawings = set()
    for fp in sx.children(tree, 'footprint'):
        ref = route._footprint_reference(fp)
        if drawings and (uid := single(fp, 'uuid').casefold()) in drawings:
            # Only a saved supply follow-up supplies this proof. Check all
            # identities against the original tree, including the target pad.
            if ref in components or _excluded_drawing(tree, fp, ref, identities) != drawings[uid]:
                raise ValueError(UNAVAILABLE)
            checked_drawings.add(uid)
            continue
        if ref and ref.casefold() in graphic_labels:
            _board_graphic(tree,fp,ref,identities)
            if ref in components:
                raise ValueError(UNAVAILABLE)
            continue
        if ref == 'REF**':
            if not _anonymous_hole(fp, identities):
                raise ValueError(UNAVAILABLE)
            continue
        if ref == '' and _unlinked_artwork(fp, identities, repeated):
            continue
        if not ref or ref.casefold() in refs:
            raise ValueError(UNAVAILABLE)
        refs.add(ref.casefold())
        component = components.get(ref)
        matches = False
        for pad in sx.children(fp, 'pad'):
            key = ref, sx.unquote(pad[1])
            label = route._net_assignment(pad, codes)[0]
            if label not in names:
                pads[key].append(None)
                continue
            matches = True
            hierarchy._ref(ref)
            hierarchy._pin(key[1])
            ident = hierarchy.flat._uuid(single(pad, 'uuid'))
            if identities[ident.lower()] != 1 or not uuid.UUID(ident).int:
                raise AmbiguousPad(f'Check {ref}.{key[1]} in KiCad. The board does not uniquely identify this pad.')
            pads[key].append((label, ident))
        if matches:
            if not component:
                raise ValueError('Unresolved sheet instance')
            owner = hierarchy.flat._uuid(single(fp, 'uuid'))
            link = single(fp, 'path')
            if (paths[link.casefold()] != 1 or identities[owner.lower()] != 1 or not uuid.UUID(owner).int
                    or link != component['path']
                    or (not root_paths and (single(fp, 'sheetname') != component['sheet']
                                             or single(fp, 'sheetfile') != component['file']))
                    or (root_paths and not _root_package(fp, component))
                    or sx.unquote(fp[1]) != component['footprint']):
                raise ValueError('The PCB footprint link differs from the saved schematic.')
            owners[ref] = owner
    if drawings and checked_drawings != drawings.keys():
        raise ValueError(UNAVAILABLE)
    if any(len(rows) != identities[uid] for uid, rows in repeated.items()):
        raise ValueError(UNAVAILABLE)
    result = {name:{} for name in names}
    for (ref, pin), ids in pads.items():
        if any(ids):
            if None in ids or pin not in components[ref]['pins']:
                raise ValueError(UNAVAILABLE)
            labels = {name for name, uid in ids}
            if len(labels) != 1:
                raise ValueError(UNAVAILABLE)
            result[labels.pop()][ref, pin] = owners[ref], sorted(uid for name, uid in ids)
    if not all(result.values()):
        raise ValueError(UNAVAILABLE)
    return result


def _members(tree, net, components):
    return _member_sets(tree, {net}, components)[net]


def _link_set(index, net):
    """Discover links by their actual terminal sets, without guessing interface roles."""
    nets = index['nets']
    selected = nets.get(net, [])
    ends = sorted({ref for ref, _ in selected})
    if len(selected) != 2 or len(ends) != 2:
        return None
    direct, sides = {}, defaultdict(dict)
    for name, pins in nets.items():
        if not 2 <= len(pins) <= 8:
            continue
        roles = {ref for ref, _ in pins} & set(ends)
        if len(roles) == 2 and len(pins) == 2:
            direct[name] = sorted(tuple(p) for p in pins)
        elif len(roles) == 1:
            owner, = roles
            devices = [pin for ref, pin in pins if ref == owner]
            if len(devices) != 1:
                continue
            for ref, pin in pins:
                if ref != owner:
                    sides[ref][pin] = owner, devices[0], name
    if not 3 <= len(direct) <= 8 or net not in direct:
        return None
    links = {}
    for ref, pins in sides.items():
        if ({r for r, _, _ in pins.values()} == set(ends) and len(pins) == 2
                and sorted(pins) == sorted(index['components'].get(ref, {}).get('pins', []))):
            links[ref] = sorted((r, first, n, last) for last, (r, first, n) in pins.items())
    if len(links) > 4:
        return None
    return ends, direct, links


def _link_mark(index, fp, saved, ref):
    """Describe the fields on a two-pin option without treating a zero as a short."""
    source = index['assembly'].get(ref)
    board = _assembly_fields(fp)
    if (not source or not board or board != _assembly_fields(saved)
            or any(source[k] != board[k] for k in ('path', 'package', 'value'))
            or set(source['flags']) != set(board['flags'])
            or not re.fullmatch(r'[A-Za-z0-9.+µΩ/-]{1,24}', source['value'])):
        return 'check value and population in KiCad'
    status = 'do not populate' if 'dnp' in source['flags'] else 'no DNP flag'
    if 'exclude_from_bom' in source['flags']:
        status += ', excluded from BOM'
    return f'marked {source["value"]} · {status}'


class PinNetDifference(ValueError):
    "Both ends have a verified identity but their assigned net names disagree."


def _circuit_members(index, tree, baseline, case):
    from . import pcb_route_worker as route
    if case.get('drawing_only'):
        raise ValueError(UNAVAILABLE)
    names = set(case['nodes'])
    current = _member_sets(tree, names, index['components'])
    boards = (tree,) if tree is baseline else (tree, baseline)
    if (any(sx.children(b, 'variant') for b in boards)
            or tree is not baseline and current != _member_sets(baseline, names, index['components'])):
        raise ValueError
    for board in boards:
        by_ref = {route._footprint_reference(fp):fp for fp in sx.children(board, 'footprint')}
        for ref in case['refs']:
            fp = by_ref[ref]
            fields = _assembly_fields(fp)
            source = index['assembly'][ref]
            if (not fields or not source or sx.one(fp, 'net_tie_pad_groups')
                    or any(fields[k] != source[k] for k in ('path','package','value','flags'))
                    or set(fields['flags']) - {'exclude_from_pos_files'}
                    or any(len(ids) != 1 for pads in current.values()
                           for (r, _), (_, ids) in pads.items() if r == ref)):
                raise ValueError
            if ref == case['refs'][0] or ref in case.get('other_functions', {}):
                functions = (case['functions'] if ref == case['refs'][0] else case['other_functions'][ref])
                for number, function in functions.items():
                    pad, = [p for p in sx.children(fp, 'pad') if sx.unquote(p[1]) == number]
                    if single(pad, 'pinfunction') not in (function, function+'_'+number):
                        raise ValueError
                    if 'pin_types' in case and single(pad, 'pintype') != case['pin_types'][number]:
                        raise ValueError
                if 'pin_types' in case and len(sx.children(fp,'pad')) != len(case['functions']):
                    raise ValueError
            elif len(sx.children(fp, 'pad')) != 2:
                raise ValueError
    if any({tuple(k) for k in index['nets'][name]} != current[name].keys() for name in names):
        ref = case['refs'][0]
        for pin, role in case['functions'].items():
            expected = [n for n in names if [ref, pin] in index['nets'][n]]
            found = [n for n in names if (ref, pin) in current[n]]
            if len(expected) == len(found) == 1 and found != expected:
                raise PinNetDifference(f'{ref}.{pin} {role} · schematic {expected[0]}, saved PCB {found[0]}. '
                                       'Confirm the intended wiring before updating the board.')
        raise ValueError
    return current


def across_part(index, tree, baseline, net, selected):
    """Both nets and the device identity must agree, even when selecting just one pad."""
    from . import pcb_route_worker as route
    from .component_review import opposite_pin
    candidates = index.get('two_pin', {})
    if not candidates:
        return []
    try:
        matches = [(ref, sx.unquote(p[1])) for fp in sx.children(tree, 'footprint')
                   if (ref := route._footprint_reference(fp)) in candidates
                   for p in sx.children(fp, 'pad') if single(p, 'uuid') == selected]
        if not matches:
            return []
        (ref, near), = matches
        ends = candidates[ref]
        members = _circuit_members(index, tree, baseline, dict(nodes=ends, refs=[ref], functions={}))
        if (near not in ('1','2') or ends[int(near)-1] != net
                or members[net][ref, near][1] != [selected]):
            raise ValueError
        for board in ((tree,) if tree is baseline else (tree, baseline)):
            fp, = [f for f in sx.children(board,'footprint') if route._footprint_reference(f) == ref]
            pads = sx.children(fp, 'pad')
            if (len(pads) != 2 or any(single(p,'pintype') != 'passive' for p in pads)
                    or any(sx.one(p,'pinfunction') and single(p,'pinfunction') not in ('','~') for p in pads)):
                raise ValueError
        other = ends[1] if near == '1' else ends[0]
        peers = [(index['components'][r]['sheet'], r, pin) for r,pin in members[other] if r != ref]
        return opposite_pin(ref, near, ends, index['assembly'][ref]['value'], peers)
    except (ValueError, AttributeError, TypeError, KeyError, IndexError):
        return ['Other side unconfirmed. Check both pad assignments, sheet links and component fields in KiCad.']


def _matrix_layout(index, tree, baseline, case):
    """Only compare dimensions on identified lands and one-to-one output nets."""
    from . import pcb_route_worker as route
    ref = case['refs'][0]
    boards = (tree,) if tree is baseline else (tree,baseline)
    rows = []
    try:
        lands = []
        for board in boards:
            fp, = [fp for fp in sx.children(board,'footprint') if route._footprint_reference(fp) == ref]
            ep, = [pad for pad in sx.children(fp,'pad') if sx.unquote(pad[1]) == '33']
            lands.append(route.exposed_drills(board,fp,ep,case['nodes'][1]))
        if lands[0] != lands[-1]:
            raise ValueError
        holes = lands[0][1]
        bores = {v[1] for v in holes.values()}
        size = f' ({route._mm(next(iter(bores)))} mm drill)' if len(bores) == 1 else ''
        rows.append(f'{ref}.33 · {len(holes)} return vias centred inside the exposed pad{size}. '
                    'Lumissil pp. 18–19 suggests 9 or 16 as typical. Verify the opposite ground area, '
                    'heat dissipation and assembly process.')
    except (ValueError, LookupError, TypeError, AttributeError):
        rows.append('Check the exposed pad and its ground vias manually. Drill count unavailable.')
    try:
        groups = {kind:{p for p,role in case['functions'].items() if p != '14' and role.startswith(kind)}
                  for kind in ('SW','CS')}
        outputs = groups['SW'] | groups['CS']
        pins = [(p,name) for name,terms in index['nets'].items() for r,p in terms if r == ref and p in outputs]
        nets = dict(pins)
        if (len(pins) != 23 or set(nets) != outputs or len(set(nets.values())) != 23
                or set(nets.values()).intersection(case['nodes'])
                or any(sum(r == ref for r,_ in index['nets'][name]) != 1 for name in nets.values())):
            raise ValueError
        _circuit_members(index,tree,baseline,dict(case,nodes=list(nets.values())))
        widths = [route.drawn_widths(b,nets.values()) for b in boards]
        if widths[0] != widths[-1]:
            raise ValueError
        def span(pads):
            sizes = set().union(*(widths[0][nets[p]] for p in pads))
            return '–'.join(route._mm(n) for n in sorted({min(sizes),max(sizes)}))
        rows.append(f'Drawn tracks · SW1–8 nets {span(groups["SW"])} mm, CS1–15 nets {span(groups["CS"])} mm. '
                    'Pin 14 excluded. Lumissil p. 19 recommends much wider switch traces. '
                    'Review narrow sections under combined load. Pours and current capacity were not assessed.')
    except (ValueError, LookupError, TypeError, AttributeError):
        rows.append('Check switch and sink widths manually. Output assignments or track sizes could not be verified.')
    return rows


def _checked_branch_fields(index, fp, key, leg, *, endpoint=False):
    actual = _assembly_fields(fp)
    if (not actual or _uncertain_fit(fp) or actual['order_fields'] is None or actual['aliases']
            or _linked_value(fp,False,passive=key == leg,endpoint=endpoint) != actual['value']
            or actual['value'] != index['assembly'][key]['value']
            or actual['order_fields'] != index['assembly'][key]['order_fields']):
        raise ValueError


def termination_members(index, tree, baseline, case):
    from . import pcb_route_worker as route
    ref,leg,*links = case['refs']
    members = _circuit_members(index,tree,baseline,case)
    for board in (tree,) if tree is baseline else (tree,baseline):
        for fp in sx.children(board,'footprint'):
            key = route._footprint_reference(fp)
            if key not in case['refs']:
                continue
            _checked_branch_fields(index,fp,key,leg)
            if key in links:
                for pad in sx.children(fp,'pad'):
                    n = sx.unquote(pad[1])
                    if (n not in ('1','2') or single(pad,'pintype')!='passive'
                            or single(pad,'pinfunction') not in ('Pin_'+n,'Pin_'+n+'_'+n)):
                        raise ValueError(UNAVAILABLE)
    return members


def matrix_members(index, tree, baseline, case):
    """Shared proof for PCB selection and saved schematic questions."""
    from . import pcb_route_worker as route
    ref, leg = case['refs']
    members = _circuit_members(index, tree, baseline, case)
    for board in (tree,) if tree is baseline else (tree, baseline):
        for fp in sx.children(board, 'footprint'):
            key = route._footprint_reference(fp)
            if key not in (ref,leg):
                continue
            _checked_branch_fields(index,fp,key,leg)
            required = case['terminal_types'] if key == ref else {'1':'passive', '2':'passive'}
            seen = set()
            for pad in sx.children(fp,'pad'):
                number = sx.unquote(pad[1])
                if (not number and sx.one(pad,'layers') == ['layers','"F.Paste"']
                        and not any(sx.children(pad,k) for k in ('net','pintype','pinfunction'))):
                    continue
                if (pad[2] != 'smd' or sorted(sx.one(pad,'layers')[1:]) not in (
                        ['"F.Cu"','"F.Mask"'], ['"F.Cu"','"F.Mask"','"F.Paste"'])
                        or number in seen or number not in required or single(pad,'pintype') != required[number]
                        or key == leg and sx.one(pad,'pinfunction') not in (None,['pinfunction','""'],['pinfunction','"~"'])):
                    raise ValueError
                seen.add(number)
            if seen != set(required):
                raise ValueError
    return members


def termination_review(index, tree, baseline, net, selected):
    """Verify the assignments of both data lines and the entire intermediate net."""
    candidates = [c for c in index.get('can_links',{}).values() if net in c['nodes']]
    if not candidates:
        return []
    try:
        case, = candidates
        members = termination_members(index,tree,baseline,case)
        if not any(ids==[selected] for _,ids in members[net].values()):
            return []
        return [*case['rows'], 'Saved PCB pin assignments match on this branch. Track continuity is unchecked.',
                *_other_symbols(index)]
    except (ValueError,LookupError,TypeError,AttributeError):
        return ['CAN termination held. Compare both bus lines, header pins and resistance on the PCB and schematic.']


def _other_symbols(index):
    other = index['unresolved']
    if not other:
        return []
    return ['Other unresolved symbols · '+', '.join(other[:6])+(' …' if len(other)>6 else '')+
            '. This is a local trace, not a whole-project match.']


def matrix_review(index, tree, baseline, net, selected):
    """Check each saved board witness again, including both ground pins and the exposed pad."""
    cases = [c for c in index.get('current_settings', {}).values() if c['nodes'][0] == net]
    if not cases:
        return []
    try:
        case, = cases
        members = matrix_members(index, tree, baseline, case)
        if not any(ids == [selected] for _, ids in members[net].values()):
            return []
        from .component_review import matrix_operating_point
        _, notes = matrix_operating_point(index['assembly'][case['refs'][1]]['value'])
        return [*case['rows'], *notes, *_matrix_layout(index,tree,baseline,case),
                'Opening snapshot · saved pin assignments only. Check routed continuity, library sources and ERC separately.']
    except (ValueError, LookupError, TypeError, AttributeError):
        return ['Current estimate held. Check the driver, ISET resistor and ground assignments on both designs.']


def regulator_review(index, tree, baseline, net, selected):
    """Do not guess a regulator from a shared rail. Require its selected pad."""
    from . import pcb_route_worker as route
    stages = index.get('regulators', {})
    if not stages:
        return []
    try:
        refs = [ref for fp in sx.children(tree, 'footprint')
                if (ref := route._footprint_reference(fp)) in stages
                and any(single(pad, 'uuid') == selected for pad in sx.children(fp, 'pad'))]
        if not refs:
            return []
        ref, = refs
        case = stages[ref]
        members = _circuit_members(index, tree, baseline, case)
        if not any(r == ref and ids == [selected] for (r,_), (_,ids) in members[net].items()):
            raise ValueError
        return [*case['rows'], 'Regulator pins compared with the saved schematic. Routed continuity is unchecked.']
    except (ValueError, AttributeError, KeyError, TypeError, IndexError):
        return ['Regulator comparison held. Check the saved pin mapping, wire assignments and fitted values.']


def type_c_review(index, tree, baseline, net, selected):
    """A stale or ambiguous second CC leg must not inherit the selected pin's match."""
    cases = [case for case in index.get('type_c', {}).values() if net in case['contacts']]
    if not cases:
        return []
    try:
        case, = cases
        current = _circuit_members(index, tree, baseline, case)
        if not any(ids == [selected] for _, ids in current[net].values()):
            raise ValueError
        return [*case['rows'], 'Saved schematic compared to pad assignments only. Check copper continuity independently.']
    except (ValueError, TypeError, AttributeError, KeyError, IndexError):
        return ['USB-C comparison held. Verify both CC pins, return connections and assembly fields in KiCad.']


def compare_bypass(index, tree, baseline, devices, supply, common, requested, terminals):
    """Cross-check the eligible markings, never infer which pin a capacitor serves."""
    from . import pcb_route_worker as route
    from .component_review import picofarads
    try:
        if index['unresolved'] or index.get('project_issues'):
            names = sorted(set(index['unresolved']).union(index.get('project_issues', {})))
            return 'Check the saved sheet links for ' + ', '.join(map(hierarchy._ref,names[:6])) + (' and others.' if len(names)>6 else '.')
        if (index.get('older_root_only') or index.get('older_contact_paths')
                or index.get('imported_packages') or index.get('drawing_only')):
            return 'Check the saved sheet links and capacitor assignments in KiCad.'
        # A changed value, connection or side can remove a part from the PCB
        # candidate set. Check for omissions in the other direction too.
        def matches(value):
            return value==requested if isinstance(requested,str) else picofarads(value)==requested
        missing = sorted(ref for ref, pins in index['capacitors'].items()
                         if ref not in terminals and set(pins)=={supply,common}
                         and matches(index['assembly'][ref]['value']))
        if missing:
            part = hierarchy._ref(missing[0])
            return (f'{part} appears on both nets in the saved schematic but is outside this count. '
                    'Check its side, marking, population and connections.')
        refs = {*devices, *terminals}
        for board in (tree, baseline):
            if sx.children(board, 'variants'):
                raise ValueError
            feet = {route._footprint_reference(fp):fp for fp in sx.children(board, 'footprint')}
            for ref in sorted(refs):
                placed = _assembly_fields(feet[ref])
                source = index['assembly'].get(ref)
                if not placed or not source:
                    return f'Check {ref} against its symbol and footprint on the saved schematic.'
                if source.get('fit_review') or _uncertain_fit(feet[ref]) or source['flags'] or placed['flags']:
                    return f'Check population for {ref} in both editors.'
                if placed['value'] != source['value']:
                    values = (placed['value'],source['value'])
                    if all(isinstance(v,str) and re.fullmatch(r'[A-Za-z0-9_.+µΩ/-]{1,24}',v) for v in values):
                        return f'{ref} · PCB marked {values[0]}, saved schematic marked {values[1]}. Check before relying on the count.'
                    return f'Compare the value of {ref} in both editors.'
        for ref, pin in sorted(terminals.items()):
            expected = [supply, common] if pin=='1' else [common, supply]
            if pin not in ('1','2') or index['capacitors'].get(ref) != expected:
                return f'Check the capacitor symbol and both pin connections on {ref}.'
        _verified_branch_pads(tree,index,{supply,common},refs,baseline=baseline)
    except (ValueError, LookupError, TypeError, AttributeError):
        return f'Check the supply and return net members, linked footprints and part fields for {" and ".join(devices)} and the candidates.'
    return None


def capacitor_bank(index, tree, baseline, net, selected):
    """Require both nodes, both revisions and the selected land before comparing distances."""
    from . import pcb_route_worker as route
    from .component_review import bank_summary, _spacing
    try:
        branches = defaultdict(dict)
        for ref, ends in index.get('capacitors', {}).items():
            if net in ends and len(set(ends)) == 2:
                other = ends[1 - ends.index(net)]
                branches[other][ref] = str(ends.index(net) + 1)
        banks = [(other, refs) for other, refs in branches.items() if 2 <= len(refs) <= 24]
        if not banks or len(banks) > 3:
            return []
        if sx.children(tree, 'variant') or sx.children(baseline, 'variant'):
            raise ValueError
        names = {net, *(name for name, _ in banks)}
        actual = _member_sets(tree, names, index['components'])
        if actual != _member_sets(baseline, names, index['components']):
            raise ValueError
        for name in names:
            expected = {tuple(k) for k in index['nets'][name]}
            if expected != actual[name].keys() or any(ref in index['unresolved'] for ref, _ in expected):
                raise ValueError
        (part, pin), = [key for key, (_, ids) in actual[net].items() if selected in ids and len(ids) == 1]
        live, saved = [{route._footprint_reference(fp):fp for fp in sx.children(b, 'footprint')}
                       for b in (tree, baseline)]
        def locate(ref, number):
            fp = live[ref]
            pad, = [row for row in sx.children(fp, 'pad') if sx.unquote(row[1]) == number]
            return route._anchor_position(fp, pad)
        source = locate(part, pin)
        result = []
        for other, refs in sorted(banks):
            labels, positions = {}, []
            for ref, number in refs.items():
                fp = live[ref]
                fields = _assembly_fields(fp)
                schematic = index['assembly'][ref]
                if schematic and (schematic.get('fit_review') or _uncertain_fit(fp) or _uncertain_fit(saved[ref])):
                    return [f'Capacitor comparison unavailable. Check the population fields for {ref} in the PCB and schematic.']
                if (not fields or not schematic or fields != _assembly_fields(saved[ref])
                        or any(fields[k] != schematic[k] for k in ('path', 'package', 'value', 'flags'))
                        or set(fields['flags']) - {'exclude_from_pos_files'}
                        or sx.one(fp, 'net_tie_pad_groups') or len(sx.children(fp, 'pad')) != 2
                        or set(index['components'][ref]['pins']) != {'1', '2'}
                        or len(actual[net][ref, number][1]) != 1
                        or len(actual[other][ref, '2' if number == '1' else '1'][1]) != 1):
                    raise ValueError
                labels[ref] = fields['value']
                point = locate(ref, number)
                positions.append((sum((a-b)**2 for a,b in zip(point,source)), ref, number, point))
            notes = bank_summary((net, other), labels)
            if not notes:
                raise ValueError
            result.extend(notes)
            if part not in refs:
                nearest = sorted(positions)[:3]
                places = ', '.join(f'{ref}.{number} {_spacing(source, point)}' for _, ref, number, point in nearest)
                result.append(f'Closest listed pads to {part}.{pin} on {net} · {places}. '
                              'PCB anchor spacing in plan view, not a routed path or a return loop.')
        return result
    except (ValueError, TypeError, AttributeError, IndexError, KeyError, ArithmeticError):
        return ['Capacitor comparison unavailable. Check the selected pad, both nets, values and population in KiCad.']


def related_links(index, tree, baseline, net):
    """For a snapshot assignment question, compare a small group of direct peers."""
    from . import pcb_route_worker as route
    try:
        group = _link_set(index, net)
        if not group:
            return []
        ends, direct, links = group
        names = set(direct) | {name for rows in links.values() for _, _, name, _ in rows}
        if any(not n.isprintable() or not 0 < len(n) <= 64 for n in names):
            return []
        actual = _member_sets(tree, names, index['components'])
        if actual != _member_sets(baseline, names, index['components']):
            return []
        for name in names:
            expected = {tuple(p) for p in index['nets'][name]}
            if (expected != actual[name].keys() or any(r in index['unresolved'] for r, p in expected)
                    or any(len(ids) != 1 for owner, ids in actual[name].values())):
                return []
        if sx.children(tree, 'variant') or sx.children(baseline, 'variant'):
            return []
        by_ref = {route._footprint_reference(fp):fp for fp in sx.children(tree, 'footprint')}
        saved = {route._footprint_reference(fp):fp for fp in sx.children(baseline, 'footprint')}
        rows = [f'{ends[0]} and {ends[1]} share {len(direct)} two-terminal nets.']
        codes = route._net_codes(tree)
        pad_rows = defaultdict(list)
        for ref, fp in by_ref.items():
            for pad in sx.children(fp, 'pad'):
                name = route._net_assignment(pad, codes)[0]
                if name in names:
                    pad_rows[name].append((fp, pad, ref + '.' + sx.unquote(pad[1])))

        def distance(name, start, end):
            lengths = {}
            first, last = (actual[name][pin][1][0] for pin in (start, end))
            try:
                reading = route.inspect_net(tree, first, name, related_endpoints=(last,))
                route._drawn_lengths(tree, reading, codes, first, pad_rows[name], measurements=lengths)
            except (ValueError, IndexError, TypeError, AttributeError, KeyError):
                return 'path unmeasured'
            label = '.'.join(end)
            if label not in lengths:
                return 'path unmeasured'
            length, offsets = lengths[label]
            note = ', '.join(f'{ref} {delta} off centre' for ref, delta in offsets.items())
            return route._span_mm(length) + (' · ' + note if note else '')

        for name in sorted(direct, key=lambda n: (n != net, n)):
            start, end = direct[name]
            a, b = '.'.join(start), '.'.join(end)
            rows.append(f'{name} · {a} to {b} · {distance(name, start, end)}')
        if links:
            rows.append('Separate nets at two-pin parts · default assembly fields')
        for ref, pieces in sorted(links.items()):
            i, j = (piece[3] for piece in pieces)
            if sorted(sx.unquote(p[1]) for p in sx.children(by_ref[ref], 'pad')) != sorted((i, j)):
                return []
            rows.append(f'{ref} · ' + _link_mark(index, by_ref[ref], saved[ref], ref))
            for owner, pin, name, terminal in pieces:
                span = distance(name, (owner, pin), (ref, terminal))
                rows.append(f'{name} · {owner}.{pin} to {ref}.{terminal} · {span}')
        if links:
            rows.append('Check the part and actual population. No path through a component is assumed.')
        rows.append('Shortest drawn paths in plan. Off-centre measurements end at the marked track point inside '
                    'the pad. Excludes vertical travel, fills and stubs. No timing or continuity check.')
        return rows
    except (ValueError, LookupError, TypeError, AttributeError, StopIteration):
        return []  # The selected net and its own findings remain available.


def exchanged_pins(sheet, pcb):
    """A reciprocal assignment, with an unchanged peer off the part on each side.

    The caller verifies the complete participating groups and package links.
    A rename, a split or a pair of labels without peers cannot identify a swap.
    """
    if sheet.keys()!=pcb.keys() or len(sheet)>4096:
        return ()
    changed = sorted(key for key in sheet if sheet[key]!=pcb[key])
    if len(changed)!=2:
        return ()
    a,b = changed
    first,second = sheet[a],sheet[b]
    if (a[0]!=b[0] or a[1].casefold()==b[1].casefold() or first!=pcb[b] or second!=pcb[a]
            or first.casefold()==second.casefold()
            or any(not n or not n.isprintable() or len(n)>48 or n!=n.strip()
                   or n.casefold().startswith('unconnected-') for n in (first,second))
            or any(not re.fullmatch(r'[a-zA-Z0-9_+-]{1,24}',v) for v in (*a,*b))):
        return ()
    anchored = {name for (ref,_),name in sheet.items() if ref.casefold()!=a[0].casefold()}
    if first not in anchored or second not in anchored:
        return ()
    left,right = ('.'.join(key) for key in changed)
    return (a,b), (f'{left} and {right} have reversed assignments.\n'
                   f'Schematic · {left} on {first}, {right} on {second}.\n'
                   f'PCB · {left} on {second}, {right} on {first}.\n'
                   'Check the pinout and intended wiring before synchronizing.')


def _exchange_on_board(index, tree, baseline, net, actual, missing, extra, members_of):
    if len(missing)!=1 or len(extra)!=1:
        return ''
    present, = extra
    absent, = missing
    if present[0]!=absent[0]:
        return ''
    try:
        other, = [n for n,group in index['nets'].items() if list(present) in group]
        peer = members_of(tree,False,other)
        if (peer!=members_of(baseline,True,other) or other==net or actual.keys() & peer.keys()
                or any(len(ids)!=1 for _,ids in (*actual.values(),*peer.values()))):
            return ''
        owned = {ref:uid for (ref,_),(uid,_) in {**actual,**peer}.items()}
        for board,field in ((tree,'uuid'),(baseline,'tstamp' if index.get('older_root_only')
                                          or index.get('older_contact_paths') else 'uuid')):
            by_id = {single(fp,field):fp for fp in sx.children(board,'footprint') if sx.one(fp,field)}
            if (sx.children(board,'variant') or sx.children(board,'variants')
                    or any(not _pin_package(by_id[uid],index['components'][ref]) for ref,uid in owned.items())):
                return ''
        expected = {tuple(k):n for n in (net,other) for k in index['nets'][n]}
        if len(expected)!=sum(len(index['nets'][n]) for n in (net,other)):
            return ''
        current = {k:n for n,group in ((net,actual),(other,peer)) for k in group}
        result = exchanged_pins(expected,current)
        return result[1] if result else ''
    except (ValueError, LookupError, TypeError, AttributeError):
        return ''


def _review_exchange(index, tree, baseline, expected, live, excluded):
    """Find one reciprocal pair before the user knows which net to select.

    A label discrepancy is only a lead. Require the same two complete,
    individually linked groups as a selected-net comparison on both captures.
    """
    candidates = defaultdict(list)
    for key in expected.keys() & live.keys():
        if len(live[key])==1 and expected[key] not in live[key]:
            candidates[key[0]].append(key)
    leads = []
    for ref, keys in candidates.items():
        if len(keys)!=2 or not re.fullmatch(r'[A-Z]{1,6}[0-9]{1,6}',ref):
            continue
        a,b = sorted(keys)
        if (all(re.fullmatch('[1-9][0-9]{0,4}',p) for _,p in keys)
                and expected[a] in live[b] and expected[b] in live[a]
                and not {expected[a],expected[b]}.intersection(excluded)):
            leads.append((a,b))
    if len(leads)!=1:
        return None
    a,b = leads[0]
    net, other = expected[a],expected[b]
    try:
        roots = _root_comparison(index,tree,baseline)
        # Compare both nets together. Do not rescan the entire PCB per contact.
        checked = _member_sets(tree,{net,other},index['components'],root_paths=roots)
        if baseline is not tree and checked!=_member_sets(baseline,{net,other},index['components'],root_paths=roots):
            return None
        def members_of(board, original, name):
            return checked[name]
        actual = checked[net]
        group = set(map(tuple,index['nets'][net]))
        note = _exchange_on_board(index,tree,baseline,net,actual,group-actual.keys(),actual.keys()-group,members_of)
        if not note:
            return None
        from . import pcb_route_worker as route
        locations = []
        for board in (tree,baseline):
            fp, = [fp for fp in sx.children(board,'footprint') if route._footprint_reference(fp)==a[0]]
            pair = []
            for ref,number in (a,b):
                pad, = [p for p in sx.children(fp,'pad') if sx.unquote(p[1])==number]
                if pad[2] not in ('smd','thru_hole'):
                    return None
                pair.append(dict(reference=ref,number=number,uuid=single(pad,'uuid').lower()))
            if locations and locations!=pair:
                return None
            locations = pair
        return note,locations
    except (ValueError,LookupError,TypeError,AttributeError):
        return None


def _assignments(index, actual):
    expected = {(ref, pin):label for label, terms in index['nets'].items() for ref, pin in terms}
    live = {pin:{label for _, _, label in items} for pin, items in actual.items()}
    return expected, live


def _partitions(expected, live, *, issues=None, marked=(), marked_rows=None, joined=None):
    """Compare joined terminal groups independently of net naming and drawing geometry."""
    pcb_groups, sch_groups = defaultdict(dict), defaultdict(dict)
    bare = defaultdict(list)
    conflicts = {}
    for key in sorted(live.keys() & expected.keys()):
        sheet = expected[key]
        if len(live[key])>1:
            conflicts.setdefault(sheet,key)
        for board in sorted(live[key]):
            sch_groups[sheet].setdefault(board, key)
            if board:  # Two bare pads do not share a PCB net.
                pcb_groups[board].setdefault(sheet, key)
            else:
                bare[sheet].append(key)
    rows = [f'{ref}.{number} · repeated PCB pads have different net assignments. Check all lands for this pin.'
            for ref,number in conflicts.values()]
    for groups, split in ((sch_groups, True), (pcb_groups, False)):
        for name, parts in groups.items():
            if split and name in conflicts:
                if issues is not None:
                    issues[name].append('Repeated PCB pads have different assignments.')
                continue
            if split and name in marked and marked_rows is not None and (len(parts)>1 or len(bare[name])>1):
                marked_rows.append(f'{name} · marked no-connect in the export. PCB labels differ or are empty. '
                                   'Do not infer a connection from this grouping.')
                continue
            if len(parts) < 2:
                # A group of unassigned pads is not a renamed PCB net. Count
                # distinct pin identities, not duplicated lands on one pin.
                if split and len(bare[name]) > 1:
                    labels = ' and '.join(f'{r}.{p}' for r,p in bare[name][:2])
                    rows.append(f'Schematic {name} · {labels} have no PCB net assignment.')
                    if issues is not None:
                        issues[name].append('Check the unassigned pads before routing.')
                continue
            first, other = sorted(parts, key=lambda n: (n != name, n))[:2]
            def example(n):
                ref, pin = parts[n]
                return f'{ref}.{pin} ({n or "no net"})'
            if split:
                rows.append(f'Schematic {name} splits on the PCB · {example(first)} and {example(other)}.')
            else:
                rows.append(f'PCB {name} joins labels from distinct schematic nets · {example(first)} and {example(other)}.')
                if joined is not None and first not in marked and other not in marked:
                    joined.append((name, parts[first]))
            if issues is not None:
                if split:
                    issues[name].append('This group splits across PCB nets. Compare the pad assignments.')
                else:
                    for group in parts:
                        peer = other if group == first else first
                        issues[group].append(f'PCB {name} also includes {peer}. Check the join.')
    return rows


def _selection(expected, live, net):
    selected = {key for key in live if net in live[key]}
    schematic = {key for key in expected if expected[key] == net}
    if not selected:
        return ['Select a net with numbered pads to compare pin assignments.']
    if not schematic:
        labels = {expected.get(key) for key in selected}
        if len(labels) == 1 and None not in labels and all(live[key] == {net} for key in selected):
            other, = labels
            if selected == {key for key in expected if expected[key] == other}:
                return [f'Same terminal labels, different names · PCB {net} · schematic {other}. Check the net names.']
    differences = []
    for key in sorted(selected | schematic):
        target, found = expected.get(key), live.get(key)
        if target and found == {target}:
            continue
        names = sorted(found or [])
        board = (' / '.join(name or 'no net' for name in names[:3]) + (' …' if len(names) > 3 else '')
                 if names else 'pad missing')
        differences.append(f'{key[0]}.{key[1]} · PCB {board} · schematic {target or "absent from export"}.')
    if not differences:
        return [f'{len(selected)} matching terminal labels on {net}. Check project ownership separately.']
    return [f'Check {differences[0]}', *differences[1:6],
            *([f'{len(differences)-6} more differences.'] if len(differences)>6 else []),
            'Compared reference text and pad numbers only. Review the pin in both editors and run KiCad schematic parity before changing copper.']


def feedback_review(index, tree, baseline, net, *, requested=False):
    """Bind the selected output and its feedback node to the snapshot. Never infer from a name."""
    from . import pcb_route_worker as route
    feedback = index.get('feedback', {})
    nodes = set(index.get('rails', {}).get(net, []))
    dividers = index.get('dividers', {})
    if net in feedback or net in dividers:
        nodes.add(net)
    if not nodes:
        return ['No supported feedback circuit found here. Select a supported regulator output or feedback net (TPS54260, TPS62902 or TPS62903-Q1).'] if requested else []
    if len(nodes) > 1:
        return ['Multiple feedback networks touch this rail. Select one regulator’s feedback pad.']
    fb, = nodes
    try:
        if fb in dividers:
            case = dividers[fb]
            if net not in (case['output'], case['switch'], fb):
                raise ValueError
            names = set(case['nodes'])
            flat = _root_comparison(index, tree, baseline)
            actual = _member_sets(tree, names, index['components'], root_paths=flat)
            if (actual != _member_sets(baseline, names, index['components'], root_paths=flat)
                    or any(set(actual[k]) != set(map(tuple,index['nets'][k])) for k in names)):
                raise ValueError
            for board in (tree, baseline):
                if sx.children(board, 'variant'):
                    raise ValueError
                parts = {route._footprint_reference(fp):fp for fp in sx.children(board, 'footprint')}
                for ref in case['refs']:
                    fp = parts[ref]
                    fields = _assembly_fields(fp)
                    source = index['assembly'][ref]
                    if (not fields or not source or _uncertain_fit(fp) or sx.one(fp, 'net_tie_pad_groups')
                            or fields['order_fields'] is None or source['order_fields'] is None
                            or set(fields['flags']) - {'exclude_from_pos_files'}
                            or any(fields[key] != source[key] for key in ('path','package','value','flags','order_fields'))):
                        raise ValueError
                for pad in sx.children(parts[case['refs'][0]], 'pad'):
                    number = sx.unquote(pad[1])
                    if number and sx.children(pad, 'pinfunction'):
                        fn = case['functions'][number]
                        if single(pad, 'pinfunction') not in (fn, fn+'_'+number):
                            raise ValueError
            try:
                signature, alert, layout = route.switch_layout(tree, case)
                if tree is not baseline and signature != route.switch_layout(baseline, case)[0]:
                    raise ValueError
            except (ValueError, TypeError, KeyError, IndexError, ArithmeticError):
                alert = 'Layout comparison held. Check pad shapes and reopen a current board snapshot.'
                layout = []
            headline = ' '.join(filter(None, [case['rows'][0], alert]))
            return [headline, *layout, *case['rows'][1:], 'Five net assignments checked against the opening snapshot. '
                    'Pin functions come from the schematic. Copper continuity is unchecked.']
        for name in {net, fb}:
            links = route._net_sheet_links(tree, name)
            if (not links or set(links) != set(map(tuple, index['nets'][name]))
                    or links != route._net_sheet_links(baseline, name)):
                raise ValueError(UNAVAILABLE)
        return feedback[fb]
    except (ValueError, TypeError, KeyError, IndexError):
        return ['Check the output and feedback pad assignments against the saved snapshot first.'] if requested else []


def _pad_pages(components, actual, selected, *, show_reuse=False):
    """Use only verified membership. An instance path, not a filename, identifies the page."""
    picks = [key for key, (_, pads) in actual.items() if selected in pads]
    if len(picks) != 1:
        return ['Select one numbered PCB pad on this net to locate it on the saved schematic.']
    ref, pin = picks[0]
    source = components[ref]['sheet']
    pages = defaultdict(list)
    files = {}
    for other, number in sorted(actual):
        part = components[other]
        page, file = part['sheet'], part['file']
        if (len(page) > 120 or not re.fullmatch(r'/(?:[\w .+()#-]{1,60}/)*', page)
                or not re.fullmatch(r'(?:sch/)?[\w .+-]{1,92}\.kicad_sch', file)
                or files.setdefault(page, file) != file):
            return ['Open the schematic in KiCad to check the sheet paths. No reliable page labels to show.']
        pages[page].append(f'{other}.{number}')
    def title(page):
        return 'the root sheet' if page == '/' else page

    peers = len(actual) - 1
    summary = f'{ref}.{pin} is on {title(source)}.'
    if not peers:
        summary += ' No other terminal on this saved net.'
    else:
        if len(pages) == 1 and peers <= 3 and sum(map(len,pages[source])) < 90:
            summary += ' Same net · ' + ', '.join(n for n in pages[source] if n != f'{ref}.{pin}') + '.'
        elif len(pages) == 1:
            summary += f' {peers} other terminals on the same sheet.'
        else:
            others = ', '.join(title(page) for page in sorted(pages) if page != source)
            summary += f' {peers} other terminal{"s" if peers > 1 else ""} on this net across {len(pages)} sheets.'
            if len(others) <= 90:
                summary += f' Also check {others}.'
    rows = []
    for page in sorted(pages, key=lambda name: (name != source, name)):
        names = pages[page]
        if page == source:
            names.remove(f'{ref}.{pin}')
            names.insert(0, f'{ref}.{pin}')
        row = f'{title(page)} · {files[page]} · ' + ', '.join(names)
        if len(rows) >= 12 or len(row.encode()) > 512 or sum(len(r.encode()) for r in rows) + len(row.encode()) > 2400:
            return [summary, f'Open {files[source]} in KiCad. The full list is too long to display here.']
        rows.append(row)
    if show_reuse and source != '/':
        # The same symbol on another placement of the drawing is not a
        # connection. Do not imply a match to that other physical footprint.
        stamp = components[ref]['path'].split('/')[-1]
        others = [(r,p['sheet']) for r,p in components.items() if p['file']==files[source]
                  and p['sheet'] != source and p['path'].split('/')[-1] == stamp and pin in p['pins']]
        if len(others) == 1:
            other, page = others[0]
            if (len(page) <= 80 and re.fullmatch(r'/(?:[\w .+()#-]{1,60}/)+', page)
                    and re.fullmatch(r'[\w-]{1,24}',other)):
                summary += f'\nSame drawing, other instance · {other}.{pin} on {page}.'
                rows.append('The other reference identifies a schematic instance only. Inspect its own PCB pad separately.')
    return [summary, *rows]


def _older_sheet_labels(fp, part, original):
    # The older PCB stores the leaf, not the whole breadcrumb. It is
    # corroboration only. The complete, unique UUID path is mandatory.
    child = part['sheet'] != '/'
    leaf = part['sheet'].rstrip('/').split('/')[-1]
    for key, expected in (('sheetname',leaf), ('sheetfile',part['file'])):
        props = [p for p in sx.children(fp,'property') if sx.unquote(p[1]).casefold()==key]
        fields = sx.children(fp,key)
        if (props and fields) or len(props)+len(fields)>1 or child and not (props or fields):
            return False
        if props:
            if not original or len(props[0]) != 3 or sx.unquote(props[0][2]) != expected:
                return False
        if fields and single(fp,key) != ('/' if not child and key=='sheetname' else expected):
            return False
    return True


def _contact_identity(board, key, other):
    from . import pcb_route_worker as route
    ids = Counter(sx.unquote(row[1]).lower() for row in route._walk(board)
                  if len(row)==2 and row[0] in (key,other) and isinstance(row[1],str))
    def identity(node):
        uid = hierarchy.flat._uuid(single(node,key))
        if sx.children(node,other) or not uuid.UUID(uid).int or ids[uid.lower()]!=1:
            raise ValueError(UNAVAILABLE)
        return uid
    return identity


def _path_limit(lower, upper, maximum):
    """Integer picometres. A nonzero interval has two strictly open ends."""
    if upper <= maximum:
        return 'Within limit'
    if lower >= maximum:
        return 'Over limit'
    return 'Too close to call'


def _routed_limits(limits, pairs, spans, bounds, assignments):
    from . import pcb_route_worker as route
    rows, unknown, missed = [], [], []
    brief = []
    for limit, pair in zip(limits, pairs, strict=True):
        a, b = pair
        title = ' to '.join('.'.join(limit[k]) for k in ('a', 'b'))
        cap = limit['max_nm']
        if not assignments[a] or not assignments[b]:
            unknown.append(f'{title} · check the pad net assignments.')
        elif assignments[a] != assignments[b]:
            unknown.append(f'{title} · different nets. Choose two pads on one net.')
        elif pair not in bounds or pair not in spans:
            unknown.append(f'{title} · no verified single-face path. Check the contacts, gaps, vias and pours.')
        else:
            low, high = bounds[pair]
            verdict = _path_limit(low, high, cap * 1000)
            group = {'Within limit':rows, 'Over limit':missed, 'Too close to call':unknown}[verdict]
            line = f'{verdict} · {title}\n≈ {route._span_mm(low)} along tracks · maximum {route._mm(cap)} mm'
            if abs(low-cap*1000) <= 500_000 and (high != low or low != cap*1000):
                line += '\nClose to limit. Compared before display rounding.'
            else:
                flag = 'Over · ' if verdict == 'Over limit' else ''
                brief.append(f'{flag}{title} · ≈ {route._span_mm(low)} of {route._mm(cap)} mm')
            group.append(line + f'\nStraight line · {route._span_mm(spans[pair][2])}')
    answers = missed + unknown + rows
    counts = [f'{len(group)} {name}' for group,name in ((missed,'over'), (unknown,'unverified'),
                                                         (rows,'within limit')) if group]
    heading = 'Track lengths · ' + ', '.join(counts) + '\n' if len(answers) > 1 else ''
    summary = '\n'.join(brief) if not unknown and len(brief) == len(answers) == 2 else answers[0]
    return heading + summary, [*answers,
        'Measured between pad centres along one surface, including track inside the pads. '
        'No allowance for via travel, package delay or timing. This review changes no design rule or copper.']


class EndpointQuestion(ValueError):
    """A missing or ambiguous user-specified endpoint. Never include raw project text."""


def _pad_locations(board, limits, *, routed):
    """Bind the requested pad numbers to unique identities before reading any geometry."""
    from . import pcb_route_worker as route
    if (board[:1] != ['kicad_pcb'] or single(board, 'version') not in ('20241229', '20260206')
            or sx.children(board, 'variant') or sx.children(board, 'variants') or not limits):
        raise ValueError('Check placement on a single KiCad 9 or 10 PCB without assembly variants.')
    identity = _contact_identity(board, 'uuid', 'tstamp')
    requested = defaultdict(set)
    for limit in limits:
        for ref, number in (limit['a'], limit['b']):
            requested[ref].add(number)
    codes = route._net_codes(board) if routed else None
    positions, faces, pad_ids, assignments = {}, {}, {}, {}
    for fp in sx.children(board, 'footprint'):
        reference = route._footprint_reference(fp)
        if not reference:
            if sx.children(fp, 'pad'):
                raise ValueError('Resolve missing or repeated footprint references before checking pad distances.')
            continue
        ref = reference.upper()
        if ref not in requested:
            continue
        if (not reference.isascii() or ref in positions or sx.children(fp,'variant') or sx.children(fp,'variants')
                or sx.children(fp,'net_tie_pad_groups') or len(sx.children(fp, 'at')) != 1):
            raise EndpointQuestion(f'Check the identity, variant and placement of {ref} in KiCad.')
        identity(fp)
        positions[ref] = {}
        for pad in sx.children(fp, 'pad'):
            number = sx.unquote(pad[1])
            if number not in requested[ref]:
                continue
            if number in positions[ref] or len(sx.children(pad,'at')) != 1:
                raise EndpointQuestion(f'{ref}.{number} needs one identifiable pad centre.')
            pad_ids[ref,number] = identity(pad)
            if routed:
                assignments[pad_ids[ref,number]] = route._net_assignment(pad, codes)[0]
            positions[ref][number] = route._pad_position(fp, pad, both_faces=True)
            copper = [sx.unquote(x) for x in sx.one(pad, 'layers', [])[1:]
                      if isinstance(x, str) and sx.unquote(x).endswith('.Cu')]
            if not copper or len(copper) != 1 or (pad[2] == 'smd' and copper[0] not in ('F.Cu','B.Cu')):
                raise EndpointQuestion(f'Check the copper layer of {ref}.{number} in KiCad.')
            faces[ref,number] = 'through' if pad[2] == 'thru_hole' else copper[0]
    for ref, numbers in requested.items():
        for number in sorted(numbers):
            if number not in positions.get(ref, {}):
                raise EndpointQuestion(f'No pad {ref}.{number} on this PCB. Check the reference and pad number.')
    pairs = [(pad_ids[tuple(row['a'])], pad_ids[tuple(row['b'])]) for row in limits]
    return pairs, assignments, positions, faces, pad_ids


def _length_difference(first, second, strokes, bounds):
    """Signed picometres. Equal squared lengths have exactly equal rounding errors."""
    def squares(key):
        return Counter((x-u)**2 + (y-v)**2 for _, (x,y), (u,v), _ in strokes[key])

    from math import isqrt
    shared = squares(first) & squares(second)
    # Only nonintegral lengths contribute an open 1 pm interval in pad_route_spans.
    cancelled = sum(n for square, n in shared.items() if isqrt(square)**2 != square)
    a, b = bounds[first]
    c, d = bounds[second]
    return a-d+cancelled, b-c-cancelled


def _comparison_locations(paths, strokes, positions):
    """Two separate front paths, in request order. Never draw the whole nets."""
    from . import pcb_route_worker as route
    from autorouter.thermal_geometry import farther_segments
    locations = []
    for path, chain, label in zip(paths, strokes, ('First path', 'Second path'), strict=True):
        if not 1 <= len(chain) <= 64:
            return []
        def centre(key):
            ref, number = path[key]
            return positions[ref][number]
        points = [centre('a')]
        for face, a, b, _ in chain:
            if face != 'F.Cu' or a != points[-1] or b in points:
                return []
            points.append(b)
        if points[-1] != centre('b'):
            return []
        location = route._stroke_location(label, points)
        if not location:
            return []
        locations.append(location)
    # Do not paint two distinct traces on top of one another. Use actual
    # widths rounded outward to board units. This isn't a DRC clearance test.
    if any(not farther_segments(a, b, c, d, (w + v + 1)//2)
           for _, a, b, w in strokes[0] for _, c, d, v in strokes[1]):
        return []
    return locations


def compare_paths(board, paths, max_nm, *, locations=None):
    """Measure two actual paths, not whole-net copper, using one snapshot and graph pass."""
    from . import pcb_route_worker as route
    pairs, nets, positions, *_ = _pad_locations(board, paths, routed=True)
    first, second = pairs
    if set(first) == set(second):
        return 'clarification', 'Both descriptions name the same route. Which second path should I compare?'
    names = [' to '.join('.'.join(row[key]) for key in ('a', 'b')) for row in paths]
    for name, (a, b) in zip(names, pairs):
        if not nets[a] or not nets[b] or nets[a] != nets[b]:
            return 'clarification', f'{name} · choose two pads assigned to the same net for this path.'
    bounds, strokes = {}, {}
    spans = route.pad_route_spans(board, pairs, path_bounds=bounds, detours=strokes, trace_all=True)
    lines, missing = [], []
    for name, key in zip(names, pairs):
        if key in spans and key in bounds and key in strokes:
            lines.append(f'{name} · ≈ {route._span_mm(spans[key][3])}')
        else:
            missing.append(f'{name} · path unverified')
    if missing:
        return 'unsupported', '\n'.join([*missing, *lines,
            'I need a continuous route on one outer layer. Check for gaps, pours, vias or ambiguous branches.'])

    low, high = _length_difference(first, second, strokes, bounds)
    largest = max(abs(low), abs(high))
    # The interval is either one exact integer or open at both ends. If it
    # straddles zero, even a zero allowance can be undecidable.
    centre = abs(low+high)//2
    near_limit = max_nm is not None and abs(largest-max_nm*1000) <= 500_000
    delta = route._span_mm(centre)
    if (near_limit or centre < 500_000) and (low != high or centre % 1_000_000):
        delta = route._mm((centre+500)//1000) + ' mm'
    heading = f'Length difference ≈ {delta}'
    if max_nm is not None:
        maximum = max_nm*1000
        if largest <= maximum:
            verdict = 'Within limit'
        elif low >= maximum or high <= -maximum:
            verdict = 'Over limit'
        else:
            verdict = 'Too close to call'
        heading = f'{verdict} · difference ≈ {delta} (limit {route._mm(max_nm)} mm)'
        if near_limit and (low != high or largest != maximum):
            heading += '\nCompared before display rounding.'
    if low > 0 or high < 0:
        lines[0 if low > 0 else 1] += ' · longer'
    if locations is not None and nets[first[0]] != nets[second[0]]:
        locations.extend(_comparison_locations(paths, (strokes[first], strokes[second]), positions))
        if locations:
            lines = ['Cyan · ' + lines[0], 'Amber · ' + lines[1]]
    return 'answered', '\n'.join([heading, *lines,
        'Track centres between pads, including copper inside pads. Side branches excluded. Timing unchecked.'])


def check_pad_distances(board, limits):
    """Measure named pads on an existing PCB without constructing an editable placement model."""
    from . import footprint_transfer as transfer, footprint_placement as placement, pcb_route_worker as route
    modes = {row.get('measure', 'spacing') for row in limits}
    if modes not in ({'spacing'}, {'track_path'}):
        raise ValueError('Check either routed length or pad spacing in one request.')
    routed = modes == {'track_path'}
    pairs, assignments, positions, faces, pad_ids = _pad_locations(board, limits, routed=routed)
    if routed:
        bounds = {}
        spans = route.pad_route_spans(board, pairs, path_bounds=bounds)
        return _routed_limits(limits, pairs, spans, bounds, assignments)
    spans = route.pad_route_spans(board, pairs)
    missed, met = [], []
    for limit in limits:
        a, b = tuple(limit['a']), tuple(limit['b'])
        squared, label = transfer._pad_measurement(limit, positions)
        maximum = limit['max_nm'] ** 2
        layers = f' · {faces[a]} to {faces[b]}'
        span = spans.get((pad_ids[a], pad_ids[b]))
        if span:
            layers += ' · Drawn path ≈ ' + route._span_mm(span[3])
        if squared > maximum:
            missed.append('Over limit · ' + placement._distance_failure(a, b, maximum, squared) + layers)
        else:
            met.append('Within limit · ' + label + layers)
    summary = f'{len(met)} of {len(limits)} pad distances within your limits. ' + (missed or met)[0]
    notes = ['The limit is for pad centres only. No clearance, timing or electrical check. Nothing moved.']
    if spans:
        notes.append('Drawn paths follow track centres between these pads. They can include copper inside a pad.')
    if len(spans) < len(limits):
        notes.append('A path needs both pads on one net with a continuous, unbranched or tree-shaped route '
                     'on one surface. Check the net, pad contacts, fills and vias in KiCad.')
    return summary, [*missed, *met, *notes]


def _contact_caption(fp, refs, identity):
    """An unlinked text-only placeholder cannot own any numbered pad."""
    if (refs != ['REF**'] or any(not isinstance(row,list) or not row or row[0] not in
            ('layer','at','version','generator','generator_version','attr','tstamp','uuid',
             'embedded_fonts','property','fp_text') for row in fp[2:])):
        return False
    text = sx.children(fp,'fp_text') + sx.children(fp,'property')
    if not text or any(single(row,'layer') not in ('F.SilkS','B.SilkS','F.Fab','B.Fab') for row in text):
        return False
    identity(fp)
    for row in text:
        identity(row)
    return True


def _board_field(fp, key, old):
    texts = [sx.unquote(t[2]) for t in sx.children(fp,'fp_text') if t[1]==key]
    props = [sx.unquote(t[2]) for t in sx.children(fp,'property') if sx.unquote(t[1]).casefold()==key]
    if len(texts+props)!=1 or not (texts if old else props):
        raise ValueError
    return (texts or props)[0]


def _supply_element(board, codes, identity, old, pad_nets):
    """Resolve a separate passive feed and sense resistor to one connector's declared bus."""
    from . import pcb_route_worker as route, component_review
    feed, sense, common = pad_nets['1'], pad_nets['8'], pad_nets['0']
    components = defaultdict(list)
    terminals = defaultdict(list)
    for fp in sx.children(board, 'footprint'):
        if not sx.children(fp,'pad'):
            continue
        name = _board_field(fp, 'reference', old)
        components[name.upper()].append(fp)
        for pin in sx.children(fp,'pad'):
            terminals[route._net_assignment(pin,codes)[0]].append((name,fp,pin))

    def eligible(name, fp):
        if (len(components[name.upper()])!=1 or _uncertain_fit(fp)
                or any(sx.children(fp,k) for k in ('dnp','variant','variants','net_tie_pad_groups','zone'))
                or sx.children(fp,'attr') not in ([['attr','smd']],[['attr','through_hole']])):
            raise ValueError
        identity(fp)

    def branch(net):
        (name,fp,_), = [c for c in terminals[net] if c[0].upper().startswith('R')]
        if not re.fullmatch(r'R[0-9]{1,6}',name):
            raise ValueError
        eligible(name,fp)
        marking = _linked_value(fp, old, passive=True)
        if marking!=_board_field(fp,'value',old):
            raise ValueError
        pads = sx.children(fp,'pad')
        if {sx.unquote(p[1]) for p in pads}!={'1','2'} or any(p[2] not in ('smd','thru_hole') for p in pads):
            raise ValueError
        for p in pads:
            identity(p)
        far, = {route._net_assignment(p,codes)[0] for p in pads} - {net}
        return name,marking,far

    resistor,marking,bus = branch(feed)
    other,sense_mark,second = branch(sense)
    component_review._marked_resistance(sense_mark)
    if (not bus or second!=bus or bus in pad_nets.values() or resistor==other
            or len(terminals[sense])!=2):
        raise ValueError
    owners = set()
    for name,fp,pin in terminals[bus]:
        if re.fullmatch(r'J[0-9]{1,6}',name) and sx.one(pin,'pinfunction') and single(pin,'pinfunction')=='VBUS':
            eligible(name,fp)
            identity(pin)
            if (single(pin,'pintype')!='power_out' or not sx.unquote(pin[1])
                    or not any(ref==name and sx.one(p,'pinfunction') and single(p,'pinfunction')=='GND'
                               and identity(p) for ref,_,p in terminals[common])):
                raise ValueError
            owners.add(name)
    connector, = owners
    # Repeated lands for one Type-C contact must agree on both assignment and role.
    port, = components[connector]
    rails = {'VBUS':bus, 'GND':common}
    numbers = defaultdict(set)
    for pad in sx.children(port,'pad'):
        number = sx.unquote(pad[1])
        role = single(pad,'pinfunction') if sx.one(pad,'pinfunction') else ''
        node = route._net_assignment(pad,codes)[0]
        if role in rails:
            identity(pad)
            if not number or node!=rails[role] or single(pad,'pintype')!='power_out':
                raise ValueError
        if number:
            numbers[number].add((node,role))
    if any(len(items)!=1 for items in numbers.values()):
        raise ValueError
    return resistor,marking,connector,other


def _controller_levels(board, codes, identity, old, facts, device):
    """Tie controller input order to individual selector contacts, independent of reference order."""
    from . import pcb_route_worker as route, component_review as components
    chip = facts[device][0][0]
    if (_board_field(chip,'value',old)!='CH224K' or single(chip,'attr')!='smd'
            or not sx.unquote(chip[1]).split(':')[-1].startswith('ESSOP-10_')):
        return []
    if any(route._net_assignment(p,codes)[0] for p in sx.children(chip,'pad') if not sx.unquote(p[1])):
        return []
    pads = [p for p in sx.children(chip,'pad') if sx.unquote(p[1])]
    pins = {sx.unquote(p[1]):p for p in pads}
    if len(pads)!=11 or set(pins)!={str(i) for i in range(11)}:
        return []
    nets = {}
    for key,pin in pins.items():
        identity(pin)
        if pin[2]!='smd':
            return []
        nets[key] = route._net_assignment(pin,codes)[0]
    if any(single(pins[key],'pinfunction')!=role or single(pins[key],'pintype')!=kind
           for key,role,kind in (('0','GND','power_in'),('1','VDD','power_in'),('8','VBUS','input'))):
        return []
    # WCH CH224DS1 v2.1 CH224K pinout. Do not pair the two grouped columns
    # in older editions by position, or use the A/Q variant's setting table.
    roles = ('9','2','3')
    expected = {key:'CFG'+str(i) for i,key in enumerate(roles,1)}
    if {n:single(p,'pinfunction') for n,p in pins.items()
            if sx.one(p,'pinfunction') and single(p,'pinfunction').startswith('CFG')}!=expected:
        return []
    uses = [nets[i] for i in (*roles,'0','1','8')]
    if any(not n or list(nets.values()).count(n)!=1 for n in uses):
        return []
    by_number = {n:(label,link,left,right) for _,n,label,link,left,right in facts[device]}
    if set(roles) - by_number.keys():
        # Complete the bank only for this verified device. An uncertain
        # neighbor cannot suppress the original selected-contact reading.
        complete = defaultdict(list)
        _selector_rows(board,codes,identity,[nets[i] for i in roles],bank=complete)
        by_number = {n:(label,link,left,right) for _,n,label,link,left,right in complete[device]}
    ordered = []
    for key in roles:
        label,link,left,right = by_number[key]
        if label!=expected[key] or {left,right}!={nets['0'],nets['1']}:
            return []
        ordered.append((link,'1' if left==nets['1'] else '3'))
    if len({link for link,_ in ordered})!=3:
        return []
    try:
        supply = _supply_element(board,codes,identity,old,nets)
    except (ValueError,KeyError,IndexError,TypeError,AttributeError):
        supply = None
    return components.ch224k_level_review(device,ordered,supply)


def _selector_rows(board, codes, identity, wanted, *, selected=None, bank=None):
    """Describe PCB assignments at three-pad solder links, never a populated switch state."""
    from . import pcb_route_worker as route
    old = single(board,'version') in ('20211014','20221018')
    if (not old and single(board,'version')!='20260206' or sx.children(board,'variant')
            or sx.children(board,'variants') or not wanted):
        return {}
    names = Counter()
    nodes = defaultdict(list)
    for fp in sx.children(board,'footprint'):
        texts = [sx.unquote(r[2]) for r in sx.children(fp,'fp_text') if r[1]=='reference']
        props = [sx.unquote(r[2]) for r in sx.children(fp,'property') if sx.unquote(r[1]).casefold()=='reference']
        names.update(name.casefold() for name in texts+props)
        ref = (texts if old else props)
        label = ref[0] if len(texts+props)==1 and ref else ''
        for p in sx.children(fp,'pad'):
            net = route._net_assignment(p,codes)[0]
            if net in wanted:
                nodes[net].append((label,fp,p))
    rows = {}
    for net, ends in nodes.items():
        if len(ends)!=2 or not re.fullmatch(r'[A-Za-z0-9_+./-]{1,64}',net):
            continue
        if any(not re.fullmatch(r'[A-Z]{1,6}[0-9]{1,6}',ref) or names[ref.casefold()]!=1
               or sx.children(fp,'net_tie_pad_groups') or _uncertain_fit(fp)
               or sx.children(fp,'dnp') or sx.children(fp,'variant') or sx.children(fp,'variants')
               or 'dnp' in sx.one(fp,'attr',[]) for ref,fp,p in ends):
            continue
        (link, fp, centre),(device, chip, pin) = sorted(ends,key=lambda e:e[0].startswith('JP'),reverse=True)
        if (device.startswith('JP') or not re.fullmatch('JP[0-9]+',link)
                or not sx.unquote(fp[1]).startswith('Jumper:SolderJumper-3_')
                or sx.unquote(centre[1])!='2' or len(sx.children(fp,'pad'))!=3):
            continue
        side = single(fp,'layer')
        pads = {sx.unquote(p[1]):p for p in sx.children(fp,'pad')}
        if side not in ('F.Cu','B.Cu') or set(pads)!={'1','2','3'}:
            continue
        if any(p[2]!='smd' or single(p,'pintype')!='passive'
               or single(p,'pinfunction')!=name or sx.children(p,'drill')
               or sx.one(p,'layers')[1:] not in ([f'"{side}"'],[f'"{side}"',f'"{side[0]}.Mask"'])
               for p,name in zip((pads['1'],centre,pads['3']),('A','C','B'))):
            continue
        a,b,c = [route._xy(sx.one(p,'at')) for p in (pads['1'],centre,pads['3'])]
        if a==c or any(x+z!=2*y for x,y,z in zip(a,b,c)):
            continue
        left,right = [route._net_assignment(pads[i],codes)[0] for i in ('1','3')]
        if (len({left,net,right})!=3 or any(not re.fullmatch(r'[A-Za-z0-9_+./-]{1,64}',v) for v in (left,right))):
            continue
        number, label = sx.unquote(pin[1]), single(pin,'pinfunction')
        if (single(pin,'pintype')!='input' or not re.fullmatch(r'[A-Za-z0-9]{1,8}',number)
                or not re.fullmatch(r'[A-Za-z0-9_+-]{1,24}',label)
                or sum(sx.unquote(p[1])==number for p in sx.children(chip,'pad'))!=1):
            continue
        for row in [fp,chip,pin,*pads.values()]:
            identity(row)
        if selected is not None and selected not in (identity(centre),identity(pin)):
            continue
        if bank is not None and label in ('CFG1','CFG2','CFG3'):
            bank[device].append((chip,number,label,link,left,right))
        rows[net] = (f'{device}.{number} ({label}) and {link}.2 share {net}. '
                     f'{link} on the {"back" if side=="B.Cu" else "front"} · pad 1 {left}, pad 3 {right}.')
    return rows


def selector_notes(board, codes, wanted, *, selected=None):
    try:
        key,other = ('uuid','tstamp') if single(board,'version')=='20260206' else ('tstamp','uuid')
        identity = _contact_identity(board,key,other)
        bank = defaultdict(list)
        rows = _selector_rows(board,codes,identity,wanted,selected=selected,bank=bank)
    except (ValueError,TypeError,IndexError,KeyError,AttributeError):
        return []
    if not rows:
        return []
    extra = []
    try:
        if len(bank)==1 and len(next(iter(bank.values())))==len(rows):
            extra = _controller_levels(board,codes,identity,key=='tstamp',bank,next(iter(bank)))
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        pass  # A missing package or another topology still permits the direct pad facts.
    return extra + [rows[n] for n in dict.fromkeys(wanted) if n in rows] + [
        'PCB assignments only. Check the fitted solder links and controller documentation. '
        'Continuity, input state and output voltage are unknown.']


def _gate_network(board, codes, ref, selected):
    """Conditional DC model from assigned pads, never fitted parts, copper continuity or measured voltages."""
    from . import pcb_route_worker as route, component_review as components
    version = single(board,'version')
    old = version in ('20211014','20221018')
    if (not old and version!='20260206' or sx.children(board,'variant') or sx.children(board,'variants')
            or not re.fullmatch(r'Q[0-9]{1,6}',ref)):
        return []
    key,other_key = ('tstamp','uuid') if old else ('uuid','tstamp')
    identity = _contact_identity(board,key,other_key)
    names, nodes = defaultdict(list), defaultdict(list)

    for fp in sx.children(board,'footprint'):
        pads = sx.children(fp,'pad')
        if not pads:
            continue
        name = _board_field(fp,'reference',old).upper()
        names[name].append(fp)
        for p in pads:
            nodes[route._net_assignment(p,codes)[0]].append(name)

    def component(name):
        part, = names[name]
        if (sx.children(part,'attr') not in ([['attr','smd']],[['attr','through_hole']])
                or any(sx.children(part,k) for k in ('dnp','variant','variants','net_tie_pad_groups','zone'))):
            raise ValueError
        identity(part)
        return part

    def package(name, count):
        part = component(name)
        lands = sx.children(part,'pad')
        if len(lands)!=count or single(part,'attr')!='smd':
            raise ValueError
        contacts = {sx.unquote(p[1]):p for p in lands}
        result = []
        for i in range(1,count+1):
            pin = contacts[str(i)]
            identity(pin)
            label = route._net_assignment(pin,codes)[0]
            if count==8 and sx.children(pin,'pinfunction'):
                expected = components.GATE_PINS[i-1]
                if single(pin,'pinfunction') not in ('',expected):
                    raise ValueError
            if (pin[2]!='smd' or sx.children(pin,'drill') or single(pin,'pintype')!=(
                    'input' if count==8 and i in (2,4) else 'passive')
                    or not re.fullmatch(r'[A-Za-z0-9_./+()~{}-]{1,64}',label)):
                raise ValueError
            result.append(label)
        return part,_board_field(part,'value',old),result

    # onsemi FDS4935A/D, Rev 2, page 1, Electrical Connection. Use
    # terminal numbers, independent of the two schematic unit names.
    chip,value,terminals = package(ref,8)
    if (value!='FDS4935A' or sx.unquote(chip[1])!=components.FET_PACKAGE
            or selected is not None and selected not in {identity(p) for p in sx.children(chip,'pad')}):
        return []
    source,gate,_,_,left,_,right,_ = terminals
    pins = set(terminals)
    if len(pins)!=4 or terminals!=[source,gate,source,gate,left,left,right,right]:
        return []
    header = (f'{ref} · The PCB assigns both FDS4935A sources (1 and 3) to {source}. '
              'Use that node as the reference for gate voltage.')
    card = [header, f'Gates 2 and 4 · {gate}. Drains 5 and 6 · {left}, 7 and 8 · {right}.',
            f'{components.GATE_SOURCE} · absolute gate-to-source limit ±20 V at 25 °C. '
            'Confirm the part and pinout. Check actual voltages including transients and leave design margin.']
    # An optional series RC branch to a drain is open in this ideal DC model.
    # Do not drop a third path merely because it looks like another passive.
    def other(name, start):
        _, value, ends = package(name,2)
        ends.remove(start)
        if ends[0]==start:
            raise ValueError
        return value,ends[0]

    pull, drive, branch = [], [], []
    for name in nodes[gate]:
        if name==ref:
            continue
        if not re.fullmatch(r'R[0-9]{1,6}',name):
            return card
        value,far = other(name,gate)
        components._marked_resistance(value)
        if far==source:
            pull.append((name,value))
            continue
        if far in pins:
            return card
        peers = [k for k in nodes[far] if k!=name]
        if len(peers)==1 and re.fullmatch(r'C[0-9]{1,6}',peers[0]):
            capacitance, drain = other(peers[0],far)
            if drain not in (left,right) or not components.picofarads(capacitance):
                return card
            branch.append(f'{name} and {peers[0]} to {drain} are open at steady DC in this model.')
        else:
            # A resistor end alone (or a second passive) cannot identify
            # a control point. Require one explicit external contact.
            if len(peers)!=1 or not re.fullmatch(r'(?:SW|J)[0-9]{1,6}',peers[0]):
                return card
            endpoint = component(peers[0])
            contacts = sx.children(endpoint,'pad')
            pin, = [p for p in contacts if route._net_assignment(p,codes)[0]==far]
            identity(pin)
            number = sx.unquote(pin[1])
            if (not re.fullmatch(r'[1-9][0-9]{0,3}',number)
                    or sum(sx.unquote(p[1])==number for p in contacts)!=1
                    or pin[2] not in ('smd','thru_hole') or single(pin,'pintype')!='passive'):
                return card
            drive.append((name,value,far,peers[0]+'.'+number))
    if len(pull)!=1 or len(drive)!=1 or len(branch)>1:
        return card
    link,a = pull[0]
    feed,b,control,contact = drive[0]
    factor = components.gate_bias_ratio(a,b)
    return card + [f'Ideal DC only · VGS = {factor} × (voltage at {contact} − source voltage).',
                   f'Assumes {link} ({a}) to source and {feed} ({b}) to {contact} on {control} are fitted as marked, '
                   'both voltages are held and gate current is zero.', *branch,
                   'Check contact state, tolerances and actual wiring. PCB labels alone do not establish bias.']


def gate_notes(board, codes, ref, selected=None):
    try:
        return _gate_network(board,codes,ref,selected)
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, ArithmeticError):
        return []


def _reversed_pads(ref, requested, differences):
    if len(differences)==2:
        (a, want_a, got_a, _), (b, want_b, got_b, _) = differences
        # Repeated labels (e.g. several grounds) cannot identify a unique pair.
        # Draw no conclusion about unrequested pads or the physical connector.
        occurrences = Counter(label for _, label in requested)
        if (got_a and got_b and (want_a, want_b) == (got_b, got_a)
                and occurrences[want_a] == occurrences[want_b] == 1):
            return f'{ref}.{a} and {ref}.{b} have each other’s requested labels.'
    return ''


def _pad_differences(ref, requested, differences):
    """One stable account of the lists while the highlight moves between pads."""
    total, count = len(requested), len(differences)
    lead = f'{count} of {total} ' + ('differs.' if count == 1 else 'differ.')
    rows = [line for _, _, _, line in differences]
    if count > 3 or sum(map(len, rows)) > 156:
        return f'{lead} Choose Show findings for the full pad list.'
    lead = _reversed_pads(ref,requested,differences) or lead
    return '\n'.join([lead, *rows])


def _contact_artwork(board, snapshot):
    """Only the saved inspector can corroborate duplicate padless artwork."""
    from autorouter.native_action import SelectionRefusal
    from . import pcb_route_worker as route
    if not snapshot:
        return {}
    by_name = defaultdict(list)
    for fp in sx.children(board,'footprint'):
        name = route._footprint_reference(fp)
        if name and 'board_only' in sx.one(fp,'attr',[])[1:]:
            by_name[name.upper()].append(fp)
    repeated = [fp for name,group in by_name.items() if len(group)>1 and name!='REF**' for fp in group]
    if not repeated:
        return {}
    try:
        _, _, drawings, _ = snapshot()
        # Keep every drawing in the full-board identity inventory. Only the
        # exact corroborated instances can share a label in this comparison.
        keys = {single(fp,'uuid').casefold() for fp in repeated}
        if not drawings or len(keys)!=len(repeated) or not keys.issubset(drawings):
            raise ValueError
        return {k:drawings[k] for k in keys}
    except _AssemblyChanged as error:
        raise SelectionRefusal(f'{error} {_RECHECK}') from None
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        raise SelectionRefusal('Cannot verify the repeated drawing labels. Check footprint references and '
                               'reopen the complete saved project.') from None


def frozen_contact_review(board, snapshot, ref, numbers, staged, raw):
    """Compare literal assignments only on a linked, unchanged saved package."""
    from . import pcb_route_worker as route, wire_review as wire
    scope = 'PCB and opening netlist · no ERC or live sheet.'
    try:
        index, baseline, drawings, root = snapshot()
        part = index['components'][ref]
        trees = {staged.name:root}
        parts,functions = {},{}
        current = _index(staged,raw,hierarchy._instance_index(trees,staged.name),
                         role_sources=parts,export_pins=functions,snapshot=True)
        if any(current[k]!=index[k] for k in ('nets','components','assembly')):
            raise ValueError
        pins = defaultdict(dict)
        for label,ends in index['nets'].items():
            for owner,n in ends:
                if n in pins[owner]:
                    raise ValueError
                pins[owner][n] = label,*functions[owner,n]
        marks = wire._verified_roles(index,parts,pins,trees,verify_fit=True)(ref)
        _contact_symbols(root,parts,{ref:marks})
        if (not numbers<=marks.keys() or part['sheet']!='/'
                or index['assembly'][ref]['flags'] or index['assembly'][ref].get('fit_review')
                or numbers.intersection(index.get('export_no_connect',{}).get(ref,()))):
            raise ValueError
        previously = None
        for capture in (board,baseline):
            fp, = [f for f in sx.children(capture,'footprint') if route._footprint_reference(f)==ref]
            body = _footprint_body(capture,fp)
            if (not _pin_package(fp,part) or (previously is not None and body!=previously)
                    or single(fp,'path')!=part['path'] or single(fp,'sheetname')!='/'
                    or single(fp,'sheetfile')!=part['file'] or sx.unquote(fp[1])!=part['footprint']
                    or _assembly_fields(fp)['value']!=index['assembly'][ref]['value']):
                raise ValueError
            _,_,pads,ambiguous,_ = _pad_inventory(capture,numbered_only=True,export_marks=True,
                                                   unnumbered=Counter(),drawings=drawings)
            if ambiguous:
                raise ValueError
            labels = {}
            for n in numbers:
                (owner,uid,_), = pads[ref,n]
                pad, = [p for p in sx.children(fp,'pad') if sx.unquote(p[1])==n]
                label,kind = marks[n]
                if (owner!=single(fp,'uuid').casefold() or 'no_connect' in kind
                        or single(pad,'pintype')!=kind or single(pad,'pinfunction')!=label):
                    raise ValueError
                labels[n] = pins[ref][n][0],uid
            previously = body
    except (ValueError,LookupError,TypeError,AttributeError,RecursionError):
        return {},'',[],'Opening netlist unverified. Review the component link and saved project.'
    return labels,scope,['Reopen after source changes. Net names in an export can hide conflicting labels. Run ERC.'],''


def _joint_pinout(ref, observed, other, *, frozen):
    """Each document can disagree independently. Never turn partial coverage into a match."""
    if not other:
        return None
    source = 'opening export' if frozen else 'saved sheet'
    issues, held, recorded, differences = [], [], [], []
    for number, (wanted,actual,pad_id,peer) in observed.items():
        address = f'{ref}.{number}'
        label, identity = other.get(number, ('',None))
        if (identity!=pad_id or not label or not label.isascii() or not label.isprintable()
                or len(label)>96 or label.startswith('unconnected-')):
            held.append(address)
            label = '(unverified)'
            if actual!=wanted:
                issues.append(('PCB differs at '+address,number))
        elif actual!=wanted or label!=wanted:
            side = 'Both' if actual!=wanted and label!=wanted else 'PCB' if actual!=wanted else source.capitalize()
            issues.append((side+(' differ at ' if side=='Both' else ' differs at ')+address, number))
        if actual!=wanted:
            differences.append((number,wanted,actual,''))
        recorded.append(f'{address} · requested {wanted} · PCB {actual or "(unassigned)"} · {source} {label}{peer}')
    if issues:
        first,n = issues[0]
        title = first+(f' (+{len(issues)-1} more in findings).' if len(issues)>1 else '.')
        swap = _reversed_pads(ref,[(k,v[0]) for k,v in observed.items()],differences)
        if swap:
            title += '\nPCB · '+swap
        elif not held:
            pcb = observed[n][1] or '(unassigned)'
            title += f'\nPCB {pcb} · {source} {other[n][0]}'
        title += '\nVerify the pinout before editing.'
    elif held:
        title = 'PCB labels match the request. Joint check incomplete.'
    elif len(observed)==1:
        title = f'{address} matches {wanted} in both.'
    else:
        title = f'Both match {len(observed)} requested labels on {ref}.'
    if held:
        title += '\nVerify the pin type and link for '+', '.join(held[:3])+(' and others.' if len(held)>3 else '.')
    return title,recorded


def check_pcb_contacts(board, selected_id, net, ref, requested, *, display_targets=None, snapshot=None,
                       paired=None):
    """Compare literal assignments in a single board revision, never authorize edits or schematic claims."""
    from autorouter.native_action import SelectionRefusal
    from . import pcb_route_worker as route
    version = single(board,'version')
    old = version in ('20211014','20221018')
    by_name = selected_id is None and net is None and display_targets is not None and not old
    if (board[:1]!=['kicad_pcb'] or not (old or version=='20260206') or sx.children(board,'variant')
            or sx.children(board,'variants') or not requested or (not by_name and not net) or len(dict(requested)) != len(requested)):
        raise SelectionRefusal('Use one PCB without variants and list each required pad once.')
    key, other_key = ('tstamp','uuid') if old else ('uuid','tstamp')
    identity = _contact_identity(board, key, other_key)
    drawings = _contact_artwork(board,snapshot) if by_name else {}
    checked_drawings = set()
    codes = route._net_codes(board)
    footprints, peers, selected = {}, {}, False
    captions = 0
    for fp in sx.children(board,'footprint'):
        pads = sx.children(fp,'pad')
        refs = [sx.unquote(r[2]) for r in sx.children(fp,'fp_text') if r[1]=='reference']
        props = [sx.unquote(r[2]) for r in sx.children(fp,'property') if sx.unquote(r[1]).casefold()=='reference']
        if not pads and not refs and not props:
            continue
        if len(refs if old else props)!=1 or (props if old else refs):
            raise ValueError('Check the footprint references in the PCB before comparing pads.')
        name = (refs if old else props)[0].upper()
        if drawings and 'board_only' in sx.one(fp,'attr',[])[1:]:
            uid = identity(fp).casefold()
            if uid in drawings:
                if (pads or name==ref or _footprint_body(board,fp)!=drawings[uid][1]
                        or uid in checked_drawings):
                    raise ValueError(UNAVAILABLE)
                checked_drawings.add(uid)
                continue
        if name=='REF**':
            if not pads and _contact_caption(fp,refs if old else props,identity):
                if name in footprints:
                    raise ValueError('Check the unannotated component before comparing pads.')
                captions += 1
                continue
            if captions:
                raise ValueError('Check the unannotated component before comparing pads.')
        if not name or name in footprints:
            raise SelectionRefusal('Resolve repeated or missing PCB references before comparing pads.')
        lands = footprints[name] = defaultdict(list)
        for pad in pads:
            lands[sx.unquote(pad[1])].append(pad)
        if sx.children(fp,'variant') or sx.children(fp,'variants'):
            raise ValueError('Check the selected assembly variant in KiCad.')
        if name == ref:
            identity(fp)
            if sx.children(fp,'net_tie_pad_groups'):
                raise ValueError('Inspect net ties and variants directly in KiCad.')
            for number,group in lands.items():
                if number and len(group)==1 and identity(group[0])==selected_id:
                    selected = route._net_assignment(group[0],codes)[0]==net
        elif re.fullmatch(r'[A-Z]{1,6}[0-9]{1,6}',name) and not sx.children(fp,'net_tie_pad_groups'):
            # One example of a distinct label owner. Prefer the largest package,
            # then the lowest numbered pad. This does not identify a power source.
            for number,group in lands.items():
                if len(group)==1 and re.fullmatch('[1-9][0-9]{0,3}',number):
                    assigned = route._net_assignment(group[0],codes)[0]
                    rank = (-len(pads),name,int(number))
                    if assigned and (assigned not in peers or rank<peers[assigned][0]):
                        peers[assigned] = rank, fp, group[0]
    if checked_drawings!=drawings.keys():
        raise ValueError(UNAVAILABLE)
    if not selected and not by_name:
        raise ValueError(f'Select a single numbered pad on {ref} and ask again.')
    if ref not in footprints:
        if by_name and re.fullmatch('[A-Z]{1,6}[0-9]{1,6}',ref):
            raise SelectionRefusal(f'No component {ref} on this PCB. Check the reference and edit your list.')
        raise ValueError('Check the component reference on this PCB.')
    issues, matches, targets, signals, differences = [], [], [], [], []
    observed = {}
    for pin,target in requested:
        group = footprints[ref].get(pin,[])
        if len(group)!=1:
            if by_name and re.fullmatch('[A-Z]{1,6}[0-9]{1,6}',ref) and re.fullmatch('[1-9][0-9]{0,3}',pin):
                if not group:
                    raise SelectionRefusal(f'No pad {pin} on {ref}. Check the footprint numbers and edit your list.')
                raise SelectionRefusal(f'{ref} has several pads numbered {pin}. Inspect these pads individually in KiCad.')
            raise ValueError(f'{ref}.{pin} needs one identifiable pad. Check the pad numbers in KiCad.')
        actual = route._net_assignment(group[0],codes)[0]
        if actual and (not actual.isprintable() or not actual.isascii() or len(actual)>96):
            raise ValueError(f'Inspect the full net label on {ref}.{pin} in KiCad.')
        if actual:
            signals.append(actual)
        line = f'{ref}.{pin} · requested {target} · PCB {actual or "(unassigned)"}'
        if actual != target:
            differences.append((pin, target, actual, line))
        peer = ''
        if actual in peers:
            (_,other,number),fp,pad = peers[actual]
            identity(fp)
            identity(pad)
            peer = f' · also on {other}.{number}'
            line += peer
        if by_name and paired is not None:
            observed[pin] = target,actual,identity(group[0]),peer
        (matches if actual==target else issues).append(line)
        if by_name and actual!=target and actual:
            targets.append(dict(reference=ref,number=pin,uuid=identity(group[0])))
    count = len(issues)
    if by_name and count==len(targets) and count<=8:
        display_targets.extend(targets)
    title = (_pad_differences(ref, requested, differences) if issues else
             f'All {len(matches)} requested pad labels match on {ref}.' if len(matches)>1 else
             f'{ref}.{requested[0][0]} matches {requested[0][1]}.')
    notes = selector_notes(board,codes,signals) if not issues else []
    if not issues and not notes and ref.startswith('Q'):
        notes = gate_notes(board,codes,ref,selected_id)
    if notes and not issues:
        title += '\n'+notes[0]+(' Choose Show findings.' if len(notes)>2 else '')
    if checked_drawings:
        notes.append(f'{len(checked_drawings)} unchanged padless drawings share artwork labels. '
                     'They have no terminals in this comparison.')
    if observed:
        labels, context, checks, guidance = paired()
        result = _joint_pinout(ref,observed,labels,frozen=snapshot is not None)
        if result:
            verdict, rows = result
            rows.extend(notes+checks)
            title = verdict+'\n'+context
            if guidance:
                title += '\n'+guidance
            rows.append('Label comparison only. Check physical routing, mating face and voltages separately.')
            return title,rows
        title = 'Joint check held. '+title+'\n'+(guidance or 'Saved pin labels unverified. Check the project links in KiCad.')
        if context:
            title += '\n'+context
        notes.extend(checks)
    return (title+'\nPCB only. Check routing, schematic, mating face and voltages separately.',
            issues+matches+notes+['Shared net names do not prove routed connections or electrical compatibility.'])


def _older_root_members(board, components, net, *, original, pages=False, flat_table=False):
    """KiCad 6 or 7 source versus 10 snapshot. Pure pad census, no rewrites or PCB authority."""
    from . import pcb_route_worker as route
    source_version = '20211014' if flat_table else '20221018'
    version, key, other = ((source_version,'tstamp','uuid') if original else ('20260206','uuid','tstamp'))
    if board[:1]!=['kicad_pcb'] or single(board,'version')!=version or sx.children(board,'variant'):
        raise ValueError(UNAVAILABLE)
    codes = route._net_codes(board)
    identity = _contact_identity(board, key, other)
    fps = sx.children(board,'footprint')
    paths = Counter(single(fp,'path').casefold() for fp in fps if sx.one(fp,'path'))
    seen, result = set(), {}
    for fp in fps:
        pads = sx.children(fp,'pad')
        if not pads and not sx.one(fp,'path'):
            continue  # Artwork cannot contribute a numbered contact to this net.
        refs = [sx.unquote(r[2]) for r in sx.children(fp,'fp_text') if r[1]=='reference']
        props = [sx.unquote(r[2]) for r in sx.children(fp,'property') if sx.unquote(r[1]).casefold()=='reference']
        if (props if original else refs):
            raise ValueError(UNAVAILABLE)
        ref, = refs if original else props
        if not ref or ref.casefold() in seen:
            raise ValueError(UNAVAILABLE)
        seen.add(ref.casefold())
        lands = defaultdict(list)
        for pad in pads:
            lands[sx.unquote(pad[1])].append((route._net_assignment(pad,codes)[0],pad))
        if not any(name==net for group in lands.values() for name,_ in group):
            continue
        part = components[ref]
        link = single(fp,'path')
        if (not _pin_package(fp,part) or link!=part['path'] or paths[link.casefold()]!=1
                or (not pages and (part['sheet']!='/' or link.count('/')!=1))
                or not link.startswith('/') or sx.unquote(fp[1])!=part['footprint']
                or not _older_sheet_labels(fp, part, original)):
            raise ValueError(UNAVAILABLE)
        owner = identity(fp)
        for pin,group in lands.items():
            if any(name==net for name,_ in group):
                if not pin or any(name!=net for name,_ in group):
                    raise ValueError(UNAVAILABLE)
                result[ref,pin] = owner, sorted(identity(pad) for _,pad in group)
    if not result:
        raise ValueError(UNAVAILABLE)
    return result


def _opposite_assignment(tree, actual, case):
    # A PCB saved by a different version can give an autogenerated net a
    # different name. Start from the physical owner, never a spelling guess.
    from . import pcb_route_worker as route
    owner = actual[case['resistor'],case['near']][0]
    fp, = [f for f in sx.children(tree,'footprint') if sx.one(f,'uuid') and single(f,'uuid')==owner]
    pad, = [p for p in sx.children(fp,'pad') if sx.unquote(p[1])==case['end']]
    name = route._net_assignment(pad,route._net_codes(tree))[0]
    if not name or not name.isprintable() or len(name)>96:
        raise ValueError(UNAVAILABLE)
    return name


def _linked_value(fp, original, *, passive, endpoint=False):
    if passive:
        lands = sx.children(fp,'pad')
        if (len(lands)!=2 or any(single(pin_row,'pintype')!='passive' for pin_row in lands)
                or any(sx.one(pin_row,'pinfunction') not in (None,['pinfunction','"~"'],['pinfunction','""'])
                       for pin_row in lands)):
            raise ValueError(UNAVAILABLE)
    if original:
        value, = [sx.unquote(row[2]) for row in sx.children(fp,'fp_text') if row[1]=='value']
    else:
        value, = [sx.unquote(row[2]) for row in sx.children(fp,'property') if sx.unquote(row[1]).casefold()=='value']
    # Generic KiCad connector values (e.g. Conn_01x04) are literal
    # identities here. Do not expand passive or electrical mark parsing.
    pattern = r'[a-zA-Z0-9_ .+µΩ/-]{1,32}' if endpoint and not passive else r'[a-zA-Z0-9 .+µΩ/-]{1,32}'
    if not re.fullmatch(pattern,value) or value.strip()!=value:
        raise ValueError(UNAVAILABLE)
    return value


def _resistor_note(case, tree, baseline, actual, far, older, components):
    ref, near, end = case['resistor'], case['near'], case['end']
    owner, pads = actual[ref,near]
    if len(pads)!=1 or far[ref,end][0]!=owner or len(far[ref,end][1])!=1 or pads==far[ref,end][1]:
        raise ValueError(UNAVAILABLE)

    def marking(board, original):
        key = 'tstamp' if original else 'uuid'
        fp, = [f for f in sx.children(board,'footprint') if sx.one(f,key) and single(f,key)==owner]
        if (not _pin_package(fp,components[ref]) or _uncertain_fit(fp)
                or sx.children(fp,'dnp') or sx.children(board,'variant')
                or set(sx.one(fp,'attr',[])[1:]).intersection({'dnp','exclude_from_bom','exclude_from_board'})):
            raise ValueError(UNAVAILABLE)
        return _linked_value(fp,original,passive=True)
    label = marking(tree, False)
    if label!=marking(baseline,older):
        raise ValueError(UNAVAILABLE)
    message = f"{ref}.{near} is on this net. {ref}.{end} is assigned to {case['other']}."
    if label==case['value']:
        message += f' Resistor marked {label}.'
    else:
        message += f" Check {ref} · schematic {case['value']} · PCB {label}."
    return message


def _input_note(case, tree, baseline, actual, far, older, pcb_name, components):
    """Require both physical pad sets, plus the same resistor on both nets."""
    r,c,u = case['resistor'],case['capacitor'],case['target']
    near,end,q,t = case['near'],case['end'],case['branch'],case['number']
    owner, pads = actual[r,near]
    if (len(pads)!=1 or far[r,end][0]!=owner or pads==far[r,end][1]
            or set(far)!={(r,end),(c,q),(u,t)}):
        raise ValueError(UNAVAILABLE)
    def markings(board, original):
        if sx.children(board,'variant'):
            raise ValueError(UNAVAILABLE)
        key = 'tstamp' if original else 'uuid'
        by_id = {single(f,key):f for f in sx.children(board,'footprint') if sx.one(f,key)}
        readings = {}
        for ref,pin in far:
            fp = by_id[far[ref,pin][0]]
            if (not _pin_package(fp,components[ref]) or _uncertain_fit(fp) or sx.children(fp,'dnp')
                    or set(sx.one(fp,'attr',[])[1:]).intersection({'dnp','exclude_from_bom','exclude_from_board'})):
                raise ValueError(UNAVAILABLE)
            value = _linked_value(fp,original,passive=ref in (r,c))
            readings[ref] = value
            pad, = [p for p in sx.children(fp,'pad') if sx.unquote(p[1])==pin]
            if ref==u and (single(pad,'pintype')!='input' or single(pad,'pinfunction') not in (case['label'],case['label']+'_'+t)):
                raise ValueError(UNAVAILABLE)
        return readings
    labels = markings(tree,False)
    if labels!=markings(baseline,older):
        raise ValueError(UNAVAILABLE)
    changed = [k for k in (r,c,u) if labels[k]!=case['values'][k]]
    title = f"Beyond {r} · {u}.{t} ({case['label']} input) and {c}.{q}."
    details = [f"{r}.{near} is on the selected net. {r}.{end}, {u}.{t} and {c}.{q} share a separate net.",
               f"Schematic labels · {r} {case['values'][r]} · {u} {case['values'][u]} · {c} {case['values'][c]}"]
    if pcb_name != case['other']:
        title += ' Net names differ.'
        details.append(f"Same three terminals · PCB {pcb_name} · schematic {case['other']}. Check names before syncing.")
    else:
        details.append(f'Separate net · {pcb_name}')
    if changed:
        title += ' Check ' + ', '.join(changed) + ' labels.'
        details.extend(f"{k} · schematic {case['values'][k]} · PCB {labels[k]}. Confirm the intended value." for k in changed)
    details.append(f'Try “Find pad {u}.{t}” to see the input. Saved pin assignments only. '
                   'Continuity, response and fitted values unchecked.')
    return title,details


def _section_links(index, closure, packages, pins):
    """Supplement a saved snapshot for locating a pad. Keep every package unresolved."""
    from .wire_review import _pin_sections
    trees, instances, _, _, project = closure
    links, members = {}, {}
    for ref, comp in packages.items():
        try:
            if not re.fullmatch(r'[a-zA-Z]{1,6}[0-9]{1,6}',ref):
                continue
            record = {}
            section = _pin_sections(closure,comp,ref,pins[ref],physical=record)
            if not section or len(section['pins'])>64:
                continue
            for path in record['paths']:
                members[ref,path] = dict(path=path, sheet=section['sheet'], file=section['file'])
            links[ref] = dict(section, **record)
        except (ValueError, LookupError, TypeError, AttributeError):
            # A common copied-sheet problem. Identify it only when *every*
            # stamped unit has the same single foreign project tag.
            try:
                ids = single(sx.one(comp,'sheetpath'),'tstamps')
                page, = [row for row in instances if ids=='/'+''.join(s+'/' for s in row['ids'])]
                stamps = hierarchy._atoms(comp,'tstamps')
                units = [s for s in sx.children(trees[page['file']],'symbol') if single(s,'uuid') in stamps]
                owners = {sx.unquote(sx.one(sx.one(s,'instances'),'project')[1]) for s in units}
                owner, = owners
                if (len(units)==len(stamps) and owner!=project and re.fullmatch(r'[a-zA-Z0-9_ .-]{0,64}',owner)):
                    index['project_issues'][ref] = owner
            except (ValueError, LookupError, TypeError, AttributeError):
                continue
    try:
        if links and _unique_page_links(trees,instances,members):
            index['package_sections'] = links
    except (ValueError, LookupError, TypeError, AttributeError):
        return


def _board_sections(fp, part):
    """KiCad 10 stores flat physical pin lists here, unlike the exported netlist."""
    table = sx.one(fp,'units')
    if table is None:
        return False
    groups = defaultdict(set)
    for number, label in part['pins'].items():
        groups[label].add(number)
    if check._board_unit_pins(table)!=groups:
        raise ValueError(UNAVAILABLE)
    return True


def _section_answer(index, tree, baseline, net, selected):
    """Locate one land by UUID and its entire package by sheet, section and exact pin assignments."""
    from . import pcb_route_worker as route
    packages = index.get('package_sections')
    if not selected or not packages:
        return []
    def locate(board):
        fp, pad = next((f,p) for f in sx.children(board,'footprint') for p in sx.children(f,'pad')
                       if single(p,'uuid')==selected)
        ref = route._footprint_reference(fp)
        part = packages[ref]
        n, path = sx.unquote(pad[1]), single(fp,'path')
        lands = sx.children(fp,'pad')
        fields = _assembly_fields(fp)
        if (sx.children(board,'variant') or sx.children(board,'variants')
                or not _pin_package(fp,part) or not fields or fields['flags']
                or fields['package']!=part['footprint'] or fields['value']!=part['value']
                or len(lands)!=len(part['pins'])
                or single(fp,'sheetfile')!=part['file'] or path not in part['paths']):
            raise ValueError(UNAVAILABLE)
        paths = Counter(single(f,'path').casefold() for f in sx.children(board,'footprint') if sx.one(f,'path'))
        if sum(paths[key.casefold()] for key in part['paths'])!=1:
            raise ValueError(UNAVAILABLE)
        _,_,pads,ambiguous,_ = _pad_inventory(board,numbered_only=True,export_marks=True,unnumbered=Counter())
        verified = {}
        for land in lands:
            pin = sx.unquote(land[1])
            fn = single(land,'pinfunction') if sx.one(land,'pinfunction') else ''
            (assignment,) = pads[ref,pin]
            name, kind = part['roles'][pin]
            if ((ref,pin) in ambiguous or single(land,'pintype')!=kind
                    or (fn not in (name,name+'_'+pin) and not (name=='~' and not fn))
                    or [ref,pin] not in index['nets'][assignment[2]]):
                raise ValueError(UNAVAILABLE)
            verified[pin] = (*assignment,fn)
        if verified[n][2]!=net:
            raise ValueError(UNAVAILABLE)
        return ref,n,path,verified,single(fp,'sheetname'),_board_sections(fp,part)
    try:
        current = locate(tree)
        if current!=locate(baseline):
            return []
        ref,n,path,_,title,metadata = current
        part = packages[ref]
        label = part['pins'][n]
        fn, kind = part['roles'][n]
        name = '' if fn in ('','~') else ' '+fn
        page = part['sheet'].strip('/') or 'Root'
        if not all(v.isprintable() and len(v)<=96 for v in (name or '-',page,part['file'],net)):
            return []
        if title!=part['sheet']:
            if title.isprintable() and len(title)<=96:
                return [f"{ref} · page names differ. PCB “{title}” · saved schematic “{part['sheet']}”.",
                        "Check the sheet name and footprint link in KiCad before syncing. Pin match withheld."]
            return []
        groups = defaultdict(list)
        for pin,unit in part['pins'].items():
            groups[unit].append(pin)
        return [f"{ref}.{n}{name} · section {label} · {page} · {net}\n"
                "Package pin labels agree. Whole net unverified.",
                f"{part['file']} · {kind.replace('_',' ')} · footprint links to section {part['paths'][path]}.",
                ("PCB section table agrees." if metadata else
                 "No PCB section table. Sections come from the saved schematic."),
                *[f"Section {key} · pins {', '.join(sorted(groups[key]))}" for key in sorted(groups)]]
    except (ValueError, LookupError, TypeError, AttributeError, StopIteration):
        return []


def pad_journey(index, tree, baseline, reading, selected):
    """One local question. Pin comparison is mandatory before adding board evidence."""
    from . import pcb_route_worker as route
    drawing = {}
    pages = compare(index,tree,baseline,reading['net'],locate_pad=selected,drawing=drawing)
    if not drawing:
        section = _section_answer(index, tree, baseline, reading['net'], selected)
        if section:
            # Retain the unresolved net census separately. This local answer
            # cannot confirm the rest of the net, assembly or synchronization.
            return section + ['Whole net · ' + row for row in pages]
        return pages
    branch = termination_review(index, tree, baseline, reading['net'], selected)
    if branch:
        pages[0] += '\n'+branch[0]+' See Details.'
        pages.extend(branch[1:])
    try:
        summary, tracks = route.linked_drawing(tree,reading,selected,drawing['near'],focus=drawing.get('focus'))
        if not summary:
            return pages
        if 'beyond' in drawing:
            net,pad,far,end = drawing['beyond']
            other = route.inspect_net(tree,pad,net)
            second, details = route.linked_drawing(tree,other,pad,far,focus=end)
            if second:
                summary += '\n'+second
                tracks += ['Separate nets. No length through the part is included.', *details]
        caption = 'PCB · '+summary+'\nDrawn paths exclude via depth and fills.'
        if len((pages[0]+caption).encode()) <= 450:
            pages[0] += '\n'+caption
        else:
            pages[0] += '\nSee PCB measurements in Details.'
            pages.append(caption)
        pages.extend(tracks)
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, ArithmeticError):
        pages.append('Track lengths unavailable. Inspect the pads and layers in KiCad.')
    current = matrix_review(index, tree, baseline, reading['net'], selected)
    if current:
        pages[0] += '\n' + current[0] + ' See Details.'
        pages.extend(current[1:])
    return pages


def compare(index, tree, baseline, net, *, locate_pad=None, drawing=None):
    """Report only exact membership. An identical terminal set does not confer net-name equality."""
    def labels(keys):
        return ', '.join(f'{r}.{p}' for r, p in sorted(keys)[:6]) + (' …' if len(keys) > 6 else '')

    blocked = [ref for ref, _ in index['nets'].get(net, []) if ref in index['unresolved']]
    if blocked:
        refs = sorted(set(blocked))
        def show(items):
            return ', '.join(items[:12]) + (f' and {len(items)-12} more' if len(items)>12 else '')
        split = index.get('package_sections',{})
        rows = ['Check the saved symbol instances for ' + show(refs)
                + ('. Whole-net checks exclude split symbols.' if any(r in split for r in refs)
                   else '. Their project or unit links could not be verified.')]
        groups = defaultdict(list)
        owners = index.get('project_issues', {})
        for ref in refs:
            if ref in owners:
                groups[owners[ref]].append(ref)
        if groups:
            for owner, members in list(groups.items())[:6]:
                name = f'“{owner}”' if owner else 'a blank project entry'
                verb = 'has' if len(members) == 1 else 'have'
                rows.append(f'{show(members)} {verb} {name}.')
            if len(groups) > 6:
                rows.append(f'{len(groups)-6} more project names need review.')
            rows.append('Check project ownership in KiCad before synchronizing.')
        saved = [f'{r}.{p}' for r,p in sorted(index['nets'][net])]
        verdict = 'No whole-net PCB match confirmed.' if any(r in split for r in refs) else 'No PCB pin match confirmed.'
        rows.append('Saved KiCad netlist only · ' + show(saved) + '. ' + verdict)
        return rows
    try:
        paged = index.get('older_contact_paths') is True
        older = paged or index.get('older_root_only')
        root_paths = not older and _root_comparison(index, tree, baseline)
        def members_of(board, original, name=net):
            if older:
                return _older_root_members(board,index['components'],name,original=original,pages=paged,
                                           flat_table=index.get('flat_table') is True)
            return _member_sets(board,{name},index['components'],root_paths=root_paths)[name]
        actual = members_of(tree,False)
        if actual != members_of(baseline,True):
            return ['This net’s pads changed after opening. Check the PCB before comparing to the snapshot.']
    except AmbiguousPad as error:
        return [str(error)]
    except (ValueError, TypeError, IndexError, KeyError):
        return ['Check the PCB footprint links, pin numbers and sheet instances in KiCad. No pin match confirmed.']
    members = set(actual)
    if net not in index['nets']:
        same = [name for name, items in index['nets'].items() if members == set(map(tuple, items))]
        if len(same) == 1:
            return [f'Same terminals, different names · schematic {same[0]} · PCB {net}. Check the names in KiCad.']
        return ['No matching schematic net name. Check for renamed or split connections in KiCad.']
    expected = set(map(tuple, index['nets'][net]))
    missing, extra = expected - members, members - expected
    if missing or extra:
        rows = ['The open PCB and snapshot netlist disagree. Check these pins before updating the PCB.']
        exchange = _exchange_on_board(index,tree,baseline,net,actual,missing,extra,members_of)
        if exchange:
            rows.insert(0, exchange)
        if missing:
            rows.append('Only on the schematic net · ' + labels(missing))
        if extra:
            rows.append('Only on the PCB net · ' + labels(extra))
        return rows
    count = sum(len(pads) for _, pads in actual.values())
    terminals = '1 terminal agrees' if len(members) == 1 else f'all {len(members)} terminals agree'
    pages = [] if locate_pad is None else _pad_pages(index['components'], actual, locate_pad, show_reuse=paged)
    matched = bool(pages and sum(locate_pad in ids for _,ids in actual.values()) == 1)
    if matched and drawing is not None:
        drawing['near'] = actual
    branch = index.get('input_branches',{}).get(net)
    if branch and matched:
        try:
            other = branch['other']
            name = _opposite_assignment(tree, actual, branch)
            far = members_of(tree,False,name)
            if (far != members_of(baseline,True,name) or set(far) != set(map(tuple,index['nets'][other]))
                    or any(len(ids)!=1 for _,ids in far.values()) or other==net or name==net
                    or (name!=other and name in index['nets'])):
                raise ValueError(UNAVAILABLE)
            note, detail = _input_note(branch, tree, baseline, actual, far, older, name, index["components"])
            pages[0] += '\n'+note
            pages.extend(detail)
            if drawing is not None:
                key = branch['resistor'],branch['end']
                drawing.update(focus=branch['resistor']+'.'+branch['near'],
                               beyond=(name,far[key][1][0],far,branch['target']+'.'+branch['number']))

        except (ValueError, TypeError, IndexError, KeyError):
            pages.append('Beyond the selected net, check the resistor, pad assignments and input in KiCad. Path unverified.')
    elif matched:
        case = index.get('resistor_ends',{}).get(net)
        if case:
            try:
                other = case['other']
                far = members_of(tree,False,other)
                if (other==net or far!=members_of(baseline,True,other)
                        or set(far)!=set(map(tuple,index['nets'][other]))):
                    raise ValueError(UNAVAILABLE)
                pages[0] += '\n' + _resistor_note(case,tree,baseline,actual,far,older,index['components'])
                pages.append('Checked assignments on both nets. Fitted value, tolerance and voltage unverified.')
            except (ValueError, TypeError, IndexError, KeyError):
                pages.append('Check both pads of the resistor in KiCad. The other connection is unverified.')
    if older:
        title = 'Sheet paths' if any(index['components'][ref]['sheet'] != '/' for ref,_ in members) else 'Root sheet'
        return [*pages, f'{title} · {terminals} across {count} assigned pad{"s" if count!=1 else ""}.',
                'Compared symbol paths and original pad IDs. Project libraries and continuity unchecked.']
    if root_paths:
        pages.append('Root sheet matched by symbol IDs and footprints. PCB sheet labels are absent.')
    return [*pages, f'Snapshot netlist · {terminals} across {count} assigned pad{"s" if count != 1 else ""}.',
            'Compared with KiCad’s saved schematic at opening. Wiring quality and electrical rules are unchecked.']


def saved_drawing_pads(raw, root, groups, project, labels):
    """Compare numbered-pad assignments to a closed flat drawing. No live or copper authority."""
    from . import pcb_route_worker as route
    tree = sx.parse(raw.decode())
    if (tree[:1] != ['kicad_pcb'] or sx.one(tree,'version') != ['version','20260206']
            or sx.children(tree,'variant')):
        raise ValueError(UNAVAILABLE)
    inventory, _, pads, ambiguous, _ = _pad_inventory(tree, numbered_only=True)
    if ambiguous or not pads:
        raise ValueError(UNAVAILABLE)
    symbols = {}
    required = {c.ref for contacts in groups.values() for c in contacts}
    path = '/' + single(root,'uuid')
    for item in sx.children(root,'symbol'):
        props = hierarchy.flat._properties(item)
        ref = props['Reference']
        if ref not in required:
            continue
        instances, unnamed = hierarchy._read_symbol_paths(item, project, path)
        if unnamed:
            return (f'PCB not compared. {ref} has no named project link. '
                    'Verify the sheet belongs to this project in KiCad.'), {}
        if (instances[path]['reference'] != ref or ref in symbols or sx.one(item,'lib_name')
                or sx.one(item,'unit') != ['unit','1'] or sx.one(item,'variant')):
            raise ValueError(UNAVAILABLE)
        symbols[ref] = (item, props)
    if set(symbols) != required:
        raise ValueError(UNAVAILABLE)
    footprints, paths = {}, Counter()
    identities = _identities(root)
    for fp in sx.children(tree,'footprint'):
        if sx.children(fp, 'path'):
            paths[single(fp, 'path').casefold()] += 1
        ref = route._footprint_reference(fp)
        if ref in inventory:
            if ref in footprints:
                raise ValueError(UNAVAILABLE)
            footprints[ref] = fp
    expected, named = {}, {}
    for title,contacts in groups.items():
        label = labels.get(title)
        for pin in contacts:
            key = pin.ref,pin.pin
            if key in expected:
                raise ValueError(UNAVAILABLE)
            expected[key] = title
            if label:
                named[key] = label
    if not expected or len(pads) > 2048:
        raise ValueError(UNAVAILABLE)
    for ref in sorted({r for r,p in expected} & set(inventory)):
        symbol, props = symbols[ref]
        fp = footprints[ref]
        identity = single(symbol,'uuid')
        if (identities[identity.casefold()] != 1 or paths['/' + identity.casefold()] != 1
                or inventory[ref][2] or sx.one(symbol,'on_board') != ['on_board','yes']
                or not props.get('Footprint') or sx.unquote(fp[1]) != props['Footprint']
                or sx.one(fp,'path') is None or single(fp,'path') != '/' + identity):
            return f'Check {ref} · footprint name or symbol link differs. Compare in KiCad.', {}
    live = {pin:{label for _, _, label in items} for pin, items in pads.items()}
    notes = defaultdict(list)
    for key,title in expected.items():
        ref,pin = key
        names = live.get(key)
        if not names:
            notes[title].append(f'{ref}.{pin} · missing on saved PCB.')
        elif len(names) != 1 or '' in names:
            notes[title].append(f'{ref}.{pin} · conflicting or empty pad assignment.')
        elif key in named and named[key] not in names:
            notes[title].append(f'{ref}.{pin} · PCB {next(iter(names))}, drawing {named[key]}.')
    extra = sorted(set(live) - set(expected))
    differences = _partitions(expected, live, issues=notes)
    if notes or differences or extra:
        first = next(iter(differences), '') or next((v[0] for v in notes.values()),'')
        if extra:
            first += f' PCB only · {extra[0][0]}.{extra[0][1]} ({len(extra)} extra).'
        return 'Saved PCB differs · ' + first.strip(), dict(notes)
    return f'Saved PCB · {len(expected)} pins match across {len(groups)} groups.', {}


def crystal_binding(index, signals, roles, orders):
    """Identify fitted parts independently of the narrower BOM comparison field set."""
    refs = {r for name in signals for r,_ in index['nets'][name]}
    return {r:dict(fields=check.digest(check._json(sorted(orders[r].items()))), functions=roles(r))
            for r in sorted(refs) if orders.get(r) is not None}


def _verified_branch_pads(tree, index, names, refs, *, related=(), baseline=None, binding=None):
    """Bind every physical land on related nets. Measure only unambiguous single-land contacts."""
    from . import pcb_route_worker as route
    compared = set(names).union(related)
    flat = _root_comparison(index, tree, tree if baseline is None else baseline)
    previous = None
    hardware = {}
    for board in (tree,) if baseline is None or baseline is tree else (tree, baseline):
        actual = _member_sets(board, compared, index['components'], root_paths=flat)
        if sx.children(board,'variant') or previous is not None and previous != actual:
            raise ValueError
        previous = actual
        if any(set(map(tuple,index['nets'][name])) != actual[name].keys() for name in compared):
            raise ValueError
        by_ref = {route._footprint_reference(fp):fp for fp in sx.children(board,'footprint')}
        for ref in refs:
            fp = by_ref[ref]
            saved, source = _assembly_fields(fp), index['assembly'][ref]
            if (not saved or not source or _uncertain_fit(fp) or source.get('fit_review')
                    or sx.one(fp,'net_tie_pad_groups') or saved['flags'] or saved['order_fields'] is None
                    or any(saved[k] != source[k] for k in ('path','package','value','flags','order_fields'))):
                raise ValueError
            if binding is not None:
                bound = binding[ref]
                if check.digest(check._json(sorted(_part_fields(fp, exported=False).items()))) != bound['fields']:
                    raise ValueError
                pads = {}
                for pad in sx.children(fp, 'pad'):
                    number = sx.unquote(pad[1])
                    if not any((ref, number) in actual[name] for name in compared):
                        continue
                    fn, kind = bound['functions'][number]
                    if ((sx.one(pad,'pinfunction') and single(pad,'pinfunction') not in (fn, fn+'_'+number))
                            or (sx.one(pad,'pintype') and single(pad,'pintype') != kind)):
                        raise ValueError
                    pads[single(pad, 'uuid')] = pad
                placement = (sx.one(fp,'at'), sx.one(fp,'layer'), pads)
                if hardware.setdefault(ref, placement) != placement:
                    raise ValueError
        for name in names:
            if any(len(lands) != 1 for (ref, _), (_, lands) in actual[name].items() if ref in refs):
                raise ValueError


def resistor_bank_links(tree, baseline, index, signal, rail, refs):
    """Corroborate a captured group with the opening drawing, never its actual population."""
    from . import pcb_route_worker as route
    if (not index or baseline is None or index.get('older_root_only') or index.get('older_contact_paths')
            or not signal or not rail or signal == rail or not 1 <= len(refs) <= 8
            or len(set(refs)) != len(refs) or not set(refs) <= set(index.get('marked_resistors', ()))
            or not set(refs) <= set(index.get('plain_resistors', ()))):
        raise ValueError(UNAVAILABLE)
    ends = {ref: {} for ref in refs}
    for net, terminals in index['nets'].items():
        for ref, number in terminals:
            if ref in ends:
                if number in ends[ref]:
                    raise ValueError(UNAVAILABLE)
                ends[ref][number] = net
    if any(set(pair) != {'1','2'} or set(pair.values()) != {signal,rail} for pair in ends.values()):
        raise ValueError(UNAVAILABLE)
    _verified_branch_pads(tree,index,[signal,rail],refs,baseline=baseline)
    for board in (tree, baseline):
        for fp in sx.children(board,'footprint'):
            ref = route._footprint_reference(fp)
            if ref in ends:
                _checked_branch_fields(index,fp,ref,ref)
    return [f'{ref} · {index["assembly"][ref]["value"]} · 1 → {pair["1"]}, 2 → {pair["2"]}'
            for ref, pair in sorted(ends.items())]


def crystal_copper(tree, index, signals, common, binding, *, baseline=None):
    """Compare saved assignments. Track totals include branches, never barrel lengths."""
    from . import pcb_route_worker as route
    from .component_review import length_pm
    try:
        names = set(signals)
        if (sx.children(tree,'variant') or len(names) not in (2,3) or common in names
                or any(not name or not name.isprintable() or len(name)>64 for name in names)):
            raise ValueError
        refs = {key for name in names for key,_ in index['nets'][name]}
        if not binding:
            raise ValueError
        _verified_branch_pads(tree, index, names, refs, related=(common,), baseline=baseline, binding=binding)
        rows = []
        for board in (tree,) if baseline is None or tree is baseline else (tree, baseline):
            codes = route._net_codes(board)
            if any(route._net_assignment(z,codes)[0] in names for z in sx.children(board,'zone')):
                raise ValueError
        for name in signals:
            _, tracks, _ = route._trace_snapshot(tree, name)
            if baseline is not None and tree is not baseline and tracks != route._trace_snapshot(baseline, name)[1]:
                raise ValueError
            total, vias, layers = 0, 0, set()
            for kind, record, _ in tracks.values():
                if kind == 'via' and not record[-1]:
                    vias += 1
                elif kind == 'segment':
                    layers.add(record[0])
                    total += length_pm(record[1], record[2])
                else:
                    raise ValueError
            if not total:
                raise ValueError
            holes = ('1 via' if vias == 1 else f'{vias} vias')
            rows.append(f'{name} · {route._span_mm(total)} · {", ".join(sorted(layers))} · {holes}')
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError):
        if baseline is not None:
            return None
        return dict(title='Saved PCB · signal lengths withheld', joined=False,
                    note='Check the saved footprint links, parts, branch pads and track types.',
                    rows=['Use Copper snapshot in PCB Editor to examine the individual nets.'])
    return dict(title='Saved PCB · crystal signals', joined=False,
                note='Track sums with branches, no via length. Connectivity and parasitics unchecked.',
                rows=rows)


def selected_crystal(index, tree, baseline, net):
    """A selection can identify a schematic circuit, never certify an oscillator."""
    matches = [case for case in index.get('crystals', ()) if net in case['signals']]
    if len(matches) != 1 or baseline is None:
        return []
    case, = matches
    signals = [net, *(name for name in case['signals'] if name != net)]
    board = crystal_copper(tree, index, signals, case['common'], case.get('binding'), baseline=baseline)
    if board is None:
        return ['Crystal comparison held. Check the pads, fitted parts and tracks, then reopen Copper snapshot.']
    reply = case['answer']
    return [reply['title'] + '. Stray capacitance unknown.', *reply['rows'],
            *reply['note'].splitlines(), *board['rows'], board['note'],
            *(row for row in reply['checks'] if not row.startswith('Stray capacitance unknown.'))]


def shunt_review(tree, index, pins, monitor, shunt, positive, legs):
    """Cross-check both short branches with this opening's native schematic observations."""
    from . import pcb_route_worker as route
    try:
        names = {pins[monitor][k][0] for k in ('9','10')} | {net for _,_,net in legs}
        if len(names) != 4 or sx.children(tree,'variant'):
            raise ValueError
        _verified_branch_pads(tree, index, names, (monitor, shunt, legs[0][0], legs[1][0]))
        routes = []
        for (leg,_,name), n in zip(legs, (positive,3-positive)):
            pin = str(index['two_pin'][leg].index(name)+1)
            routes.append((name, (leg,pin), (shunt,str(n))))
        rows = route.shunt_entries(tree,routes)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError):
        return ['PCB taps unconfirmed. Check matching pads, assembly, vias, fills and shared branches in KiCad.']
    return ['Saved PCB · separate track endpoints inside both shunt pads.', *rows,
            'Only drawn track endpoints and widths checked. Verify pad current distribution and Kelvin pickup.']


def saved_export_pads(raw, root, index, *, boards=None, stacked_opens=()):
    """Compare complete named endpoint sets, never infer physical continuity or assembly status."""
    from . import pcb_route_worker as route
    tree = sx.parse(raw.decode())
    if (tree[:1] != ['kicad_pcb'] or sx.one(tree,'version') not in (['version','20260206'],['version','20241229'])
            or sx.children(tree,'variant') or index['sheets'] != 1):
        raise ValueError(UNAVAILABLE)
    if single(tree,'version') == '20241229':
        # Saved v9 only. Every assigned land must name its numeric net
        # explicitly. _pad_inventory cross-checks each number and name.
        codes = route._net_codes(tree)
        if (codes.get('0') != '' or any(not re.fullmatch('0|[1-9][0-9]{0,8}',code) for code in codes)
                or any(len(row) != 3 or row[1] not in codes
                       for fp in sx.children(tree,'footprint') for pad in sx.children(fp,'pad')
                       for row in sx.children(pad,'net'))):
            raise ValueError(UNAVAILABLE)
    unnumbered = Counter()
    inventory, _, pads, ambiguous, _ = _pad_inventory(tree, numbered_only=True, export_marks=True,
                                                      unnumbered=unnumbered)
    if ambiguous or not 0 < len(pads) <= 2048:
        raise ValueError(UNAVAILABLE)
    paths = Counter(single(fp,'path').casefold() for fp in sx.children(tree,'footprint') if sx.one(fp,'path'))
    ids = _identities(root)
    root_paths = _root_comparison(index, tree, tree)
    linked = set()
    for fp in sx.children(tree,'footprint'):
        ref = route._footprint_reference(fp)
        comp = index['components'].get(ref)
        if not comp or ref not in inventory or inventory[ref][2] or not sx.one(fp,'path'):
            continue
        path = single(fp,'path')
        if (path == comp['path'] and paths[path.casefold()] == 1 and ids[path[1:].casefold()] == 1
                and (_root_package(fp, comp) if root_paths else
                     single(fp,'sheetfile') == comp['file'] and single(fp,'sheetname') == comp['sheet'])
                and sx.unquote(fp[1]) == comp['footprint']):
            linked.add(ref)
    actual = defaultdict(set)
    for pin, lands in pads.items():
        names = {label for _, _, label in lands}
        if len(names) != 1:
            raise ValueError(UNAVAILABLE)
        name, = names
        if name:
            actual[name].add(pin)
    expected = {(ref,pin) for nodes in index['nets'].values() for ref,pin in nodes}
    notes, matched = {}, set()
    for name, nodes in index['nets'].items():
        target = set(map(tuple, nodes))
        if target != actual[name]:
            ref, pin = min(target ^ actual[name])
            if (ref,pin) not in target:
                issue = 'additional pad on this PCB net'
            elif (ref,pin) not in pads:
                issue = 'missing numbered PCB pad'
            else:
                issue = 'different or empty PCB assignment'
        else:
            unresolved = sorted((r,p) for r,p in target if r not in linked or p not in index['components'][r]['pins'])
            if not unresolved:
                matched.add(name)
                continue
            ref, pin = unresolved[0]
            # Equal endpoint names cannot establish assignment to this project.
            owners = index.get('project_issues', {})
            if all(r in owners and not owners[r] for r, _ in unresolved):
                notes[name] = ['Same numbered pads. Project name missing on the sheet. Verify the link in KiCad.']
                continue
            if len(unresolved) > 1:
                notes[name] = [f'{len(unresolved)} PCB links unconfirmed. Check symbol units and packages.']
                continue
            issue = 'verify symbol unit, package and PCB link'
        notes[name] = [f'{ref}.{pin} · {issue}.']
    for name in stacked_opens:
        matched.discard(name)
        notes.setdefault(name,[]).append('Compare each no-connect pad separately in KiCad.')
    # A net with assigned but unnumbered through holes has no exact
    # schematic endpoint census. Keep its findings, including any other
    # discrepancy, while allowing unrelated nets to be compared.
    for name,count in unnumbered.items():
        matched.discard(name)
        if name in index['nets']:
            notes.setdefault(name,[]).append(
                f'{count} assigned through-hole pad{"s" if count!=1 else ""} without a number. '
                'Compare this net in KiCad. No complete pin match.')
    extras = sorted(pads.keys() - expected)
    summary = f'Saved PCB · {len(matched)}/{len(index["nets"])} net assignments confirmed.'
    if root_paths:
        summary += ' Root symbol IDs used. PCB sheet labels absent.'
    if notes:
        summary += f' {len(notes)} to review.'
    if extras:
        ref, pin = extras[0]
        summary += f' {len(extras)} extra pad numbers, including {ref}.{pin}.'
    if unnumbered:
        summary += f' Unnumbered through-hole pads with nets: {sum(unnumbered.values())}.'
    if boards is not None:
        boards.append(tree)
    return summary, notes, matched


def _pad_inventory(tree, *, numbered_only=False, export_marks=False, unnumbered=None, review_holes=None,
                   drawings=None):
    """Keep conflicting identities localizable, including collisions with non-pad items."""
    from . import pcb_route_worker as route
    if not tree or tree[0] != 'kicad_pcb':
        raise ValueError(UNAVAILABLE)
    result, seen, padless, ids = {}, set(), set(), set()
    pins = defaultdict(list)
    codes = route._net_codes(tree)
    identities = _identities(tree)
    ambiguous, holes = set(), set()

    def identify(row):
        uid = hierarchy.flat._uuid(single(row, 'uuid')).casefold()
        if uid in ids or not uuid.UUID(uid).int:
            raise ValueError(UNAVAILABLE)
        ids.add(uid)
        return uid

    graphic_labels = _graphic_labels(tree)
    checked_drawings = set()
    for fp in sx.children(tree, 'footprint'):
        reference = route._footprint_reference(fp)
        owner = identify(fp)
        lands = sx.children(fp, 'pad')
        if drawings and owner in drawings:
            # Always traverse the original PCB. Recheck the whole drawing,
            # including collisions with the UUIDs of pads and copper.
            graphic = _excluded_drawing(tree, fp, reference, identities)
            if graphic != drawings[owner]:
                raise ValueError(UNAVAILABLE)
            checked_drawings.add(owner)
            padless.add(graphic[0])
            continue
        if (numbered_only and not lands and not sx.children(fp,'path')
                and 'board_only' in sx.one(fp,'attr',[])):
            # Logo-only footprints have no terminal in this comparison.
            # Keep their identities in the full-board collision check.
            padless.add(owner)
            continue
        if reference and reference.casefold() in graphic_labels:
            padless.add(_board_graphic(tree,fp,reference,identities))
            continue
        if reference == 'REF**':
            if not numbered_only and not lands:
                padless.add(_board_graphic(tree, fp, reference, identities, unlinked_silk=True))
                continue
            if export_marks and numbered_only and not lands:
                padless.add(_board_graphic(tree, fp, reference, identities, export_mark=True))
                continue
            hole = _anonymous_hole(fp, identities, export_mark=export_marks and numbered_only)
            if not hole:
                raise ValueError(UNAVAILABLE)
            holes.add(hole)
            continue
        if not reference and not lands:
            padless.add(owner)
            continue
        if (not reference or len(reference) > 64 or not reference.isprintable()
                or reference.casefold() in seen):
            raise ValueError(UNAVAILABLE)
        seen.add(reference.casefold())
        numbers = frozenset(sx.unquote(p[1]) for p in lands)
        result[reference] = (owner, numbers, 'board_only' in sx.one(fp, 'attr', []))
        for pad in lands:
            number, label = sx.unquote(pad[1]), route._net_assignment(pad, codes)[0]
            if not number and not label:
                continue
            if (not number and label
                    and (review_holes is not None or (numbered_only and export_marks and unnumbered is not None))
                    and pad[2:4]==['thru_hole','circle'] and sx.one(pad,'drill')
                    and sx.one(pad,'layers',[])[1:2]==['"*.Cu"'] and len(label)<=200 and label.isprintable()
                    and not any(sx.children(pad,k) for k in ('pinfunction','pintype'))):
                pad_id = identify(pad)
                if identities[pad_id]!=1 or identities[owner]!=1:
                    raise ValueError(UNAVAILABLE)
                if review_holes is not None:
                    # Only for the opening review. Never count these as matched pins.
                    review_holes[pad_id] = (owner, reference, label)
                else:
                    unnumbered[label] += 1
                continue
            if (not number or not number.isprintable() or len(number) > 64
                    or len(label) > 200 or (label and not label.isprintable())):
                raise ValueError(UNAVAILABLE)
            uid = hierarchy.flat._uuid(single(pad, 'uuid')).casefold()
            if identities[uid] != 1 or not uuid.UUID(uid).int or identities[owner] != 1:
                ambiguous.add((reference, number))
            pins[reference, number].append((owner, uid, label))
    if drawings and checked_drawings != drawings.keys():
        raise ValueError(UNAVAILABLE)
    # Keep the literal pad number inventory available even when no
    # statement about individual assigned lands is supportable.
    assignments = {pin:sorted(items) for pin, items in pins.items()}
    return result, padless, assignments, frozenset(ambiguous), holes


def saved_endpoint_labels(index, tree, roles):
    """Read selected numbered pads only. No continuity or complete-net verdict."""
    read, other = _endpoint_reader(index, tree)
    return {ref:read(ref, assignments) for ref,assignments in roles.items()}, other


class _DifferentPadSet(ValueError):
    """Linked package with different pin numbers. Never count it as matched."""


def _endpoint_reader(index, tree):
    """Freeze one pad inventory. Individual package failures stay local to that package."""
    from . import pcb_route_worker as route
    if index['sheets']!=1 or sx.children(tree,'variant'):
        raise ValueError(UNAVAILABLE)
    other = Counter()
    inventory,_,pads,ambiguous,_ = _pad_inventory(tree,numbered_only=True,export_marks=True,unnumbered=other)
    if ambiguous:
        raise ValueError(UNAVAILABLE)
    paths = Counter(single(fp,'path').casefold() for fp in sx.children(tree,'footprint') if sx.one(fp,'path'))
    by_ref = {route._footprint_reference(fp):fp for fp in sx.children(tree,'footprint')}

    def read(ref, assignments, *, resistor=False, capacitor=False):
        fp = by_ref[ref]
        source = index['components'][ref]
        path = single(fp,'path')
        if (path!=source['path'] or paths[path.casefold()]!=1 or source['sheet']!='/'
                or inventory[ref][2] or single(fp,'sheetfile')!=source['file'] or single(fp,'sheetname')!=source['sheet']
                or sx.unquote(fp[1])!=source['footprint'] or _assembly_fields(fp)['flags']!=index['assembly'][ref]['flags']):
            raise ValueError(UNAVAILABLE)
        _checked_branch_fields(index,fp,ref,ref if resistor or capacitor else None,endpoint=True)
        numbers = inventory[ref][1]
        if numbers!=assignments.keys():
            missing = sorted(assignments.keys()-numbers)
            extra = sorted(numbers-assignments.keys())
            if (set(source['pins'])==assignments.keys() and missing and extra and len(missing)+len(extra)<=6
                    and all(re.fullmatch('[a-zA-Z0-9_+-]{1,16}',p) for p in missing+extra)):
                raise _DifferentPadSet(f'{ref} · schematic only: {", ".join(missing)}. PCB only: {", ".join(extra)}.')
            raise ValueError(UNAVAILABLE)
        if not _root_package(fp,source) or len(sx.children(fp,'pad'))!=len(assignments):
            raise ValueError(UNAVAILABLE)
        labels = {}
        for pad in sx.children(fp,'pad'):
            n = sx.unquote(pad[1])
            name,kind = assignments[n]
            # Only the already checked two-pad passive branch can lack a
            # function. Named contacts always require the literal PCB field.
            blank = ((resistor and not name or capacitor and name in ('','~') and kind=='passive')
                     and not sx.children(pad,'pinfunction'))
            if (not blank and single(pad,'pinfunction') not in (name,name+'_'+n)) or single(pad,'pintype')!=kind:
                raise ValueError(UNAVAILABLE)
            (_,_,net), = pads[ref,n]
            labels[n] = net
        return labels
    return read, other


def marked_pad_review(index, tree, baseline, net, selected):
    """Bind the exact selected pad to its marked symbol pin in the opening snapshot."""
    from . import pcb_route_worker as route
    marks = index.get('marked_power')
    if not marks or not selected:
        return []
    try:
        def identify(board):
            fp,pad = next(((f,p) for f in sx.children(board,'footprint') for p in sx.children(f,'pad')
                           if single(p,'uuid')==selected), (None,None))
            if fp is None:
                return None
            key, number = route._footprint_reference(fp),sx.unquote(pad[1])
            if key not in marks or not any(number in g['pins'] for g in marks[key]['groups']):
                return None
            if sx.one(fp,'net_tie_pad_groups'):
                raise ValueError
            lands,_ = saved_endpoint_labels(index,board,{key:marks[key]['roles']})
            if lands[key][number]!=net:
                raise ValueError
            return (key,number,single(fp,'uuid'),lands[key],
                    {sx.unquote(p[1]):single(p,'uuid') for p in sx.children(fp,'pad')})
        identity = identify(tree)
        if identity is None or identity != identify(baseline):
            return []
        key,number,_,labels,_ = identity
        group, = [g for g in marks[key]['groups'] if number in g['pins']]
        pins = group['pins']
        distinct = len({labels[n] for n in pins if labels[n]})
        title = f'{key}.{number} · no-connect mark on the saved schematic.'
        if distinct>1:
            title += f' One drawing point has {distinct} different PCB net labels.'
        return [title, *group['notes'], *(f'{key}.{n} · PCB label '+(labels[n] or 'unassigned') for n in pins),
                'Check the intended supply and return pins in the schematic before routing. '
                'These labels do not prove a connection or a break. ERC was not run for this snapshot.']
    except (ValueError, LookupError, AttributeError, TypeError, RecursionError):
        return []


def connector_endpoints(index, tree, ends, branches, pins):
    """Compare headers first. Only follow the displayed schematic links on matched headers."""
    read, other = _endpoint_reader(index, tree)
    changes, header_pins = [], []
    for ref,assignments in ends.items():
        labels = read(ref,{n:('Pin_'+n,'passive') for n in assignments})
        for n,net in labels.items():
            if net!=assignments[n]:
                header_pins.append((ref,n))
                changes.append(f'{ref}.{n} · PCB {net or "unassigned"}, schematic {assignments[n]}')
    if changes:
        return 'PCB differences · '+str(len(changes))+'. First difference: '+changes[0]+'. Review both editors.', [], header_pins
    note = 'Saved PCB · each header matches its own schematic pin labels.'
    findings, focus = [], []
    if branches:
        ports = {name for row in ends.values() for name in row.values()}
        held, reasons, matched = [], [], 0
        for ref,(roles,resistor) in branches.items():
            try:
                labels = read(ref,roles,resistor=resistor)
            except _DifferentPadSet as exc:
                reasons.append(str(exc))
                held.append(ref)
                continue
            except (ValueError,LookupError,TypeError,AttributeError):
                held.append(ref)
                continue
            for n,net in labels.items():
                expected = pins[ref][n][0]
                # A displayed series resistor also has an internal terminal.
                # Check both pads, even between two intermediate nets.
                if not resistor and expected not in ports and net not in ports:
                    continue
                if net==expected:
                    matched += 1
                else:
                    focus.append((ref,n))
                    findings.append(f'{ref}.{n} · PCB {net or "unassigned"}, schematic {expected}.')
        if focus:
            note = 'Linked pad differences · '+str(len(focus))+'. '+findings[0]+' Headers match. Review both editors.'
            findings = ['Saved PCB · different pad assignments',*findings[:6]]
            if len(focus)>6:
                findings.append(f'Plus {len(focus)-6} more. Compare the full netlist in KiCad.')
        note += f' {matched} linked pads match.'
        if held:
            note += ' Unverified: '+', '.join(held)+'.'
            findings.extend(reasons)
            findings.append('Check footprint links, pin numbers, values and population for '+', '.join(held)+'.')
        note += ' Shown links only. Continuity unchecked.'
    else:
        note += ' Continuity and other parts unchecked.'
    for name in sorted(set().union(*(row.values() for row in ends.values()))):
        if other[name]:
            note += f' {name} also has {other[name]} unnumbered through-hole pads.'
    return note, findings, focus


def _checked_inventory(tree, baseline, *, drawings=None):
    values = _pad_inventory(tree, drawings=drawings)
    if values != _pad_inventory(baseline, drawings=drawings):
        return None, None, None, True, None
    return values


def _hole_location(tree, baseline, ref, label, count):
    """Optional geometry beside a held pin comparison. Never turn holes into pins."""
    from . import pcb_route_worker as route
    try:
        geometry = route.enclosed_hole_group(tree,ref,label,count)
        if tree is not baseline and geometry!=route.enclosed_hole_group(baseline,ref,label,count):
            return ''
        pin,_,_,circles = geometry
        drills = {drill for _,_,_,drill,_ in circles}
        size = f' ({route._mm(next(iter(drills)))} mm drill)' if len(drills)==1 else ''
        fit = f'pads{size} fit' if count!=1 else f'pad{size} fits'
        return (f' On the front, the circular {fit} inside {ref}.{pin}. '
                'Check the footprint and drill drawing. No pin or continuity inferred.')
    except (ValueError,LookupError,AttributeError,TypeError,ArithmeticError):
        return ''


def _unnumbered_finding(tree):
    """Show a concrete example on this capture without relaxing the complete inventory."""
    from . import pcb_route_worker as route
    codes = route._net_codes(tree)
    instances = Counter(ref.casefold() for fp in sx.children(tree,'footprint')
                        for ref in route._inspection_references(fp))
    for fp in sx.children(tree,'footprint'):
        refs = route._inspection_references(fp)
        if len(refs)!=1 or instances[refs[0].casefold()]!=1 or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,31}',refs[0]):
            continue
        labels = Counter(route._net_assignment(p,codes)[0] for p in sx.children(fp,'pad') if not sx.unquote(p[1]))
        for net,count in labels.items():
            if net and len(net)<=80 and net.isprintable():
                title = (f'Project pin check held · {refs[0]} has {count} unnumbered '
                         f'pad{"s" if count>1 else ""} on {net}.')
                return title, [title,'Check the footprint and intended connections in KiCad. These pads may be deliberate. '
                               'Without pad numbers Copperpath cannot match them to schematic pins. '
                               'Other project differences remain unchecked.']
    return None


def project_pins(index, tree, baseline, *, focus=None, attention=None, marked=None, face_review=None,
                 exchanges=None, functions=None, drawings=None, mounting=()):
    """A missing number may have no PCB object to select. Include the project view on any net.

    Inspect the export for PCB synchronization, not every symbol in XML (which can
    include parts deliberately excluded from the board). No ownership or parity pass.
    """
    try:
        omitted = {}
        if attention is None:
            actual, padless, assigned, ambiguous, holes = _checked_inventory(tree, baseline, drawings=drawings)
        else:
            original = {}
            inventory = _pad_inventory(tree, review_holes=omitted, drawings=drawings)
            if inventory != _pad_inventory(baseline, review_holes=original, drawings=drawings) or omitted != original:
                return 'Pad assignments or footprints changed. Reopen a saved snapshot to compare pins.', []
            actual, padless, assigned, ambiguous, holes = inventory
        if actual is None:
            return 'Pad assignments or footprints changed. Reopen a saved snapshot to compare pins.', []
    except (ValueError, IndexError, KeyError, TypeError, AttributeError):
        try:
            issue = _unnumbered_finding(tree)
            if issue:
                if attention is not None:
                    attention.add('pins')
                return issue
        except (ValueError, LookupError, TypeError, AttributeError):
            pass
        return 'Project pin list unavailable. Check footprint references and assigned pads in KiCad.', []
    declared = set(index['components']).union(index['unresolved'])
    missing = defaultdict(list)
    for name, terminals in index['nets'].items():
        for ref, pin in terminals:
            if ref in actual and pin not in actual[ref][1]:
                missing[ref].append((pin, name))
    extra = sorted(ref for ref in actual.keys() - declared if not actual[ref][2])
    absent = sorted(declared - actual.keys())
    details, counts = [], []
    expected, live = _assignments(index, assigned)
    if marked is None:
        # Some KiCad exports group unrelated, explicitly open terminals.
        # Only the flag on every node qualifies, never a net-name heuristic.
        flags = index.get('export_no_connect', {})
        marked = {name for name, terms in index['nets'].items()
                  if terms and all(pin in flags.get(ref, ()) for ref, pin in terms)}
    marked_rows, joined = [], []
    differences = [] if ambiguous else _partitions(expected, live, marked=marked, marked_rows=marked_rows,
                                                    joined=joined)
    if exchanges is not None and functions is not None and joined and not ambiguous:
        excluded = set(marked).union(label for _,_,label in omitted.values())
        # Even one marked or untyped endpoint is enough to withhold the
        # shortcut. Keep the original split/join findings for manual review.
        for key,net in expected.items():
            kind = functions.get(key,('',''))[1]
            if not kind or kind.endswith('no_connect') or kind=='unspecified':
                excluded.add(net)
        pair = _review_exchange(index,tree,baseline,expected,live,excluded)
        if pair:
            exchanges.append(pair)
    if face_review is not None and joined and not omitted:
        from . import pcb_route_worker as route
        name, pin = joined[0]
        if len(assigned[pin]) == 1:
            face_review.extend(route.joined_face_review(tree, name, assigned[pin][0][1]))
    if attention is not None and (ambiguous or differences or missing or absent or extra):
        attention.add('pins')
        if (mounting and extra == mounting and not (ambiguous or differences or missing or absent
                                                     or omitted or marked_rows or holes or padless)):
            attention.add('mounting_only')
            details.append(_mounting_note(mounting))
    if ambiguous:
        names = ', '.join(f'{ref}.{pin}' for ref, pin in sorted(ambiguous)[:5])
        more = f' and {len(ambiguous)-5} more' if len(ambiguous) > 5 else ''
        details.append('Project-wide pad assignments unavailable. Check repeated or empty identifiers in KiCad.')
        details.append(f'Inspect {names}{more}. Review the pad and footprint properties before synchronizing. '
                       'The counts below use references and pad numbers only.')
    if differences:
        counts.append(f'{len(differences)} split or joined net group' + ('s' if len(differences) > 1 else ''))
        details.extend(differences[:6])
    if missing:
        total = sum(map(len, missing.values()))
        first = sorted(missing)[0]
        counts.append(f'{total} missing pad number{"s" if total != 1 else ""} on '
                      + (first if len(missing) == 1 else f'{len(missing)} footprints'))
        for ref, rows in sorted(missing.items())[:6]:
            shown = ', '.join(f'{pin} ({net})' if len(net) <= 40 else pin for pin, net in sorted(rows)[:6])
            details.append(f'{ref} · schematic pins with no matching pad number · {shown}'
                           + (f' (+{len(rows)-6} more)' if len(rows) > 6 else ''))
        if len(missing) > 6:
            details.append(f'Check {len(missing)-6} more footprints in KiCad.')
    for refs, label in ((absent, 'schematic references without a footprint'),
                        (extra, 'PCB references outside the schematic export')):
        if refs:
            counts.append(f'{len(refs)} {label}' if len(refs) != 1 else '1 ' + label.replace('references', 'reference'))
            details.append(label[0].upper() + label[1:] + ' · ' + ', '.join(refs[:8])
                           + (f' (+{len(refs)-8} more)' if len(refs) > 8 else ''))
    if drawings is not None and not ambiguous:
        # Count distinct exported contacts, not footprints, pad faces or
        # physical connections. A renamed net can keep the same partition.
        if not expected or len(expected) != sum(map(len, index['nets'].values())):
            details.append('No unique exported contact count. Check the schematic netlist.')
        else:
            different = sorted(k for k in expected.keys() & live.keys() if live[k] != {expected[k]})
            located = len(expected.keys() & live.keys())
            details.append(f'PCB net labels match on {located-len(different)} of {len(expected)} exported pins. '
                           'Copper continuity and circuit behavior unchecked.')
            if different:
                shown = ', '.join(f'{r}.{n}' for r,n in different[:5])
                details.append(f'Different or empty labels · {shown}' + (' …' if len(different)>5 else '')
                               + '. Compare names and connected groups in KiCad.')
    if (attention is not None or drawings is not None) and not ambiguous:
        unmatched = sorted(live.keys()-expected.keys())
        if unmatched:
            shown = ', '.join(f'{ref}.{n}' for ref,n in unmatched[:5])
            assigned_count = sum(bool(live[k]-{''}) for k in unmatched)
            counts.append(f'{len(unmatched)} pad numbers outside exported groups')
            details.append(f'PCB pads outside exported groups · {shown}'+(' …' if len(unmatched)>5 else '')+
                           f'. {assigned_count} with net labels. Check auxiliary and omitted pins separately.')
    if marked_rows:
        counts.append(f'No-connect groups with different or empty pad labels · {len(marked_rows)}')
        details.extend(marked_rows[:6])
    if omitted:
        attention.add('incomplete')
        counts.append(f'{len(omitted)} unnumbered pad{"s" if len(omitted)!=1 else ""} unchecked')
        counts_by_part = Counter((r, net) for _, r, net in omitted.values())
        for (ref, label), n in sorted(counts_by_part.items())[:5]:
            location = '' if ambiguous else _hole_location(tree,baseline,ref,label,n)
            details.append(f'{ref} · {n} unnumbered through-hole pad{"s" if n!=1 else ""} on {label}.'
                           + (location or ' No schematic match assumed. Review this net in KiCad.'))
        if len(counts_by_part)>5:
            details.append('More unnumbered through-hole pads need review in KiCad.')
        details.append('Numbered pads only. Full pin comparison held.')
    if holes:
        counts.append(f'{len(holes)} unassigned mounting hole' + ('s' if len(holes) > 1 else ''))
        noun = 'hole' if len(holes) == 1 else 'holes'
        details.append(f'Check {len(holes)} unnamed mounting {noun} separately. No assigned net or schematic link.')
    graphics = [row for row in padless if isinstance(row,tuple) and row[1] != 'REF**']
    marks = [row for row in padless if isinstance(row,tuple) and row[1] == 'REF**']
    unnamed = len(padless) - len(graphics) - len(marks)
    if marks:
        counts.append(f'{len(marks)} unlinked artwork item' + ('s' if len(marks) > 1 else ''))
        details.append('REF** artwork has no pads or symbol path. Check ownership and mask openings separately.')
    if unnamed:
        counts.append(f'{unnamed} unreferenced footprints without pads')
        details.append(f'{unnamed} unreferenced footprints have no terminals. Check their graphics and ownership in KiCad.')
    if graphics:
        layers = ', '.join(sorted({layer for _,_,items in graphics for layer in items}))
        details.append(f'Board-only graphics · {len(graphics)} on {layers}. No pads or symbol links. '
                       'Check artwork and mask openings separately before fabrication.')
        counts.append(f'{len(graphics)} board-only graphics')
    if counts:
        details.append('Compared labels and pad assignments only. Check footprint ownership and board-only items. '
                       'Run KiCad DRC with schematic parity before making changes.')
    if ambiguous:
        if not focus:
            return details[0] + (' ' + ', '.join(counts) + '.' if counts else ''), details
        if focus:
            # A renamed group can reach terminals outside the literal net.
            # Never give that interpretation under a partial identity hold.
            if (focus not in index['nets'] or
                    any(focus in live[key] or expected.get(key) == focus for key in ambiguous)):
                return details[0], details
            selected = _selection(expected, live, focus)
            return 'Selected labels only · ' + selected[0], selected + details
    if focus:
        selected = _selection(expected, live, focus)
        return selected[0], selected + details
    if differences:
        return differences[0], details
    return ('Project check · ' + ', '.join(counts) + '.' if counts else ''), details
