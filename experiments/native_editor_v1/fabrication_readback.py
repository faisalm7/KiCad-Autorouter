"""Read back a local KiCad 10.0.8 manufacturing review in its native output formats.

Expected kicad-cli arguments, without board plot presets, BOM presets or variants:

* pcb export gerbers --layers <comma-separated plot_layers> --no-protel-ext
  --precision 6 --check-zones -o <gerber_dir> <board>
* pcb export drill --format excellon --drill-origin absolute --excellon-units mm
  --excellon-zeros-format decimal --excellon-separate-th --excellon-oval-format route
  -o <drill_dir> <board>
* pcb export pos --format csv --units mm --side both --smd-only --exclude-fp-th
  --exclude-dnp -o <positions.csv> <board>
* sch export bom --fields Reference,Value,Footprint,QUANTITY
  --labels Reference,Value,Footprint,Quantity --exclude-dnp -o <bom.csv> <schematic>

The caller owns native zone refill, DRC/ERC, project parity, source identity and
atomic delivery. These functions read regular files in the caller's bounded,
isolated export. They never invoke KiCad or interpret a design-supplied program.
"""
from __future__ import annotations

from collections import Counter
import csv
import io
import json
import math
from pathlib import Path
import re

from autorouter import provenance, sexpr as sx


MIB = 1024 * 1024
MAX_PARTS = 10_000
MAX_HITS = 100_000
MAX_COMMANDS = 250_000
NM = 1_000_000
VERSION = "10.0.8"
TECH_LAYERS = {
    "F.Mask": ("SolderMask,Top", "Soldermask,Top", "Negative"),
    "B.Mask": ("SolderMask,Bot", "Soldermask,Bot", "Negative"),
    "F.Paste": ("SolderPaste,Top", "Paste,Top", "Positive"),
    "B.Paste": ("SolderPaste,Bot", "Paste,Bot", "Positive"),
    "F.SilkS": ("Legend,Top", "Legend,Top", "Positive"),
    "B.SilkS": ("Legend,Bot", "Legend,Bot", "Positive"),
    "Edge.Cuts": ("Profile", "Profile,NP", "Positive"),
}
ADVANCED_DRILLS = {"backdrill", "tertiary_drill", "front_post_machining", "back_post_machining"}
# KiCad 10.0.8 gbr_plotter_aperture_macros.h, APER_MACRO_ROUNDRECT_HEADER.
# The filled center, four circles and four connecting strokes all use dark exposure.
ROUNDRECT_PRIMITIVES = (
    "4,1,4,$2,$3,$4,$5,$6,$7,$8,$9,$2,$3,0",
    "1,1,$1+$1,$2,$3", "1,1,$1+$1,$4,$5", "1,1,$1+$1,$6,$7", "1,1,$1+$1,$8,$9",
    "20,1,$1+$1,$2,$3,$4,$5,0", "20,1,$1+$1,$4,$5,$6,$7,0",
    "20,1,$1+$1,$6,$7,$8,$9,0", "20,1,$1+$1,$8,$9,$2,$3,0",
)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _text(path, limit):
    try:
        return provenance.read_bytes(Path(path).absolute(), limit).decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Could not read a complete UTF-8 file for {Path(path).name}.") from exc


def _lines(path, limit):
    text = _text(path, limit)
    _require(text.count("\n") <= MAX_COMMANDS and "\x00" not in text, "Export command count or encoding is invalid.")
    return text.splitlines()


def _tree(path, kind):
    tree = sx.parse(_text(path, 16 * MIB))
    _require(tree and tree[0] == kind, f"Expected a {kind} source.")
    return tree


def _atom(node, index):
    _require(isinstance(node, list) and len(node) > index and type(node[index]) is str,
             "Missing or ambiguous KiCad field.")
    return sx.unquote(node[index])


def _field(node, key):
    field = sx.one(node, key)
    _require(field and len(field) == 2, f"Expected one {key} field.")
    return _atom(field, 1)


def _flag(node, key):
    value = _field(node, key)
    _require(value in ("yes", "no"), f"Unsupported {key} flag.")
    return value == "yes"


def _layers(board):
    table = sx.one(board, "layers")
    _require(table and len(table) <= 130, "Missing or oversized PCB layer table.")
    copper, names, ids = [], set(), set()
    for row in table[1:]:
        name = _atom(row, 1)
        _require(len(row) in (3, 4) and _atom(row, 0).isdecimal() and row[0] not in ids
                 and name not in names, "Ambiguous PCB layer declaration.")
        if _atom(row, 2) in {"signal", "power", "mixed", "jumper"}:
            _require(len(copper) == len(names), "Copper layers must precede technical layers.")
            copper.append(name)
        else:
            _require(row[2] == "user" and not name.endswith(".Cu"), "Unrecognized PCB layer type.")
        names.add(name)
        ids.add(row[0])
    expected = ["F.Cu", *(f"In{i}.Cu" for i in range(1, len(copper) - 1)), "B.Cu"]
    _require(2 <= len(copper) <= 32 and len(copper) % 2 == 0 and copper == expected,
             "Only contiguous, canonically named 2–32-layer copper stacks are supported.")
    _require("Edge.Cuts" in names, "The PCB has no enabled Edge.Cuts layer.")
    layers = {}
    for i, name in enumerate(copper, 1):
        side = "Top" if i == 1 else "Bot" if i == len(copper) else "Inr"
        function = f"Copper,L{i},{side}"
        layers[name] = (function, function, "Positive")
    layers.update((name, data) for name, data in TECH_LAYERS.items() if name in names)
    return copper, layers


def plot_layers(board_path):
    """Return canonical CLI layer arguments for the enabled PCB stack in this review."""
    return list(_layers(_tree(board_path, "kicad_pcb"))[1])


def _properties(item):
    values = {}
    for prop in sx.children(item, "property"):
        name = _atom(prop, 1)
        if name in {"Reference", "Value", "Footprint"}:
            _require(name not in values, f"Duplicate {name} property.")
            value = _atom(prop, 2)
            _require(value.isprintable() or not value, f"Nonprinting {name} requires BOM text expansion.")
            _require("${" not in value and len(value) <= 4096, f"Expanded or oversized {name} is unsupported.")
            values[name] = value
    return values


def _file_set(folder, max_count, max_bytes):
    folder = provenance.canonical(Path(folder).absolute())
    _require(folder.is_dir(), "An export directory is missing.")
    result, size = {}, 0
    for path in folder.iterdir():
        _require(len(result) < max_count and not path.is_symlink() and path.is_file(),
                 "Unexpected entry or too many files in export directory.")
        size += path.stat().st_size
        _require(size <= max_bytes, "Export directory exceeds the readback byte limit.")
        result[path.name] = path
    return result


def _unique_json(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "Duplicate key in Gerber job.")
    return obj


def _project_attribute(source, project):
    # KiCad derives the Gerber GUID from the first 15 characters of the PCB
    # filename (extension included), interleaving the UUID version/variant.
    raw = "".join(f"{ord(c) & 255:02x}" for c in source.name.ljust(15, "X")[:15])
    guid = f"{raw[:8]}-{raw[8:12]}-4{raw[12:15]}-9{raw[15:18]}-{raw[18:30]}"
    _require(isinstance(project, dict) and project.get("Name") == source.stem and project.get("GUID") == guid
             and isinstance(project.get("Revision"), str), "Gerber job project identity differs.")
    def ascii_field(text):
        escaped = text.replace(",", "_").replace("*", r"\u002A").replace("%", r"\u0025")
        return "".join(c if c.isascii() else "_" for c in escaped)
    return ",".join((ascii_field(source.stem), guid, ascii_field(project["Revision"])))


def _position(item, name="at", angle=False):
    row = sx.one(item, name)
    _require(row and len(row) in ((3, 4) if angle else (3,)), f"Malformed PCB {name}.")
    x, y = (sx.coordinate_units(_atom(row, n), NM) for n in (1, 2))
    if not angle:
        return x, y
    degrees = sx.coordinate_units(_atom(row, 3), 1000) / 1000 if len(row) == 4 else 0
    return x, y, degrees


