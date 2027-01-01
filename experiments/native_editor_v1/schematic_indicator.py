"""Independent checks for the three-part, native single-sheet indicator transaction."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from uuid import UUID

from autorouter import native_action, provenance, schematic_classes as fields, schematic_hierarchy as hierarchy, sexpr
from experiments.native_editor_v1 import indicator_block, native_intent, pcb_label_validation, resources
from experiments.native_editor_v1 import schematic_check_worker as worker, schematic_field_review as reference

OPERATION = 'schematic.indicator.insert'
ITEMS = {'symbol', 'wire', 'text', 'label', 'global_label'}
METADATA = {'version', 'generator', 'generator_version', 'uuid', 'paper', 'title_block',
            'lib_symbols', 'sheet_instances', 'embedded_fonts'}
INPUTS = {'snapshot.kicad_sch', 'request.json', 'proposed.kicad_sch'}
BLOCK_RECOVERY = ('Copperpath could not verify its installed indicator circuit. '
                  'Reopen your project with a complete Copperpath Editors installation.')
UNIT = 10000  # pinned eeschema internal units per millimetre
PLAN_KEYS = {'schema', 'operation', 'state', 'status', 'requires_editor_approval', 'selection',
             'min_mv', 'max_mv', 'max_ua', 'resistance_ohm', 'refs', 'nets', 'item_ids', 'ink_bounds'}


def require(ok, message):
    if not ok:
        raise native_action.SelectionRefusal(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def object_id(item):
    return fields._uuid(fields._single(item, 'uuid'))


def members(tree, *, inspect_junctions=False, electrical_read=False, pin_inspection=False):
    item_types = ITEMS | {'junction'} if inspect_junctions else ITEMS
    if electrical_read:
        item_types = item_types | {'rectangle'}
        if pin_inspection:
            item_types = item_types | {'no_connect'}
    fields._only(tree, METADATA | item_types)
    result = {}
    ids = {object_id(tree)}
    for item in (row for row in tree[1:] if row[0] in item_types):
        uid = object_id(item)
        if item[0] == 'junction':
            fields._only(item, {'uuid','at','diameter','color'})
            at = sexpr.one(item, 'at')
            require(uid != '00000000-0000-0000-0000-000000000000' and at is not None and len(at) == 3
                    and _dimension(fields._single(item, 'diameter')) == 0
                    and sexpr.one(item, 'color') == ['color','0','0','0','0'],
                    'This schematic inspection supports junctions with KiCad’s default diameter and color.')
            for coordinate in at[1:]:
                _dimension(coordinate)
        children = [uid, *(object_id(pin) for pin in sexpr.children(item, 'pin'))]
        require(not ids.intersection(children) and len(children) == len(set(children)),
                'A drawing object or symbol pin has an ambiguous identity.')
        ids.update(children)
        result[uid] = item
    libs = sexpr.one(tree, 'lib_symbols')
    require(libs is not None and all(x[0] == 'symbol' for x in libs[1:]),
            'The current symbols cannot be resolved from the sheet.')
    symbols = {fields._atom(row[1], 'cached symbol'): row for row in libs[1:]}
    require(len(symbols) == len(libs)-1, 'There are duplicate cached symbol names.')
    return result, symbols, [row for row in tree[1:] if row[0] in METADATA - {'lib_symbols'}]


def fresh_id(seed, original):
    data = bytearray(hashlib.sha256((seed + ':' + original).encode()).digest()[:16])
    data[6] = (data[6] & 15) | 128
    data[8] = (data[8] & 63) | 128
    return str(UUID(bytes=bytes(data)))


def _dimension(value):
    return sexpr.coordinate_units(value, UNIT)


def wire_points(wire):
    points = sexpr.children(sexpr.one(wire, 'pts'), 'xy')
    require(len(points)==2 and all(len(p)==3 for p in points), 'A wire lacks two complete endpoints.')
    return tuple(tuple(_dimension(v) for v in p[1:]) for p in points)


def _on_line(point, line):
    a, b = line
    return (b[0]-a[0])*(point[1]-a[1]) == (b[1]-a[1])*(point[0]-a[0])


def _on_span(point, line):
    return _on_line(point,line) and min(line)<=point<=max(line)


def _would_join(first, second):
    a, b = map(wire_points, (first,second))
    return (sexpr.one(first,'stroke') == sexpr.one(second,'stroke')
            and all(_on_line(end,a) for end in b) and max(min(a),min(b))<=min(max(a),max(b)))


def _stable_original_wires(items):
    wires=[]
    for row in items.values():
        if row[0] != 'wire': continue
        a,b = wire_points(row)
        require(a!=b, 'Native history cannot preserve a zero-length source wire.')
        require(not any(_would_join(previous,row) for previous in wires),
                'Native history cannot guarantee existing touching or overlapping collinear wire identities.')
        wires.append(row)


def reviewed_circuit(items, libraries):
    """Derive the same physical spans independently *before* assigning new IDs."""
    result={key:sexpr.clone(value) for key,value in items.items()}
    # These are the two orientations in the pinned block. Use the symbol's
    # actual embedded pins to keep a local-label join away from any terminal.
    pins=set()
    for part in (row for row in result.values() if row[0]=='symbol'):
        lib=libraries[fields._single(part,'lib_id')]
        at=sexpr.one(part,'at')
        x,y=map(_dimension,at[1:3])
        orientation=(at[3],fields._single(part,'mirror') if sexpr.one(part,'mirror') else None)
        require(orientation in (('0','y'),('90',None)), 'Unknown orientation in reviewed symbol.')
        for unit in sexpr.children(lib,'symbol'):
            for pin in sexpr.children(unit,'pin'):
                u,v=map(_dimension,sexpr.one(pin,'at')[1:3])
                dx,dy=(-u,-v) if orientation==('0','y') else (-v,-u)
                pins.add((x+dx,y+dy))
    require(len(pins)==6,'All six physical indicator terminals must be independently located.')
    joins=0
    while True:
        wires=sorted((uid for uid,row in result.items() if row[0]=='wire'))
        pair=next(((uid,other) for i,uid in enumerate(wires) for other in wires[i+1:]
                   if _would_join(result[uid],result[other])), None)
        if pair is None: break
        keep, remove = pair
        first, second = wire_points(result[keep]), wire_points(result[remove])
        common=set(first) & set(second)
        require(len(common)==1,'The reviewed indicator has overlapping or duplicate schematic wires.')
        joint=common.pop()
        labels=[row for row in result.values() if row[0]=='label'
                and tuple(map(_dimension,sexpr.one(row,'at')[1:3]))==joint]
        require(joint not in pins and len(labels)==1
                and not any(_on_span(joint,wire_points(result[uid])) for uid in wires if uid not in pair),
                'A wire join would cross an electrical branch or component terminal.')
        points=[*sexpr.children(sexpr.one(result[keep],'pts'),'xy'),
                *sexpr.children(sexpr.one(result[remove],'pts'),'xy')]
        points.sort(key=lambda p:tuple(map(_dimension,p[1:])))
        sexpr.one(result[keep],'pts')[1:]=[points[0],points[-1]]
        del result[remove]
        joins+=1
    require(joins==3 and len(result)==16,'The reviewed circuit must produce seven checked wire spans and sixteen added objects.')
    return result


def _expected_item(row, plan, seed, displacement, project, root):
    """Map every editable value from the pinned block, with no access to the candidate."""
    row = sexpr.clone(row)
    references = dict(zip(('J1', 'R1', 'D1'), plan['refs'], strict=True))
    if row[0] == 'symbol':
        by_name = {fields._atom(prop[1], 'property'): prop for prop in sexpr.children(row, 'property')}
        ref = fields._atom(by_name['Reference'][2], 'reference')
        new_ref = references[ref]
        by_name['Reference'][2] = json.dumps(new_ref)
        if ref == 'R1':
            by_name['Value'][2] = json.dumps({2700: '2.7k', 3300: '3.3k'}[plan['resistance_ohm']])
            by_name['Manufacturer Part Number'][2] = json.dumps(plan['resistor_mpn'])
        instance = sexpr.one(row, 'instances')
        instance[1:] = [['project', json.dumps(project, ensure_ascii=False),
                         ['path', '"/' + root + '"', ['reference', json.dumps(new_ref)], ['unit', '1']]]]
    elif row[0] == 'text' and row[1] == '"4.75–5.25 V DC"':
        def voltage(mv):
            return f'{mv//1000}.{mv%1000:03d}'.rstrip('0').rstrip('.')
        span = voltage(plan['min_mv'])
        if plan['min_mv'] != plan['max_mv']:
            span += '–' + voltage(plan['max_mv'])
        row[1] = json.dumps(span+' V DC', ensure_ascii=False)
    elif row[0] == 'label':
        row[1] = json.dumps(plan['nets'][('VIN+', 'LED_A', 'RETURN').index(fields._atom(row[1], 'label'))])
    for owner in [row, *sexpr.children(row, 'pin')]:
        uid = sexpr.one(owner, 'uuid')
        uid[1] = json.dumps(fresh_id(seed, fields._atom(uid[1], 'UUID')))
    stack = [row]
    while stack:
        node = stack.pop()
        if node[0] in {'at', 'xy'}:
            for axis, delta in enumerate(displacement, 1):
                iu = _dimension(node[axis]) + delta
                sign = '-' if iu < 0 else ''
                node[axis] = sign + (f'{abs(iu)//UNIT}.{abs(iu)%UNIT:04d}'.rstrip('0').rstrip('.'))
        stack.extend(child for child in node if isinstance(child, list))
    return row


def _normalized(row):
    """Account only for documented default fields emitted on reading a KiCad 10 symbol."""
    if not isinstance(row, list):
        return row
    result = []
    for child in row:
        if isinstance(child, list):
            if row[0] == 'symbol' and child in (['body_style', '1'], ['in_pos_files', 'yes']):
                continue
            if row[0] == 'property' and child in (['show_name', 'no'], ['do_not_autoplace', 'no']):
                continue
            if (row[0] == 'property' and child == ['effects', ['font', ['size', '1.27', '1.27']]]):
                continue  # KiCad omits exactly the default field effects.
        result.append(_normalized(child))
    if row[0] == 'symbol':
        atoms = [v for v in result if isinstance(v, str)]
        return atoms + sorted((v for v in result if isinstance(v, list)), key=sexpr.dump)
    return result


def verify_candidate(before, after, request, block, document):
    """Prove source preservation and exact three-part delta before launching any native worker."""
    require(sha(block) == indicator_block.REVIEWED_TEMPLATE, BLOCK_RECOVERY)
    require(isinstance(request, dict) and set(request) == {'schema', 'request', 'context'}
            and request['schema'] == 'copperpath.editor-request/1', 'The indicator request is incomplete.')
    context = request['context']
    require(isinstance(context, dict) and context.get('operation') == OPERATION
            and context.get('document') == str(document) and context.get('project') == document.stem
            and re.fullmatch(re.escape(str(document)) + r'@[1-9][0-9]{0,19}', str(context.get('instance')))
            and context.get('revision_sha256') == sha(before) and context.get('candidate_sha256') == sha(after),
            'The indicator belongs to an earlier sheet, candidate or editor.')
    instruction = request['request']
    require(type(instruction) is str and re.fullmatch(r'Indicator [1-9][0-9]{0,4} [1-9][0-9]{0,4} [1-9][0-9]{0,5}', instruction),
            'Use a reviewed supply range and current limit.')
    _, low, high, current = instruction.split()
    electrical = native_intent.indicator_values(int(low), int(high), int(current))
    plan = context['approved']
    require(type(plan) is dict and set(plan) == PLAN_KEYS and plan['schema'] == 'copperpath.editor-indicator/1'
            and plan['operation'] == OPERATION and plan['state'] == plan['status'] == 'proposed'
            and plan['requires_editor_approval'] is True and plan['selection'] == context['selection']
            and all(type(plan[k]) is int for k in ('min_mv', 'max_mv', 'max_ua', 'resistance_ohm'))
            and (plan['min_mv'], plan['max_mv'], plan['max_ua']) == (int(low), int(high), int(current))
            and plan['resistance_ohm'] == electrical['resistance_ohms'], 'The proposed resistor or limits do not match the reviewed brief.')
    source, candidate, template = [fields._tree(data, 'schematic', 'kicad_sch') for data in (before, after, block)]
    original, old_libs, old_header = members(source)
    target, new_libs, new_header = members(candidate)
    template_items, libraries, _ = members(template)
    reviewed = reviewed_circuit(template_items, libraries)
    _stable_original_wires(original)
    root = object_id(source)
    selected = context.get('selected_ids')
    require(isinstance(selected, list) and all(isinstance(x,str) for x in selected)
            and selected == sorted(set(selected)) and all(fields._uuid(x) == x for x in selected),
            'The editor selection is ambiguous.')
    signature = root + ('@' + sha(json.dumps(selected, separators=(',', ':')).encode()) if selected else '')
    require(root == context['sheet_uuid'] and signature == context['selection']
            and old_header == new_header and all(target.get(uid) == part for uid, part in original.items()),
            'The proposal changed existing sheet content, project metadata or selection.')
    require(context['source_item_count'] == len(original)
            and fields._single(source, 'version') == '20260306' and sexpr.one(source, 'embedded_fonts') == ['embedded_fonts', 'no'],
            'This operation requires one supported KiCad 10 root sheet.')
    used_libs = {fields._single(item, 'lib_id') for item in original.values() if item[0]=='symbol'}
    require(set(old_libs) == used_libs, 'An unused or aliased symbol definition has unqualified native Undo behavior.')
    require(all(name not in old_libs or item == old_libs[name] for name, item in libraries.items())
            and new_libs == {**old_libs, **libraries}, 'A cached symbol or its geometry does not match the reviewed component or original schematic.')
    existing_refs = {fields._properties(obj)['Reference'] for obj in original.values() if obj[0] == 'symbol'}
    labels = {fields._atom(obj[1], 'net label') for obj in original.values() if obj[0] in {'label', 'global_label'}}
    refs = []
    for prefix in ('J', 'R', 'D'):
        number = 1
        while prefix+str(number) in existing_refs: number += 1
        refs.append(prefix+str(number))
    names = []
    for base in ('VIN+', 'LED_A', 'RETURN'):
        name, index = base, 1
        while name in labels:
            index += 1
            name = f'{base}_{index}'
        names.append(name)
    require(refs == plan['refs'] and names == plan['nets'] and context['source_refs'] == sorted(existing_refs),
            'The proposed references or labels conflict with the current sheet.')
    bounds, usable, offset = plan['ink_bounds'], context['usable_bounds'], context['translation_iu']
    for values, length in ((bounds,4), (usable,4), (offset,2)):
        require(type(values) is list and len(values) == length and all(type(i) is int and abs(i) <= 4_000_000 for i in values),
                'The page, drawing bounds or placement displacement is invalid.')
    require(usable[0] <= bounds[0] < bounds[2] <= usable[2] and usable[1] <= bounds[1] < bounds[3] <= usable[3]
            and all(v%12700 == 0 for v in offset), 'The complete indicator must fit the usable page and connection grid.')
    occupied = context.get('occupied_bounds')
    require(isinstance(occupied, dict) and occupied.keys() == original.keys(),
            'The occupied drawing bounds do not cover every original sheet item.')
    for box in occupied.values():
        require(type(box) is list and len(box)==4 and all(type(v) is int and abs(v)<=20_000_000 for v in box)
                and box[0]<=box[2] and box[1]<=box[3], 'An original item has unsupported drawing bounds.')
        gap = 25400  # 2.54 mm around existing ink, in the same units as KiCad.
        require(bounds[2] < box[0]-gap or bounds[0] > box[2]+gap or bounds[3] < box[1]-gap or bounds[1] > box[3]+gap,
                'The indicator drawing would overlap existing content or its reserved separation.')
    seed = 'Copperpath schematic.indicator.insert/1:' + sha(before) + ':' + instruction
    expected = [_expected_item(item, {**plan, **electrical}, seed, offset, document.stem, root) for item in reviewed.values()]
    ids = {object_id(item) for item in expected}
    require(ids.isdisjoint(original) and set(target) - set(original) == ids and plan['item_ids'] == sorted(ids),
            'The additions contain a missing, reused or unexpected item identity.')
    for item in expected:
        # Include visible references/value fields and wire ends as an independent
        # lower bound. The editor additionally measures complete painted text and
        # symbol envelopes with KiCad's actual glyph and pin geometry.
        points = sexpr.children(item, 'at')
        if item[0] == 'wire':
            points += sexpr.children(sexpr.one(item,'pts'), 'xy')
        if item[0] == 'symbol':
            points += [sexpr.one(prop,'at') for prop in sexpr.children(item,'property')
                       if sexpr.one(prop,'hide') != ['hide','yes']]
        for point in points:
            x, y = map(_dimension, point[1:3])
            require(bounds[0]<=x<=bounds[2] and bounds[1]<=y<=bounds[3],
                    'A proposed wire, symbol or visible annotation lies outside the verified circuit bounds.')
        require(_normalized(item) == _normalized(target[object_id(item)]),
                'The proposed '+item[0]+' differs from the reviewed circuit geometry, field, pin or annotation.')
    return plan, electrical


def _sheet_components(sheet, source):
    tree = fields._tree(sheet, 'sheet', 'kicad_sch')
    root = object_id(tree)
    instances = [dict(file=source.name, ids=(), names=())]
    if sexpr.children(tree, 'symbol'):
        components, power = hierarchy._symbols({source.name: tree}, instances, {source.name: {'/' + root}}, root, source.stem)
        require(not power, 'Power-symbol semantics need a separate insertion check.')
    else:
        components = {}
    return root, instances, components


def native_observation(sheet, source, netlist, erc):
    root, instances, components = _sheet_components(sheet, source)
    export = fields._tree(netlist, 'native netlist', 'export')
    nets, terminals = hierarchy._netlist(export, components, instances, str(source), '10.0.8')
    report = reference.read_erc(source, erc, '/'+root)
    return {'terminals': len(terminals), 'graph': {net: sorted(pins) for net, pins in nets.items()}, 'erc': report}


RESISTOR_SELECTION = 'Select one annotated, two-pin Device:R resistor on the supported root sheet.'
RESISTOR_GRAPH = 'KiCad could not verify both resistor pins and their complete connections on this sheet.'
UNCONFIRMED_PIN = 'The netlist lists a resistor pin on its own, but the electrical rules did not confirm it as unconnected. Inspect that pin in KiCad.'
POWER_READ = 'Resistor inspection supports stock one-pin global GND and VDD symbols. This sheet contains another power-symbol form.'
POWER_LIBRARY_SHA256 = 'dfd086b4029e347d7a0041744b684ba8dda351ba8d8f7838cc0cbaeb06c87b54'


def _local_text(value, limit):
    return type(value) is str and bool(value) and value == value.strip() and value.isprintable() and len(value.encode()) <= limit


def _global_power_definitions(libraries, *, electrical_read=False):
    """Recognize only the electrical definitions shared by stock GND/VDD and their legacy caches."""
    approved = set()
    for key, definition in libraries.items():
        marker = sexpr.one(definition, 'power')
        if marker is None and not key.startswith('power:'):
            continue
        # Diagnostic reads may also describe direct global supply symbols. Never
        # infer the actual voltage or a source from the spelling on the drawing.
        direct = electrical_read and re.fullmatch(r'power:[A-Za-z0-9+_.-]{1,24}', key)
        require((direct or key in ('power:GND','power:VDD')) and marker in (['power'], ['power','global']), POWER_READ)
        name = key.split(':')[1]
        fields._only(definition, {'power','pin_numbers','pin_names','exclude_from_sim','in_bom','on_board',
                                  'in_pos_files','duplicate_pin_numbers_are_jumpers','property','symbol',
                                  'embedded_fonts'}, start=2)
        props = fields._properties(definition)
        flag = electrical_read and key == 'power:PWR_FLAG'
        require(props.get('Reference') == ('#FLG' if flag else '#PWR') and props.get('Value') == name and props.get('Footprint') == '', POWER_READ)
        units = sexpr.children(definition, 'symbol')
        for unit in units:
            allowed = (name+'_0_0', name+'_0_1') if flag else (name+'_0_1', name+'_1_1')
            require(fields._atom(unit[1], 'unit') in allowed, POWER_READ)
            fields._only(unit, {'polyline','pin'}, start=2)
        pins = [(fields._atom(unit[1], 'unit'), pin) for unit in units for pin in sexpr.children(unit, 'pin')]
        require(len(pins) == 1 and pins[0][0] == name+('_0_0' if flag else '_1_1'), POWER_READ)
        pin = pins[0][1]
        fields._only(pin, {'at','length','number','name'}, start=3)
        pin_name, pin_number = sexpr.one(pin, 'name'), sexpr.one(pin, 'number')
        require(pin[:3] == ['pin','power_out' if flag else 'power_in','line'] and fields._single(pin,'length') == '0'
                and sexpr.one(pin,'at') in (['at','0','0',rotation] for rotation in
                    (('90','270') if electrical_read else ('270' if name == 'GND' else '90',)))
                and pin_name and len(pin_name) >= 2 and fields._atom(pin_name[1],'pin name') in ('', '~')
                and pin_number and len(pin_number) >= 2 and fields._atom(pin_number[1],'pin') == '1', POWER_READ)
        fields._only(pin_name, {'effects'}, start=2)
        approved.add(key)
    return approved


def _power_labels(items, libraries, document, *, electrical_read):
    """Separate a display-name difference from physical part verification."""
    renamed = set()
    power = _global_power_definitions(libraries, electrical_read=electrical_read)
    project_names = set()
    for symbol in (item for item in items.values() if item[0] == 'symbol'):
        group = sexpr.one(symbol, 'instances')
        project = sexpr.one(group, 'project') if group else None
        require(project is not None and len(group) == 2 and len(project) == 3, RESISTOR_SELECTION)
        project_names.add(fields._atom(project[1], 'instance project'))
        lib_id = fields._single(symbol, 'lib_id')
        if lib_id in power:
            props = fields._properties(symbol)
            require(sexpr.one(symbol, 'lib_name') is None and fields._single(symbol,'unit') == '1'
                    and re.fullmatch((r'#FLG' if lib_id == 'power:PWR_FLAG' else r'#PWR') + r'[0-9]{1,6}',
                                     props.get('Reference',''))
                    and int(props['Reference'][4:]) > 0
                    and props.get('Footprint') == '', POWER_READ)
            name = lib_id.split(':')[1]
            if props.get('Value') != name:
                require(electrical_read and name != 'PWR_FLAG'
                        and re.fullmatch(r'[A-Za-z0-9+_.-]{1,48}', props.get('Value', '')), POWER_READ)
                renamed.add((name, props['Value']))
    require(project_names in ({document.stem}, {''}),
            'The placed symbols must identify the same saved project and root sheet.')
    return power, project_names, sorted(renamed)


def _flat_inspection_parts(closure, items, libraries, document, *, electrical_read=False):
    root = closure[3]
    power, project_names, renamed = _power_labels(items, libraries, document, electrical_read=electrical_read)
    require(not renamed, POWER_READ)
    # The native exporter indexes this root by UUID. A sole blank project name is
    # meaningful only with the exact root path, unit and placed reference on every symbol.
    parts, virtual = hierarchy._symbols(*closure[:4], project_names.pop(), inspected_global_power=power,
                                        electrical_read=electrical_read)
    for binding in virtual:
        require(binding['path'] == '/'+root and fields._single(items[binding['uuid']], 'lib_id') in power, POWER_READ)
    return parts, power


def _resistor_context(sheet, document, target, reference):
    try:
        require(type(sheet) is bytes and 0 < len(sheet) <= worker.SHEET_LIMIT and document.is_absolute() and '..' not in document.parts
                and document.suffix == '.kicad_sch' and re.fullmatch(r'R[1-9][0-9]{0,5}', reference), RESISTOR_SELECTION)
        closure = hierarchy._closure({document.name: sheet}, document.name, read_only_current_flat=True)
        tree = closure[0][document.name]
        require(fields._single(tree, 'version') == '20260306' and not sexpr.children(tree, 'sheet'), RESISTOR_SELECTION)
        sheets = sexpr.one(tree,'sheet_instances')
        if sheets is not None:
            path = sexpr.one(sheets,'path')
            require(len(sheets) == 2 and path and len(path) == 3 and fields._atom(path[1],'sheet') == '/'
                    and re.fullmatch('[1-9][0-9]{0,3}', fields._single(path,'page')), RESISTOR_SELECTION)
        items, libraries, _ = members(tree, inspect_junctions=True)
        parts, power = _flat_inspection_parts(closure, items, libraries, document)
        part = parts.get(reference)
        require(part and part['lib_id'] == 'Device:R' and not part['alias']
                and set(part['units']) == {1} and part['definition']['units'] == {1: {'1', '2'}}, RESISTOR_SELECTION)
        require(all(pin[1] == 'passive' for unit in sexpr.children(libraries['Device:R'], 'symbol')
                    for pin in sexpr.children(unit, 'pin')), RESISTOR_SELECTION)
        uid = part['units'][1]['uuid']
        placed = items[uid]
        properties = fields._properties(placed)
        signature = closure[3] + '@' + sha(json.dumps([uid], separators=(',', ':')).encode())
        require(placed[0] == 'symbol' and properties['Reference'] == reference and target == signature, RESISTOR_SELECTION)
        value = properties['Value']
        require(_local_text(value, 64), 'The selected resistor needs a short, readable Value field.')
        pin_ids = {fields._atom(row[1], 'placed pin'): object_id(row) for row in sexpr.children(placed, 'pin')}
        return value, parts, closure[1], power, pin_ids
    except native_action.SelectionRefusal:
        raise
    except (TypeError, KeyError, ValueError, AttributeError, RecursionError, IndexError):
        raise native_action.SelectionRefusal(RESISTOR_SELECTION) from None


def selected_resistor(sheet_bytes, document: Path, target: str, reference: str):
    """Return the selected placed symbol's Value field. Pin connectivity still requires KiCad."""
    return _resistor_context(sheet_bytes, document, target, reference)[0]


