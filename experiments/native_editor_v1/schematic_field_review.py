"""Check a proposed J1 reference-field move on the owned root schematic.

Both byte strings must be complete serializations of the same live sheet with
the same writer. Positions use KiCad schematic IU (10,000 per mm, Y down).
This pure check reports the complete input hashes and direct label contacts.
The editor supplies approval, fresh capture, native connectivity/ERC and Undo.
"""

import hashlib
import json
from pathlib import Path
import re

from autorouter import provenance, schematic_classes, schematic_hierarchy, sexpr


PROJECT = "owned-placement-ordinary"
SHEET_UUID = "25adc561-9f83-5f0d-a226-172407434622"
SHEET_PATH = "/" + SHEET_UUID
SYMBOL_UUID = "1b153835-a578-5e27-a2af-f44212b0630c"
PEER_UUID = "3e70a59e-1b79-5de1-922f-17b475eb7648"
REFERENCE = "J1"
IU_PER_MM = 10_000
_PIN_NETS = {"1": "ROUTE_A", "2": "ROUTE_B"}


def _named(rows, name):
    matches = [row for row in rows if len(row) >= 2 and type(row[1]) is str
               and sexpr.unquote(row[1]) == name]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one {name}.")
    return matches[0]


def _position(item):
    at = sexpr.one(item, "at")
    if not at or len(at) != 4:
        raise ValueError("A schematic position with an explicit angle is required.")
    for atom in at[1:3]:
        if type(atom) is not str or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", atom):
            raise ValueError("Expected a serialized decimal coordinate.")
    point = tuple(sexpr.coordinate_units(atom, IU_PER_MM) for atom in at[1:3])
    return at, point


def _placed(tree, uuid):
    matches = [s for s in sexpr.children(tree, "symbol")
               if schematic_classes._single(s, "uuid") == uuid]
    if len(matches) != 1:
        raise ValueError("The selected symbol UUID is absent or ambiguous.")
    return matches[0]


def _check_root(tree):
    instances = sexpr.one(tree, "sheet_instances")
    if instances is not None:
        paths = sexpr.children(instances, "path")
        if (len(instances) != 2 or len(paths) != 1 or len(paths[0]) != 3
                or paths[0][1] != '"/"' or not schematic_classes._single(paths[0], "page")):
            raise ValueError("Expected a single root sheet instance.")
    counts = dict.fromkeys((SHEET_UUID, SYMBOL_UUID, PEER_UUID), 0)
    pending = [tree]
    while pending:
        node = pending.pop()
        if node[:1] == ["uuid"] and len(node) == 2 and type(node[1]) is str:
            value = sexpr.unquote(node[1])
            if value in counts:
                counts[value] += 1
        pending.extend(child for child in node if type(child) is list)
    if any(count != 1 for count in counts.values()):
        raise ValueError("Ambiguous schematic object UUID.")
    displayed = [schematic_classes._single(symbol, "uuid") for symbol in sexpr.children(tree, "symbol")
                 if schematic_classes._properties(symbol).get("Reference", "").casefold() == REFERENCE.casefold()]
    if displayed != [SYMBOL_UUID]:
        raise ValueError("Ambiguous displayed reference.")


def _reference_at(symbol):
    field = _named(sexpr.children(symbol, "property"), "Reference")
    if len(field) < 4 or field[2] != '"J1"':
        raise ValueError("The selected reference field must contain the literal J1.")
    for scope in (field, sexpr.one(field, "effects", [])):
        if "hide" in scope or sexpr.one(scope, "hide") not in (None, ["hide", "no"]):
            raise ValueError("The selected reference field must be visible.")
    if sexpr.one(field, "show_name") not in (None, ["show_name", "no"]):
        raise ValueError("The visible field must show only the reference.")
    if sexpr.one(symbol, "fields_autoplaced") not in (None, ["fields_autoplaced", "no"]):
        raise ValueError("Automatic field placement is outside this trial.")
    return _position(field)