def _nearest_nm(value):
    # KiROUND uses llround, including exact half-nm ties away from zero.
    fraction, integer = math.modf(abs(value))
    magnitude = int(integer) + (fraction >= 0.5)
    return -magnitude if value < 0 else magnitude


def _rotate(x, y, degrees):
    angle = degrees % 360
    if angle % 90 == 0:
        return ((x, y), (y, -x), (-x, -y), (-y, x))[int(angle // 90)]
    if angle % 90 == 45:
        # EDA_ANGLE uses the same sqrt(1/2) value for both diagonals.
        diagonal = math.sqrt(0.5)
        c = diagonal if angle in (45, 315) else -diagonal
        s = diagonal if angle in (45, 135) else -diagonal
    else:
        rad = math.radians(angle)
        c, s = math.cos(rad), math.sin(rad)
    return _nearest_nm(y * s + x * c), _nearest_nm(y * c - x * s)


def _world(point, pose):
    x, y = _rotate(*point, pose[2])
    return x + pose[0], y + pose[1]


def _edge(a, b):
    return (a, b) if a <= b else (b, a)


def _curve_key(start, end, sense):
    # Preserve which side of a chord carries the arc even when KiCad reverses
    # the order of a contour. Board coordinates have downward-positive Y.
    return (*_edge(start, end), sense if start <= end else -sense)


def _profile(board):
    # The centerlines and cutouts must match. Native DRC supplies the design's
    # board-outline tolerances and the rest of its outline validity checks.
    endpoints, straight, arcs = Counter(), Counter(), {}
    def arc(start, middle, end):
        determinant = (middle[0] - start[0]) * (end[1] - start[1]) - (middle[1] - start[1]) * (end[0] - start[0])
        _require(determinant, "Degenerate source arc on Edge.Cuts.")
        key = _curve_key(start, end, 1 if determinant > 0 else -1)
        _require(key not in arcs, "Overlapping endpoints on curved Edge.Cuts tracks are unsupported.")
        arcs[key] = middle
        endpoints.update((start, end))

    items = [(board, (0, 0, 0))]
    items.extend((fp, _position(fp, angle=True)) for fp in sx.children(board, "footprint"))
    for parent, pose in items:
        for item in parent:
            if not isinstance(item, list) or not item or not sx.one(item, "layer") or _field(item, "layer") != "Edge.Cuts":
                continue
            kind = item[0]
            if kind in ("gr_arc", "fp_arc"):
                arc(*(_world(_position(item, key), pose) for key in ("start", "mid", "end")))
                continue
            if kind in ("gr_circle", "fp_circle"):
                center, point = _world(_position(item, "center"), pose), _world(_position(item, "end"), pose)
                radius = round(math.dist(center, point))
                _require(radius > 0, "Zero-radius circle on Edge.Cuts.")
                cx, cy = center
                for half in (-radius, radius):
                    arc((cx - radius, cy), (cx, cy + half), (cx + radius, cy))
                continue
            if kind in ("gr_line", "fp_line", "gr_rect", "fp_rect"):
                a, b = _position(item, "start"), _position(item, "end")
                if kind.endswith("_rect"):
                    chain = [a, (b[0], a[1]), b, (a[0], b[1]), a]
                else:
                    chain = [a, b]
            elif kind in ("gr_poly", "fp_poly"):
                rows = sx.one(item, "pts", [])[1:]
                _require(len(rows) >= 3 and all(row[:1] == ["xy"] and len(row) == 3 for row in rows),
                         "Only straight PCB polygon vertices are supported on Edge.Cuts.")
                points = [(sx.coordinate_units(row[1], NM), sx.coordinate_units(row[2], NM)) for row in rows]
                chain = points + [points[0]]
            else:
                raise ValueError(f"Unsupported outline item on Edge.Cuts: {kind}.")
            for start, end in zip(chain, chain[1:]):
                start, end = _world(start, pose), _world(end, pose)
                if start == end:
                    continue
                endpoints.update((start, end))
                straight[_edge(start, end)] += 1
    _require(endpoints and all(n == 2 for n in endpoints.values()) and all(n == 1 for n in straight.values()),
             "Captured PCB outline is missing, open or branched.")
    return straight, arcs


GERBER_POINT = re.compile(r"X(-?\d{1,10})Y(-?\d{1,10})(?:I(-?\d{1,10})J(-?\d{1,10}))?D0([123])\*")


def _x2_value(value):
    # KiCad's 10.0.8 standard Gerber writer escapes four reserved characters
    # and non-ASCII BMP characters. Refuse forms that can lose identity.
    _require((not value or value.isprintable()) and not (value.startswith('"') and value.endswith('"'))
             and all(ord(c) <= 0xffff for c in value), "Unsupported quoted or non-BMP Gerber pad identity.")
    return "".join(f"\\u{ord(c):04X}" if c in "\\,%*" or not c.isascii() else c for c in value)


def _copper_net(item, net_names, empty):
    row = sx.one(item, "net")
    value = ""
    if row is not None:
        if len(row) == 3:
            value = _atom(row, 2)
            _require(net_names.get(_atom(row, 1)) == value, "PCB copper item's net number and name disagree.")
        else:
            value = _field(item, "net")
            if not row[1].startswith('"') and value.isdecimal():
                _require(value in net_names, "Unknown PCB copper net number.")
                value = net_names[value]
    _require(value != "N/C", "The literal net name N/C is ambiguous with KiCad's unconnected Gerber pad name.")
    return _x2_value(value) if value else empty


def _pad_copper_layers(pad, copper):
    field = sx.one(pad, "layers")
    _require(field and len(field) >= 2, "Missing PCB pad layer set.")
    selected = {_atom(field, i) for i in range(1, len(field))}
    _require("*" not in selected and not any(n.endswith(".Cu") and n not in {*copper, "*.Cu", "F&B.Cu", "*In.Cu"} for n in selected),
             "Unsupported copper layer mask on a PCB pad.")
    result = set(copper).intersection(selected)
    if "*.Cu" in selected:
        result.update(copper)
    if "F&B.Cu" in selected:
        result.update(("F.Cu", "B.Cu"))
    if "*In.Cu" in selected:
        result.update(copper[1:-1])
    return result


def _unplated_drill_only(pad, size, offset):
    # The stock FlashLayer skips copper only for these hole-covering NPTH
    # geometries. A real copper washer needs separate aperture qualification.
    drill = sx.one(pad, "drill", [])
    values = [v for v in drill[1:] if isinstance(v, str)]
    if offset != (0, 0):
        return False
    if _atom(pad, 3) == "circle" and len(values) == 1:
        return sx.coordinate_units(values[0], NM) >= size[0]
    if _atom(pad, 3) == "oval" and values[:1] == ["oval"]:
        _require(len(values) in (2, 3), "Unsupported pad drill dimensions.")
        return sx.coordinate_units(values[1], NM) >= size[0] and sx.coordinate_units(values[-1], NM) >= size[1]
    return False


def _pad_aperture(pad, shape, size, angle):
    if shape == "circle":
        _require(size[0] == size[1], "An unequal-diameter circular pad needs separate artwork review.")
        return ("C", size[0])
    if shape in ("rect", "oval") and angle % 90 == 0:
        dx, dy = size if angle % 180 == 0 else size[::-1]
        return ("R" if shape == "rect" else "O", dx, dy)
    if shape == "roundrect":
        raw = _field(pad, "roundrect_rratio") if sx.one(pad, "roundrect_rratio") else "0.25"
        _require(len(raw) <= 128 and re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", raw),
                 "Invalid rounded copper pad radius ratio.")
        ratio = float(raw)
        _require(0 <= ratio <= 0.5, "Rounded copper pad radius ratio falls outside KiCad's supported range.")
        radius = _nearest_nm(min(size) * ratio)
        # GERBER_PLOTTER::writeApertureList uses integer halves and keeps a 10 nm
        # minimum offset for each corner. The macro coordinates are local Gerber XY.
        hx, hy = (max(10, extent // 2 - radius) for extent in size)
        corners = tuple(_rotate(x, y, -angle) for x, y in ((-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)))
        return ("RoundRect", radius, corners)
    # For these rotated macros the D03 origin, aperture family and role are checked.
    return ({"rect": "RotRect", "oval": "HorizOval"}[shape],)


def _net_names(board):
    net_names = {"0": ""}
    for row in sx.children(board, "net"):
        key, name = _atom(row, 1), _atom(row, 2)
        _require(net_names.get(key, name) == name, "Ambiguous PCB net mapping for copper artwork.")
        net_names[key] = name
    return net_names


def _source_pad_flashes(board, copper, net_names):
    flashes = {layer: Counter() for layer in copper}
    count = 0
    for fp in sx.children(board, "footprint"):
        pose, ref = _position(fp, angle=True), _properties(fp).get("Reference")
        _require(ref, "A copper pad footprint lacks its reference.")
        for pad in sx.children(fp, "pad"):
            layers = _pad_copper_layers(pad, copper)
            if not layers:
                continue
            _require(not sx.one(pad, "padstack") and not sx.one(fp, "stackup"),
                     f"{ref} has an unsupported per-layer padstack or footprint layer remap.")
            number, kind, shape = (_atom(pad, n) for n in (1, 2, 3))
            size = _position(pad, "size")
            _require(min(size) > 0, f"{ref} has a zero-sized copper pad.")
            drill = sx.one(pad, "drill", [])
            offset = _position(drill, "offset") if sx.one(drill, "offset") else (0, 0)
            if kind == "np_thru_hole":
                _require(_unplated_drill_only(pad, size, offset), f"Unplated copper washer on {ref} requires a separate pad review.")
                continue
            _require(kind in ("smd", "thru_hole") and number and shape in {"circle", "rect", "oval", "roundrect"}
                     and not sx.one(pad, "chamfer"), f"{ref} has an unsupported copper pad type, number or shape.")
            _require(kind != "smd" or layers <= {"F.Cu", "B.Cu"}, f"Internal SMD copper on {ref} requires a separate pad review.")
            _require(sx.one(pad, "remove_unused_layers") in (None, ["remove_unused_layers", "no"])
                     and not sx.one(pad, "zone_layer_connections"), f"{ref} has connectivity-dependent pad annuli.")
            prop = sx.one(pad, "property")
            _require(prop is None or _atom(prop, 1) in ("pad_prop_pressfit", "pad_prop_mechanical"),
                     f"{ref} has a special fabrication pad aperture outside this review.")
            net = _copper_net(pad, net_names, "N/C")
            function = _x2_value(_field(pad, "pinfunction")) if sx.one(pad, "pinfunction") else ""
            role = "ComponentPad" if kind == "thru_hole" else "SMDPad,CuDef"
            x, y, angle = _position(pad, angle=True)
            origin = _world((x, y), pose)
            center = _world(offset, (*origin, angle))
            aperture = _pad_aperture(pad, shape, size, angle)
            for layer in layers:
                external = layer in ("F.Cu", "B.Cu")
                identity = (_x2_value(ref), _x2_value(number), function) if external else (_x2_value(ref),)
                flashes[layer][(identity, net, center, role, aperture)] += 1
                count += 1
            _require(count <= MAX_COMMANDS, "Captured PCB exceeds the copper pad flash review limit.")
    vias = Counter()
    for via in sx.children(board, "via"):
        _require(not sx.one(via, "padstack") and not sx.one(via, "zone_layer_connections")
                 and sx.one(via, "remove_unused_layers") in (None, ["remove_unused_layers", "no"]),
                 "Per-layer or connectivity-dependent via lands require a separate artwork review.")
        diameter = sx.coordinate_units(_field(via, "size"), NM)
        _require(diameter > 0, "Inherited via land diameter requires native rule resolution.")
        vias[(_position(via), _copper_net(via, net_names, ""), ("C", diameter))] += 1
    return flashes, vias


def _object_attribute(line, attributes):
    if line == "%TD*%":
        attributes.clear()
    elif line.startswith("%TD."):
        attributes.pop(line[4:-2], None)
    elif line.startswith("%TO."):
        fields = line[4:-2].split(",")
        name, values = fields[0], fields[1:]
        if name in ("P", "C", "N"):
            if values:
                _require((name == "P" and len(values) in (2, 3)) or (name != "P" and len(values) == 1),
                         "Malformed X2 component, pin or net attribute.")
                attributes[name] = values
            else:
                attributes.pop(name, None)


def _pad_flash(layer, expected, objects, role, aperture, pos, dark, vias):
    if role == "ViaPad" and not ({"P", "C"} & objects.keys()):
        net = objects.get("N")
        key = (pos, net[0] if net else None, aperture)
        _require(dark and vias[key] > 0, f"{layer} has an unregistered copper via flash, net or land diameter.")
        vias[key] -= 1
        if vias[key] == 0:
            del vias[key]
        return
    external = layer in ("F.Cu", "B.Cu")
    pin, component, net = objects.get("P"), objects.get("C"), objects.get("N")
    _require(dark and role in {"ComponentPad", "SMDPad,CuDef"} and net
             and (bool(pin) and not component if external else bool(component) and not pin),
             f"{layer} contains an unattributed or unsupported copper pad flash.")
    identity = (pin[0], pin[1], pin[2] if len(pin) == 3 else "") if external else tuple(component)
    key = (identity, net[0], pos, role, aperture)
    if expected[key] <= 0 and aperture and aperture[0] == "RoundRect":
        label = f"{identity[0]} pad {identity[1]}" if external else f"{identity[0]} pad"
        raise ValueError(f"{layer} rounded copper flash for {label} differs from the captured pad identity, net, "
                         "position, radius or corners, or is duplicated.")
    _require(expected[key] > 0, f"{layer} has an unexpected, duplicate or misregistered copper pad flash.")
    expected[key] -= 1
    if expected[key] == 0:
        del expected[key]


def _artwork(path, layer, attrs, project_attribute, profile, required_ink, tracks, regions, pad_flashes, via_flashes):
    _, function, polarity = attrs
    lines = _lines(path, 16 * MIB)
    _require(0 < len(lines) <= MAX_COMMANDS and lines[-1] == "M02*" and lines.count("M02*") == 1,
             f"{layer} Gerber is missing, oversized or unterminated.")
    def attributes(prefix):
        return [line[len(prefix):-2] for line in lines if line.startswith(prefix) and line.endswith("*%")]
    _require(attributes("%TF.FileFunction,") == [function], f"{layer} Gerber X2 file function differs.")
    _require(attributes("%TF.FilePolarity,") == ([] if layer == "Edge.Cuts" else [polarity]),
             f"{layer} Gerber X2 file polarity differs.")
    _require(attributes("%TF.ProjectId,") == [project_attribute], f"{layer} Gerber project identity differs.")
    _require(attributes("%TF.GenerationSoftware,") == [f"KiCad,Pcbnew,{VERSION}"]
             and attributes("%TF.SameCoordinates,") == ["Original"], f"{layer} Gerber generator or origin differs.")
    for prefix, expected in (("%MO", "%MOMM*%"), ("%FS", "%FSLAX46Y46*%")):
        _require([line for line in lines if line.startswith(prefix)] == [expected], f"{layer} Gerber format differs.")
    _require(lines.count("G04 APERTURE END LIST*") == 1 and lines.count("G04 APERTURE LIST*") == 1,
             f"{layer} Gerber aperture table is incomplete.")
    split = lines.index("G04 APERTURE END LIST*")
    _require(lines.index("G04 APERTURE LIST*") < split and
             [line for line in lines[:split] if line.startswith("%LP")] == ["%LPD*%"], f"{layer} Gerber initial polarity differs.")
    definitions, roles, apertures, macros, role = {}, {}, {}, set(), None
    macro = None
    primitive_index = 0
    for line in lines[:split]:
        if pad_flashes is not None and macro is None:
            _require(line.count("*") == 1, f"{layer} copper aperture header contains a compound command.")
        if macro is not None:
            end = line.endswith("*%")
            command = line[:-1] if end else line
            _require("%" not in command, f"{layer} Gerber macro contains an unexpected delimiter.")
            if pad_flashes is not None and macro == "RoundRect":
                _require(command.endswith("*") and command.count("*") == 1,
                         f"{layer} RoundRect copper macro contains a compound or unterminated primitive.")
                if not command.startswith("0 "):  # A single Gerber macro comment primitive.
                    _require(primitive_index < len(ROUNDRECT_PRIMITIVES)
                             and command[:-1] == ROUNDRECT_PRIMITIVES[primitive_index],
                             f"{layer} RoundRect copper macro differs from KiCad's rounded pad primitives.")
                    primitive_index += 1
                if end:
                    _require(primitive_index == len(ROUNDRECT_PRIMITIVES),
                             f"{layer} RoundRect copper macro omits a rounded pad primitive.")
            if end:
                macro = None
        elif line.startswith("%AM") and line.endswith("*"):
            macro = line[3:-1]
            _require(macro not in macros and macro not in ("C", "O", "R", "P"), f"{layer} has an ambiguous Gerber aperture macro.")
            macros.add(macro)
            primitive_index = 0
        elif line.startswith("%TA.AperFunction,") and line.endswith("*%"):
            role = line[len("%TA.AperFunction,"):-2]
        elif line in ("%TD*%", "%TD.AperFunction*%"):
            role = None
        elif line.startswith("%ADD"):
            match = re.fullmatch(r"%ADD([1-9]\d{1,4})([A-Za-z_][\w.]*),?([^*]*)\*%", line)
            _require(match and match[1] not in definitions, f"{layer} Gerber aperture definition is invalid.")
            # A stock straight track uses a solid circular aperture of its board width.
            diameter = match[3] if match[2] == "C" and re.fullmatch(r"[0-9]{1,4}\.\d{1,6}", match[3]) else None
            definitions[match[1]] = sx.coordinate_units(diameter, NM) if diameter else None
            roles[match[1]] = role
            if pad_flashes is not None and role == "ViaPad":
                _require(diameter, f"{layer} via lands require a solid circular aperture.")
                apertures[match[1]] = ("C", definitions[match[1]])
            if pad_flashes is not None and role in ("ComponentPad", "SMDPad,CuDef"):
                name, params = match[2], match[3].split("X")
                if name in ("C", "O", "R"):
                    _require(len(params) == (1 if name == "C" else 2), f"{layer} has an unsupported compound pad aperture.")
                    apertures[match[1]] = (name, *(sx.coordinate_units(p, NM) for p in params))
                else:
                    _require(name in {"RoundRect", "RotRect", "HorizOval"} and name in macros and match[3],
                             f"{layer} has an unsupported or undeclared pad aperture macro.")
                    if name == "RoundRect":
                        _require(len(params) == 10 and params[-1] == "0"
                                 and all(re.fullmatch(r"-?[0-9]{1,4}\.[0-9]{6}", p) for p in params[:-1]),
                                 f"{layer} RoundRect aperture needs the stock radius, four corner centers and final zero.")
                        values = [sx.coordinate_units(p, NM) for p in params[:-1]]
                        apertures[match[1]] = (name, values[0], tuple(zip(values[1::2], values[2::2])))
                    else:
                        apertures[match[1]] = (name,)
        elif pad_flashes is not None:
            _require(line in ("%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G01*", "G75*")
                     or (line.startswith("%TF.") and line.endswith("*%") and "*" not in line[:-2])
                     or (line.startswith("G04 ") and line.endswith("*") and "*" not in line[:-1]),
                     f"{layer} contains an unsupported copper command before its aperture table ends.")
    _require(macro is None, f"{layer} Gerber aperture macro is unterminated.")
    ink = Counter()
    endpoints, edges, curves = Counter(), Counter(), {}
    selected, last, region, interpolation = None, None, False, "G01*"
    dark, has_ink = True, False
    missing = tracks.copy()
    missing_regions = regions.copy()
    refill_review = (f"In your working PCB, choose Fill All Zones and inspect {layer}. "
                     "Choose Check current PCB to review the updated drawings. Use Save a Copy to keep the refilled board.")
    missing_pads = pad_flashes.copy() if pad_flashes is not None else None
    objects = {}
    remaining_vias = via_flashes.copy() if pad_flashes is not None else None
    region_role = region_net = None
    contour = None
    for line in lines[split + 1:-1]:
        if missing_pads is not None:
            _require(line.count("*") == 1, f"{layer} contains an unsupported compound copper command.")
        if line in ("G01*", "G02*", "G03*"):
            interpolation = line
        elif line in ("G36*", "G37*"):
            _require(region == (line == "G37*") and layer != "Edge.Cuts", f"{layer} Gerber region is unsupported or unbalanced.")
            region = line == "G36*"
            if missing_pads is not None:
                if region:
                    _require(dark, f"{layer} contains clear copper that needs a composite image check.")
                    _require("P" not in objects and "C" not in objects
                             and region_role not in ("ComponentPad", "SMDPad,CuDef", "ViaPad"),
                             f"{layer} has an unsupported region-based device pad or via land.")
                    _require(region_role in ("Conductor", "NonConductor"),
                             f"{layer} has an unregistered copper region or aperture role.")
                    region_net = objects.get("N", [None])[0]
                    _require(bool(region_net) == (region_role == "Conductor") and (region_net or "N" not in objects),
                             f"{layer} copper region has the wrong net or role.")
                    contour = []
                else:
                    _require(contour and contour[0] == contour[-1], f"{layer} copper region is open.")
                    key = (region_net, _contour(contour))
                    _require(missing_regions, f"{layer} plot contains an additional copper fill contour compared with "
                             f"the captured PCB. {refill_review}")
                    _require(missing_regions[key] > 0,
                             f"{layer} copper region differs from the captured zone fill. {refill_review}")
                    missing_regions[key] -= 1
                    if not missing_regions[key]:
                        del missing_regions[key]
                    contour = None
        elif line in ("%LPD*%", "%LPC*%"):
            dark = line == "%LPD*%"
            _require(dark or layer != "Edge.Cuts", "Clear-polarity contour on the Gerber profile.")
            _require(dark or missing_pads is None, f"{layer} contains clear copper that needs a composite image check.")
        elif line.startswith(("%TO.", "%TD")) and line.endswith("*%"):
            if missing_pads is not None:
                _require(contour is None, f"{layer} copper region attributes changed during exposure.")
                _object_attribute(line, objects)
                if line in ("%TD*%", "%TD.AperFunction*%"):
                    region_role = None
        elif line.startswith("%TA.AperFunction,") and line.endswith("*%"):
            _require(contour is None, f"{layer} copper region aperture changed during exposure.")
            region_role = line[len("%TA.AperFunction,"):-2]
        elif line == "G75*" or (line.startswith(("G04 ", "%TA.")) and line.endswith(("*", "*%"))):
            continue
        elif (tool := re.fullmatch(r"D([1-9]\d{1,4})\*", line)):
            _require(tool[1] in definitions, f"{layer} Gerber selects an undefined aperture.")
            selected = tool[1]
        else:
            pt = GERBER_POINT.fullmatch(line)
            _require(pt, f"{layer} contains an unsupported Gerber drawing command.")
            pos = int(pt[1]), -int(pt[2])  # board-file coordinate system
            op = pt[5]
            if contour is not None:
                _require(op == ("1" if contour else "2") and (not contour or interpolation == "G01*") and pt[3] is None,
                         f"{layer} has a curved or multiple-path copper region outside the captured straight contour.")
                contour.append(pos)
            if op == "1":
                _require(last is not None and (selected or region), f"{layer} has an incomplete Gerber stroke.")
                _require((pt[3] is None) == (interpolation == "G01*"), f"{layer} arc interpolation differs.")
                if pad_flashes is not None:
                    pad_roles = ("ComponentPad", "SMDPad,CuDef", "ViaPad")
                    _require(not ("P" in objects or region_role in pad_roles
                                  or (not region and roles[selected] in pad_roles)),
                             f"{layer} has an unsupported stroked or region-based device pad or via land.")
                    if not region:
                        _require(dark and interpolation == "G01*" and last != pos and definitions[selected]
                                 and roles[selected] == "Conductor" and region_role is None and set(objects) == {"N"},
                                 f"{layer} has an unsupported straight copper track exposure, aperture role or net attribute.")
                        track = (objects["N"][0], *_edge(last, pos), definitions[selected])
                        _require(missing[track] > 0, f"{layer} has an unexpected straight copper track, net, position, width or duplicate.")
                        missing[track] -= 1
                        if not missing[track]:
                            del missing[track]
                if last != pos or pt[3] is not None:
                    ink["draws"] += 1
                    has_ink |= dark
                    if layer == "Edge.Cuts":
                        endpoints.update((last, pos))
                        if pt[3] is None:
                            edges[_edge(last, pos)] += 1
                        else:
                            key = _curve_key(last, pos, 1 if interpolation == "G02*" else -1)
                            _require(key not in curves, "Duplicate curved Gerber profile stroke.")
                            curves[key] = (last[0] + int(pt[3]), last[1] - int(pt[4]))
            elif op == "3":
                _require(selected and not region and layer != "Edge.Cuts", f"{layer} Gerber flash is unsupported.")
                if missing_pads is not None:
                    _pad_flash(layer, missing_pads, objects, roles[selected], apertures.get(selected), pos, dark, remaining_vias)
                ink["flashes"] += 1
                has_ink |= dark
            last = pos
    _require(not region, f"{layer} Gerber region was not closed.")
    if layer == "Edge.Cuts":
        _require(endpoints and all(n == 2 for n in endpoints.values()), "Gerber profile is missing, open or branched.")
        straight, arcs = profile
        _require(edges == straight and curves.keys() == arcs.keys(), "Gerber profile differs from the captured PCB contours.")
        for key, center in curves.items():
            # Endpoints and I/J are printed at integer nm. Check the source's
            # third point on the same directed sweep, at that output precision.
            radii = [math.dist(center, pt) for pt in (*key[:2], arcs[key])]
            _require(max(radii) - min(radii) <= 2, "Gerber arc center or radius differs from the captured PCB contour.")
    _require(not missing_regions, f"{layer} Gerber omits a captured copper fill contour. {refill_review}")
    if layer in required_ink:
        _require(has_ink, f"{layer} Gerber has no artwork for features on the captured board.")
    _require(not missing, f"{layer} Gerber omits a captured straight copper track, position or width.")
    _require(not missing_pads, f"{layer} Gerber omits a captured copper pad flash.")
    _require(not remaining_vias, f"{layer} Gerber omits a through-via copper land.")
    pad_count = sum(pad_flashes.values()) if pad_flashes is not None else 0
    external = layer in ("F.Cu", "B.Cu")
    return {"layer": layer, "file": path.name, "file_function": function, "draws": ink["draws"],
            "flashes": ink["flashes"], "verified_straight_tracks": sum(tracks.values()),
            "verified_external_pad_identities": pad_count if external else 0,
            "verified_through_via_lands": sum(via_flashes.values()) if pad_flashes is not None else 0,
            "verified_inner_pad_registrations": 0 if external else pad_count}


def _contour(points):
    # Keep the entire traversal, including bridges into and out of thermal or hole boundaries.
    # A cyclic shift or reversal of the whole closed path preserves its filled area.
    if len(points) > 1 and points[0] == points[-1]:
        points = points[:-1]
    counts = Counter(points)
    anchor = min((p for p in counts if counts[p] == 1), default=None)
    _require(len(counts) >= 3 and anchor is not None and all(a != b for a, b in zip(points, points[1:])),
             "A degenerate or ambiguous copper fill contour needs a separate artwork review.")
    i = points.index(anchor)
    forward = tuple(points[i:] + points[:i])
    return min(forward, (forward[0], *reversed(forward[1:])))


def _zone_regions(zone, regions, net_names):
    for poly in sx.children(zone, "filled_polygon"):
        layer = _field(poly, "layer")
        if layer not in regions:
            continue
        names = [n[0] for n in poly[1:] if isinstance(n, list) and n]
        _require(len(names) == len(poly) - 1 and names.count("pts") == names.count("layer") == 1
                 and names.count("island") <= 1 and set(names) <= {"pts", "layer", "island"},
                 "An unresolved copper fill boundary or hole needs a separate artwork review.")
        pts = sx.one(poly, "pts")
        _require(all(isinstance(n, list) and len(n) == 3 and n[0] == "xy" for n in pts[1:]),
                 "Only complete straight-sided copper fill contours can be compared.")
        points = [(sx.coordinate_units(_atom(p, 1), NM), sx.coordinate_units(_atom(p, 2), NM)) for p in pts[1:]]
        island = sx.one(poly, "island")
        _require(island in (None, ["island", "yes"], ["island", "no"]), "Unexpected copper fill island role.")
        # KiCad plots an isolated island from a copy of the zone whose net has been cleared.
        net = None if island == ["island", "yes"] else _copper_net(zone, net_names, None)
        regions[layer][(net, _contour(points))] += 1


def _required_ink(board, copper, net_names):
    required = {"Edge.Cuts"}
    tracks = {name: Counter() for name in copper}
    regions = {name: Counter() for name in copper}
    setup = sx.one(board, "setup", [])
    def shrinking(scopes, keys):
        return any(_field(scope, key).startswith("-") for scope in scopes for key in keys if sx.one(scope, key))
    def require_pad_layers(pad, footprint):
        layers = {_atom(row, i) for row in sx.children(pad, "layers") for i in range(1, len(row))}
        if "*.Cu" in layers:
            layers.update(copper)
        if "F&B.Cu" in layers:
            layers.update(("F.Cu", "B.Cu"))
        if _atom(pad, 2) != "np_thru_hole" and not sx.one(pad, "padstack") and sx.one(pad, "remove_unused_layers") in (None, ["remove_unused_layers", "no"]):
            required.update(layers & set(copper))
        for coating, keys in (("Mask", ("pad_to_mask_clearance", "solder_mask_margin")),
                              ("Paste", ("pad_to_paste_clearance", "pad_to_paste_clearance_ratio", "solder_paste_margin", "solder_paste_margin_ratio"))):
            if not shrinking((setup, footprint, pad), keys):
                for side in ("F", "B"):
                    if layers & {f"{side}.{coating}", f"*.{coating}"}:
                        required.add(f"{side}.{coating}")

    for part in [board, *sx.children(board, "footprint")]:
        for item in part:
            if not isinstance(item, list) or not item:
                continue
            kind = item[0]
            if kind in {"segment", "arc", "gr_line", "fp_line", "gr_arc", "fp_arc", "gr_rect", "fp_rect",
                        "gr_circle", "fp_circle", "gr_poly", "fp_poly"}:
                layers = sx.one(item, "layers") or sx.one(item, "layer")
                _require(layers and len(layers) >= 2, "Missing layer on a PCB track or graphic.")
                names = {_atom(layers, i) for i in range(1, len(layers))}
                required.update(names)
                if kind == "segment":
                    cu = names.intersection(copper)
                    _require(part is board and len(cu) == 1, "Ambiguous copper layer on a straight track.")
                    a, b = _position(item, "start"), _position(item, "end")
                    width = sx.coordinate_units(_field(item, "width"), NM)
                    _require(a != b and width > 0, "Zero-length or zero-width copper tracks need separate artwork review.")
                    tracks[cu.pop()][(_copper_net(item, net_names, ""), *_edge(a, b), width)] += 1
                elif names.intersection(copper):
                    raise ValueError("Copper arcs and graphical copper shapes require a separate artwork review.")
            elif kind == "pad" and _atom(item, 2) in ("smd", "thru_hole", "np_thru_hole"):
                # With annular removal/per-layer custom padstacks, individual
                # copper layers can genuinely have no flashed annulus.
                require_pad_layers(item, part)
            elif kind == "via" and not sx.one(item, "padstack") and sx.one(item, "remove_unused_layers") in (None, ["remove_unused_layers", "no"]):
                required.update(copper)
            elif kind == "zone":
                _require(part is board or not sx.children(item, "filled_polygon"),
                         "Footprint-local filled copper needs a separate artwork review.")
                _zone_regions(item, regions, net_names)
                required.update(_field(poly, "layer") for poly in sx.children(item, "filled_polygon") if sx.children(poly, "pts"))
            elif kind != "footprint" and sx.one(item, "layer") and _atom(sx.one(item, "layer"), 1) in copper:
                raise ValueError(f"Copper artwork from {kind} requires a separate source geometry review.")
    return required, tracks, regions


def _gerbers(board, source, folder, copper, layers):
    files = _file_set(folder, len(layers) + 1, 64 * MIB)
    jobs = [p for p in files.values() if p.suffix == ".gbrjob"]
    _require(len(jobs) == 1, "Expected one Gerber job file.")
    job = json.loads(_text(jobs[0], MIB), object_pairs_hook=_unique_json)
    _require(isinstance(job, dict), "Invalid Gerber job.")
    specs, rows = job.get("GeneralSpecs"), job.get("FilesAttributes")
    _require(isinstance(specs, dict) and type(specs.get("LayerNumber")) is int
             and specs["LayerNumber"] == len(copper), "Gerber job copper layer count differs from captured PCB.")
    software = job.get("Header", {}).get("GenerationSoftware") if isinstance(job.get("Header"), dict) else None
    _require(software == {"Vendor": "KiCad", "Application": "Pcbnew", "Version": VERSION}, "Unexpected Gerber job generator.")
    size = specs.get("Size")
    _require(isinstance(size, dict) and all(type(size.get(n)) in (int, float) and 0 < size[n] and math.isfinite(size[n]) for n in ("X", "Y")),
             "Gerber job has no positive board outline size.")
    project_attribute = _project_attribute(source, specs.get("ProjectId"))
    stack = job.get("MaterialStackup")
    copper_names = [_atom(row, 3) if len(row) == 4 and row[3] != "hide" else _atom(row, 1)
                    for row in sx.one(board, "layers")[1:len(copper) + 1]]
    _require(isinstance(stack, list) and all(isinstance(row, dict) for row in stack)
             and [row.get("Name") for row in stack if row.get("Type") == "Copper"] == copper_names,
             "Gerber job material stack does not match the captured copper layer names and order.")
    _require(isinstance(rows, list) and len(rows) == len(layers), "Gerber job layer inventory differs.")
    profile = _profile(board)
    net_names = _net_names(board)
    required, tracks, regions = _required_ink(board, copper, net_names)
    pad_flashes, via_flashes = _source_pad_flashes(board, copper, net_names)
    by_function = {attrs[0]: name for name, attrs in layers.items()}
    found, claimed = {}, {jobs[0].name}
    for row in rows:
        _require(isinstance(row, dict) and isinstance(row.get("FileFunction"), str), "Invalid Gerber job layer entry.")
        layer = by_function.get(row["FileFunction"])
        filename = row.get("Path")
        _require(layer is not None and layer not in found and row.get("FilePolarity") == layers[layer][2],
                 "Gerber job file function or polarity does not match the captured layer set.")
        _require(type(filename) is str and filename in files and filename not in claimed and filename.endswith(".gbr"),
                 "Gerber job references an unexpected, repeated or missing file.")
        claimed.add(filename)
        found[layer] = _artwork(files[filename], layer, layers[layer], project_attribute, profile, required,
                                tracks.get(layer, Counter()), regions.get(layer, Counter()), pad_flashes.get(layer), via_flashes)
    _require(claimed == set(files), "Unexpected unlisted Gerber export.")
    return [found[name] for name in layers]


def _um(nm):
    # The stock metric decimal EXCELLON_WRITER formats mm doubles to three places.
    return round(float(format(nm * 1e-6, ".3f")) * 1000)


def _hit(shape, role, diameter, start, end):
    return (shape, role, diameter, *_edge(start, end))


def _source_drills(board):
    holes = {"PTH": Counter(), "NPTH": Counter()}
    def add(kind, role, pos, dims, angle):
        dx, dy = dims
        diameter = _um(min(dx, dy))
        _require(diameter > 0, "Zero or sub-resolution drill size.")
        step = abs(dx - dy) // 2  # KiCad uses integer-nm half-length.
        x, y = _rotate(step if dx > dy else 0, step if dy > dx else 0, angle)
        start = (_um(pos[0] - x), _um(-pos[1] + y))
        end = (_um(pos[0] + x), _um(-pos[1] - y))
        _require(dx == dy or start != end, "Slot endpoints collapse at Excellon resolution.")
        holes[kind][_hit("round" if dx == dy else "slot", role, diameter, start, end)] += 1

    def ordinary_drill(item):
        _require(not any(isinstance(row, list) and row and row[0] in ADVANCED_DRILLS for row in item),
                 "Backdrill, tertiary drill and post-machining are outside this drill review.")
    for via in sx.children(board, "via"):
        ordinary_drill(via)
        _require(not any(isinstance(row, str) and row in {"blind", "buried", "micro"} for row in via[1:])
                 and [_atom(sx.one(via, "layers"), n) for n in (1, 2)] == ["F.Cu", "B.Cu"],
                 "Blind, buried and microvias require a separate layer-span drill review.")
        diameter = sx.coordinate_units(_field(via, "drill"), NM)
        _require(diameter > 0, "Inherited via drill diameter requires native rule resolution.")
        add("PTH", "ViaDrill", _position(via), (diameter, diameter), 0)
    for fp in sx.children(board, "footprint"):
        pose = _position(fp, angle=True)
        for pad in sx.children(fp, "pad"):
            ordinary_drill(pad)
            kind = _atom(pad, 2)
            drill = sx.one(pad, "drill")
            if kind not in ("thru_hole", "np_thru_hole"):
                _require(kind in ("smd", "connect") and (not drill or all(isinstance(x, list) and x[:1] == ["offset"] for x in drill[1:])),
                         "Non-through pad carries an unsupported drill.")
                continue
            _require(drill, "Through pad has no explicit drill.")
            # KiCad stores the copper shape offset under drill. The hole is centered at pad.at.
            numbers = [x for x in drill[1:] if isinstance(x, str)]
            _require(all(isinstance(x, str) or (x[:1] == ["offset"] and len(x) == 3) for x in drill[1:]),
                     "Unknown pad drill geometry.")
            oval = numbers[:1] == ["oval"]
            nums = numbers[1:] if oval else numbers
            _require(len(nums) == 1 or (oval and len(nums) == 2), "Unsupported pad drill dimensions.")
            dx, dy = (sx.coordinate_units(x, NM) for x in (nums[0], nums[-1]))
            x, y, angle = _position(pad, angle=True)
            prop = sx.one(pad, "property", [])
            role = {"pad_prop_castellated": "CastelletedDrill", "pad_prop_pressfit": "ComponentDrill,PressFit"}.get(
                prop[1] if len(prop) == 2 else "", "ComponentDrill")
            add("NPTH" if kind == "np_thru_hole" else "PTH", role, _world((x, y), pose), (dx, dy), angle)
    _require(sum(sum(ctr.values()) for ctr in holes.values()) <= MAX_HITS, "Captured board exceeds drill hit limit.")
    return holes


DRILL_XY = re.compile(r"X(-?\d{1,4}\.\d{1,3})Y(-?\d{1,4}\.\d{1,3})")


def _drill_point(line):
    xy = DRILL_XY.fullmatch(line)
    _require(xy, "Invalid Excellon absolute metric coordinate.")
    return tuple(sx.coordinate_units(n, 1000) for n in xy.groups())


def _drill_file(path, kind, ncu, expected):
    lines = _lines(path, 8 * MIB)
    _require(0 < len(lines) <= MAX_COMMANDS and lines[0] == "M48" and lines[-1] == "M30"
             and lines.count("%") == 1, "Excellon header or termination is incomplete.")
    split = lines.index("%")
    plating = "Plated" if kind == "PTH" else "NonPlated"
    header = lines[1:split]
    header_commands = [line for line in header if not line.startswith((";", "T"))]
    function = f"; #@! TF.FileFunction,{plating},1,{ncu},{kind}"
    _require(header_commands == ["FMAT,2", "METRIC"] and lines[split + 1:split + 3] == ["G90", "G05"]
             and [l for l in header if l.startswith("; #@! TF.FileFunction,")] == [function]
             and f"; #@! TF.GenerationSoftware,Kicad,Pcbnew,{VERSION}" in header
             and "; FORMAT={-:-/ absolute / metric / decimal}" in header, f"{kind} Excellon format, origin or plating differs.")
    role, tools = None, {}
    for line in header:
        if line.startswith("; #@! TA.AperFunction,"):
            prefix = f"; #@! TA.AperFunction,{plating},{kind},"
            _require(role is None and line.startswith(prefix), "Conflicting Excellon tool plating.")
            role = line[len(prefix):]
        elif line.startswith("T"):
            tool = re.fullmatch(r"(T[1-9]\d{0,4})C(\d{1,4}\.\d{3})", line)
            _require(tool and tool[1] not in tools and role in {"ViaDrill", "ComponentDrill", "ComponentDrill,PressFit", "CastelletedDrill"},
                     "Invalid Excellon tool diameter, role or identity.")
            diameter = sx.coordinate_units(tool[2], 1000)
            _require(diameter > 0, "Zero Excellon tool diameter.")
            tools[tool[1]] = (role, diameter)
            role = None
    _require(role is None, "Excellon tool attribute lacks a definition.")
    actual, used, selected, i = Counter(), set(), None, split + 3
    while i < len(lines) - 1:
        line = lines[i]
        if line.startswith("T"):
            _require(line in tools, "Excellon selects an undefined drill tool.")
            selected = line
        else:
            _require(selected is not None, "Excellon hit has no selected tool.")
            if line.startswith("G00"):
                _require(lines[i + 1:i + 2] == ["M15"] and i + 4 < len(lines) and lines[i + 2].startswith("G01")
                         and lines[i + 3:i + 5] == ["M16", "G05"], "Incomplete Excellon routed slot.")
                a, b = _drill_point(line[3:]), _drill_point(lines[i + 2][3:])
                _require(a != b, "Excellon slot has zero travel.")
                shape = "slot"
                i += 4
            else:
                a = b = _drill_point(line)
                shape = "round"
            actual[_hit(shape, *tools[selected], a, b)] += 1
            used.add(selected)
        i += 1
    _require(used == set(tools) and actual == expected,
             f"{kind} drill hits, slots, tool diameters, roles or positions differ from the captured PCB.")
    return {"file": path.name, "round": sum(v for k, v in actual.items() if k[0] == "round"),
            "slots": sum(v for k, v in actual.items() if k[0] == "slot"), "hits": sum(actual.values())}


_ASSEMBLY_NAMES = {n.casefold(): n for n in (
    "Effective tolerance", "Tolerance", "Voltage rating", "Power rating", "Manufacturer", "MPN")}
# Use the same explicit aliases in the snapshot comparison and final readback.
# "MFR" by itself is not a part number.
for _label in ("manufacturer part number", "manufacturer_part_number", "mfr. part #"):
    _ASSEMBLY_NAMES[_label] = "MPN"


def _assembly_fields(item, ref):
    """Read literal declarations only. Keep untrusted fields out of spreadsheet cells."""
    values = {}
    for prop in sx.children(item, "property"):
        name = _ASSEMBLY_NAMES.get(_atom(prop, 1).strip().casefold())
        if not name:
            continue
        value = _atom(prop, 2)
        if not value.strip():
            continue
        _require(value.isprintable() and len(value) <= 160 and "${" not in value,
                 f"Review {name} on {ref}. Use a short, literal assembly field.")
        _require(name not in values or values[name] == value,
                 f"Conflicting {name} fields on {ref}. Check the assembly specification.")
        values[name] = value
    return values


class _AssemblyConflict(ValueError):
    """A confirmed contradiction, distinct from an unsupported BOM comparison."""


def assembly_conflict(board, schematic, *, inventory=None):
    """Give an early reason to pause, never grant routing or output authority."""
    try:
        expected, notes = _part_data(board, schematic)
        if inventory is not None:
            inventory.update(notes, references=sorted(expected))
    except _AssemblyConflict as error:
        return str(error)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        pass  # No conclusion. The full check is still mandatory at delivery.
    return ''


def _part_data(board, schematic):
    _require(not sx.children(schematic, "sheet"), "BOM verification currently requires a single root schematic sheet.")
    _require(not sx.children(schematic, "rule_area"), "Schematic rule-area assembly overrides require separate BOM verification.")
    _require(not sx.children(schematic, "variant") and not sx.children(schematic, "variants"),
             "Review schematic assembly variants before saving manufacturing files.")
    root_path = "/" + _field(schematic, "uuid")
    parts, units, declarations = {}, {}, {}
    for symbol in sx.children(schematic, "symbol"):
        _require(not sx.children(symbol, "variant"), "Check component assembly variants before saving outputs.")
        props = _properties(symbol)
        project = sx.one(sx.one(symbol, "instances", []), "project")
        path = sx.one(project or [], "path")
        _require(path and _atom(path, 1) == root_path and not sx.children(path, "variant"),
                 "Ambiguous schematic instance, hierarchy or assembly variant.")
        ref = _field(path, "reference")
        unit = _field(path, "unit")
        _require(ref == props.get("Reference") and unit == _field(symbol, "unit") and unit.isdecimal() and int(unit) > 0,
                 "Schematic reference or unit differs from the root instance.")
        if ref.startswith("#"):
            continue  # KiCad's SYMBOL_FILTER_NON_POWER excludes pseudo-references from the BOM.
        _require(ref and ref[-1] in "0123456789" and len(ref) <= 128 and {"Value", "Footprint"} <= props.keys(),
                 "Unannotated or incomplete schematic BOM fields.")
        part = (props["Value"], props["Footprint"], _flag(symbol, "in_bom"), _flag(symbol, "on_board"),
                _flag(symbol, "dnp"), _field(symbol, "lib_id"),
                sx.one(symbol, "in_pos_files") is None or _flag(symbol, "in_pos_files"))
        _require(ref not in parts or (parts[ref] == part and unit not in units[ref]),
                 f"Conflicting units, BOM fields or assembly flags for {ref}.")
        if part[2] and not part[4]:
            fields = _assembly_fields(symbol, ref)
            _require(ref not in declarations or declarations[ref] == fields,
                     f"Assembly fields differ between schematic units of {ref}. Review the package.")
            declarations[ref] = fields
        parts[ref] = part
        units.setdefault(ref, set()).add(unit)
        _require(len(parts) <= MAX_PARTS, "Schematic exceeds the BOM component limit.")
    linked, board_only, footprint_fields = set(), [], {}
    for fp in sx.children(board, "footprint"):
        props = _properties(fp)
        ref = props.get("Reference")
        _require(ref and ref not in linked and ref not in board_only, "Duplicate or missing PCB footprint reference.")
        flags = sx.one(fp, "attr", [])[1:]
        _require(not sx.children(fp, "variant"), "PCB assembly variants require separate BOM verification.")
        if "board_only" in flags:
            _require(ref not in parts and ("exclude_from_bom" in flags or "dnp" in flags),
                     f"Board-only footprint {ref} has no unambiguous schematic BOM disposition.")
            board_only.append(ref)
            continue
        _require(ref in parts, f"PCB footprint {ref} has no matching schematic component.")
        value, library, in_bom, on_board, dnp, _, in_positions = parts[ref]
        _require(on_board and value == props.get("Value") and library == _atom(fp, 1),
                 f"PCB footprint, value or on-board status differs for {ref}.")
        if in_bom != ("exclude_from_bom" not in flags) or dnp != ("dnp" in flags):
            side = "schematic" if dnp else "PCB"
            if dnp != ("dnp" in flags):
                detail = f"Only the {side} marks it do not populate."
            else:
                side = "PCB" if in_bom else "schematic"
                detail = f"Only the {side} excludes it from the bill of materials."
            raise _AssemblyConflict(f"PCB and schematic assembly flags differ for {ref}. {detail} "
                                    "Review the symbol and footprint before saving outputs.")
        if not in_positions and "exclude_from_pos_files" not in flags:
            raise _AssemblyConflict(f"{ref} is excluded from positions in the schematic only. Review its PCB position flag.")
        if ref in declarations:
            footprint_fields[ref] = _assembly_fields(fp, ref)
        linked.add(ref)
    _require(linked == {ref for ref, part in parts.items() if part[3]}, "A schematic component is missing from the PCB.")
    expected = {ref: (p[0], p[1], "1") for ref, p in parts.items() if p[2] and not p[4]}
    notes = {"dnp": sorted(r for r, p in parts.items() if p[4]), "excluded_from_bom": sorted(r for r, p in parts.items() if not p[2]),
             "excluded_from_board": sorted(r for r, p in parts.items() if not p[3]), "board_only": sorted(board_only)}
    declarations_by_ref = {}
    for ref, symbol in sorted(declarations.items()):
        footprint = footprint_fields.get(ref, {})
        for key in sorted(symbol.keys() | footprint.keys()):
            both = key in symbol and key in footprint
            if both and symbol[key] != footprint[key]:
                raise _AssemblyConflict(f"{ref} has different {key} values on the PCB and schematic. "
                                        "Resolve them before saving outputs.")
            origin = "both" if both else "schematic only" if key in symbol else "PCB only"
            declarations_by_ref.setdefault(ref, {})[key] = dict(source=origin, value=symbol.get(key, footprint.get(key)))
    if declarations_by_ref:
        notes["assembly_fields"] = declarations_by_ref
    return expected, notes


def _bom(board, schematic, path):
    expected, notes = _part_data(board, schematic)
    reader = csv.reader(io.StringIO(_text(path, 2 * MIB), newline=""), strict=True)
    try:
        _require(next(reader, None) == ["Reference", "Value", "Footprint", "Quantity"], "Unexpected BOM column labels.")
        rows = {}
        for row in reader:
            _require(len(rows) < MAX_PARTS and len(row) == 4 and row[0] not in rows and row[0],
                     "Duplicate, empty, grouped or malformed BOM row.")
            rows[row[0]] = tuple(row[1:])
    except csv.Error as exc:
        raise ValueError("Malformed BOM CSV.") from exc
    _require(rows == expected, "Exported BOM reference, value, footprint or quantity differs from the schematic.")
    return {"file": Path(path).name, "references": sorted(rows), "quantity": len(rows), **notes}


def _position_targets(board):
    """Independent inventory for KiCad's default, SMD-only, no-TH, no-DNP export."""
    expected, omitted, seen = {}, {}, set()
    _require(not sx.children(board, "variant") and not sx.children(board, "variants"),
             "Review assembly variants before exporting positions.")
    for fp in sx.children(board, "footprint"):
        props = _properties(fp)
        ref = props.get("Reference")
        _require(ref and ref.casefold() not in seen and len(seen) < MAX_PARTS,
                 "Check for missing or duplicate placement references.")
        seen.add(ref.casefold())
        _require(not sx.children(fp, "variant"), f"Review assembly variants on {ref}.")
        flags = sx.one(fp, "attr", [])[1:]
        pads = sx.children(fp, "pad")
        # 10.0.8 FOOTPRINT::HasThroughHolePads tests *every* non-SMD pad.
        reason = ("do not populate" if "dnp" in flags else
                  "excluded from position files" if "exclude_from_pos_files" in flags else
                  "through-hole footprint" if "through_hole" in flags and "smd" not in flags else
                  "no SMD footprint flag" if "smd" not in flags else
                  "includes non-SMD pads" if any(_atom(p, 2) != "smd" for p in pads) else None)
        if reason:
            omitted.setdefault(reason, []).append(ref)
            continue
        _require(pads and "through_hole" not in flags,
                 f"Check the SMD pads and drills on {ref} before exporting positions.")
        _require("exclude_from_bom" not in flags and "board_only" not in flags,
                 f"{ref} would appear in SMD positions without a schematic BOM entry. Review its assembly flags.")
        layer = _field(fp, "layer")
        _require(layer in ("F.Cu", "B.Cu"), f"Check the assembly side for {ref}.")
        sides = set()
        for pad in pads:
            drill = sx.one(pad, "drill")
            if drill:
                # KiCad stores a copper-shape offset here even on an undrilled land.
                _require(len(drill) == 2 and sx.one(drill, "offset"), f"Unexpected SMD drill on {ref}.")
                _position(drill, "offset")
            sides.update(_pad_copper_layers(pad, ("F.Cu", "B.Cu")))
        _require(sides == {layer}, f"Check the copper pad sides against the placement side on {ref}.")
        item = _atom(fp, 1).split(":")
        value = props.get("Value")
        _require(len(item) == 2 and item[0] and all(v and v.isprintable() and v.strip() == v
                 and v[0] not in "=+-@＝＋－＠" and '"' not in v and "${" not in v for v in (ref, value, item[1])),
                 f"Use literal, unambiguous text fields on {ref} before saving the position CSV.")
        at = sx.one(fp, "at")
        _require(at and len(at) in (3, 4), f"Check the origin and orientation for {ref}.")
        x, y = (sx.coordinate_units(_atom(at, n), NM) for n in (1, 2))
        angle = sx.coordinate_units(_atom(at, 3), NM) if len(at) == 4 else 0
        expected[ref] = (value, item[1], x, -y, angle, "top" if layer == "F.Cu" else "bottom")
    return expected, {reason: sorted(refs) for reason, refs in omitted.items()}


def export_plan(board_path):
    board = _tree(board_path, "kicad_pcb")
    return list(_layers(board)[1]), bool(_position_targets(board)[0])


def _positions(board, path, bom):
    expected, omitted = _position_targets(board)
    _require(expected.keys() <= set(bom["references"]), "An SMD position has no verified BOM entry.")
    info = {"file": None, "omitted": omitted, "top": 0, "bottom": 0}
    if not expected:
        _require(path is None, "Unexpected position file for a board without eligible SMD parts.")
        return info
    _require(path is not None, "The SMD position file is missing.")
    reader = csv.reader(io.StringIO(_text(path, 512 * 1024), newline=""), strict=True)
    try:
        _require(next(reader, None) == ["Ref", "Val", "Package", "PosX", "PosY", "Rot", "Side"],
                 "Unexpected KiCad position columns.")
        seen = set()
        for row in reader:
            _require(len(row) == 7 and row[0] in expected and row[0] not in seen,
                     "Unexpected, duplicate or malformed SMD position row.")
            ref, value, package, x, y, rotation, side = row
            _require(all(re.fullmatch(r"-?[0-9]{1,4}\.[0-9]{6}", v) for v in (x, y, rotation)),
                     f"Unexpected KiCad position precision for {ref}.")
            observed = (value, package, *(sx.coordinate_units(v, NM) for v in (x, y, rotation)), side)
            _require(observed == expected[ref],
                     f"Position file differs for {ref}. Check its value, package, origin, rotation and side.")
            seen.add(ref)
            info[side] += 1
    except csv.Error as exc:
        raise ValueError("Malformed KiCad position CSV.") from exc
    if missing := expected.keys() - seen:
        raise ValueError(f"{min(missing)} is missing from the SMD positions. Check its assembly settings.")
    info["file"] = Path(path).name
    return info


def verify_outputs(board_path, schematic_path, gerber_dir, drill_dir, bom_path, *, position_path=None):
    """Return a JSON-ready inventory verified against the captured design, or refuse."""
    source = Path(board_path)
    board, schematic = _tree(source, "kicad_pcb"), _tree(schematic_path, "kicad_sch")
    copper, layers = _layers(board)
    gerbers = _gerbers(board, source, gerber_dir, copper, layers)
    holes = _source_drills(board)
    files = _file_set(drill_dir, 2, 16 * MIB)
    names = {kind: f"{source.stem}-{kind}.drl" for kind in holes}
    _require(set(files) == set(names.values()), "Expected separate through PTH and NPTH drill files only.")
    drills = {kind: _drill_file(files[name], kind, len(copper), holes[kind]) for kind, name in names.items()}
    inventory = {"copper_layers": copper, "gerbers": gerbers, "drills": drills, "bom": _bom(board, schematic, bom_path)}
    inventory["positions"] = _positions(board, position_path, inventory["bom"])
    return inventory