def reading_locations(tree, document, terminals):
    """Match checked root-sheet endpoints to visible, unambiguous symbol pins."""
    from . import fabrication
    try:
        if not 1 <= len(terminals) <= native_intent.RESISTOR_PEER_CHOICE_LIMIT or len(set(terminals)) != len(terminals):
            return []
        if sexpr.children(tree, 'sheet') or sexpr.children(tree, 'variant'):
            return []
        counts = fabrication._uuid_counts(tree)
        path = '/' + fabrication._owned_uuid(tree, counts)
        placed = {}
        for sym in sexpr.children(tree, 'symbol'):
            ref = fields._properties(sym)['Reference']
            placed.setdefault(ref.casefold(), []).append(sym)
        libraries = {}
        for lib in sexpr.children(sexpr.one(tree,'lib_symbols'), 'symbol'):
            libraries.setdefault(fields._atom(lib[1],'symbol library'), []).append(lib)
        result = []
        for ref, number in terminals:
            if not re.fullmatch('[A-Za-z0-9_+-]{1,32}',ref) or not re.fullmatch('[A-Za-z0-9_+-]{1,16}',number):
                return []
            symbol, = placed[ref.casefold()]
            if (fields._properties(symbol)['Reference'] != ref or sexpr.one(symbol, 'lib_name')
                    or fields._single(symbol,'unit') != '1' or sexpr.one(symbol,'body_style') not in (None,['body_style','1'])):
                return []
            rows, _ = hierarchy._read_symbol_paths(symbol, document.stem, path)
            if rows[path] != dict(reference=ref, unit='1'):
                return []
            lib, = libraries[fields._single(symbol,'lib_id')]
            definition = hierarchy._definition(lib, drawing_only=True)
            if definition['power'] or set(definition['units']) != {1} or number not in definition['units'][1]:
                return []
            pin, = [p for p in sexpr.children(symbol,'pin') if fields._atom(p[1],'pin') == number]
            drawing, = [p for unit in sexpr.children(lib,'symbol') for p in sexpr.children(unit,'pin')
                        if fields._atom(sexpr.one(p,'number')[1],'number') == number]
            if (sexpr.one(pin,'alternate') or sexpr.one(drawing,'hide') not in (None,['hide','no'])
                    or 'hide' in drawing):
                return []
            result.append(dict(reference=ref, number=number, symbol_uuid=fabrication._owned_uuid(symbol,counts),
                               pin_uuid=fabrication._owned_uuid(pin,counts)))
        return result
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        return []  # Never replace findings with a navigation error.


