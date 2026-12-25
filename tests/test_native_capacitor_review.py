from dataclasses import replace
from fractions import Fraction
import unittest

from experiments.native_editor_v1 import capacitor_review as cr


class CatalogueCheck(unittest.TestCase):
    def setUp(self):
        self.spec = cr.Requirement(2200, 50000, 'EIA 0402', Fraction(33001, 10), 'Test requirement')
        self.item = cr.Listing('Synthetic', 'Test data', '2n2', 'EIA 0402', 50000, 6300)

    def test_nominal_never_qualifies(self):
        result = cr.review(self.spec, self.item)
        self.assertEqual(result.required_pf, (2090, 2310))
        self.assertFalse(result.conflicts)
        self.assertEqual(len(result.missing), 1)
        self.assertIn('DC bias', result.describe())
        self.assertIn('No part assigned', result.describe())

    def test_different_failures(self):
        for field, changed in [('value', '2.3nF'), ('package', 'EIA 0603'),
                               ('initial_ppm', 50001), ('rated_mv', 3300)]:
            result = cr.review(self.spec, replace(self.item, **{field: changed}))
            self.assertEqual(len(result.conflicts), 1)
        missing = cr.review(self.spec, replace(self.item, value='222', rated_mv=None, initial_ppm=None))
        self.assertEqual(len(missing.missing), 4)
        self.assertFalse(missing.conflicts)

    def test_sourced_interval_and_bad_evidence(self):
        data = replace(self.item, operating_pf=(2090, 2310), operating_basis='Synthetic corner guarantee')
        ok = cr.review(self.spec, data)
        self.assertFalse(ok.conflicts or ok.missing)
        self.assertIn(data.operating_basis, ok.describe())
        self.assertTrue(cr.review(self.spec, replace(data, operating_pf=(2089, 2310))).conflicts)
        self.assertTrue(cr.review(self.spec, replace(data, operating_pf=(2090, 2311))).conflicts)
        for changes in (dict(operating_basis=None), dict(operating_pf=None), dict(operating_pf=(1, 0)),
                        dict(rated_mv=True), dict(operating_pf=(5000, 2000)),
                        dict(source=''), dict(source='fake\nApproved'), dict(package='1608')):
            with self.assertRaises(ValueError):
                cr.review(self.spec, replace(data, **changes))
