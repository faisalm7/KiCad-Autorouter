"""Independent centreline diagnostics. Tiny plots supply the post-review subset only."""
from dataclasses import replace
from hashlib import sha256
import unittest

from experiments.artwork_paths import Plot, dependencies, read_plot


def sample():
    files = {'holes': b'X2.0Y-1.0\n', 'unplated': b'M30\n'}
    rows = []
    for layer, ref, x in [('F.Cu', 'J1', 0), ('B.Cu', 'R7', 4_000_000)]:
        files[layer] = (
            'G04 APERTURE END LIST*\nD10*\n'
            f'%TO.P,{ref},2*%\n%TO.N,one*%\nX{x}Y-1000000D03*\n%TD*%\n'
            'D11*\n%TO.N,one*%\nX2000000Y-1000000D03*\n%TD*%\n'
            f'D12*\n%TO.N,one*%\nX{x}Y-1000000D02*\nX2000000Y-1000000D01*\nM02*\n'
        ).encode()
        rows.append(dict(layer=layer, file=layer, verified_straight_tracks=1,
                         verified_through_via_lands=1, verified_external_pad_identities=1,
                         draws=1, flashes=2))
    verification = dict(output_sha256={k: sha256(b).hexdigest() for k, b in files.items()},
                        outputs=dict(gerbers=rows, copper_layers=['F.Cu', 'B.Cu'],
                                     drills=dict(PTH=dict(file='holes', hits=1, slots=0),
                                                 NPTH=dict(file='unplated', hits=0))))
    return verification, files


class PlatedPaths(unittest.TestCase):
    expected = {('J1', '2'): 'one', ('R7', '2'): 'one'}

    def test_overlap_in_projection_needs_plated_drill(self):
        view = read_plot(*sample())
        self.assertEqual(dependencies(view, self.expected),
                         {(2_000_000, 1_000_000): {'one': [[('J1', '2')], [('R7', '2')]]}})
        for plot in (replace(view, holes=frozenset()), replace(view, tracks=view.tracks[:1])):
            with self.assertRaisesRegex(ValueError, 'terminal groups'):
                dependencies(plot, self.expected)

    def test_parallel_links_and_mid_track_contacts(self):
        plot = Plot((('F.Cu', (0, 0), (6, 0)), ('B.Cu', (1, 0), (5, 0)),
                     ('B.Cu', (3, -1), (3, 1))),
                    {('J1', '2'): ('F.Cu', (0, 0)), ('R7', '2'): ('B.Cu', (3, -1))},
                    frozenset({(2, 0), (4, 0)}))
        self.assertEqual(dependencies(plot, self.expected), {(2, 0): {}, (4, 0): {}})

    def test_different_schematic_or_cancelled(self):
        view = read_plot(*sample())
        with self.assertRaisesRegex(ValueError, 'terminal groups'):
            dependencies(view, {**self.expected, ('J1', '2'): 'other'})
        with self.assertRaisesRegex(ValueError, 'terminals differ'):
            dependencies(view, {('J1', '2'): 'one'})
        with self.assertRaisesRegex(ValueError, 'changed'):
            dependencies(view, self.expected, current=lambda: False)

    def test_unmatched_drills_and_unmodelled_copper(self):
        for key, old, new in [('holes', b'2.0', b'2.1'), ('F.Cu', b'D12*', b'G36*')]:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'Unmatched|separate review'):
                v, files = sample()
                files[key] = files[key].replace(old, new)
                v['output_sha256'][key] = sha256(files[key]).hexdigest()
                read_plot(v, files)

    def test_edits_to_either_drill_or_either_plot_invalidate(self):
        v, files = sample()
        for key in files:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'changed'):
                read_plot(v, {**files, key: files[key] + b' '})