def resistor_peer_locations(tree, document, terminals):
    """Resolve every requested terminal in one census of the verified flat sheet, or omit navigation."""
    try:
        if not 1 <= len(terminals) <= native_intent.RESISTOR_PEER_CHOICE_LIMIT:
            return []
        wanted = {}
        for source_pin, reference, number in terminals:
            pins = wanted.setdefault(reference, set())
            if source_pin not in ('1', '2') or number in pins:
                return []
            pins.add(number)
        items, libraries, _ = members(tree, inspect_junctions=True)
        root = '/' + object_id(tree)
        matches = {}
        for symbol_uuid, placed in items.items():
            if placed[0] != 'symbol':
                continue
            reference = fields._properties(placed).get('Reference')
            if reference not in wanted:
                continue
            project = fields._atom(sexpr.one(sexpr.one(placed, 'instances'), 'project')[1], 'project')
            unit = fields._single(placed, 'unit')
            if (project not in ('', document.stem) or hierarchy._instance_paths(placed, project, ('reference', 'unit'))
                    != {root: {'reference': reference, 'unit': unit}}):
                return []
            key = fields._single(placed, 'lib_name' if sexpr.one(placed, 'lib_name') is not None else 'lib_id')
            definition = hierarchy._definition(libraries[key])
            if definition['power']:
                continue
            placed_pins = sexpr.children(placed, 'pin')
            pin_ids = {fields._atom(p[1], 'placed pin'): object_id(p) for p in placed_pins}
            if len(pin_ids) != len(placed_pins):
                return []
            for number in wanted[reference] & definition['units'][int(unit)]:
                located = (symbol_uuid, pin_ids[number])
                if (reference, number) in matches or '00000000-0000-0000-0000-000000000000' in located:
                    return []
                matches[reference, number] = located
        result = []
        for source_pin, reference, number in sorted(terminals):
            symbol_uuid, pin_uuid = matches[reference, number]
            result.append(dict(reference=reference, number=number, source_pin=source_pin,
                               symbol_uuid=symbol_uuid, pin_uuid=pin_uuid))
        return result
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return []


def _unconnected_findings(raw, source, sheet_uuid, pin_ids, singletons):
    def excerpt(value):
        text = ''.join(c if c.isprintable() else ascii(c)[1:-1] for c in value[:128]).strip()
        raw_text = text.encode()
        if len(value) > 128 or len(raw_text) > 128:
            return raw_text[:124].decode('utf-8', 'ignore') + '…'
        return text or 'No description'

    report = reference.read_erc(source, raw, '/' + sheet_uuid)
    worker._complete_erc(report)
    require(all(row['key'] != 'pin_not_connected' for row in report['ignored_checks']), UNCONFIRMED_PIN)
    confirmed = set()
    selected_ids = set(pin_ids.values())
    counts = dict(error=0, warning=0, exclusion=0, ignored=len(report['ignored_checks']))
    examples = {'error': [], 'warning': [], 'exclusion': []}
    for finding in report['sheets'][0]['violations']:
        severity = 'exclusion' if finding.get('excluded') else finding['severity']
        counts[severity] += 1
        if len(examples[severity]) < native_intent.RESISTOR_FINDING_LIMIT:
            items = finding['items']
            examples[severity].append(dict(severity=severity, description=excerpt(finding['description']),
                                           item=excerpt(items[0]['description']) if items else None, item_count=len(items)))
        if finding['type'] != 'pin_not_connected':
            continue
        affected = {item['uuid'] for item in finding['items']} & selected_ids
        if affected:
            require(len(finding['items']) == 1 and severity in ('error', 'warning')
                    and confirmed.isdisjoint(affected), UNCONFIRMED_PIN)
            confirmed.update(affected)
    require(confirmed == {pin_ids[number] for number in singletons}, UNCONFIRMED_PIN)
    counts['examples'] = [row for group in examples.values() for row in group][:native_intent.RESISTOR_FINDING_LIMIT]
    return counts


def _resistor_readback(netlist, source, reference, value, parts, instances, *, pin_ids=None, sheet_uuid=None, read_erc=None):
    try:
        tree = fields._tree(netlist, 'source netlist', 'export')
        nets, _ = hierarchy._netlist(tree, parts, instances, str(source), '10.0.8')
        components = sexpr.children(sexpr.one(tree, 'components'), 'comp')
        selected, = (row for row in components if fields._single(row, 'ref') == reference)
        require(fields._single(selected, 'value') == value,
                'The selected symbol and the KiCad netlist give different values. Refresh the sheet before inspecting it.')
        pin_nets = {pin: (net, peers) for net, peers in nets.items() for ref, pin in peers if ref == reference}
        require(set(pin_nets) == {'1', '2'}, RESISTOR_GRAPH)
        require(pin_nets['1'][0] != pin_nets['2'][0], 'Both resistor pins are on one net. Inspect that connection in KiCad.')
        pins = []
        singletons = []
        for number in ('1', '2'):
            net, terminals = pin_nets[number]
            pin = (reference, number)
            peers = sorted(terminals - {pin})
            require(_local_text(net, 128) and len(peers) <= 16 and all(
                ref != reference and len(ref) <= 32 and re.fullmatch('[A-Za-z]+[1-9][0-9]*', ref)
                and re.fullmatch(r'[A-Za-z0-9_+.\-]{1,16}', peer_pin) for ref, peer_pin in peers),
                'Each resistor pin needs a separate net with at most sixteen identifiable physical peer terminals.')
            row = dict(number=number, net=net, peers=[dict(reference=ref, pin=p) for ref, p in peers])
            if not peers:
                entry, = (n for n in sexpr.children(sexpr.one(tree, 'nets'), 'net') if fields._single(n, 'name') == net)
                node, = sexpr.children(entry, 'node')
                require(sexpr.one(node, 'pintype') is not None and fields._single(node, 'pintype') == 'passive'
                        and pin_ids and number in pin_ids and read_erc is not None, UNCONFIRMED_PIN)
                singletons.append(number)
                row['erc_finding'] = 'pin_not_connected'
            pins.append(row)
        result = dict(reference=reference, value=value, pins=pins)
        if singletons:
            result['sheet_erc'] = _unconnected_findings(read_erc(), source, sheet_uuid, pin_ids, singletons)
        return result
    except native_action.SelectionRefusal:
        raise
    except (TypeError, KeyError, ValueError, AttributeError, RecursionError, IndexError):
        raise native_action.SelectionRefusal(RESISTOR_GRAPH) from None


READING_CHANGED = 'The proof for the earlier resistor reading is missing or changed. Choose Resistor details to read the selected part again.'


def _inspection_power_pins(cli, power):
    if not power:
        return {}
    _, sources = pcb_label_validation.shipped_library_files(cli.parents[1]/'SharedSupport', 'sym-lib-table', power)
    require(set(sources) == {'symbols/power.kicad_sym'}, POWER_READ)
    return {sources['symbols/power.kicad_sym']: (512*1024, POWER_LIBRARY_SHA256)}


def _check_resistor_source(job, files, document, captured, current, stock_pins):
    from .installed_worker import schematic_files
    require(not os.path.lexists(job/'cancel') and current() is not False, 'The resistor inspection stopped.')
    actual = schematic_files(document)
    view = document.with_suffix('.kicad_prl').name
    if view not in files:
        actual.pop(view, None)
    require(actual == files and provenance.read_bytes(job/'snapshot.kicad_sch', worker.SHEET_LIMIT) == captured,
            'The source project or captured sheet changed. Inspect the current resistor again.')
    require(all(provenance.file_digest(p, limit)[0] == expected for p,(limit,expected) in stock_pins.items()),
            'The stock KiCad power-symbol library changed. Reopen a verified installation before inspecting this sheet.')


def _resistor_source_digest(job, files, document, captured, target, reference):
    return native_intent._digest([str(job), str(document), target, reference, sha(captured),
                                  {name: sha(raw) for name, raw in files.items()}])


def _resistor_proof_pins(proof, job, files, document, captured, target, reference, cli, power_pins):
    work = job/'native'
    source = work/'source'
    worker.private_dir(work)
    worker.private_dir(source)
    worker.private_dir(work/'config'/'10.0')
    tools = worker.tool_file_pins(cli)
    tables = pcb_label_validation.TABLES
    require(type(proof) is dict and set(proof) == {'schema', 'source_sha256', 'tool_sha256', 'shipped_tables_sha256',
                                                  'power_sha256', 'artifacts_sha256'}
            and proof['schema'] == 'copperpath.schematic.resistor-reading/1'
            and proof['source_sha256'] == _resistor_source_digest(job, files, document, captured, target, reference)
            and proof['tool_sha256'] == {p.name: expected for p, expected in tools.items()}
            and proof['shipped_tables_sha256'] == tables
            and proof['power_sha256'] == (POWER_LIBRARY_SHA256 if power_pins else None), READING_CHANGED)
    artifacts = proof['artifacts_sha256']
    require(type(artifacts) is dict and not os.path.lexists(work/'candidate'), READING_CHANGED)
    limits = {'source-netlist.net': worker.OUTPUT_LIMIT, 'source-netlist.log': 64*1024,
              'source-netlist-process.json': worker.OUTPUT_LIMIT, 'config/10.0/kicad_common.json': 128*1024}
    erc_limits = {'source-erc.json': worker.OUTPUT_LIMIT, 'source-erc.log': 64*1024,
                  'source-erc-process.json': worker.OUTPUT_LIMIT}
    if 'source-erc.json' in artifacts:
        limits.update(erc_limits)
    else:
        require(not any(os.path.lexists(work/name) for name in erc_limits), READING_CHANGED)
    require(set(artifacts) == set(limits) and all(type(h) is str and re.fullmatch('[0-9a-f]{64}', h)
                                                   for h in artifacts.values()), READING_CHANGED)
    pins = {work/name: (limit, artifacts[name]) for name, limit in limits.items()}
    pins.update({p: (128*1024**2, h) for p, h in tools.items()})
    pins.update(power_pins)
    for folder in (work/'config'/'10.0', cli.parents[1]/'SharedSupport'/'template'):
        pins.update({folder/name: (128*1024, h) for name, h in tables.items()})
    staged = {**files, document.name: captured}
    require(set(os.listdir(source)) == set(staged), READING_CHANGED)
    pins.update({source/name: (worker.SHEET_LIMIT, sha(raw)) for name, raw in staged.items()})
    pins[job/'snapshot.kicad_sch'] = (worker.SHEET_LIMIT, sha(captured))
    return pins


