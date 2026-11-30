import unittest
from pathlib import Path

from autorouter import sexpr
from experiments.native_editor_v1 import indicator_block as block


SHEET = (Path(__file__).resolve().parents[1] / 'examples/indicator-design-block/Copperpath.kicad_blocks'
         / 'DC_Indicator.kicad_block/DC_Indicator.kicad_sch')


class IndicatorBlock(unittest.TestCase):
    def test_stock_insertion_annotations_are_project_specific(self):
        symbol = next(item for item in sexpr.children(sexpr.read(SHEET), 'symbol')
                      if sexpr.one(item, 'lib_id') == ['lib_id', '"Device:LED"'])
        bindings = sexpr.one(symbol, 'instances')
        template = bindings[1]
        current = ['project', '"MyProject"', ['path', '"/b2c7e870-ed50-47ca-b657-2d2dbb206a2a"',
                                              ['reference', '"D1"'], ['unit', '1']]]
        bindings.append(current)
        view = block._active_symbols(['kicad_sch', symbol], 'MyProject')
        self.assertEqual(sexpr.one(view[1], 'instances'), ['instances', current])
        self.assertEqual(bindings, ['instances', template, current])
        template[2][1] = '"/foreign-root"'
        with self.assertRaisesRegex(ValueError, 'source and active annotations'):
            block._active_symbols(['kicad_sch', symbol], 'MyProject')

    def test_connections_do_not_establish_that_items_fit_the_page(self):
        tree = sexpr.read(SHEET)
        self.assertEqual(block._page_anchors(tree)['outside'], [])
        resistor = next(item for item in sexpr.children(tree, 'symbol')
                        if sexpr.one(item, 'lib_id') == ['lib_id', '"Device:R"'])
        sexpr.one(resistor, 'at')[1] = '220'
        outside, = block._page_anchors(tree)['outside']
        self.assertEqual((outside['item'], outside['x_mm']), ('R1', 220))
