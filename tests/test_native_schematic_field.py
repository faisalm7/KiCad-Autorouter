"""Offline checks on full owned schematic bytes, without an Eeschema process."""

from hashlib import sha256
from pathlib import Path
import unittest

from autorouter import sexpr
from experiments.native_editor_v1 import schematic_field_review as review


SOURCE = (Path(__file__).resolve().parents[1] / "examples/owned-placement-routing/source"
          / "owned-placement-ordinary.kicad_sch")
ORIGIN = (406400, 406400)


def symbol(tree, ref="J1"):
    return next(s for s in sexpr.children(tree, "symbol")
                if field(s)[2] == '"' + ref + '"')


def field(owner, name="Reference"):
    return next(f for f in sexpr.children(owner, "property") if sexpr.unquote(f[1]) == name)


def label(tree, name="ROUTE_A"):
    return next(x for x in sexpr.children(tree, "global_label") if sexpr.unquote(x[1]) == name)


def serialize(tree):
    return (sexpr.dump(tree) + "\n").encode()


class NativeSchematicFieldTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = SOURCE.read_bytes()

    def pair(self, x="41.64", y="40.64"):
        before = sexpr.parse(self.raw.decode())
        after = sexpr.clone(before)
        sexpr.one(field(symbol(after)), "at")[1:3] = [x, y]
        return before, after

    def check(self, before, after, **overrides):
        if type(before) is list:
            before = serialize(before)
        if type(after) is list:
            after = serialize(after)
        request = dict(project=review.PROJECT, sheet_path=review.SHEET_PATH, symbol_uuid=review.SYMBOL_UUID,
                       reference="J1", from_iu=ORIGIN, to_iu=(416400, 406400),
                       expected_before_sha256=sha256(before).hexdigest())
        return review.verify_reference_move(before, after, **{**request, **overrides})

    def test_exact_cardinal_moves_bind_full_owned_source_and_candidate(self):
        for x, y, end in (("41.64", "40.64", (416400, 406400)),
                          ("39.64", "40.64", (396400, 406400)),
                          ("40.64", "40.6399", (406400, 406399)),
                          ("40.64", "40.6401", (406400, 406401))):
            with self.subTest(end=end):
                _, candidate = self.pair(x, y)
                after = serialize(candidate)
                proof = self.check(self.raw, after, to_iu=end)
                self.assertEqual(proof["direct_pin_labels"], {"1": "ROUTE_A", "2": "ROUTE_B"})
                self.assertEqual(proof["from_iu"], list(ORIGIN))
                self.assertEqual(proof["to_iu"], list(end))
                self.assertEqual(proof["iu_per_mm"], 10_000)
                self.assertEqual(proof["before_sha256"], sha256(self.raw).hexdigest())
                self.assertEqual(proof["after_sha256"], sha256(after).hexdigest())

    def test_unrelated_unsaved_field_survives_exactly(self):
        before, after = self.pair()
        for tree in (before, after):
            field(symbol(tree, "J3"), "Value")[2] = '"unsaved value"'
        self.check(before, after)
        field(symbol(after, "J3"), "Value")[2] = '"silently reverted"'
        with self.assertRaisesRegex(ValueError, "additional"):
            self.check(before, after)

    def test_rejects_extra_changes_anywhere_in_the_candidate(self):
        changes = {
            "symbol position": (lambda t: sexpr.one(symbol(t), "at"), 1, "40.6401"),
            "other field position": (lambda t: sexpr.one(field(symbol(t), "Value"), "at"), 2, "41"),
            "field angle": (lambda t: sexpr.one(field(symbol(t)), "at"), 3, "90"),
            "field text": (lambda t: field(symbol(t)), 2, '"J7"'),
            "pin mapping": (lambda t: sexpr.children(symbol(t), "pin")[0], 1, '"3"'),
            "pin UUID": (lambda t: sexpr.one(sexpr.children(symbol(t), "pin")[0], "uuid"),
                         1, '"00000000-0000-0000-0000-000000000011"'),
            "net label": (label, 1, '"changed_net"'),
            "contact geometry": (lambda t: sexpr.one(label(t), "at"), 1, "38.1001"),
            "page geometry": (lambda t: sexpr.one(t, "paper"), 1, '"A3"'),
        }
        for name, (node, index, value) in changes.items():
            with self.subTest(name=name):
                before, after = self.pair()
                node(after)[index] = value
                with self.assertRaises(ValueError):
                    self.check(before, after)
        before, after = self.pair()
        field(symbol(after)).append(["do_not_autoplace", "yes"])
        with self.assertRaisesRegex(ValueError, "additional"):
            self.check(before, after)

    def test_exact_request_and_schematic_grid(self):
        before, after = self.pair()
        for key, value in (("sheet_path", "/"), ("project", "other"), ("reference", "J2"),
                           ("symbol_uuid", review.PEER_UUID), ("expected_before_sha256", "0" * 64),
                           ("from_iu", (406401, 406400)), ("to_iu", ORIGIN),
                           ("to_iu", (416401, 406400)), ("to_iu", (406401, 406401)),
                           ("to_iu", (True, 406400)), ("to_iu", (406401.0, 406400))):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.check(before, after, **{key: value})
        for bad in ("41.64001", "4_1.64", '"41.64"', "nan"):
            with self.subTest(x=bad), self.assertRaises(ValueError):
                before, after = self.pair(x=bad)
                self.check(before, after)

    def test_hidden_reference_automatic_placement_and_ambiguous_identity(self):
        for change in ("hide on field", "hide in effects", "old hide atom", "automatic", "duplicate",
                       "wrong instance", "duplicate path", "duplicate sheet object ID", "duplicate display"):
            with self.subTest(change=change):
                before, after = self.pair()
                for tree in (before, after):
                    owner = symbol(tree)
                    prop = field(owner)
                    instance = sexpr.one(sexpr.one(sexpr.one(owner, "instances"), "project"), "path")
                    if change == "hide on field":
                        prop.append(["hide", "yes"])
                    elif change == "hide in effects":
                        sexpr.one(prop, "effects").append(["hide", "yes"])
                    elif change == "old hide atom":
                        sexpr.one(prop, "effects").append("hide")
                    elif change == "automatic":
                        owner.append(["fields_autoplaced", "yes"])
                    elif change == "duplicate":
                        owner.append(sexpr.clone(prop))
                    elif change == "wrong instance":
                        instance[1] = '"/other"'
                    elif change == "duplicate path":
                        sexpr.one(sexpr.one(owner, "instances"), "project").append(sexpr.clone(instance))
                    elif change == "duplicate sheet object ID":
                        sexpr.one(label(tree), "uuid")[1] = '"' + review.SYMBOL_UUID + '"'
                    else:
                        field(symbol(tree, "J2"))[2] = '"J1"'
                with self.assertRaises(ValueError):
                    self.check(before, after)

    def test_refuses_disconnected_or_ambiguous_starting_contact(self):
        for change in ("missing local label", "missing peer label", "overlapping labels", "no connect"):
            with self.subTest(change=change):
                before, after = self.pair()
                for tree in (before, after):
                    contacts = [n for n in sexpr.children(tree, "global_label") if n[1] == '"ROUTE_A"']
                    if change.startswith("missing"):
                        tree.remove(contacts[0 if change == "missing local label" else 1])
                    elif change == "overlapping labels":
                        tree.append(sexpr.clone(contacts[0]))
                    else:
                        tree.append(["no_connect", sexpr.one(contacts[0], "at")[:3],
                                     ["uuid", '"00000000-0000-0000-0000-000000000012"']])
                with self.assertRaisesRegex(ValueError, "contact"):
                    self.check(before, after)