def _check_resistor_pins(job, pins):
    require(all(provenance.file_digest(path, limit)[0] == expected for path, (limit, expected) in pins.items()),
            READING_CHANGED)
    require(not os.path.lexists(job/'cancel'), 'The resistor inspection stopped.')


def inspect_resistor(job, files, document, captured, target, reference, *, cli, current, evidence_pins=None, reuse_proof=None):
    """Check the source netlist and corroborate solitary pins by placed pin UUID in stock ERC."""
    require(reuse_proof is None or type(reuse_proof) is dict and not reuse_proof, READING_CHANGED)
    job, document, cli = map(provenance.canonical, (job, document, cli))
    worker.private_dir(job)
    value, parts, instances, power, pin_ids = _resistor_context(captured, document, target, reference)
    stock_pins = _inspection_power_pins(cli, power)

    def fresh():
        _check_resistor_source(job, files, document, captured, current, stock_pins)
    fresh()
    try:
        tools = worker.signed_tools(cli)
    except (ValueError, OSError, subprocess.SubprocessError):
        raise native_action.SelectionRefusal(worker.REFUSALS['tools']) from None

    def read(source, raw, read_erc):
        return _resistor_readback(raw, source, reference, value, parts, instances, pin_ids=pin_ids,
                                  sheet_uuid=target.split('@', 1)[0], read_erc=read_erc)

    artifacts = {} if reuse_proof is not None else None
    checked = worker._native(job/'native', files, captured, None, fresh, cli=cli, installed_profile=True,
                             sheet_name=document.name, read_source_netlist=read, allow_source_erc=True,
                             source_artifacts=artifacts)['source']
    if reuse_proof is not None:
        proof = dict(schema='copperpath.schematic.resistor-reading/1', artifacts_sha256=artifacts, tool_sha256=tools,
                     shipped_tables_sha256=checked['shipped_tables_sha256'], power_sha256=POWER_LIBRARY_SHA256 if power else None,
                     source_sha256=_resistor_source_digest(job, files, document, captured, target, reference))
        fresh()
        pins = _resistor_proof_pins(proof, job, files, document, captured, target, reference, cli, stock_pins)
        _check_resistor_pins(job, pins)
    else:
        pins = {job/'native/source-netlist.net': (worker.OUTPUT_LIMIT, checked['sha256']['netlist'])}
        if 'sheet_erc' in checked['observation']:
            pins[job/'native/source-erc.json'] = (worker.OUTPUT_LIMIT, checked['sha256']['erc'])
        require(worker.tool_identity(cli) == tools and all(
            provenance.file_digest(report, limit)[0] == expected for report, (limit, expected) in pins.items()),
            'The KiCad checker or source report changed. Inspect the resistor again.')
        pins.update(stock_pins)
        fresh()
    if evidence_pins is not None:
        evidence_pins.update(pins)
    if reuse_proof is not None:
        reuse_proof.update(proof)
    return checked['observation']


def replay_resistor(job, files, document, captured, target, reference, *, cli, current, evidence_pins, reuse_proof):
    """Reconstruct a current read from its authenticated original job, without launching KiCad."""
    from .assistant_job import pinned_bytes
    try:
        job, document, cli = map(provenance.canonical, (job, document, cli))
        worker.private_dir(job)
        value, parts, instances, power, pin_ids = _resistor_context(captured, document, target, reference)
        stock = _inspection_power_pins(cli, power)
        _check_resistor_source(job, files, document, captured, current, stock)
        pins = _resistor_proof_pins(reuse_proof, job, files, document, captured, target, reference, cli, stock)
        work = job/'native'

        def report(name):
            path = work/name
            require(path in pins, READING_CHANGED)
            limit, expected = pins[path]
            return pinned_bytes(path, limit, expected, pins, READING_CHANGED)

        result = _resistor_readback(report('source-netlist.net'), work/'source'/document.name, reference, value,
                                    parts, instances, pin_ids=pin_ids, sheet_uuid=target.split('@', 1)[0],
                                    read_erc=lambda: report('source-erc.json'))
        require(('sheet_erc' in result) == (work/'source-erc.json' in pins), READING_CHANGED)
        _check_resistor_source(job, files, document, captured, current, stock)
        _check_resistor_pins(job, pins)
        evidence_pins.update(pins)
        return result
    except native_action.SelectionRefusal:
        raise
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError):
        raise native_action.SelectionRefusal(READING_CHANGED) from None


def existing_library_review(support, board_parts, schematic_parts, *, library_pins=None):
    """Identify the original parts that a subsequent PCB library check cannot resolve."""
    issues = []
    symbols = {ref:part['lib_id'] for ref,part in schematic_parts.items()}
    for kind,table,parts in (('footprint','fp-lib-table',board_parts),('symbol','sym-lib-table',symbols)):
        raw, resolve = pcb_label_validation.shipped_library_resolver(support,table,symbol_pins=library_pins)
        if library_pins is not None:
            library_pins['template/'+table] = sha(raw)
        groups = {}
        for ref,key in parts.items():
            groups.setdefault(key,[]).append(ref)
        for key,refs in sorted(groups.items()):
            try:
                name, path = resolve(key)
                if kind == 'footprint' and library_pins is not None and name not in library_pins:
                    library_pins[name] = provenance.file_digest(path, pcb_label_validation.LIBRARY_LIMIT)[0]
            except ValueError:
                issues.append(dict(kind=kind, part=key, references=sorted(refs)))
    different = {ref:dict(pcb=key,schematic=schematic_parts[ref]['footprint'])
                 for ref,key in board_parts.items() if key != schematic_parts[ref]['footprint']}
    return dict(unresolved=issues, different_assignments=different)


def handoff_library_pins(support, handoff):
    return {support/name: (128*1024 if name.startswith('template/') else pcb_label_validation.LIBRARY_LIMIT, pin)
            for name, pin in handoff['library_files_sha256'].items()}


def handoff_libraries_current(support, handoff):
    try:
        return all(provenance.file_digest(path, limit)[0] == pin
                   for path, (limit, pin) in handoff_library_pins(support, handoff).items())
    except (ValueError, OSError):
        return False


def first_board_issue(document, files):
    """Check the inspection copy. The native pane separately authenticates its external source."""
    return _board_issue(document, files, paired=False)


def _board_issue(document, files, *, paired):
    try:
        settings = json.loads(files[document.with_suffix('.kicad_pro').name], object_pairs_hook=provenance._strict_object)
    except (ValueError, KeyError):
        return 'The project’s PCB information could not be read. Review the saved project in KiCad.'
    if type(settings) is not dict or settings.get('boards', []) != []:
        return 'This project has conflicting PCB information. Review its saved board in KiCad.'
    for board in (document.with_suffix('.kicad_pcb'), document.with_suffix('.brd')):
        for entry in (board, board.with_name('~' + board.name + '.lck')):
            try:
                if paired and entry == document.with_suffix('.kicad_pcb'):
                    from .installed_worker import MAX_INPUT
                    if provenance.read_bytes(entry, MAX_INPUT) != files.get(entry.name):
                        return 'The saved PCB changed. Check both files again.'
                    continue
                entry.lstat()
            except FileNotFoundError:
                if paired and entry == document.with_suffix('.kicad_pcb'):
                    return 'Reopen this schematic with the original saved layout.'
                continue
            except OSError:
                return 'The PCB or its editor lock could not be checked. Review the saved project in KiCad.'
            return 'A PCB or its editor lock is present. Review the current board in KiCad.'
    return None


def pcb_handoff(support, plan, native, netlist, original, document, board):
    """Read the six actual library pads and distinguish the existing PCB from pending transfer."""
    previous = native['source']['observation']
    proposed = native['candidate']['observation']
    require(sha(netlist) == native['candidate']['sha256']['netlist'],
            'The schematic netlist changed. Request a fresh check before board transfer.')
    export = fields._tree(netlist, 'native netlist', 'export')
    components = sexpr.children(sexpr.one(export, 'components'), 'comp')
    assignments = {fields._single(part, 'ref'): fields._single(part, 'footprint') for part in components}
    footprints = {ref: assignments.get(ref) for ref in plan['refs']}
    expected = [indicator_block.PARTS[role][1] for role in ('J1', 'R1', 'D1')]
    require(list(footprints.values()) == expected, 'An indicator footprint assignment differs from the reviewed circuit.')
    table, modules = pcb_label_validation.shipped_library_files(support, 'fp-lib-table', footprints.values())
    require(sha(table) == native['candidate']['shipped_tables_sha256']['fp-lib-table'],
            'The footprint table differs from the one used for the native netlist.')
    files = {'template/fp-lib-table': sha(table)}
    parts = {}
    for ref, assignment in footprints.items():
        library, name = assignment.split(':')
        relative = f'footprints/{library}.pretty/{name}.kicad_mod'
        raw = provenance.read_bytes(modules[relative], 128*1024)
        footprint = fields._tree(raw, 'KiCad footprint', 'footprint')
        require(len(footprint) > 1 and fields._atom(footprint[1], 'footprint name') == name,
                f'{ref} resolves to a different footprint in the installed library.')
        nets = {pin: net for net, terminals in proposed['graph'].items() for item, pin in terminals if item == ref}
        pads = []
        for pad in sexpr.children(footprint, 'pad'):
            layers = sexpr.one(pad, 'layers', [])
            require(len(pad) >= 4 and pad[2] in ('smd', 'thru_hole')
                    and any(sexpr.unquote(layer) in ('*.Cu', 'F.Cu', 'B.Cu') for layer in layers[1:]),
                    f'{ref} has a pad outside the checked copper-pad types.')
            pads.append(fields._atom(pad[1], 'pad number'))
        require(sorted(pads) == sorted(nets) == ['1', '2'],
                f'{ref} needs exactly one copper pad for each connected pin, 1 and 2.')
        parts[ref] = {'footprint': assignment, 'pad_nets': nets}
        files[relative] = sha(raw)
    missing_sheet_fields = {}
    unqualified_footprints = []
    library_review = None
    if board is None:
        state = 'no_board'
        guidance = ('After saving the project copy, open its .kicad_pro in KiCad Manager. Open PCB Editor '
                    'and choose Tools > Update PCB from Schematic. Review the three footprint additions. '
                    'Set the outline and component positions before routing.')
    else:
        _, _, originals = _sheet_components(original, document)
        tree = fields._tree(board, 'existing PCB', 'kicad_pcb')
        board_nets, _, extra_pads = hierarchy._board(tree, originals)
        source_nets = {net: {tuple(pin) for pin in pins} for net, pins in previous['graph'].items()}
        require(not extra_pads and board_nets == source_nets
                and originals.keys().isdisjoint(footprints),
                'The existing PCB pad assignments differ from the source schematic. Reconcile the board before transfer.')
        state = 'pending_transfer'
        guidance = 'The existing PCB keeps its original pads. These three footprints still need to be transferred and placed.'
        board_parts = {}
        for item in sexpr.children(tree, 'footprint'):
            ref = fields._properties(item)['Reference']
            board_parts[ref] = fields._atom(item[1], 'PCB footprint')
            missing = [name for name in ('sheetname', 'sheetfile')
                       if sexpr.one(item, name) is None or not fields._single(item, name)]
            if missing:
                missing_sheet_fields[ref] = missing
            if ':' not in assignments[ref]:
                unqualified_footprints.append(ref)
        if missing_sheet_fields:
            guidance += ('\nReview changes to existing parts in KiCad’s update preview. Sheet information is '
                         'missing on ' + ', '.join(sorted(missing_sheet_fields)) + '.')
        library_review = existing_library_review(support,board_parts,originals,library_pins=files)
        if library_review['unresolved']:
            guidance += ('\nKeep the checked schematic. For a PCB update in KiCad, verify the existing parts against '
                         'their original libraries. Copperpath’s PCB check requires the shipped KiCad libraries.')
            for issue in library_review['unresolved']:
                reason = 'library name missing' if ':' not in issue['part'] else 'unavailable in the shipped libraries'
                if issue['kind'] == 'symbol' and f"symbols/{issue['part'].split(':', 1)[0]}.kicad_sym" in files:
                    reason = 'symbol could not be resolved in its installed library'
                guidance += f"\n{', '.join(issue['references'])} · {issue['kind']} {issue['part']} · {reason}."
        for ref,part in library_review['different_assignments'].items():
            guidance += f"\n{ref} uses {part['pcb']} on the PCB and {part['schematic']} in the schematic. Review which footprint to retain."
    return dict(status=state, guidance=guidance, parts=parts, library_files_sha256=files,
                existing_missing_sheet_fields=missing_sheet_fields,
                existing_unqualified_footprints=sorted(unqualified_footprints), existing_library_review=library_review)


