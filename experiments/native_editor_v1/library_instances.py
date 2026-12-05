"""Use KiCad's pinned footprint reader and transforms inside the detached stock worker."""
import json
from pathlib import Path

import pcbnew


def build(folder):
    if pcbnew.GetBuildVersion() != '10.0.8':
        raise ValueError('Footprint construction needs the checked KiCad version.')
    request = json.loads((folder/'inputs/instances.json').read_text())
    board = pcbnew.BOARD()
    nets = {}
    for ref, item in request.items():
        library, name = item['library'].split(':')
        fp = pcbnew.FootprintLoad(str(folder/'inputs'/(library+'.pretty')), name)
        if not fp:
            raise ValueError('The stock library footprint could not be opened.')
        fp.SetFPIDAsString(item['library'])
        fp.SetReference(ref)
        fp.SetValue(item['value'])
        fp.SetPath(pcbnew.KIID_PATH(item['path']))
        fp.SetSheetname('/')
        fp.SetSheetfile(item['sheet'])
        fp.SetFilters(item['filters'])
        for key, value in item['fields'].items():
            new_field = not fp.HasField(key)
            fp.SetField(key, value)
            if new_field:
                field = fp.GetField(key)
                field.SetVisible(False)
                field.SetLayer(pcbnew.F_Fab)
                field.SetPosition(fp.GetPosition())
        board.Add(fp)
        for pad in fp.Pads():
            assigned = item['pads'][pad.GetNumber()]
            name = assigned['net']
            if name not in nets:
                nets[name] = pcbnew.NETINFO_ITEM(board, name)
                board.Add(nets[name])
            pad.SetNet(nets[name])
            pad.SetPinFunction(assigned['function'])
            pad.SetPinType(assigned['type'])
        fp.SetOrientationDegrees(item['pose']['rotation_deg'])
        fp.SetPosition(pcbnew.VECTOR2I(*item['pose']['at_nm']))
    pcbnew.PCB_IO_KICAD_SEXPR().SaveBoard(str(folder/'instances.kicad_pcb'), board)


if __name__ == '__main__':
    build(Path.cwd())
