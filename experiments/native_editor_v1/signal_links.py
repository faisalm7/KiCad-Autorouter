"""Read-only cross-probe from a copper snapshot to KiCad's saved schematic netlist.

No class, electrical or routing authority. Freeze the source once when opening
the snapshot. Recheck its evidence and the current pad membership on each use.
"""
from collections import Counter, defaultdict
import uuid
from pathlib import Path
import os
import re

from autorouter import provenance, schematic_hierarchy as hierarchy, sexpr as sx
from . import pcb_label_validation as validation, schematic_check_worker as check

single = hierarchy.flat._single
UNAVAILABLE = 'Saved schematic comparison unavailable. Check the sheets in KiCad.'
LIMIT = 4 * 1024**2


def check_member(name):
    if not re.fullmatch(r'(?:sch/)?[A-Za-z0-9_][A-Za-z0-9_. -]{0,90}\.kicad_sch', name):
        raise ValueError('Use ordinary local child sheets beside the project or in sch/.')
    return hierarchy._relative(name)


def _capture(sheet, raw):
    """No directory traversal, variable expansion, library lookup or link following."""
    if len(raw) > check.OUTPUT_LIMIT or '/' in str(check_member(sheet.name)):
        raise ValueError(UNAVAILABLE)
    sheets, trees = {sheet.name: raw}, {}
    names = {sheet.name.casefold()}
    while len(trees) < len(sheets):
        name = next(k for k in sheets if k not in trees)
        tree = sx.parse(sheets[name].decode())
        if (tree[:1] != ['kicad_sch'] or single(tree, 'version') not in ('20250114', '20250610', '20260306')
                or sx.children(tree, 'variant')):
            raise ValueError(UNAVAILABLE)
        trees[name] = tree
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


def _schematic_part(comp, symbol, project, paths, instance, ref):
    """Nominal calculations can use a unique sheet-local source, never establish PCB ownership."""
    try:
        entry, = sx.children(sx.one(symbol, 'instances'), 'project')
        owner = sx.unquote(entry[1])
        if owner not in ('', project):
            return None
        rows = hierarchy._instance_paths(symbol, owner, ('reference', 'unit'))
        if (set(rows) != paths or rows[instance] != {'reference':ref, 'unit':'1'}
                or single(symbol, 'unit') != '1' or single(symbol, 'on_board') != 'yes'
                or single(symbol, 'dnp') != 'no' or single(symbol, 'in_bom') != 'yes'):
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


def _index(staged, raw, closure):
    """Follow one-unit symbols by sheet instance and UUID, never by label alone."""
    trees, instances, paths, root_id, project = closure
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
    definitions = {}
    for filename, tree in trees.items():
        for symbol in sx.children(tree, 'symbol'):
            key = filename, hierarchy.flat._uuid(single(symbol, 'uuid'))
            if key in definitions:
                raise ValueError(UNAVAILABLE)
            definitions[key] = symbol

    components, folded, owners, unresolved = {}, set(), set(), []
    project_issues, observations, terminals_by_part = {}, {}, defaultdict(dict)
    for comp in sx.children(sx.one(doc, 'components'), 'comp'):
        ref = hierarchy._ref(single(comp, 'ref'))
        if ref.casefold() in folded:
            raise ValueError(UNAVAILABLE)
        folded.add(ref.casefold())
        stamps = hierarchy._atoms(comp, 'tstamps')
        if len(stamps) != 1:
            unresolved.append(ref)
            continue  # An unverified package with multiple symbol units cannot corroborate a net.
        stamp, = stamps
        link = sx.one(comp, 'sheetpath')
        ids = single(link, 'tstamps')
        name, filename = by_id[ids]
        symbol = definitions[filename, stamp]
        observed = _schematic_part(comp, symbol, project, paths[filename], '/' + root_id + ids[:-1], ref)
        if observed and single(link, 'names') == name:
            observations[ref] = observed
        try:
            bindings = hierarchy._instance_paths(symbol, project, ('reference', 'unit'))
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
        pins = [sx.unquote(row[1]) for row in sx.children(symbol, 'pin')]
        components[ref] = dict(path=ids + stamp, sheet=name, file=filename,
                               footprint=single(comp, 'footprint'), pins=sorted(set(pins)))

    nets, seen = {}, set()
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
            if ref in observations:
                try:
                    fn = single(node, 'pinfunction') if sx.one(node, 'pinfunction') else ''
                    terminals_by_part[ref][pin] = (label, fn, single(node, 'pintype'))
                except ValueError:
                    observations.pop(ref)
        if not terminals:
            raise ValueError(UNAVAILABLE)
        nets[label] = sorted(terminals)
    from .component_review import feedback_notes
    return dict(nets=nets, components=components, sheets=len(instances), unresolved=unresolved,
                feedback=feedback_notes(observations, terminals_by_part, nets),
                project_issues=project_issues)