def verify_native(before, after, plan):
    """Check terminal assignments and ERC, then describe the verified input connection."""
    p, a, g = ('/'+net for net in plan['nets'])
    j, r, d = plan['refs']
    added = {p: sorted([(j,'1'),(r,'1')]), a: sorted([(r,'2'),(d,'2')]), g: sorted([(j,'2'),(d,'1')])}
    require(added.keys().isdisjoint(before['graph']) and after['graph'] == {**before['graph'], **added}
            and after['terminals'] == before['terminals']+6,
            'KiCad did not reproduce every original net and the six required indicator pin connections. Check LED polarity and net labels.')
    require(before['erc'] == after['erc'], 'The indicator changes the electrical-rule findings. The complete reports are retained.')
    findings = worker._findings(after)  # Active errors block insertion; inherited warnings stay visible.
    power = f'New power connector {j} has pin 1 on {p} (positive) and pin 2 on {g} (return).'
    if before['graph']:
        power += ' Both nets are separate from the original sheet nets.'
    return {**findings, 'summary': f'{power}\n{findings["summary"]}'}


def _read_installed_block(path):
    path = Path(path)
    require(path == Path(__file__).resolve().parents[2]/indicator_block.TEMPLATE_MEMBER, BLOCK_RECOVERY)
    try:
        return provenance.read_bytes(path, 32*1024)
    except (OSError, ValueError) as error:
        raise native_action.SelectionRefusal(BLOCK_RECOVERY) from error


def _sheet_job(job, document, expected):
    job, document = map(provenance.canonical, (job, document))
    for path in (job, job.parent, job.parents[1]):
        worker.private_dir(path)
    require(job.parent.name == 'native-jobs' and re.fullmatch(r'[a-f0-9]{32}', job.name)
            and document.parent == job.parents[1]/'inspection',
            'Reopen the intended schematic in Copperpath Editors before checking the change.')
    require(set(os.listdir(job)) == expected, 'Start a fresh check from the active sheet.')
    return job, document


def _sheet_inputs(job, document, config):
    from experiments.native_editor_v1.installed_worker import schematic_files

    def source_files():
        files = schematic_files(document)
        prl = document.with_suffix('.kicad_prl').name
        if prl in files and prl not in config['saved_sha256']:
            require(isinstance(json.loads(files.pop(prl)), dict), 'The local view preferences are unreadable.')
        return files
    files = source_files()
    pins = {name: sha(raw) for name, raw in files.items()}
    require(pins == config['saved_sha256'], 'The protected schematic project changed. Reopen it before reviewing changes.')
    board = files.get(document.with_suffix('.kicad_pcb').name)
    request_raw = provenance.read_bytes(job/'request.json', 32*1024)
    request = json.loads(request_raw, object_pairs_hook=provenance._strict_object)
    before = provenance.read_bytes(job/'snapshot.kicad_sch', worker.SHEET_LIMIT)
    return source_files, files, pins, board, request_raw, request, before


def check_indicator(job, config, document, cli, lane, block_path):
    job, document = _sheet_job(job, document, INPUTS)
    block = _read_installed_block(block_path)
    source_files, files, pins, board, request_raw, request, before = _sheet_inputs(job, document, config)
    board_issue = first_board_issue(document, files) if board is None else None
    candidate = provenance.read_bytes(job/'proposed.kicad_sch', worker.SHEET_LIMIT)
    plan, electrical = verify_candidate(before, candidate, request, block, document)
    require(request['context']['saved_sha256'] == pins, 'The checked project sidecars have changed.')
    def current():
        require(not os.path.lexists(job/'cancel'), 'The indicator check was cancelled.')
        require(source_files() == files and provenance.read_bytes(job/'snapshot.kicad_sch', worker.SHEET_LIMIT) == before
                and provenance.read_bytes(job/'proposed.kicad_sch', worker.SHEET_LIMIT) == candidate
                and provenance.read_bytes(job/'request.json', 32*1024) == request_raw,
                'The current project, intent or proposed geometry changed.')
        require(_read_installed_block(block_path) == block, BLOCK_RECOVERY)
    with resources.review_lane(job, lane, lambda: resources.measure(job.parents[1])):
        current()
        tools = worker.signed_tools(cli)
        findings = {}
        def checked_findings(old, new):
            findings.update(verify_native(old, new, plan))
        native = worker._native(job/'native', files, before, candidate, current, cli=cli, installed_profile=True,
                                sheet_name=document.name, observe=native_observation, verify_pair=checked_findings)
        try:
            if board_issue:
                raise native_action.SelectionRefusal(board_issue)
            netlist = provenance.read_bytes(job/'native/candidate-netlist.net', worker.OUTPUT_LIMIT)
            handoff = pcb_handoff(cli.parents[1]/'SharedSupport', plan, native, netlist,
                                  before, document, board)
        except (OSError, ValueError) as exc:
            # A schematic insertion is independently qualified. An incomplete physical
            # comparison cannot provide approval or readiness for a board operation.
            reason = str(exc) if isinstance(exc, native_action.SelectionRefusal) else (
                'Check the installed footprint libraries and reconcile the original PCB with the schematic.')
            handoff = dict(status='unverified', guidance=reason)
        if handoff['status'] == 'unverified':
            board_summary = board_issue or 'PCB footprint check incomplete.'
            board_details = handoff['guidance']
        else:
            board_summary = 'All six pins match footprint pads.'
            if handoff['status'] == 'no_board':
                board_summary += ' This project has no PCB yet. Choose the board outline and connector position before placement.'
            elif handoff['existing_library_review']['unresolved']:
                affected = {ref for item in handoff['existing_library_review']['unresolved'] for ref in item['references']}
                noun = 'part' if len(affected) == 1 else 'parts'
                board_summary += f' PCB transfer is held. Check the original libraries for {len(affected)} existing {noun}.'
            elif handoff['existing_library_review']['different_assignments']:
                board_summary += ' PCB transfer needs review. Existing footprint assignments differ between the PCB and schematic.'
            elif handoff['existing_missing_sheet_fields'] or handoff['existing_unqualified_footprints']:
                board_summary += ' Review the existing parts before updating the PCB.'
            board_details = '\n'.join(
                f"{ref} · {part['footprint']} · pad 1 {part['pad_nets']['1']} · pad 2 {part['pad_nets']['2']}"
                for ref, part in handoff['parts'].items()) + '\n' + handoff['guidance']
        connector, resistor, led = plan['refs']
        calculation = native_intent.indicator_current_summary(plan, electrical, reference=resistor)
        summary = f'{calculation}\n{findings["summary"]}.\n'
        details = (f'The verified path runs from {connector} pin 1 through {resistor} to {led} anode pin 2. '
                   f'{led} cathode pin 1 returns to {connector} pin 2. '
                   'KiCad verified the six terminal assignments.\n'
                   f'{calculation}\n'
                   f'The upper bound uses {plan["max_mv"]/1000:g} V, zero LED forward drop '
                   'and minimum initial resistance. Brightness, connector fit and performance '
                   'over temperature or ageing need engineering review.\n\n')
        result = dict(schema=1, status='checked', request=request, before=before.decode(), candidate=candidate.decode(),
                      request_sha256=sha(request_raw), snapshot_sha256=sha(before), checked_before_sha256=sha(before),
                      checked_candidate_sha256=sha(candidate), plan={**plan, **electrical}, action=plan,
                      native=native)

        def write_result(out, physical, short, full):
            reviewed = dict(findings, summary=summary + short, details=details + full + '\n\n' + findings['details'])
            payload = worker._json(dict(result, findings=reviewed, pcb_handoff=physical,
                                        tool_sha256=tools, saved_inputs_sha256=pins))
            require(len(payload) <= worker.OUTPUT_LIMIT, 'This result exceeds the native review limit.')
            out.seek(0)
            out.write(payload)
            out.truncate()
            out.flush()
            return payload

        with tempfile.NamedTemporaryFile(dir=job, prefix='pending-result-') as out:
            payload = write_result(out, handoff, board_summary, board_details)
            require(worker.tool_identity(cli) == tools, 'The native checker changed during the indicator review.')
            issue = None
            if handoff['status'] != 'unverified' and not handoff_libraries_current(cli.parents[1]/'SharedSupport', handoff):
                issue = 'The PCB library evidence changed. Keep the checked schematic and run a fresh preview before transfer.'
            if not issue and handoff['status'] == 'no_board':
                issue = first_board_issue(document, files)
            if issue:
                payload = write_result(out, dict(status='unverified', guidance=issue), issue, issue)
            current()
            os.link(out.name, job/'checked-result.json', follow_symlinks=False)
    return sha(payload)


# A literal nominal change is distinct from sizing a resistor for a specified load.
# Keep the units case-sensitive. In particular "m" is never normalized to "M".
RESISTOR_CHANGE = 'schematic.resistor.value'
CAPACITOR_CHANGE = 'schematic.capacitor.value'
_CAP_CHANGE = re.compile(r'(?:Change|change|Set|set) (C[1-9][0-9]{0,5}) from ([0-9.pnuF]+) to ([0-9.pnuF]+)')
_CAP_HELP = 'Select one unpolarized Device:C and include both markings, for example “Change C2 from 100nF to 82nF”.'
_MARKING = r'[0-9]{1,6}(?:[RkKM][0-9]{0,4}|\.[0-9]{1,4}[RkKM])'
# Loaded-divider sheets store whole ohms. Accept those digits only on the
# source side and only with the checked sheet contract below.
_CHANGE = re.compile(r'(?:Change|change|Set|set) (R[1-9][0-9]{0,5}) from (' + _MARKING
                     + r'|[1-9][0-9]{0,5}) to (' + _MARKING + ')')
_SUPPLY_CHANGE = re.compile(r'Change (R[1-9][0-9]{0,5}) from (' + _MARKING + r' 1%) to (' + _MARKING + r' 1%)')
_MARKED = _MARKING + r' [0-9]{1,2}(?:\.[0-9]{1,4})?%'
_TIGHTEN = re.compile(r'Change (R[1-9][0-9]{0,5}) from (' + _MARKED + ') to (' + _MARKED + ')')
_SUPPLY_QUESTION = re.compile(
    r'([A-Z]{1,6}[1-9][0-9]{0,5})[.](setting [0-9]{1,3}(?:[.][0-9]{1,3})?V within (?:[1-9][0-9]?|0)(?:[.][0-9]{1,2})?%)')
_CHANGE_HELP = 'Select one resistor and use its exact marking, for example “Change R1 from 4k7 to 2k2”.'
_CHANGE_PCB = 'Check the saved PCB first. All parts, values, symbol links and pad nets must match this sheet.'
_CHANGE_PART = ('Select a stock chip resistor with a visible value and no order code. '
                'Review any rating, tolerance or assembly requirements in KiCad.')


def resistor_revision(before, document, instruction, selection):
    return _passive_revision(before, document, instruction, selection, RESISTOR_CHANGE)


def _nominal_label(kind, target, width):
    """Shortest exact editable marking within the existing label. No rounding."""
    from .. import passive_tolerance as rc
    from . import component_review as parts
    scales = (('n', 10**9), ('p', 10**12), ('u', 10**6)) if kind == 'C' else (
        ('R', 1), ('k', 1000), ('M', 10**6))
    labels = []
    for unit, scale in scales:
        number = rc._number(target * scale if kind == 'C' else target / scale)
        if kind == 'C':
            label = number + unit
            if parts.picofarads(label) == target * 10**12:
                labels.append(label)
        else:
            label = number.replace('.', unit) if '.' in number else number + unit
            if re.fullmatch(_MARKING, label) and parts._ohms(label) == target:
                labels.append(label)
    return min((s for s in labels if len(s) <= width), key=len, default=None)


