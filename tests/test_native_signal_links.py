"""A snapshot is a pin census. It must never confer edit or electrical authority."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from autorouter import sexpr as sx
from experiments.native_editor_v1 import signal_links as links


def uid(n):
    return f'00000000-0000-4000-8000-{n:012}'


def footprint(n, net, shared=''):
    second = f'(pad "1" (net "{shared}") (uuid "{uid(n+300)}"))' if shared else ''
    return (f'(footprint "Demo:Land" (uuid "{uid(n+100)}") (property "Reference" "U{n}") '
            f'(path "/{uid(n)}")(sheetname "/")(sheetfile "A.kicad_sch") '
            f'(pad "1" (net "{net}") (uuid "{uid(n+200)}")){second})')


class SignalLinks(unittest.TestCase):
    def setUp(self):
        self.index = dict(components={f'U{i}':dict(path='/'+uid(i), sheet='/', file='A.kicad_sch',
                        footprint='Demo:Land', pins=['1']) for i in range(1, 4)},
                          unresolved=[], nets={'BUS':[['U1', '1'], ['U2', '1']]})
        self.board = '(kicad_pcb' + footprint(1, 'BUS') + footprint(2, 'BUS') + footprint(3, 'OTHER') + ')'

    def read(self, board, saved=None):
        return '\n'.join(links.compare(self.index, sx.parse(board), sx.parse(saved or board), 'BUS'))

    def test_membership_and_unrelated_changes(self):
        self.assertIn('2 terminals agree', self.read(self.board))
        self.assertIn('2 terminals agree', self.read(self.board.replace('OTHER', 'ELSE'), self.board))
        self.assertIn('2 terminals agree across 3 assigned pads',
                      self.read(self.board.replace(footprint(1, 'BUS'), footprint(1, 'BUS', 'BUS'))))
        self.assertNotIn('agree', self.read(self.board.replace(footprint(1, 'BUS'), footprint(1, 'BUS', 'OTHER'))))

    def test_split_net_locates_displaced_pins_and_distinguishes_live_edit(self):
        changed = self.board.replace('"BUS"', '"OTHER"', 1).replace(footprint(3,'OTHER'),footprint(3,'BUS'))
        self.assertIn('Only on the schematic net · U1.1', self.read(changed))
        self.assertIn('Only on the PCB net · U3.1', self.read(changed))
        self.assertIn('changed after opening', self.read(changed, self.board))
        self.index['nets']['renamed'] = self.index['nets'].pop('BUS')
        self.assertIn('different names', self.read(self.board))
        self.assertNotIn('agree', self.read(self.board))

    def test_foreign_references_duplicate_owners_and_links_fail_closed(self):
        for a, b in [(203,201),(103,101),(3,1),(103,201),(203,101)]:
            self.assertNotIn('agree', self.read(self.board.replace(uid(a),uid(b))))
        for a in (201,101):
            self.assertNotIn('agree', self.read(self.board.replace(uid(a),uid(999)), self.board))
        for a,b in [('Demo:Land','Demo:Wrong'), ('A.kicad_sch','B.kicad_sch'), (uid(1),uid(4)),
                    ('"U3"','"U1"'), (uid(101),'00000000-0000-0000-0000-000000000000')]:
            self.assertNotIn('agree', self.read(self.board.replace(a,b)))
        self.index['unresolved'] = ['U2']
        self.assertIn('instances for U2', self.read(self.board))
        for owner, wording in [('Previous','“Previous”'), ('','blank project entry')]:
            self.index['project_issues'] = {'U2':owner}
            result = self.read(self.board)
            self.assertIn(wording,result)
            self.assertIn('Saved KiCad netlist only · U1.1, U2.1',result)
            self.assertIn('No PCB pin match confirmed',result)
            self.assertNotIn('agree',result)

    def test_no_expansion_alias_or_uncontrolled_sheet_reads(self):
        for member in ['../file.kicad_sch', 'sch/../file.kicad_sch', '/file.kicad_sch', 'usr/file.kicad_sch',
                       'x.kicad_sym', '\n.kicad_sch', 'sch//A.kicad_sch', '$HOME/A.kicad_sch']:
            with self.assertRaises(ValueError):
                links.check_member(member)
        with TemporaryDirectory() as directory:
            folder = Path(directory).resolve()
            root = folder/'A.kicad_sch'
            child = folder/'B.kicad_sch'
            template = ('(kicad_sch (version 20250114)(uuid "%s")(sheet (uuid "%s")'
                        '(property "Sheetname" "Child")(property "Sheetfile" "B.kicad_sch") %%s'
                        '(instances (project "A" (path "/%s" (page "2"))))))' % (uid(1),uid(2),uid(1)))
            child.write_text(f'(kicad_sch (version 20250114)(uuid "{uid(3)}"))')
            raw = (template % '').encode()
            self.assertEqual(len(links._capture(root, raw)[1][1]), 2)
            with self.assertRaises(ValueError):
                links._capture(root, (template % '(property "Sheet file" "C.kicad_sch")').encode())
            child.rename(folder/'C.kicad_sch')
            child.symlink_to(folder/'C.kicad_sch')
            with self.assertRaises(ValueError):
                links._capture(root, raw)