def _direct_contacts(tree, components):
    library_key = "OwnedPlacement:Dual"
    library = _named(sexpr.children(sexpr.one(tree, "lib_symbols"), "symbol"), library_key)
    body = _named(sexpr.children(library, "symbol"), "Dual_1_1")
    offsets = {}
    for pin in sexpr.children(body, "pin"):
        number = sexpr.one(pin, "number")
        offsets[sexpr.unquote(number[1])] = _position(pin)[1]
    if set(offsets) != set(_PIN_NETS):
        raise ValueError("The owned connector's two pin anchors are required.")

    labels = {}
    for label in sexpr.children(tree, "global_label"):
        labels.setdefault(_position(label)[1], []).append(sexpr.unquote(label[1]))
    contacts = set()
    for ref, uid in ((REFERENCE, SYMBOL_UUID), ("J2", PEER_UUID)):
        part = components.get(ref)
        if (not part or part["alias"] or part["lib_id"] != library_key
                or part["units"] != {1: {"uuid": uid, "unit": 1, "path": SHEET_PATH,
                                         "file": PROJECT + ".kicad_sch"}}
                or part["definition"]["pins"] != set(_PIN_NETS)):
            raise ValueError(f"The owned {ref} root instance and pin identities are required.")
        symbol = _placed(tree, uid)
        at, (x, y) = _position(symbol)
        if (at[3] != "0" or sexpr.one(symbol, "mirror") is not None
                or sexpr.one(symbol, "body_style") not in (None, ["body_style", "1"])):
            raise ValueError("Only the unmirrored, unrotated owned connector is qualified.")
        for number, name in _PIN_NETS.items():
            dx, dy = offsets[number]
            anchor = (x + dx, y - dy)  # Library Y points up, sheet Y points down.
            if labels.get(anchor) != [name] or anchor in contacts:
                raise ValueError(f"Expected a distinct, directly labeled {name} contact on {ref}.{number}.")
            contacts.add(anchor)
    for marker in sexpr.children(tree, "no_connect"):
        at = sexpr.one(marker, "at")
        if at is None or len(at) != 3:
            raise ValueError("Malformed no-connect marker.")
        if tuple(sexpr.coordinate_units(v, IU_PER_MM) for v in at[1:]) in contacts:
            raise ValueError("No-connect marker on a required contact.")


def verify_reference_move(before, after, *, expected_before_sha256, project, sheet_path,
                          symbol_uuid, reference, from_iu, to_iu):
    """Return bound offline evidence or raise ValueError for any extra change."""
    if (project, sheet_path, symbol_uuid, reference) != (PROJECT, SHEET_PATH, SYMBOL_UUID, REFERENCE):
        raise ValueError("The request does not identify the owned J1 root-sheet instance.")
    for point in (from_iu, to_iu):
        if (type(point) not in (tuple, list) or len(point) != 2
                or any(type(v) is not int or abs(v) > 2_000_000_000 for v in point)):
            raise ValueError("Expected two integer schematic IU coordinates.")
    dx, dy = (b - a for a, b in zip(from_iu, to_iu))
    if (dx == 0) == (dy == 0) or max(abs(dx), abs(dy)) > IU_PER_MM:
        raise ValueError("Expected one nonzero cardinal move of at most 1 mm.")
    before_hash = hashlib.sha256(schematic_classes._raw(before, "before")).hexdigest()
    if before_hash != expected_before_sha256:
        raise ValueError("The reviewed source capture is stale.")
    filename = PROJECT + ".kicad_sch"
    closure = schematic_hierarchy._closure({filename: before}, filename, read_only_current_flat=True)
    tree = closure[0][filename]
    if closure[3] != SHEET_UUID or len(closure[1]) != 1:
        raise ValueError("The owned single root sheet is required.")
    _check_root(tree)
    components, _ = schematic_hierarchy._symbols(*closure)
    _direct_contacts(tree, components)
    source_at, original = _reference_at(_placed(tree, SYMBOL_UUID))
    candidate = schematic_classes._tree(after, "after", "kicad_sch")
    candidate_at, final = _reference_at(_placed(candidate, SYMBOL_UUID))
    if original != tuple(from_iu) or final != tuple(to_iu):
        raise ValueError("The field positions differ from the reviewed move.")
    axis = 1 if dx else 2
    source_at[axis] = candidate_at[axis]
    if tree != candidate:
        raise ValueError("An additional schematic change accompanies the reference-field move.")
    return {"before_sha256": before_hash, "after_sha256": hashlib.sha256(after).hexdigest(),
            "project": project, "sheet_uuid": SHEET_UUID, "sheet_path": sheet_path, "symbol_uuid": symbol_uuid,
            "reference": reference, "field": "Reference", "from_iu": list(original),
            "to_iu": list(final), "iu_per_mm": IU_PER_MM, "direct_pin_labels": dict(_PIN_NETS)}