def value_draft(drawing, document, choice):
    """Turn a calculated SI target into an inert draft for the same saved symbol.

    The current editor must still select the symbol and run the entire revision
    check. Never parse the rounded display columns or transfer a candidate.
    """
    from . import footprint_transfer
    ref = choice['reference']
    tree = fields._tree(drawing, 'saved sheet', 'kicad_sch')
    root = object_id(tree)
    _, models, _ = footprint_transfer.sheet_parts(drawing, document)
    part = models[ref]
    kind = ref[0]
    require(kind in ('C', 'R') and part['lib_id'] == 'Device:' + kind, _CHANGE_PART)
    uid = part['units'][1]['uuid']
    symbol, = (s for s in sexpr.children(tree, 'symbol') if object_id(s) == uid)
    old = fields._properties(symbol)['Value']
    new = _nominal_label(kind, choice['candidate'], len(old))
    require(new is not None, 'The new value needs a longer marking. Review it in the schematic.')
    message = f'Change {ref} from {old} to {new}'
    selection = root + '@' + sha(json.dumps([uid]).encode())
    operation = CAPACITOR_CHANGE if kind == 'C' else RESISTOR_CHANGE
    _, plan = _passive_revision(drawing, document, message, selection, operation)
    factor, units = (10**12, 'pf') if kind == 'C' else (1, 'ohms')
    require(plan['symbol_uuid'] == uid and str(choice['original'] * factor) == plan['old_' + units]
            and str(choice['candidate'] * factor) == plan['new_' + units], _CHANGE_PCB)
    focus = dict(sheet=document.name, sheet_sha256=sha(drawing), root_uuid=root,
                 symbol_uuid=uid, reference=ref, value=old, lib_id=part['lib_id'])
    return dict(message=message, focus=focus)


def _supply_parts(raw, document):
    """Only the value snapshot of a stock, single-unit root with no renamed power symbols."""
    closure = hierarchy._closure({document.name: raw}, document.name, read_only_current_flat=True)
    tree = closure[0][document.name]
    require(fields._single(tree,'version') == '20260306' and len(closure[1]) == 1
            and not any(sexpr.children(tree,k) for k in ('sheet','variant')),
            'This check requires one KiCad 10 sheet without variants. Review the sheet and parts in KiCad.')
    require(not any(sexpr.children(tree,k) for k in ('text','text_box')),
            'This check cannot verify sheets with text annotations. Keep the notes. '
            'Check the symbol pins and pad assignments in KiCad.')
    items, libraries, _ = members(tree, inspect_junctions=True)
    power, names, renamed = _power_labels(items, libraries, document, electrical_read=True)
    require(not renamed and power <= {'power:PWR_FLAG'} and names == {document.stem}, POWER_READ)
    for sym in sexpr.children(tree,'symbol'):
        if fields._single(sym,'lib_id') == 'Device:R':
            props = fields._properties(sym)
            require(set(props) <= {'Reference','Value','Footprint','Datasheet','Description'},
                    'Review the resistor fields. A separate tolerance or order code needs an independent check.')
    parts, flags = hierarchy._symbols(*closure[:4], document.stem, inspected_global_power=power,
                                      electrical_read=True, virtual_flags=bool(power))
    require(all(row['path']=='/'+closure[3] and
                fields._single(items[row['uuid']], 'lib_id')=='power:PWR_FLAG'
                and sexpr.one(items[row['uuid']], 'on_board') == ['on_board','no']
                and sexpr.one(items[row['uuid']], 'in_bom') == ['in_bom','no'] for row in flags)
            and all(not p['ids'] and not p['alias'] and set(p['units']) == {1} for p in parts.values()),
            _CHANGE_PART)
    return closure[1], parts, power


def _supply_marking(fit, old):
    """Format the exact choice without dropping or changing the existing tolerance."""
    from . import component_review
    if (not re.fullmatch(_MARKING + r' 1%',old) or not re.fullmatch(r'R[1-9][0-9]{0,5}',fit.top)
            or fit.tolerance * 100 != 1 or fit.existing == fit.proposed
            or component_review._ohms(old[:-3]) != fit.existing):
        return None
    literal = _nominal_label('R',fit.proposed,len(old)-3)
    return literal+' 1%' if literal else None


def offer_divider_trial(result, sheet, captured, root, fit, *, linked=None):
    """An optional location and draft only. The edit worker must derive it again."""
    if fit.existing == fit.proposed:
        return
    try:
        locations = reading_locations(root, sheet, [(fit.top,'1'),(fit.top,'2')])
        if len(locations)!=2 or locations[0]['symbol_uuid'] != locations[1]['symbol_uuid']:
            return
        _, parts, _ = _supply_parts(captured, sheet)
        if linked is not None:
            from .filtered_sheet import SUPPLY_PACKAGES
            contacts = result.get('locations', ())
            if (not all(p in contacts for p in locations) or set(parts) != set(linked)
                    or any(p['footprint'] not in SUPPLY_PACKAGES.get(p['lib_id'], ())
                           or linked[ref]['library'] != p['footprint'] for ref,p in parts.items())):
                return
            # Keep every verified branch accessible. The first two pins identify
            # the only resistor that can be previewed, in either orientation.
            locations.extend(p for p in contacts if p not in locations)
        uid = locations[0]['symbol_uuid']
        require(parts[fit.top]['units'][1]['uuid']==uid, RESISTOR_SELECTION)
        selected = object_id(root)+'@'+sha(json.dumps([uid]).encode())
        old = fields._properties(next(s for s in sexpr.children(root,'symbol') if object_id(s)==uid))['Value']
        new = _supply_marking(fit, old)
        if not new:
            result['summary'] += '\nReview the new label and tolerance in KiCad before editing.'
            return
        _passive_revision(captured, sheet, f'Change {fit.top} from {old} to {new}', selected,
                          RESISTOR_CHANGE, supply=True)
        result.update(locations=locations,trial_marking=new)
    except (native_action.SelectionRefusal, ValueError, KeyError, StopIteration, TypeError, IndexError):
        return


def _passive_revision(before, document, instruction, selection, operation, *, exercise=None, supply=False,
                      power=None):
    """Patch only the selected literal, preserving KiCad's exact serialization for Undo/readback."""
    from . import component_review, filtered_sheet, footprint_transfer as transfer
    require(operation in (RESISTOR_CHANGE, CAPACITOR_CHANGE), 'Choose a supported value change.')
    cap = operation == CAPACITOR_CHANGE
    library = 'Device:C' if cap else 'Device:R'
    bodies = transfer.CAPACITOR_BODIES if cap else transfer.RESISTOR_BODIES
    help_text = _CAP_HELP if cap else _CHANGE_HELP
    require(not supply or (not cap and exercise is None), _CHANGE_HELP)
    tightening = power is not None
    if tightening:
        require(not supply and not cap and exercise is None and len(power) == 8 and power[0] == 'dc_power',
                'Start from a DC power comparison with an explicit tolerance and a per-resistor limit.')
    match = (_TIGHTEN if tightening else _SUPPLY_CHANGE if supply else _CAP_CHANGE if cap else _CHANGE).fullmatch(instruction)
    require(match and 0 < len(before) <= worker.SHEET_LIMIT, help_text)
    ref, old, new = match.groups()
    if cap:
        require(transfer.capacitor_markings(old, new), help_text)
    if tightening:
        a, previous = component_review._marked_resistance(old)
        b, proposed = component_review._marked_resistance(new)
        require(old.split()[0] == new.split()[0] and a == b and 0 < proposed == power[-1] < previous,
                'Keep the exact resistance and use the tighter tolerance from this power comparison.')
    elif supply:
        a,b = (component_review._marked_resistance(value)[0] for value in (old,new))
    else:
        a, b = map(component_review.picofarads if cap else component_review._ohms, (old, new))
    # The native editor measures the complete proposed tolerance label on
    # the current canvas before preview and again at approval.
    require(tightening or (a and b and a != b and len(new) <= len(old)),
            'Use two different positive values. Keep the new marking within the existing label length.')
    tree = fields._tree(before, 'live schematic', 'kicad_sch')
    root = object_id(tree)
    _, models, _ = (_supply_parts if supply else transfer.sheet_parts)(before, document)
    part = models.get(ref)
    require(part and part['lib_id'] == library and not part['alias'] and not part['ids']
            and set(part['units']) == {1}, _CAP_HELP if cap else RESISTOR_SELECTION)
    uid = part['units'][1]['uuid']
    require(selection == root + '@' + sha(json.dumps([uid]).encode()), 'Select the component named in the change.')
    items, _, _ = members(tree, inspect_junctions=True)
    symbol = items[uid]
    props = fields._properties(symbol)
    require(not supply or 'Effective tolerance' not in props, _CHANGE_PART)
    require(props.get('Reference') == ref and props.get('Value') == old,
            'The old marking does not match the selected part. Check its current Value.')
    require(b'${' not in before and b'@{' not in before,
            'Review text variables and cross-references in KiCad before changing a value.')
    notes = [sexpr.unquote(item[1]) for item in sexpr.children(tree,'text')]
    if old.isdigit() and not notes:
        raise native_action.SelectionRefusal('This resistor has no unit. Confirm its value in KiCad. '
                                            'Only a checked divider sheet can supply whole-ohm values.')
    if tightening:
        require(not notes and not sexpr.children(tree,'text_box') and 'Effective tolerance' not in props,
                'Review drawing notes and any additional tolerances in KiCad before changing this part.')
    elif exercise is not None:
        from .. import passive_tolerance as rc
        require(not cap and exercise['reference'] == ref and not old.isdigit()
                and new in (m for m, _ in exercise['options'])
                and rc.bench_terms(tree, exercise['source'], exercise['load'])
                and all('Effective tolerance' not in fields._properties(sym)
                        for sym in sexpr.children(tree,'symbol')),
                'Check the selected resistor, source, load and drawing notes. No value has changed.')
    elif notes or 'Effective tolerance' in props:
        require('Effective tolerance' in props, _CHANGE_PART if not cap else _CAP_HELP)
        try:
            if any(n.startswith(filtered_sheet.pad.TITLE) for n in notes):
                if cap or old.isdigit() or sexpr.children(tree, 'text_box'):
                    raise ValueError()
                filtered_sheet.pad.from_notes(notes)
            else:
                filtered_sheet._operating_brief(notes)
        except (ValueError, ArithmeticError, IndexError):
            raise native_action.SelectionRefusal('Review the operating notes and effective tolerance in KiCad.') from None
    part_help = 'Check the plain chip capacitor, package, visible marking and specifications in KiCad.' if cap else _CHANGE_PART
    require(transfer._generic_passive_fields(props, library)
            and props.get('Footprint') in bodies
            and not sexpr.children(symbol, 'variant')
            and all(sexpr.one(symbol, k) == [k, v] for k, v in (
                ('dnp','no'), ('in_bom','yes'), ('on_board','yes'), ('exclude_from_sim','no'))), part_help)
    value, = (p for p in sexpr.children(symbol, 'property') if sexpr.unquote(p[1]) == 'Value')
    require(not sexpr.children(value, 'hide') and not sexpr.children(sexpr.one(value,'effects', []), 'hide')
            and value[2] == json.dumps(old), part_help)
    # Locate the atom by ordinal, not a global text substitution. Compare the
    # entire tree after patching, even if the same marking occurs elsewhere.
    text = before.decode()
    def atoms(node):
        for child in node:
            if isinstance(child, list):
                yield from atoms(child)
            else:
                yield node, child
    tokens = (m for m in sexpr.TOKEN.finditer(text) if m[0] not in ('(', ')')
              and not m[0].isspace() and not m[0].startswith(';'))
    for (parent, atom), token in zip(atoms(tree), tokens):
        require(atom == token[0], help_text)
        if parent is value and atom == value[2]:
            value[2] = json.dumps(new)
            candidate = (text[:token.start()] + value[2] + text[token.end():]).encode()
            require(sexpr.parse(candidate.decode()) == tree, help_text)
            quantities = dict(old_pf=str(a), new_pf=str(b)) if cap else dict(old_ohms=str(a), new_ohms=str(b))
            return candidate, dict(reference=ref, symbol_uuid=uid, old=old, new=new,
                                   selection=selection, **quantities)
    raise native_action.SelectionRefusal(help_text)


def _revision_observation(raw, source, netlist, erc):
    from . import footprint_transfer as transfer
    root, instances, parts = _sheet_components(raw, source)
    return dict(parts=transfer.observations(netlist, source, parts, instances),
                erc=reference.read_erc(source, erc, '/' + root))