def freeze(session, board, files, cli, child_pins):
    """One detached export, optional only in explicit measurement mode."""
    sheet = board.with_suffix('.kicad_sch')
    project = board.with_suffix('.kicad_pro').name
    try:
        source, closure = _capture(sheet, files[sheet.name])
    except (ValueError, LookupError, TypeError, OSError, RecursionError):
        return None

    def current():
        for name, raw in inputs.items():
            if (provenance.read_bytes(board.parent/name, check.OUTPUT_LIMIT if name == sheet.name else check.SHEET_LIMIT) != raw
                    or os.path.lexists((board.parent/name).with_name('~' + Path(name).name + '.lck'))):
                raise ValueError('A saved sheet changed. Reopen the snapshot.')
        if validation.tool_identity(cli) != tools:
            raise ValueError('The native checker changed. Reopen Copperpath.')

    child_pins.update({board.parent/k: check.digest(raw) for k, raw in source.items() if k != sheet.name})
    tools = validation.tool_identity(cli)
    inputs = {project: files[project], **source}
    artifacts = {}
    def observe(path, raw):
        try:
            return _index(path, raw, closure)
        except (ValueError, LookupError, TypeError, RecursionError):
            return None
    result = check._native(session/'signals', {k:v for k,v in inputs.items() if k != sheet.name},
                           source[sheet.name], None, current, cli=cli, installed_profile=True,
                           sheet_name=sheet.name, read_source_netlist=observe, source_artifacts=artifacts,
                           signal_origin=board.parent)['source']['observation']
    current()
    if result is None:
        return None
    result.update(files={k:check.digest(v) for k,v in files.items()},
                  evidence={**artifacts, **{'source/' + k:check.digest(v) for k,v in inputs.items()}})
    raw = check._json(result)
    if len(raw) > check.OUTPUT_LIMIT:
        return None
    check._write_new(session/'signal-links.json', raw)
    return check.digest(raw)


class AmbiguousPad(ValueError):
    pass


def _members(tree, net, components):
    """Every land of a shared pin must have one assignment on one linked footprint."""
    from . import pcb_route_worker as route
    codes = route._net_codes(tree)
    identities = Counter(sx.unquote(row[1]).casefold() for row in route._walk(tree)
                         if len(row) == 2 and row[0] == 'uuid' and isinstance(row[1], str))
    paths = Counter(single(fp, 'path').casefold() for fp in sx.children(tree, 'footprint')
                    if sx.one(fp, 'path'))
    pads, refs, owners = defaultdict(list), set(), {}
    for fp in sx.children(tree, 'footprint'):
        ref = route._footprint_reference(fp)
        if not ref or ref.casefold() in refs:
            raise ValueError(UNAVAILABLE)
        refs.add(ref.casefold())
        component = components.get(ref)
        matches = False
        for pad in sx.children(fp, 'pad'):
            key = ref, sx.unquote(pad[1])
            label = route._net_assignment(pad, codes)[0]
            if label != net:
                pads[key].append(None)
                continue
            matches = True
            hierarchy._ref(ref)
            hierarchy._pin(key[1])
            ident = hierarchy.flat._uuid(single(pad, 'uuid'))
            if identities[ident.lower()] != 1 or not uuid.UUID(ident).int:
                raise AmbiguousPad(f'Check {ref}.{key[1]} in KiCad. The board does not uniquely identify this pad.')
            pads[key].append(ident)
        if matches:
            if not component:
                raise ValueError('Unresolved sheet instance')
            owner = hierarchy.flat._uuid(single(fp, 'uuid'))
            link = single(fp, 'path')
            if (paths[link.casefold()] != 1 or identities[owner.lower()] != 1 or not uuid.UUID(owner).int
                    or link != component['path']
                    or single(fp, 'sheetname') != component['sheet'] or single(fp, 'sheetfile') != component['file']
                    or sx.unquote(fp[1]) != component['footprint']):
                raise ValueError('The PCB footprint link differs from the saved schematic.')
            owners[ref] = owner
    result = {}
    for (ref, pin), ids in pads.items():
        if any(ids):
            if None in ids or pin not in components[ref]['pins']:
                raise ValueError(UNAVAILABLE)
            result[ref, pin] = owners[ref], sorted(ids)
    if not result:
        raise ValueError(UNAVAILABLE)
    return result


