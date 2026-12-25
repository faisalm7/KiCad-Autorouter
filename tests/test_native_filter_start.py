from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

from experiments.native_editor_v1 import filter_start as start

EXAMPLE = dict(name='Review_A', volts='3.3', sourceMin='25', sourceMax='75', loadMin='200',
               loadMax='500', gainMin='45', gainMax='50', poleMin='800', poleMax='1200',
               draw='450', resistor='1', capacitor='10')


class StartFilter(unittest.TestCase):
    def test_required_inputs_and_exact_units(self):
        doc, b = start.parse(dict(EXAMPLE, loadMin='200.001', gainMax='49.5', capacitor='10.0001'))
        self.assertEqual(doc.name, 'Review_A.kicad_sch')
        self.assertEqual(b, start.divider.Brief(3300,25,75,200001,500000,450,495,800,1200,450,10000,100001))
        for change in (dict(name='../escape'), dict(name='X/Y'), dict(name='test.kicad_sch'),
                       dict(volts='12.001'), dict(volts='3,300'), dict(volts=3), dict(draw='4e3'),
                       dict(gainMin='45.01'), dict(loadMin='200.0001'), dict(sourceMin='76'),
                       dict(poleMax='800'), dict(resistor=''), dict(capacitor='0'), dict(create=True)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                start.parse(dict(EXAMPLE, **change))
        with self.assertRaises(ValueError):
            start.parse({k: v for k, v in EXAMPLE.items() if k != 'capacitor'})

    def test_project_review_never_rounds_inward_or_hides_a_finding(self):
        _, b = start.parse(EXAMPLE)
        choice, count = start.divider.select(b, start.RESISTORS, start.CAPS)
        settings = dict(sheets=[dict(violations=[])], ignored_checks=[dict(description='A disabled check')])
        review = start.summary(choice, count, settings, b)
        for phrase in ('45.982–47.575%', '869.685–1097.771 Hz', '285.53 µA', 'A disabled check', '3.3 V'):
            self.assertIn(phrase, review)
        settings['sheets'][0]['violations'].append(dict(description='unwired terminal'))
        with self.assertRaisesRegex(ValueError, 'unwired terminal'):
            start.summary(choice, count, settings, b)

    def test_review_binds_files_and_exact_choice(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve()
            record = dict(inputs=EXAMPLE, review='checked', files={'a': start.checker.digest(b'bytes')})
            start.entry.write_record(job/'review.json', record)
            review = dict(name='Review_A', detail='checked', review=start.checker.digest(
                json.dumps(record, sort_keys=True, allow_nan=False).encode()))
            for changed, data in ((dict(detail='other'), b'bytes'), (dict(review='other'), b'bytes'), ({}, b'new')):
                with self.assertRaisesRegex(ValueError, 'checked design changed'):
                    start.still_current(job, {'a': data}, dict(review, **changed), None)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS exclusive publication')
    def test_exact_approval_changed_destination_and_racing_empty_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            with patch.object(start.entry, 'APP', base/'Copperpath.app'):
                doc, _ = start.parse(EXAMPLE)
                template = start.entry.ROOT/'examples/owned-placement-routing/source/owned-placement-ordinary.kicad_pro'
                files = start.entry.blank_project(doc, template.read_bytes())
                folder = base/'Designs'
                folder.mkdir()
                state = base/'private'
                review = dict(name=doc.stem, review='a'*64)
                yes = dict(create=review['review'], device=folder.stat().st_dev, inode=folder.stat().st_ino, folder=str(folder))
                (base/'link').symlink_to(folder)
                for change in (dict(create=False), dict(create='b'*64), dict(inode=0), dict(folder=str(base/'link'))):
                    with self.assertRaises(ValueError):
                        start.publish(doc, files, review, dict(yes, **change), state)
                self.assertEqual(list(folder.iterdir()), [])
                target = folder/doc.stem
                read = start.entry.worker.schematic_files
                def racing(*args, **opts):
                    target.mkdir()
                    return read(*args, **opts)
                with patch.object(start.entry.worker, 'schematic_files', side_effect=racing):
                    with self.assertRaises(FileExistsError):
                        start.publish(doc, files, review, yes, state)
                self.assertEqual(list(target.iterdir()), [])

    def test_cancelling_local_form_cannot_publish_or_open(self):
        with patch.object(start, '_receive', return_value=None), patch.object(start, 'publish') as publish, \
                patch.object(start.entry, 'start') as launch:
            start.launch()
            publish.assert_not_called()
            launch.assert_not_called()