def _verify_terminals(old, new, plan):
    ref = plan['reference']
    cap = ref.startswith('C')
    graph = 'Check both capacitor terminals and their complete connections in KiCad.' if cap else RESISTOR_GRAPH
    expected = old['parts']
    part = expected[ref]
    require(part['path'] == '/' + plan['symbol_uuid'] and part['value'] == plan['old']
            and set(part['pads']) == {'1','2'} and new['parts'] == {
                **expected, ref: {**part, 'value': plan['new']}}, graph)
    counts, findings = worker.describe_erc(new['erc'])
    require(old['erc'] == new['erc'] and not any(counts[k] for k in ('error','warning','exclusion')),
            'Review electrical findings in KiCad before changing the value. The schematic is unchanged.')
    disabled = [r['key'] for r in new['erc']['ignored_checks']]
    require(not {'lib_symbol_issues', 'lib_symbol_mismatch'}.intersection(disabled),
            'Enable symbol library checks in KiCad before changing this value.')
    links = [part['pads'][i]['net'] for i in ('1','2')]
    require(all(links) and links[0] != links[1] and all(
        len(net) <= 80 and net.isprintable() and len([1 for other in expected.values()
            for pin in other['pads'].values() if pin['net'] == net]) > 1 for net in links), graph)
    return links, disabled, findings


def _require_operating_limits(plan, missed):
    # Only validated markings and the calculator's fixed categories cross the
    # worker's printable-ASCII refusal channel. Don't lose the failing test.
    if missed:
        raise native_action.SelectionRefusal(
            f"{plan['reference']} at {plan['new']} misses the written limits for "
            + ', '.join(missed) + '. Try another value or review the operating notes.')


def _revision_pair(old, new, plan, files, document, candidate):
    from . import component_review, filtered_sheet, footprint_transfer as transfer
    links, disabled, findings = _verify_terminals(old, new, plan)
    ref = plan['reference']
    cap = ref.startswith('C')
    graph = 'Check both capacitor terminals and their complete connections in KiCad.' if cap else RESISTOR_GRAPH
    expected = old['parts']
    part = expected[ref]
    board_name = document.with_suffix('.kicad_pcb').name
    require(board_name in files, _CHANGE_PCB)
    board = fields._tree(files[board_name], 'saved PCB', 'kicad_pcb')
    differences, fps = transfer.census(board, expected)
    require(not any(v for k, v in differences.items() if k != 'retained_labels'), _CHANGE_PCB)
    pads = {sexpr.unquote(p[1]): p for p in sexpr.children(fps[ref], 'pad')}
    reading = transfer.compare_selected_pad(board, new['parts'], object_id(pads['1']), links[0])
    reading.update(schema='copperpath.pad-schematic/1', errors=0, warnings=0, exclusions=0, disabled_erc=disabled)
    transfer.qualify_passive_value(reading, board, new['parts'], {**files, document.name:candidate}, board_name)
    _, models, _ = transfer.sheet_parts(candidate, document)
    tree = sexpr.parse(candidate.decode())
    definitions = sexpr.one(tree, 'lib_symbols')
    libraries = {sexpr.unquote(lib[1]):lib for lib in sexpr.children(definitions,'symbol')}
    quantity = (f"Nominal capacitance · {plan['old_pf']} → {plan['new_pf']} pF" if cap else
                f"Nominal resistance · {plan['old_ohms']} → {plan['new_ohms']} Ω")
    constrained = bool(sexpr.children(tree, 'text'))
    notes = [sexpr.unquote(t[1]) for t in sexpr.children(tree,'text')]
    attenuator = any(n.startswith(filtered_sheet.pad.TITLE) for n in notes)
    if attenuator:
        placed, _, _ = members(tree, inspect_junctions=True)
        try:
            brief, refs, choice = filtered_sheet.pad_revision(notes, placed, new['parts'], models, libraries)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError):
            raise native_action.SelectionRefusal('Check the attenuator wiring, symbols and operating notes in KiCad.') from None
        require(not cap and ref in refs and not plan['old'].isdigit(), graph)
        _require_operating_limits(plan, choice.missed)
        comparison = filtered_sheet.sheet_part_comparison(brief, refs, choice.ohms, plan, attenuator=choice)
        review = filtered_sheet._pad_limits(notes, placed, new['parts'], models, libraries)
        effect = '\n'.join((f"Proposed {ref} · {plan['new']}", review.summary(), review.details))
    elif constrained:
        placed, _, _ = members(tree, inspect_junctions=True)
        try:
            brief = filtered_sheet._operating_brief(notes)
            refs, vals, assessment = filtered_sheet.evaluate_limits(brief, new['parts'], models, libraries, placed)
        except (ValueError, TypeError, IndexError, KeyError, AttributeError, ArithmeticError):
            units = 'nF' if cap else 'ohms'
            raise native_action.SelectionRefusal(
                f'Cannot check this filter. Use a whole number of {units} and verify the wiring, '
                'operating notes and effective tolerances in KiCad.') from None
        require(ref in (refs[2:] if cap else refs[:2]), graph)
        missed = assessment[3]
        _require_operating_limits(plan, missed)
        comparison = filtered_sheet.sheet_part_comparison(brief, refs, vals, plan)
        effect = '\n'.join((f"Current {ref} · {plan['old']}", *filtered_sheet.operating_report(
            brief, refs, vals, assessment, proposed=True)))
    elif cap:
        # This is the single-atom patch of the live sheet. The saved sheet
        # may predate an unrelated edit, so do not derive its bank from disk.
        placed = {fields._properties(sym)['Reference']:sym for sym in sexpr.children(tree, 'symbol')}
        values = {r:fields._properties(sym).get('Value') for r,sym in placed.items()}
        require(values.get(ref) == plan['new'], graph)
        values[ref] = plan['old']
        effect = component_review.capacitor_revision_effect(
            expected, models, libraries, ref, plan['new'], values, placed=placed, board=fps)
    else:
        require(not plan['old'].isdigit(), _CHANGE_PART)
        effect = component_review.resistor_revision_effect(expected, models, libraries, ref, plan['new'])
    require(reading['schema'] == 'copperpath.pad-schematic/2'
            and reading['value_correction']['library_id'] == ('Device:C' if cap else 'Device:R'),
            _CAP_HELP if cap else _CHANGE_PART)
    extra = {}
    title = f"{ref} · {plan['old']} → {plan['new']} · schematic only"
    if attenuator:
        title += f"\n{quantity} · meets the written loss, port and power limits in the ideal circuit."
    elif constrained and not cap:
        extra['checked_divider'] = True
        title += f"\n{quantity} · within the written gain, pole and draw limits."
    if constrained:
        title += '\n' + comparison[0]
        effect = comparison[1] + '\n\n' + effect
    return dict(summary=title, **extra,
                details=(f"Unchanged connections · pin 1 {links[0]} · pin 2 {links[1]}\n"
                         f"{quantity}\n"
                         f"Same footprint · {part['library']}\n"
                         f"{effect}\n"
                         "Confirm the rating and circuit behavior. The saved PCB still carries the old marking. "
                         "Check the value separately on the PCB after saving.\n\n" + findings['details']))


def _range_revision(before, candidate, plan, question, current):
    """Recompute on both independent KiCad exports. Never trust the earlier answer."""
    from .. import passive_tolerance as rc
    verified_rows = []

    def observe(raw, sheet, netlist, erc):
        observed = _revision_observation(raw, sheet, netlist, erc)
        request = question
        if verified_rows:
            require(len(verified_rows) == 1 and raw == candidate, READING_CHANGED)
            # Run the inverse trial to confirm both the new drawing and
            # the original value under the exact same operating conditions.
            request = dict(question, options=((plan['old'], question['tolerances_ppm'].resistor_ppm),))
        else:
            require(raw == before, READING_CHANGED)
        pair, _ = rc.compare_drawing(sheet, raw, netlist, erc, **request, current=current,
                                     verified=dict(sheet=sha(raw), netlist=sha(netlist), erc=sha(erc)))
        if not verified_rows:
            choice = rc.reviewable_option(pair, question)
            require(choice and choice[0] == plan['new'],
                    'Review the alternatives again. Exactly one new value must meet both limits across the ranges.')
            verified_rows.append((pair[0], choice[1]))
        else:
            require(tuple(reversed(pair)) == verified_rows[0],
                    'The new circuit response differs from the preview. No change was applied.')
            verified_rows.append(pair)
        return observed

    def verify(old, new):
        links, disabled, finding = _verify_terminals(old, new, plan)
        require(len(verified_rows) == 2, READING_CHANGED)
        result = verified_rows[1][0]
        stop = question['tolerances_ppm']
        n = rc._number
        from fractions import Fraction
        conditions = (f"Source {n(question['source'])} Ω · load {n(question['load'])} Ω · "
                      f"R ±{n(Fraction(stop.resistor_ppm, 10000))}% · C ±{n(Fraction(stop.capacitor_ppm, 10000))}%")
        sample = (f"{n(question['minimum_hz'])} Hz ≥ {n(question['minimum'])} · "
                  f"{n(question['maximum_hz'])} Hz ≤ {n(question['maximum'])} V/V")
        return dict(before_layout=True,
                    summary=(f"{plan['reference']} · {plan['old']} → {plan['new']}\n{sample}\n{conditions}\n"
                             f"Both ideal samples meet the limits. {len(disabled)} ERC checks disabled."),
                    details='\n'.join((
                        'Unchanged connections · pin 1 ' + links[0] + ' · pin 2 ' + links[1],
                        'Signal, output, return · ' + ' / '.join('.'.join(question[k]) for k in ('drive','output','common')),
                        f"At {n(question['minimum_hz'])} Hz · {rc._range_text(result.floor.squared_range)}",
                        f"At {n(question['maximum_hz'])} Hz · {rc._range_text(result.ceiling.squared_range)}",
                        'Same footprint · ' + new['parts'][plan['reference']]['library'],
                        'Gain relative to the unloaded source. Check behavior outside these samples, drift and ratings separately.',
                        finding['details'])))

    return observe, verify


def _power_revision(before, candidate, plan, question, current):
    """Repeat the stated DC test on both native exports, without trusting the earlier reply."""
    from . import wire_review
    from .filtered_divider import bound
    readings = []

    def observe(raw, sheet, netlist, erc):
        current()
        require(len(readings) < 2 and raw == (candidate if readings else before), READING_CHANGED)
        observed = _revision_observation(raw, sheet, netlist, erc)
        root = fields._tree(raw, 'power check', 'kicad_sch')
        closure = hierarchy._instance_index({sheet.name:root}, sheet.name)
        peaks = {}
        # Each export already contains the exact marking to measure. Do not
        # try every alternative again, or compare rounded text with the cap.
        wire_review.passive_groups(sheet, netlist, closure, observed['erc'], question[:-1],
                                   current=current, verified_peaks=peaks)
        require(plan['reference'] in peaks, RESISTOR_GRAPH)
        readings.append(peaks)
        return observed

    def verify(old, new):
        links, disabled, finding = _verify_terminals(old, new, plan)
        current()
        require(len(readings) == 2, READING_CHANGED)
        start, end = readings
        require(start.keys() == end.keys() and all(0 <= end[k] <= start[k] for k in start),
                'Check the resistor ranges again. The new power bounds disagree with the original drawing.')
        limit = question[6]
        require(1000 * max(start.values()) >= limit,
                'The existing markings are already below this limit. No change is needed.')
        require(1000 * max(end.values()) < limit,
                'That resistor alone cannot meet this power limit. Compare the alternatives again.')
        def worst(peaks):
            p = max(peaks.values())
            return ', '.join(sorted(k for k in peaks if peaks[k] == p)) + ' up to ' + bound(p*1000) + ' mW'
        drive, common = ('.'.join(pin) for pin in question[1:3])
        return dict(before_layout=True,
                    summary=(f"{plan['reference']} · {plan['old']} → {plan['new']}\n"
                             f"{worst(start)} → {worst(end)}\n"
                             f"{float(question[3]):.10g} V DC from {drive} to {common}. "
                             f"Below {float(limit):.12g} mW each. {len(disabled)} ERC checks disabled."),
                    details='\n'.join([
                        'Only the tolerance in Value changes. Resistance, footprint and pin connections stay the same.',
                        f"Pin 1 · {links[0]}   Pin 2 · {links[1]}",
                        'Maximum dissipation over independent marked ranges, before → after',
                        *(f'{ref} · {bound(start[ref]*1000)} → {bound(end[ref]*1000)} mW' for ref in sorted(start)),
                        'Each peak is rounded up after comparison. Other ports open, ideal steady DC only. '
                        'Check sourcing, ratings, temperature and actual loads separately.', finding['details']]))

    return observe, verify