def native_observation(sheet, source_path, netlist, erc):
    """Read both native outputs for one captured sheet. The caller binds the actual subprocess and input."""
    source = Path(source_path)
    if not source.is_absolute() or source.name != PROJECT + ".kicad_sch":
        raise ValueError("Expected the exact owned schematic path used for native export.")
    closure = schematic_hierarchy._closure({source.name: sheet}, source.name, read_only_current_flat=True)
    if closure[3] != SHEET_UUID or len(closure[1]) != 1:
        raise ValueError("Expected the owned root sheet.")
    components, _ = schematic_hierarchy._symbols(*closure)
    tree = schematic_classes._tree(netlist, "native netlist", "export")
    nets, terminals = schematic_hierarchy._netlist(tree, components, closure[1], str(source), "10.0.8")
    for pin, name in _PIN_NETS.items():
        if nets.get(name) != {(REFERENCE, pin), ("J2", pin)}:
            raise ValueError(f"Native contacts for {name} differ from the checked J1 and J2 pins.")

    return {"terminals": len(terminals), "graph": {k: sorted(v) for k, v in nets.items()},
            "erc": read_erc(source, erc, SHEET_PATH)}


def read_erc(source, erc, sheet_path):
    """Read the complete pinned native report for one known root sheet."""
    return read_sheet_erc(source, erc, {sheet_path: None})


def read_sheet_erc(source, erc, expected):
    """One report per captured instance. Names are required on a hierarchy."""
    report = json.loads(schematic_classes._raw(erc, "native ERC"), object_pairs_hook=provenance._strict_object)
    if (type(report) is not dict or report.get("$schema") != "https://schemas.kicad.org/erc.v1.json"
            or report.get("kicad_version") != "10.0.8" or report.get("source") != source.name
            or report.get("coordinate_units") != "mm" or not isinstance(report.get("date"), str)
            or report.get("included_severities") != ["error", "warning", "exclusion"]
            or type(report.get("ignored_checks")) is not list or type(report.get("sheets")) is not list
            or not expected or len(report["sheets"]) != len(expected)):
        raise ValueError("Missing or unexpected complete KiCad 10.0.8 electrical-rule report.")
    remaining = dict(expected)
    for root in report["sheets"]:
        if (type(root) is not dict or not isinstance(root.get("uuid_path"), str) or root["uuid_path"] not in remaining
                or type(root.get("violations")) is not list or not isinstance(root.get("path"), str)):
            raise ValueError("Electrical-rule report identifies a different or incomplete sheet.")
        name = remaining.pop(root["uuid_path"])
        if name is not None and name != root["path"]:
            raise ValueError("Electrical-rule report names a different sheet.")
        for finding in root["violations"]:
            if (type(finding) is not dict or not isinstance(finding.get("type"), str)
                    or not isinstance(finding.get("description"), str) or type(finding.get("items")) is not list
                    or finding.get("severity") not in ("error", "warning", "exclusion")):
                raise ValueError("Incomplete electrical-rule finding.")
    # Two independent exports can visit findings in a different order. Keep every
    # item, location, exclusion, project-ignored check and repeated finding.
    del report["date"]
    for root in report["sheets"]:
        root["violations"].sort(key=lambda row: json.dumps(row, sort_keys=True))
    report["ignored_checks"].sort(key=lambda row: json.dumps(row, sort_keys=True))
    return report
