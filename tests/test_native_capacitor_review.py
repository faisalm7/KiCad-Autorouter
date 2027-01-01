from dataclasses import replace
from fractions import Fraction
import unittest

from experiments.native_editor_v1 import capacitor_review as cr


class CatalogueCheck(unittest.TestCase):
    def test_signed_margins_preserve_fractional_boundaries_and_unknowns(self):
        item = cr.Listing('x','test','10n','EIA 0603',100000,1570,(9000,11000),'supplied')
        for peak in (Fraction(156999,100),1570,Fraction(157001,100),Fraction(1166550000000,743044741)):
            for low in (Fraction(89999,10),9000,Fraction(90001,10)):
                for hi in (Fraction(109999,10),11000,Fraction(110001,10)):
                    row = cr.margins(peak_mv=peak,required_pf=(low,hi),item=item)
                    self.assertEqual(row['rating_margin_mv']>=0,1570>=peak)
                    self.assertEqual(row['operating_margin_pf']>=0,low<=9000 and hi>=11000)
                    self.assertLess(row['minimum_rating_mv']-peak,1)
                    self.assertGreaterEqual(row['minimum_rating_mv'],peak)
        absent=cr.margins(peak_mv=1,required_pf=(10000,10000),item=replace(item,rated_mv=None,operating_pf=None))
        self.assertIsNone(absent['rating_margin_mv'])
        self.assertIsNone(absent['operating_margin_pf'])
        with self.assertRaises(ValueError):
            cr.margins(peak_mv=1,required_pf=('1/4','3/4'),item=item)

    def test_long_or_unrecognized_local_listing_cannot_become_a_model_request(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from experiments.native_editor_v1 import assistant_job as job
        from autorouter.native_action import SelectionRefusal

        with TemporaryDirectory() as folder:
            path = Path(folder).resolve(strict=True)/'native-jobs'/'check'
            path.mkdir(parents=True)
            for phase in ('prepare','send','inspect'):
                for length in (128,129):
                    request = 'Check C7 at 8 nF on this layout; part ±'
                    msg = request+'x'*(length-len(request.encode()))
                    (path/'request.json').write_text(json.dumps(dict(schema=job.SCHEMA, phase=phase,
                        message=msg,previous=None,identity={},preparation=None)))
                    with self.assertRaisesRegex(SelectionRefusal,'too long' if length>128 else 'Use Compare'):
                        job._run(path,dict(editor='pcbnew'),None,None,None,stock_cli=None)

    def test_listing_keeps_operator_target_and_does_not_infer_an_operating_range(self):
        question = 'What about C15 at 60 nF on this layout?'
        self.assertEqual(cr.trial_listing(question), (question, None))
        suffix = '; part Example-1/A, 0.068 µF, EIA 0603, +/-2.25%, 1.569 V DC'
        original, item = cr.trial_listing(question + suffix)
        self.assertEqual(original, question)
        self.assertEqual(cr.picofarads(item.value), 68000)
        self.assertEqual((item.initial_ppm, item.rated_mv, item.operating_pf), (22500,1569,None))
        _, unknown = cr.trial_listing(question + '; part A, 60nF, EIA 0603, ?, ?')
        self.assertEqual((unknown.initial_ppm, unknown.rated_mv), (None,None))
        for bad in (suffix + ' and apply', suffix + '; change R1', suffix.replace('µF', 'mF'),
                    suffix.replace('0.068 µF', '683'), suffix.replace('µF', 'µf'),
                    suffix.replace('EIA ', ''), suffix.replace('V DC', 'V AC'),
                    suffix.replace('1.569', '0'), suffix.replace('+/-', '-'), suffix.replace('/', '\n'),
                    suffix.replace('Example', 'x'*40)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cr.trial_listing(question + bad)

    def test_revised_target_is_not_selected_again_from_the_initial_menu(self):
        from experiments.native_editor_v1 import filtered_divider, filtered_sheet
        b = filtered_divider.Brief(3300,25,75,200000,500000,450,500,800,1200,450,10000,100000)
        selected, count = filtered_divider.select(b, [6200,5600], [57,60])
        self.assertEqual((count,selected.c_nf),(2,57))
        basis = dict(notes=[text for _, text in filtered_sheet.operating_notes(b)],
                     refs=['R8','R3','C15'],values=[6200,5600,57])
        devices = [('C15','C','57/1000000000',100000),('R8','R',6200,10000),('R3','R',5600,10000)]
        trial = dict(reference='C15',original=Fraction(57,10**9),candidate=Fraction(60,10**9))
        item = cr.Listing('Test catalogue', 'Synthetic listing', '60n', 'EIA 0603',100000,1570)
        def run(listing=item,package=filtered_sheet.CAPACITOR,current=lambda:True,**changes):
            return cr.review_trial(basis,devices,dict(trial,**changes),package,listing,current=current)
        result = run()
        self.assertEqual(result.required_pf,(54000,66000))
        self.assertFalse(result.conflicts)
        self.assertIn('DC bias',str(result.missing))
        self.assertIn('DC rating',str(run(replace(item,rated_mv=1569)).conflicts))
        self.assertIn('57000 pF',str(run(replace(item,value='57n')).conflicts))
        for options in [dict(package='unknown'),dict(reference='C1'),dict(candidate=trial['original']),
                        dict(original=Fraction(56,10**9)),dict(candidate=Fraction(68,10**9)),
                        dict(current=iter([True,False]).__next__)]:
            with self.assertRaises(ValueError):
                run(**options)
        devices[1] = ('R8','R',6100,10000)
        with self.assertRaisesRegex(ValueError,'saved circuit'):
            run()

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