def _supply_revision(before, candidate, plan, focus, current):
    """Check the requested band twice, from separate KiCad exports, never from the displayed answer."""
    from dataclasses import replace
    from . import footprint_transfer as transfer, component_review
    readings = []
    reason = 'The same resistor and supply limits must match both exports. Check the voltage again.'

    def observe(raw, sheet, netlist, erc):
        current()
        require(len(readings)<2 and raw==(candidate if readings else before), reason)
        instances, parts, _ = _supply_parts(raw, sheet)
        tree = fields._tree(raw,'supply revision','kicad_sch')
        report = reference.read_erc(sheet, erc, '/'+object_id(tree))
        worker._complete_erc(report)
        observed = transfer.observations(netlist, sheet, parts, instances)
        fits = []
        reviews = worker._application_reviews(sheet, tree, netlist, report, focus, None, fits_out=fits)
        require(len(reviews)==1 and len(fits)==1,reason)
        fit, = fits
        require(fit.top==plan['reference'] and fit.margin>=0 and
                observed[fit.top]['value']==plan['new' if readings else 'old'],reason)
        if readings:
            first = readings[0][0]
            require(fit==replace(first, existing=first.proposed),reason)
        else:
            require(_supply_marking(fit,plan['old'])==plan['new'],reason)
        readings.append((fit,reviews[0][1]))
        return dict(parts=observed,erc=report)

    def verify(old, new):
        links, disabled, finding = _verify_terminals(old, new, plan)
        require(len(readings)==2,reason)
        fit, rows = readings[1]
        return dict(before_layout=True,
            summary=(f"{fit.top} · {plan['old']} → {plan['new']}\n"
                     f"{focus[0]} · {focus[1].removeprefix('setting ')} · {component_review._voltage_interval(fit.span)}\n"
                     f"Divider estimate at 5 V in, 25 °C junction. Check loads, stability and regulation. "
                     f"{len(disabled)} ERC checks disabled."),
            details='\n'.join(['Unchanged connections · pin 1 '+links[0]+' · pin 2 '+links[1],
                'Same footprint · '+new['parts'][fit.top]['library'],
                'Before · '+readings[0][1][0], 'Proposed · '+rows[0], *rows[1:], finding['details']]))

    return observe, verify


def _sampled_change(session, pin, pins, plan):
    """Reconstruct the original two requirements, without using a model or a prior verdict."""
    from .. import passive_layout as layout
    from . import native_job_channel as channel
    issue = 'Reopen the original board and compare the same component and gain limits again.'
    raw = channel.owned_bytes(session/'sample-conditions.json', 2048)
    require(sha(raw) == pin, issue)
    data = json.loads(raw, object_pairs_hook=provenance._strict_object)
    basis = data['basis']
    require('track_question' in basis and basis['reference'] == plan['reference']
            and basis['value'] == plan['old'] and data['symbol'] == plan['symbol_uuid']
            and data == dict(layout.gain_context(basis, pins), symbol=plan['symbol_uuid']), issue)
    return layout.revision_scenario(basis, pins)


def _candidate_gain(sheet, raw, netlist, erc, scenario, current):
    """Check the actual proposed drawing at both samples. Copper is checked separately."""
    from .. import passive_layout as layout, passive_tolerance as rc
    layout._fresh(current)
    ports = scenario['drive'], scenario['output'], scenario['common']
    source, load = scenario['source'], scenario['load']
    parts, nodes, *_ = rc._read_network(
        sheet, raw, netlist, erc, dict(sheet=sha(raw), netlist=sha(netlist), erc=sha(erc)),
        ports, source, load, scenario['frequencies'][0], scenario['tolerances_ppm'])
    rows = ['Proposed sheet · ideal wiring · gain in V/V']
    for hz, target, lower in layout._sample_goals(scenario):
        layout._fresh(current)
        limit = dict(minimum=target) if lower else dict(maximum=target)
        result = rc.diagnose_gain(parts, *nodes, source, load, hz, **limit)
        layout._fresh(current)
        sample = f"{rc._number(hz)} Hz {'min' if lower else 'max'} {rc._number(target)}"
        if result.status != 'enclosed':
            reason = 'the tolerance range is unresolved'
            if result.status == 'miss':
                reason = 'nominal fits but a tolerance case misses' if result.nominal_inside else 'a calculated case misses'
            raise native_action.SelectionRefusal(
                f"Ideal gain at {sample}: {reason}. Edit the value or compare again on the PCB.")
        rows.append(f'{sample} · {rc._range_text(result.squared_range)}')
    require(len(rows) == 3, 'Check both gain requirements again on the PCB.')
    return '\n'.join(rows)


def check_passive_change(job, config, document, cli, lane):
    """Review one explicit nominal or tolerance change. No schematic or PCB write authority."""
    job, document = _sheet_job(job, document, INPUTS - {'proposed.kicad_sch'})
    source_files, files, pins, board, request_raw, request, before = _sheet_inputs(job, document, config)
    ctx = request['context']
    ranged = 'range_question' in ctx
    paired = ranged and board is not None
    require((ranged or board)
            and set(request) == {'schema','request','context'}
            and request['schema'] == 'copperpath.editor-request/1' and ctx.get('operation') in (RESISTOR_CHANGE, CAPACITOR_CHANGE)
            and ctx.get('document') == str(document) and ctx.get('project') == document.stem
            and re.fullmatch(re.escape(str(document)) + r'@[1-9][0-9]{0,19}', str(ctx.get('instance')))
            and ctx.get('revision_sha256') == sha(before) and ctx.get('saved_sha256') == pins,
            'Select the part on the current root sheet of a saved PCB project.')
    exercise = supply = tolerance_check = None
    if ranged:
        from .. import passive_tolerance as rc
        require(ctx['operation'] == RESISTOR_CHANGE and not config.get('sheet_reading_only')
                and isinstance(ctx['range_question'], str), _CHANGE_PCB)
        supply = _SUPPLY_QUESTION.fullmatch(ctx['range_question'])
        issue = _board_issue(document, files, paired=paired)
        require(not issue, 'Close the other PCB editor and recheck the linked project.' if paired else _CHANGE_PCB)
        if ctx['range_question'].startswith('dc power '):
            from . import wire_review
            tolerance_check = wire_review.sheet_network_question(ctx['range_question'])
            require(tolerance_check and tolerance_check[0] == 'dc_power' and len(tolerance_check) == 8
                    and len(ctx['range_question']) <= 128,
                    'Compare one tighter tolerance with a voltage and a per-resistor power limit first.')
        elif not supply:
            require(not paired, _CHANGE_PCB)
            exercise = rc.comparison_request(ctx['range_question'])
            require(exercise is not None, 'Start with a comparison of effective resistor and capacitor limits.')
    candidate, plan = _passive_revision(before, document, request['request'], ctx['selection'], ctx['operation'],
                                       exercise=exercise, supply=bool(supply), power=tolerance_check)
    require(ctx['selected_ids'] == [plan['symbol_uuid']] and ctx['sheet_uuid'] == plan['selection'].split('@')[0]
            and object_id(fields._tree(files[document.name], 'saved sheet', 'kicad_sch')) == ctx['sheet_uuid'],
            'The selected part or sheet changed. Check the current selection before continuing.')

    def current():
        require(not os.path.lexists(job/'cancel'), 'The value check was cancelled.')
        if ranged:
            require(not _board_issue(document, files, paired=paired),
                    'The saved board or its editor lock changed. Recheck the project.' if paired else _CHANGE_PCB)
        require(source_files() == files and provenance.read_bytes(job/'snapshot.kicad_sch', worker.SHEET_LIMIT) == before
                and provenance.read_bytes(job/'request.json', 32*1024) == request_raw,
                'The captured design or the request changed. Review the new value again.')
        return True

    with resources.review_lane(job, lane, lambda: resources.measure(job.parents[1])):
        current()
        tools = worker.signed_tools(cli)
        support = cli.parents[1]/'SharedSupport'
        if ranged:
            from . import footprint_transfer
            _, models, power = (_supply_parts if supply else footprint_transfer.sheet_parts)(before, document)
            packages = {ref:part['footprint'] for ref,part in models.items()}
            resources_used, paths = {}, {}
            stock = existing_library_review(support, packages, models, library_pins=resources_used)
            require((supply or not power) and all(packages.values()) and not any(stock.values()),
                    'Verify the stock parts and footprint assignments before starting the layout.')
            if supply:
                for path, (limit, pin) in _inspection_power_pins(cli, power).items():
                    require(provenance.file_digest(path, limit)[0] == pin, POWER_READ)
                    resources_used[str(path.relative_to(support))] = pin
                observe, review = _supply_revision(before, candidate, plan, supply.groups(), current)
            elif tolerance_check:
                observe, review = _power_revision(before, candidate, plan, tolerance_check, current)
            else:
                observe, review = _range_revision(before, candidate, plan, exercise, current)
        else:
            tables, paths, libraries = pcb_label_validation._resource_files(support, board, before, document.stem)
            resources_used = {**libraries, **{'template/'+name:sha(raw) for name,raw in tables.items()}}
            sample_pin = os.environ.get('COPPERPATH_NATIVE_SAMPLE_SHA256')
            scenario = _sampled_change(job.parents[1], sample_pin, pins, plan) if sample_pin is not None else None

            def observe(raw, sheet, netlist, erc):
                observed = _revision_observation(raw, sheet, netlist, erc)
                if scenario is not None and raw == candidate:
                    observed['gain'] = _candidate_gain(sheet, raw, netlist, erc, scenario, current)
                return observed

            def review(old, new):
                result = _revision_pair(old, new, plan, files, document, candidate)
                if scenario is not None:
                    result['sample_sha256'] = sample_pin
                    result['details'] = new['gain'] + '\n\n' + result['details']
                # A checked sheet edit does not imply its PCB is portable.
                from . import filtered_sheet
                models = filtered_sheet.layout_copy_models(before, document, board, old['parts'], support)
                if models:
                    result['layout_copy'] = dict(board=sha(board), models=models)
                    resources_used.update(models)
                return result
        findings = {}
        def verify(old, new):
            findings.update(review(old, new))
            if paired and tolerance_check:
                from . import filtered_sheet
                try:
                    layout, off, ink = filtered_sheet.paired_power_copy(
                            job, files, document, before, candidate, plan, old, new, cli, current)
                except native_action.SelectionRefusal:
                    raise
                except (ValueError, KeyError, IndexError, TypeError, OSError, AttributeError) as exc:
                    raise native_action.SelectionRefusal(
                        'Check both documents, pad links and PCB findings. Use a routed rectangular board with '
                        'unlocked front 0603 resistors and stock two-pin headers. No change was made.') from exc
                resources_used.update(layout['models'])
                findings.update(before_layout=False, layout_copy=layout)
                findings['summary'] += f' {len(off)} PCB checks disabled.'
                findings['details'] = ('Project copy · only the matching Value on F.Fab and the sheet will change. '
                    'All pad links checked. Original copper and geometry retained. Both pairs passed active DRC. '
                    'New label checked against the front fabrication drawing with a 0.1 mm margin.\n'
                    'PCB checks disabled · ' + (', '.join(off) or 'none') + '\n' + findings['details'])
            elif paired:
                from . import filtered_sheet
                message = ('Review the PCB links, stock packages and installed models. '
                           'This sheet change needs the matching saved layout.')
                try:
                    pins3d = filtered_sheet.supply_layout_models(before, document, board, old['parts'], support)
                except (ValueError, KeyError, IndexError, TypeError, OSError, AttributeError) as exc:
                    raise native_action.SelectionRefusal(message) from exc
                require(pins3d, message)
                resources_used.update(pins3d)
                findings.update(before_layout=False, layout_copy=dict(board=sha(board), models=pins3d))
                findings['details'] = (f"Sheet only. The PCB will still show {plan['reference']} at {plan['old']}. "
                    "Review the PCB update before regenerating parts or manufacturing files.\n" + findings['details'])
        native = worker._native(job/'native', files, before, candidate, current, cli=cli, installed_profile=True,
                                sheet_name=document.name, observe=observe, verify_pair=verify)
        payload = worker._json(dict(schema=1, status='checked', request=request, request_sha256=sha(request_raw),
                    candidate=candidate.decode(), snapshot_sha256=sha(before), checked_before_sha256=sha(before),
                    checked_candidate_sha256=sha(candidate), plan=plan, findings=findings, native=native,
                    library_files_sha256=resources_used, tool_sha256=tools))
        require(len(payload) <= worker.OUTPUT_LIMIT, 'This value review exceeds the editor limit.')
        with tempfile.NamedTemporaryFile(dir=job, prefix='pending-result-') as out:
            out.write(payload)
            out.flush()
            require(worker.tool_identity(cli) == tools
                    and all((support/k == paths.get(k, support/k)) and
                            provenance.file_digest(support/k, pcb_label_validation.LIBRARY_LIMIT)[0] == pin
                            for k,pin in resources_used.items()), 'The installed libraries or checks changed.')
            current()
            os.link(out.name, job/'checked-result.json', follow_symlinks=False)
    return sha(payload)