def feedback_review(index, tree, baseline, net):
    """Attach only a saved-sheet estimate for an unchanged, unambiguous pad set."""
    from . import pcb_route_worker as route
    rows = index.get('feedback', {}).get(net)
    if not rows:
        return []
    try:
        links = route._net_sheet_links(tree, net)
        if (links and set(links) == set(map(tuple, index['nets'][net]))
                and links == route._net_sheet_links(baseline, net)):
            return rows
    except (ValueError, TypeError, KeyError, IndexError):
        pass
    return []


def compare(index, tree, baseline, net):
    """Report only exact membership. An identical terminal set does not confer net-name equality."""
    def labels(keys):
        return ', '.join(f'{r}.{p}' for r, p in sorted(keys)[:6]) + (' …' if len(keys) > 6 else '')

    blocked = [ref for ref, _ in index['nets'].get(net, []) if ref in index['unresolved']]
    if blocked:
        refs = sorted(set(blocked))[:6]
        rows = ['Check the saved symbol instances for ' + ', '.join(refs)
                + '. Their project or unit links could not be verified.']
        owners = index.get('project_issues', {})
        for ref in refs:
            if ref in owners:
                name = f'“{owners[ref]}”' if owners[ref] else 'a blank project entry'
                rows.append(f'{ref} has {name}. Check project ownership in KiCad before synchronizing.')
        rows.append('Saved KiCad netlist only · ' + labels(index['nets'][net]) + '. No PCB pin match confirmed.')
        return rows
    try:
        actual = _members(tree, net, index['components'])
        if actual != _members(baseline, net, index['components']):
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
        if missing:
            rows.append('Only on the schematic net · ' + labels(missing))
        if extra:
            rows.append('Only on the PCB net · ' + labels(extra))
        return rows
    count = sum(len(pads) for _, pads in actual.values())
    terminals = '1 terminal agrees' if len(members) == 1 else f'all {len(members)} terminals agree'
    return [f'Snapshot netlist · {terminals} across {count} assigned pad{"s" if count != 1 else ""}.',
            'Compared with KiCad’s saved schematic at opening. Wiring quality and electrical rules are unchecked.']


def _pad_inventory(tree):
    """Reference and literal pad-number census. Multiple lands may share a terminal."""
    from . import pcb_route_worker as route
    if not tree or tree[0] != 'kicad_pcb':
        raise ValueError(UNAVAILABLE)
    result, seen, padless = {}, set(), set()
    for fp in sx.children(tree, 'footprint'):
        reference = route._footprint_reference(fp)
        if not reference and not sx.children(fp, 'pad'):
            key = hierarchy.flat._uuid(single(fp, 'uuid'))
            if key in padless or not uuid.UUID(key).int:
                raise ValueError(UNAVAILABLE)
            padless.add(key)
            continue
        if (not reference or len(reference) > 64 or not reference.isprintable()
                or reference.casefold() in seen):
            raise ValueError(UNAVAILABLE)
        seen.add(reference.casefold())
        pads = frozenset(sx.unquote(p[1]) for p in sx.children(fp, 'pad'))
        attrs = sx.one(fp, 'attr', [])
        result[reference] = (single(fp, 'uuid'), pads, 'board_only' in attrs)
    if padless.intersection(owner for owner, _, _ in result.values()):
        raise ValueError(UNAVAILABLE)
    return result, padless


def project_pins(index, tree, baseline):
    """A missing number may have no PCB object to select. Include the project view on any net.

    Inspect the export for PCB synchronization, not every symbol in XML (which can
    include parts deliberately excluded from the board). No ownership or parity pass.
    """
    try:
        actual, padless = _pad_inventory(tree)
        if (actual, padless) != _pad_inventory(baseline):
            return 'Pad numbers or footprints changed. Reopen a saved snapshot to compare pins.', []
    except (ValueError, IndexError, KeyError, TypeError, AttributeError):
        return 'Project pin list unavailable. Check duplicate or missing references in KiCad.', []
    declared = set(index['components']).union(index['unresolved'])
    missing = defaultdict(list)
    for name, terminals in index['nets'].items():
        for ref, pin in terminals:
            if ref in actual and pin not in actual[ref][1]:
                missing[ref].append((pin, name))
    extra = sorted(ref for ref in actual.keys() - declared if not actual[ref][2])
    absent = sorted(declared - actual.keys())
    details, counts = [], []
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
    if padless:
        counts.append(f'{len(padless)} unreferenced footprints without pads')
        details.append('These have no terminals to compare. Check their graphics and ownership in KiCad.')
    if not counts:
        return '', []
    details.append('Whole snapshot · compared reference text and pad numbers only. Check symbol and footprint '
                   'drawings and board-only items before updating the PCB. Run KiCad DRC with schematic parity.')
    return 'Project check · ' + ', '.join(counts) + '.', details
