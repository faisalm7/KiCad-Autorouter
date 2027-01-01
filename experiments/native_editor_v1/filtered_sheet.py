"""Propose a new passive network sheet in memory. Never open or replace a user project."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import re

from autorouter import provenance, sexpr as sx
from . import filtered_divider, resistive_pad as pad, footprint_transfer as transfer, installed_entry
from . import schematic_indicator as indicator, pcb_label_validation as validation

# Pinned KiCad 10.0.8 libraries. See examples/indicator-design-block/KiCad-library-notice.md.
HEADER = 'Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical'
RESISTOR = 'Resistor_SMD:R_0603_1608Metric'
CAPACITOR = 'Capacitor_SMD:C_0603_1608Metric'
LARGE_CAP = 'Capacitor_SMD:C_0805_2012Metric'
INDUCTOR = 'Inductor_SMD:L_0805_2012Metric'
CONVERTER = 'Package_TO_SOT_SMD:SOT-23-5'
SWITCHER = 'Regulator_Switching:TLV62569DBV'
SUPPLY_PACKAGES = {
    'Connector_Generic:Conn_01x02': (HEADER,), 'Device:R': (RESISTOR,),
    'Device:C': (CAPACITOR, LARGE_CAP), 'Device:L': (INDUCTOR,), SWITCHER: (CONVERTER,),
}
STOCK = {
    'Regulator_Switching': '5ed99614cda09a88b90f3140d18d0cd088d530a936ec7c8474307c8c2660de49',
    'power': 'dfd086b4029e347d7a0041744b684ba8dda351ba8d8f7838cc0cbaeb06c87b54',
    LARGE_CAP: '62775a51fe74ba7f1b572de327bdbd3fc92582721b2abcaa47787865590d89cb',
    CONVERTER: '455a3f7c3e5eb5b8847eaa5df23e18651e78ab9f75afd09a0883758a0d901761',
    INDUCTOR: '22f5100d304229ddc07ba8218e3b631d6db4f8fe0b5c310b078c7e41ad56517d',
    'Device': 'd8cd2847723eef0397104b8647872c80147795358312230604a502750f87023d',
    'Connector_Generic': 'b40057d620867e58e8c3d1be9ab822bba6955e76ccfc566fd0945eedcf527fd3',
    RESISTOR: '7190ac4a00125b807e54129ef0d87d87f2a658eeb74d025a7028203419b09f23',
    CAPACITOR: 'fe0dbfefbb181a0466f93a8de52d84ba7b00fcd9acdbb69575f4128a0af4e405',
    HEADER: '5301303268f72ba9cc94b7fdbac355951933e6854272ce8d300b679b86b5d45d',
}
NETS = {
    '/INPUT': {('J1', '1'), ('R1', '1')},
    '/FILTERED': {('R1', '2'), ('R2', '1'), ('C1', '1'), ('J2', '1')},
    '/RETURN': {('J1', '2'), ('R2', '2'), ('C1', '2'), ('J2', '2')},
}
require = indicator.require


def nets(choice):
    if not isinstance(choice, pad.Choice):
        return NETS
    result = defaultdict(set)
    for index, pair in enumerate(pad.ports(choice.circuit), 1):
        for i, node in enumerate(pair, 1):
            result[node].add((f'R{index}', str(i)))
    for ref, label in (('J1', '/INPUT'), ('J2', '/OUTPUT')):
        result[label].add((ref, '1'))
        result['/RETURN'].add((ref, '2'))
    return dict(result)


def components(choice):
    terminals = {
        'J1': ('Connector_Generic:Conn_01x02', 'Input', HEADER),
        'J2': ('Connector_Generic:Conn_01x02', 'Output', HEADER),
    }
    if isinstance(choice, pad.Choice):
        return terminals | {f'R{i}': ('Device:R', f'{value}R', RESISTOR)
                            for i, value in enumerate(choice.ohms, 1)}
    return terminals | {
        'R1': ('Device:R', str(choice.r1_ohm), RESISTOR),
        'R2': ('Device:R', str(choice.r2_ohm), RESISTOR),
        'C1': ('Device:C', f'{choice.c_nf}n', CAPACITOR),
    }


def _stock(path, key):
    data = provenance.read_bytes(path, 8 * 1024**2)
    require(indicator.worker.digest(data) == STOCK[key], f'Review the changed KiCad library for {key}.')
    return data


def _symbols(support, identifiers):
    # These exact pinned editions delimit direct symbol records with a single tab.
    # Parse only the requested declarations rather than two entire catalogues.
    for lib in sorted({s.split(':')[0] for s in identifiers}):
        data = _stock(support / 'symbols' / (lib+'.kicad_sym'), lib)
        for key in sorted(k for k in identifiers if k.startswith(lib+':')):
            name = key.split(':')[1]
            header = f'\n\t(symbol "{name}"\n'.encode()
            require(data.count(header) == 1, 'Cannot resolve one stock schematic symbol.')
            start = data.index(header)
            end = data.index(b'\n\t)\n', start)
            row = sx.parse(data[start:end+3].decode())
            require(row[:2] == ['symbol', json.dumps(name)], 'The embedded symbol is ambiguous.')
            row[1] = json.dumps(key)
            yield row


def footprints(support, choice):
    """Library geometry with explicit planned net names for preliminary placement only."""
    _, resolve = validation.shipped_library_resolver(support, 'fp-lib-table')
    parts = {}
    for ref, (_, _, key) in components(choice).items():
        _, path = resolve(key)
        template = sx.parse(_stock(path, key).decode())
        pins = {pin: dict(net=net) for net, pairs in nets(choice).items() for r, pin in pairs if r == ref}
        parts[ref] = transfer._named_pad_tree(template, dict(pads=pins))
    return parts


def operating_notes(brief):
    b = brief
    def scaled(value, digits):
        return format(Decimal(value).scaleb(-digits).normalize(), 'f')

    return (
        (39, 'Input divider and low-pass filter  /  design proposal'),
        (45, f'Source 0–{scaled(b.source_max_mv, 3)} V DC through {b.series_min_ohm}–{b.series_max_ohm} Ω'
             f'    |    Load {scaled(b.load_min_ohm, 3)}–{scaled(b.load_max_ohm, 3)} kΩ to RETURN'),
        (96, f'Required gain {scaled(b.gain_min_permille, 3)}–{scaled(b.gain_max_permille, 3)}'
             f'    |    Pole {b.pole_min_hz}–{b.pole_max_hz} Hz    |    DC draw up to {b.draw_max_ua} µA'),
        (101, f'Operating tolerances: resistors ±{scaled(b.resistor_ppm, 4)}%, effective capacitance ±{scaled(b.capacitor_ppm, 4)}%'),
        (106, 'Verify ratings, source drive and load behavior before use. No manufacturer parts selected.'),
    )


def _operating_brief(notes):
    """Read only the explicit on-sheet limits. Text has no authority to request edits."""
    # Re-render to check the complete grammar, including units, direction and any extra notes.
    numbers = []
    for prefix in ('Source ', 'Required gain ', 'Operating tolerances:'):
        line, = (s for s in notes if s.startswith(prefix))
        if len(line) > 200:
            raise ValueError('Unexpected note length.')
        numbers.extend(Fraction(n) for n in re.findall(r'[0-9]+(?:\.[0-9]+)?', line))
    if len(numbers) != 13 or numbers[0] != 0:
        raise ValueError('Incomplete operating notes.')
    scale = (1000, 1, 1, 1000, 1000, 1000, 1000, 1, 1, 1, 10000, 10000)
    brief = filtered_divider.Brief(*(int(n*s) for n, s in zip(numbers[1:], scale)))
    if sorted(notes) != sorted(note for _, note in operating_notes(brief)):
        raise ValueError('Operating notes have changed format or conflict.')
    return brief


def scenario_note(tree, source, load, *, target_hz=None, trial_hz=None, dc_volts=None):
    """Compare explicit inputs only. A note cannot establish circuit topology or intent."""
    notes = [sx.unquote(t[1]) for t in sx.children(tree,'text')]
    if not notes and not sx.children(tree,'text_box'):
        return ''
    unknown = 'What-if only. Check the drawing notes separately.'
    if sx.children(tree,'text_box'):
        return unknown
    try:
        b = _operating_brief(notes)
    except (ValueError, ArithmeticError):
        return unknown
    if dc_volts is not None:
        return (_outside_ranges(b, source, load, dc_volts=dc_volts)
                or 'What-if only. Source voltage and resistances fall inside the written ranges. Check pin roles and tolerances separately.')
    return (_outside_ranges(b, source, load, target_hz=target_hz, trial_hz=trial_hz)
            or 'What-if only. The two resistances fall inside the notes. DC gain and pole limits are separate checks.')


def _outside_ranges(b, source, load, *, target_hz=None, trial_hz=None, dc_volts=None):
    exceptions = []
    if dc_volts is not None and dc_volts * 1000 > b.source_max_mv:
        exceptions.append(f'source limit {b.source_max_mv/1000:g} V')
    if not b.series_min_ohm <= source <= b.series_max_ohm:
        exceptions.append(f'source {b.series_min_ohm}–{b.series_max_ohm} Ω')
    if load is None or not b.load_min_ohm <= load <= b.load_max_ohm:
        exceptions.append(f'load {b.load_min_ohm}–{b.load_max_ohm} Ω')
    if target_hz is not None and not b.pole_min_hz <= target_hz <= b.pole_max_hz:
        exceptions.append(f'target {target_hz:.10g} Hz versus pole {b.pole_min_hz}–{b.pole_max_hz} Hz')
    if trial_hz is not None and not b.pole_min_hz <= trial_hz <= b.pole_max_hz:
        exceptions.append(f'proposed corner {trial_hz:.7g} Hz versus pole {b.pole_min_hz}–{b.pole_max_hz} Hz')
    if exceptions:
        return 'What-if outside the written ranges · ' + ', '.join(exceptions) + '.'
    return ''


def _passive_branches(brief, parts, physical, libraries, items):
    """Match roles by both verified terminals, independent of reference and symbol position."""
    from . import component_review as reader
    ports, devices = {}, []
    if len(parts) != 5 or len([row for row in items.values() if row[0] == 'symbol']) != len(parts):
        raise ValueError('Unexpected component count.')
    for ref, part in parts.items():
        symbol = physical[ref]
        placed = items[symbol['units'][1]['uuid']]
        key = symbol['lib_id']
        props = indicator.fields._properties(placed)
        header = key == 'Connector_Generic:Conn_01x02'
        if (symbol['alias'] or set(part['pads']) != {'1', '2'} or props.get('Value') != part['value']
                or not re.fullmatch(r'[A-Za-z]+[0-9]{1,8}', ref) or props['Reference'] != ref
                or sx.one(placed, 'dnp') != ['dnp', 'no'] or sx.one(placed, 'in_bom') != ['in_bom','yes']
                or sx.one(placed, 'on_board') != ['on_board', 'yes']):
            raise ValueError('Check component population and pin assignments.')
        pins = tuple(reader._endpoint(part, libraries[symbol['key']], n, 'Pin_'+n if header else '', 'passive')
                     for n in ('1', '2'))
        if header:
            ports[part['value']] = pins
            continue
        if key not in ('Device:R', 'Device:C') or (isinstance(brief, pad.Brief) and key != 'Device:R'):
            raise ValueError('Unexpected circuit element.')
        ppm = brief.resistor_ppm if key == 'Device:R' else brief.capacitor_ppm
        tolerance = f'+/-{ppm} ppm'
        if (props.get('Effective tolerance') != tolerance
                or part['fields'].get('Effective tolerance') != tolerance):
            raise ValueError('Check the effective tolerance.')
        value = reader._ohms(part['value']) if key == 'Device:R' else reader.picofarads(part['value']) / 1000
        if value is None or value.denominator != 1 or value <= 0:
            raise ValueError('Check the value and units.')
        devices.append((key, frozenset(pins), ref, int(value)))
    source, common = ports['Input']
    output, other = ports['Output']
    if common != other or common != '/RETURN' or len({source, common, output}) != 3:
        raise ValueError('Check the connector assignments.')
    return source, common, output, devices


def _measured(brief, parts, physical, libraries, items):
    source, common, output, devices = _passive_branches(brief, parts, physical, libraries, items)
    matched = []
    for kind, first, last in [('Device:R',source,output), ('Device:R',output,common), ('Device:C',output,common)]:
        row, = ((ref, value) for key, ends, ref, value in devices if key == kind and ends == {first, last})
        matched.append(row)
    return tuple(zip(*matched))


def evaluate_limits(brief, parts, physical, libraries, items):
    """Use measured terminals and tolerances for both sheet diagnosis and PCB synchronization."""
    refs, values = _measured(brief, parts, physical, libraries, items)
    return refs, values, filtered_divider.assess(brief, *values)


def _window_text(brief, ref, vals):
    span = filtered_divider.capacitor_window(brief, *vals[:2])
    if not span:
        return f'No whole-nF value for {ref} meets all three limits with these resistors.'
    first, last = span
    window = str(first) if first == last else f'{first}–{last}'
    return f'{ref} range with these resistors · {window} nF nominal, whole nF only.'


def _trial_circuit(staged, netlist, closure, question, tree, notes):
    if sx.children(tree, 'text_box'):
        raise ValueError()
    brief = _operating_brief(notes)
    models, power = indicator.hierarchy._symbols(*closure)
    if power:
        raise ValueError()
    parts = transfer.observations(netlist, staged, models, closure[1])
    items, libraries, _ = indicator.members(tree, inspect_junctions=True)
    refs, values = _measured(brief, parts, models, libraries, items)
    ports = {part['value']: part['pads'] for part in parts.values()
             if part['value'] in ('Input', 'Output')}
    expected = (ports['Input']['1'], ports['Output']['1'], ports['Input']['2'])
    if any(parts[r]['pads'][p]['net'] != pad['net'] for (r, p), pad in zip(question[1:4], expected)):
        raise ValueError('Check ports.')
    return brief, refs, values


def trial_limits(staged, netlist, closure, question, **frequencies):
    """Separate one ideal AC sample from an assessment over the written operating ranges."""
    from . import component_review as reader
    tree = closure[0][staged.name]
    notes = [sx.unquote(t[1]) for t in sx.children(tree, 'text')]
    if isinstance(question[-1], reader.GainTargets):
        if any(sx.children(tree,key) for key in ('table','image')):
            raise ValueError('Review tables and images separately. Ask for a single gain measurement without choosing a part.')
        if not notes and not sx.children(tree,'text_box'):
            return None
        if 'Input divider and low-pass filter  /  design proposal' not in notes:
            raise ValueError('Review the drawing notes before choosing a value. Ask for gain at a single frequency instead.')
        try:
            brief, refs, values = _trial_circuit(staged,netlist,closure,question,tree,notes)
            position = refs.index(question[-1].reference)
        except (ValueError, TypeError, IndexError, KeyError, AttributeError, ArithmeticError) as error:
            raise ValueError('Cannot verify the written operating limits. Check the ports, values and tolerance fields.') from error
        outside = _outside_ranges(brief,*question[5:7])
        if outside:
            raise ValueError(outside + ' Use resistances inside the written ranges to choose a part.')
        def missed(value):
            trial = list(values)
            if value is not None:
                if position == 2 and value % 1000:
                    return ['unsupported fractional nF']
                trial[position] = value//1000 if position == 2 else value
            return filtered_divider.assess(brief,*trial)[-1]
        return missed
    if 'Input divider and low-pass filter  /  design proposal' not in notes:
        note = scenario_note(tree, *question[5:7], **frequencies)
        return [note] if note else []
    try:
        brief, refs, values = _trial_circuit(staged,netlist,closure,question,tree,notes)
        outside = _outside_ranges(brief, *question[5:7], **frequencies)
        prefix = [outside] if outside else []
        caption = 'Drawing'
        change = question[7] if len(question) > 7 else None
        if isinstance(change, reader.Cutoff):
            return [*prefix, 'Ideal target only. Check the actual part before editing. ' + _window_text(brief, refs[2], values)]
        if change:
            position = refs.index(change[0])
            mark = reader._trial_value(change, 'C' if position == 2 else 'R')
            value = reader.picofarads(mark) / 1000 if position == 2 else reader._ohms(mark)
            if value.denominator != 1:
                return [*prefix, 'Written limits unchecked. Compare whole ohms or whole nF.']
            values = list(values)
            values[position] = int(value)
            caption = f'Trial {change[0]} {mark}'
        gain, pole, draw, missed = filtered_divider.assess(brief, *values)
    except (ValueError, TypeError, IndexError, KeyError, AttributeError, ArithmeticError):
        return ['Written limits unchecked. Review the terminals, notes and effective tolerances.']
    from .filtered_divider import bound
    result = 'misses ' + ', '.join(missed) if missed else 'meets DC gain, pole and draw limits'
    return [*prefix, f'{caption} over the written ranges only · {result}.',
            f'Pole {bound(pole[0], False)}–{bound(pole[1])} Hz (required {brief.pole_min_hz}–{brief.pole_max_hz}) · '
            f'gain {bound(gain[0]*100, False)}–{bound(gain[1]*100)}% DC · draw ≤ {bound(draw)} µA.',
            _window_text(brief, refs[2], values)]


def pad_observation(notes, items, parts, physical, libraries):
    brief, circuit = pad.from_notes(notes)
    source, common, output, devices = _passive_branches(brief, parts, physical, libraries, items)
    require((source, common, output) == ('/INPUT', '/RETURN', '/OUTPUT'), 'Check both port labels.')
    matched = []
    for pair in pad.ports(circuit):
        row, = ((ref, value) for _, ends, ref, value in devices if ends == set(pair))
        matched.append(row)
    refs, ohms = zip(*matched)
    return brief, refs, pad.evaluate(brief, circuit, ohms)


# SHA-256 of sx.dump on the two pinned 10.0.8 declarations from _symbols.
# The detached pad reader can replay this proof without a live library resolver.
_PAD_DEFINITIONS = {
    'Connector_Generic:Conn_01x02': '02e8d38f70604bb94f83c7c516ff70e189e31b39954cbe282bfba0946efe2f86',
    'Device:R': '79258be7a89a80c7a6a6b96bfb88ceaa34b9a719a2bc14f37836e7a19ff9d805',
}


def pad_revision(notes, items, parts, physical, libraries):
    """Additional proof for a value-only change. No package, variant or population changes."""
    require({key: indicator.sha(sx.dump(lib).encode()) for key, lib in libraries.items()} == _PAD_DEFINITIONS,
            'Check both stock connector and resistor definitions before changing a value.')
    for model in physical.values():
        obj = items[model['units'][1]['uuid']]
        require(set(model['units']) == {1} and not sx.children(obj, 'variant')
                and sx.one(obj, 'exclude_from_sim') == ['exclude_from_sim', 'no'],
                'Check all five components and their inclusion settings before updating the network.')
    return pad_observation(notes, items, parts, physical, libraries)


def _power_diagnosis(brief, refs, result):
    """Explain the existing hold. Never replace the written-limits decision."""
    if 'power bound' not in result.missed:
        return '', '', False
    peaks = pad.peak_witnesses(brief, result)
    rows = [f'Ideal resistive peak · limit {brief.limit_uw} µW per resistor']
    over = []
    for ref, bound, (power, witness) in zip(refs, result.power_uw, peaks, strict=True):
        if bound <= brief.limit_uw:
            continue
        if power > brief.limit_uw:
            over.append(ref)
            point = ', '.join(f'{name} {value} Ω' for name, value in zip(refs, witness, strict=True))
            rows.append(f'{ref} exceeds the limit at {point}.')
        rows.append(f'{ref} · conservative bound {pad.bound(bound)} µW, '
                    f'calculated peak {pad.bound(power, False)}–{pad.bound(power)} µW.')
    highest = max(range(len(peaks)), key=lambda i: peaks[i][0])
    reason = (', '.join(over) + ' can exceed the power limit.' if over else
              f'Calculated peaks stay within the limit (highest {refs[highest]} ≤ '
              f'{pad.bound(peaks[highest][0])} µW). The conservative check still blocks delivery with these values.')
    rows.append('The conservative check combines maximum drop and minimum resistance. '
                'They may occur at different values. Delivery still requires that check. '
                'Verify ratings, temperature and actual drive separately.')
    return reason, '\n'.join(rows), not over and result.missed == ('power bound',)


def pad_report(notes, items, parts, physical, libraries):
    b, refs, result = pad_observation(notes, items, parts, physical, libraries)
    lo, hi = result.loss_db
    loss = f'{pad.bound(Fraction(lo), False)}–{pad.bound(Fraction(hi))} dB'
    status = 'Outside limits · '+', '.join(result.missed) if result.missed else 'Within written limits'
    reason, evidence, _ = _power_diagnosis(b, refs, result)
    if reason:
        status = 'Review required · '+', '.join(result.missed)
    summary = f'{result.circuit} attenuator · {status}. Loss {loss} at {b.ohm} Ω.'
    if reason:
        summary += ' ' + reason
    limits = ' · '.join(f'{ref} ≤ {pad.bound(p/1000)} mW' for ref, p in zip(refs, result.power_uw))
    terms = ' and '.join(f'{pad.bound(x*100)}%' for x in result.port_error)
    return summary, (f'{summary}\nMaximum resistance errors at input and output ≤ {terms}.\n'
                     f'Peak power bounds · {limits}.\n'
                     f'Independent ±{b.resistor_ppm/10000:g}% variation with resistive terminations. '
                     'Ideal common return. Confirm part ratings, drive, drift and bandwidth.'
                     + ('\n'+evidence if evidence else ''))


@dataclass(frozen=True)
class LimitsReview:
    missed: tuple[str, ...]
    measurement: str
    advice: str
    details: str
    # Only populated after resolving these roles from both checked terminals.
    basis: dict

    def summary(self):
        verdict = 'Outside the saved limits · ' + ', '.join(self.missed) if self.missed else 'Meets the saved limits'
        if 'power bound' in self.missed:
            verdict = 'Review required · ' + ', '.join(self.missed)
        return f'{verdict} in the ideal circuit.\n{self.measurement}' + ('\n'+self.advice if self.advice else '')


def _pad_ranges(result):
    lo, hi = result.loss_db
    return (f'{pad.bound(Fraction(lo), False)}–{pad.bound(Fraction(hi))} dB · '
            f'port error ≤ {pad.bound(max(result.port_error)*100)}% · '
            f'≤ {pad.bound(max(result.power_uw)/1000)} mW each')


def _pad_limits(notes, items, parts, physical, libraries):
    b, refs, trial = pad_observation(notes, items, parts, physical, libraries)
    target = (f'{trial.circuit} · {b.loss_cdb/100:g} ±{b.spread_cdb/100:g} dB at {b.ohm} Ω · '
              f'{b.match_ppm/10000:g}% port limit · {b.limit_uw/1000:g} mW each\n'
              f'Nominal {pad.nominal_loss(b, trial):.3f} dB. With ±{b.resistor_ppm/10000:g}% resistors')
    current = ', '.join(f'{ref} {ohm} Ω' for ref, ohm in zip(refs, trial.ohms))
    reason, evidence, conservative_only = _power_diagnosis(b, refs, trial)
    # Do not prescribe a substitution just because the looser bound crossed.
    repair = None if conservative_only else pad.repair(b, trial)
    advice = ''
    if repair:
        changes = ', '.join(f'{ref} from {v} to {new} Ω'
                            for ref, v, new in zip(refs, trial.ohms, repair.ohms) if v != new)
        advice = f'Review {changes} on the schematic. Same wiring, {_pad_ranges(repair)}.'
        changed = [(ref, str(new)+'R') for ref, a, new in zip(refs, trial.ohms, repair.ohms) if a != new]
        if len(changed) == 1:
            ref, value = changed[0]
            prior = parts[ref]['value']
            if (indicator._CHANGE.fullmatch(f'Change {ref} from {prior} to {value}') and not prior.isdigit()
                    and len(value) <= len(prior) and parts[ref]['library'] in transfer.RESISTOR_BODIES
                    and transfer._generic_passive_fields(parts[ref]['fields'], 'Device:R')):
                advice += f' Select {ref} there and ask “Set {ref} to {value}” to preview.'
    elif conservative_only:
        advice = 'Review the power calculation before replacing parts.'
    elif trial.missed:
        advice = 'No fit from one E24 substitution or nearby symmetric sets. Review the network on the schematic.'
    details = '\n'.join([current, *(text for _, text in pad.notes(b, trial.circuit)[2:])])
    if reason:
        advice = reason + ('\n' + advice if advice else '')
        details += '\n' + evidence
    return LimitsReview(trial.missed, target + ' · ' + _pad_ranges(trial), advice, details,
                        dict(notes=notes, refs=refs, values=trial.ohms))


def _divider_ranges(b, gain, pole, draw):
    bound = filtered_divider.bound
    return (f'DC gain {bound(gain[0], False)}–{bound(gain[1])} '
                f'(target {b.gain_min_permille/1000:g}–{b.gain_max_permille/1000:g}) · '
                f'pole {bound(pole[0], False)}–{bound(pole[1])} Hz '
                f'(target {b.pole_min_hz}–{b.pole_max_hz}) · draw ≤ {bound(draw)} µA (limit {b.draw_max_ua} µA)')


def _divider_limits(notes, items, parts, physical, libraries):
    b = _operating_brief(notes)
    refs, values, (gain, pole, draw, missed) = evaluate_limits(b, parts, physical, libraries, items)
    measured = _divider_ranges(b, gain, pole, draw)
    advice = ''
    if missed:
        option = filtered_divider.substitution(b, values)
        if option:
            i, new = option
            unit = 'nF' if i == 2 else 'Ω'
            advice = (f'Review {refs[i]} from {values[i]} to {new} {unit} on the schematic. '
                      'This meets all three limits at the same tolerances.')
        else:
            advice = 'No single substitution in the checked E24 and E12 ranges fits. Review the divider on the schematic.'
    current = f'{refs[0]} {values[0]} Ω in series, {refs[1]} {values[1]} Ω and {refs[2]} {values[2]} nF to return.'
    return LimitsReview(tuple(missed), measured, advice,
                        '\n'.join([current, *(text for _, text in operating_notes(b)[1:])]),
                        dict(notes=notes, refs=refs, values=values))


def _component_demands(brief, refs, values, *, attenuator=None):
    if attenuator is not None:
        return dict(mode='Peak', limit_uw=brief.limit_uw, limits={
            key: str(n) for key, n in zip(refs, attenuator.power_uw, strict=True)})
    loads = filtered_divider.steady_demands(brief, *values[:2])
    return dict(mode='DC', limits={key: str(n) for key, n in zip(refs, loads, strict=True)},
                voltage_ref=refs[2], effective_nf=[str(x) for x in filtered_divider._range(
                    values[2], brief.capacitor_ppm)])


def sheet_part_comparison(brief, refs, values, plan, *, attenuator=None):
    """Recompute from the checked one-field patch, including any user revision to the draft."""
    ref = plan['reference']
    index = refs.index(ref)
    cap = attenuator is None and index == 2
    unit, scale = ('pf', 1000) if cap else ('ohms', 1)
    if Fraction(plan['new_' + unit]) != values[index] * scale:
        raise ValueError('The proposed marking differs from the checked circuit.')
    old = Fraction(plan['old_' + unit]) / scale
    if old.denominator != 1 or not 1 <= old <= (10**7 if attenuator else 10**12):
        return ('Check the part rating separately.',
                'No before-and-after load comparison. The fitted value is outside the whole-ohm or whole-nF model.')
    fitted = list(values)
    fitted[index] = int(old)
    prior = pad.evaluate(brief, attenuator.circuit, tuple(fitted)) if attenuator else None
    return part_comparison({
        'Fitted': dict(demands=_component_demands(brief, refs, fitted, attenuator=prior)),
        'Trial': dict(demands=_component_demands(brief, refs, values, attenuator=attenuator))
    }, ref)


def trial_on_brief(basis, devices, ref, candidate, *, demands=None):
    """Apply the same SI substitution to the original, independently specified operating ranges."""
    notes, refs, values = basis['notes'], basis['refs'], list(basis['values'])
    attenuator = any(line.startswith(pad.TITLE) for line in notes)
    if len(set(refs)) != 3 or len(refs) != 3 or len(devices) != 3 or ref not in refs:
        raise ValueError('Recheck the operating requirements and all three fitted parts.')
    if attenuator:
        b, topology = pad.from_notes(notes)
    else:
        b = _operating_brief(notes)
    lookup = {name:(kind,Fraction(value),ppm) for name,kind,value,ppm in devices}
    for i, (name, value) in enumerate(zip(refs, values, strict=True)):
        kind, scale = ('R',1) if attenuator or i < 2 else ('C',10**9)
        ppm = b.resistor_ppm if kind == 'R' else b.capacitor_ppm
        if type(value) is not int or lookup.get(name) != (kind,Fraction(value,scale),ppm):
            raise ValueError('The fitted values or tolerances differ from the saved circuit. Compare track effects again.')
        if name == ref:
            quantity = candidate*scale
            if quantity.denominator != 1:
                raise ValueError('The saved operating check requires whole ohms and whole nF.')
            values[i] = int(quantity)
    if attenuator:
        result = pad.evaluate(b,topology,tuple(values))
        if demands is not None:
            demands.update(_component_demands(b, refs, values, attenuator=result))
        return result.missed, _pad_ranges(result)
    gain, pole, draw, missed = filtered_divider.assess(b,*values)
    if demands is not None:
        demands.update(_component_demands(b, refs, values))
    return tuple(missed), _divider_ranges(b,gain,pole,draw)


def part_comparison(assessment, ref):
    """Summarize modeled demand, never treat an upper bound as a component rating."""
    before, after = (assessment[k]['demands'] for k in ('Fitted', 'Trial'))
    mode = before['mode']
    if (mode not in ('DC', 'Peak') or ref not in before['limits'] or len(before['limits']) != 3
            or before.keys() != after.keys() or before['limits'].keys() != after['limits'].keys()
            or any(before[k] != after[k] for k in before if k not in ('limits','effective_nf'))
            or (mode == 'DC' and before['voltage_ref'] not in before['limits'])):
        raise ValueError('Compare again with the same components and operating limits.')
    rows = [f'{mode} upper bounds · fitted → trial · ideal wiring']
    increased = []
    for key, raw in before['limits'].items():
        voltage = key == before.get('voltage_ref')
        unit = 'mV' if voltage else 'µW'
        old, new = Fraction(raw), Fraction(after['limits'][key])
        if min(old, new) <= 0:
            raise ValueError('Recheck the operating model.')
        a, b = filtered_divider.bound(old), filtered_divider.bound(new)
        if new > old:
            increased.append(key)
        if key == ref:
            lead = f'{ref} trial · {mode} ≤ {b} {unit}. Check the part rating.'
        if old == new:
            rows.append(f'{key} · {b} {unit} unchanged')
        else:
            trend = 'higher' if new > old else 'lower'
            rows.append(f'{key} · {a} → {b} {unit} · {trend} bound')
    if increased:
        rows.append('Review higher bounds on ' + ', '.join(increased) + '.')
    if mode == 'DC':
        def interval(result):
            low, high = map(Fraction, result['effective_nf'])
            if not 0 < low <= high:
                raise ValueError('Recheck the effective capacitance.')
            # Exact decimal representation of whole nF at whole ppm.
            def exact(x):
                micro = x * 10**6
                if micro.denominator != 1:
                    raise ValueError('Check the capacitance precision.')
                return format(Decimal(micro.numerator).scaleb(-6).normalize(), 'f')
            return f'{exact(low)}–{exact(high)} nF'
        cap = before['voltage_ref']
        rows.append(f'{cap} in use · {interval(before)} → {interval(after)}')
        if ref == cap:
            voltage = filtered_divider.bound(Fraction(after['limits'][cap]))
            lead = f'{cap} · verify {interval(after)} in use. DC ≤ {voltage} mV.'
        rows.append('Steady DC only. Confirm effective capacitance at bias and check transients separately.')
    else:
        rows.append(f'Peak power limit from the brief · {before["limit_uw"]} µW per resistor.')
    rows.append('Separate bounds rounded up. Check part ratings, derating, package and availability before ordering.')
    return lead, '\n'.join(rows)


def target_values(basis, ref, kind, original):
    """Return nominal targets near the fitted value. No stock or manufacturer inference."""
    def nearest(values):
        return sorted(values,key=lambda x:(abs(x-original),x))
    if kind == 'C' and basis is not None:
        if list(basis['refs'])[2] != ref or any(line.startswith(pad.TITLE) for line in basis['notes']):
            raise ValueError('Check the capacitor and its saved circuit first.')
        b = _operating_brief(basis['notes'])
        span = filtered_divider.capacitor_window(b,*basis['values'][:2])
        if span is None:
            return [], 'No whole nF value meets the saved DC, draw and pole limits at the fitted resistances.'
        lo, hi = span
        center = min(hi,max(lo,round(original*10**9)))
        values = (Fraction(n,10**9) for n in range(max(lo,center-34),min(hi,center+34)+1))
        return nearest(values), f'Saved limits permit {lo}–{hi} nF in whole steps before the routed gain check.'
    if kind == 'R':
        values = {Fraction(x,1000)*10**d for x in filtered_divider.E24_1K_10K for d in range(6)}
        return nearest(values), 'E24 nominal targets from 1 Ω to 1 MΩ.'
    if kind != 'C':
        raise ValueError('Use a checked resistor or capacitor.')
    values = {Fraction(x*10**d,10**13) for x in filtered_divider.E12_10N_100N for d in range(7)}
    return nearest(values), 'E12 nominal targets from 1 pF to 10 µF.'


class TrialClarification(ValueError):
    """Ask for a single missing detail. Never represent it as a completed analysis."""


@dataclass(frozen=True)
class PartComparison:
    reference: str
    pad_uuid: str
    current_misses: tuple[str, ...]
    trial_misses: tuple[str, ...]
    alternative: tuple[tuple[str, int], ...]
    summary: str
    details: str


def _compare_part(question, board, notes, items, parts, physical, libraries):
    """Choose tools from the verified circuit, then branch on the two checked outcomes."""
    from . import component_review as reader
    ref, number, unit = question
    attenuator = any(line.startswith(pad.TITLE) for line in notes)
    if attenuator:
        b, refs, baseline = pad_observation(notes, items, parts, physical, libraries)
        values = baseline.ohms
        limits = (f'Loss {b.loss_cdb/100:g} ±{b.spread_cdb/100:g} dB at {b.ohm} Ω · '
                  f'port error ≤ {b.match_ppm/10000:g}% · ≤ {b.limit_uw/1000:g} mW each')
    else:
        b = _operating_brief(notes)
        refs, values, baseline = evaluate_limits(b, parts, physical, libraries, items)
        limits = (f'Gain {b.gain_min_permille/1000:g}–{b.gain_max_permille/1000:g} · '
                  f'pole {b.pole_min_hz}–{b.pole_max_hz} Hz · draw ≤ {b.draw_max_ua} µA')
    if ref not in refs:
        raise TrialClarification('Which component should I compare? Choose ' + ', '.join(refs) + '.')
    index = refs.index(ref)
    kind = 'R' if attenuator or index < 2 else 'C'
    if physical[ref]['lib_id'] != 'Device:'+kind:
        raise ValueError()
    units = ('Ω', 'Ω', 'Ω' if attenuator else 'nF')
    try:
        mark = reader._trial_value(question, kind)
        value = reader._ohms(mark) if kind == 'R' else reader.picofarads(mark)/1000
        if value.denominator != 1 or not 1 <= value <= 10**7:
            raise ValueError()
    except ValueError as error:
        raise TrialClarification(f'What value should I check for {ref}? Use whole {units[index]} '
                                 'from 1 to 10000000 and include the unit.') from error
    fp, = (obj for obj in sx.children(board, 'footprint')
           if indicator.fields._properties(obj)['Reference'] == ref)
    pin, = (obj for obj in sx.children(fp, 'pad') if sx.unquote(obj[1]) == '1')
    uuid = transfer.single(pin, 'uuid')
    require(uuid and sum(transfer.single(p, 'uuid') == uuid for obj in sx.children(board, 'footprint')
                         for p in sx.children(obj, 'pad')) == 1, 'Check pad identities.')

    def assess(row):
        return (pad.evaluate(b, baseline.circuit, row) if attenuator
                else filtered_divider.assess(b, *row))

    def metrics(result):
        if attenuator:
            return result.missed, _pad_ranges(result), f'Nominal loss {pad.nominal_loss(b, result):.3f} dB.'
        gain, pole, draw, missed = result
        bound = filtered_divider.bound
        return tuple(missed), (f'Gain {bound(gain[0], False)}–{bound(gain[1])} · '
                               f'pole {bound(pole[0], False)}–{bound(pole[1])} Hz · ≤ {bound(draw)} µA'), ''

    proposed = list(values)
    proposed[index] = int(value)
    old, before, nominal = metrics(baseline)
    candidate = assess(proposed)
    new, after, expected = metrics(candidate)
    detail = ['Saved operating requirements', *notes, 'Current values',
              ', '.join(f'{r} {x} {u}' for r, x, u in zip(refs, values, units)),
              nominal, before, f'Checking only {ref} at {int(value)} {units[index]}', expected, after]
    verdict = 'Misses ' + ', '.join(new) if new else 'Within limits'
    state = 'misses ' + ', '.join(old) if old else 'within limits'
    lines = [f'{ref} at {int(value)} {units[index]} · {verdict}']
    if attenuator and 'port resistance' in new:
        z = Fraction(b.ohm)
        _, inp, out, _ = pad._point(candidate.circuit, tuple(map(Fraction, candidate.ohms)), z, Fraction(b.peak_mv))
        typical = max(abs(inp/z-1), abs(out/z-1))
        if typical*10**6 <= b.match_ppm:
            lines.append(f'Port error rises from {pad.bound(typical*100)}% nominal to '
                         f'{pad.bound(max(candidate.port_error)*100)}% at tolerance extremes. '
                         f'Limit {b.match_ppm/10000:g}%.')
    if len(lines) == 1:
        lines.extend([after, 'Limits · ' + limits])
    lines.append(f'Now · {values[index]} {units[index]} · {state}')
    fitted_hold_only = False
    if attenuator:
        for label, option in [('Trial', candidate), ('Fitted', baseline)]:
            reason, evidence, conservative_only = _power_diagnosis(b, refs, option)
            if option is baseline:
                fitted_hold_only = conservative_only
            if reason:
                lines.append(f'{label} · {reason}')
                detail.append(f'{label} · {evidence}')
    changes = ()
    if not new:
        lines.append('Already fitted.' if tuple(proposed) == tuple(values) else 'Review this value on the schematic first.')
    elif not old:
        lines.append(f'Keep the existing {ref} to meet all written limits.')
    elif fitted_hold_only:
        lines.append('Review the fitted power calculation before replacing parts.')
    else:
        # The hypothetical edit never becomes part of the search's starting state.
        option = pad.repair(b, baseline) if attenuator else filtered_divider.substitution(b, values)
        if option:
            corrected = list(values)
            if attenuator:
                corrected[:] = option.ohms
            else:
                corrected[option[0]] = option[1]
            failed, bounds, typical = metrics(assess(corrected))
            require(not failed, 'The alternative did not verify.')
            changes = tuple((r, y) for r, x, y in zip(refs, values, corrected) if x != y)
            alternative = ', '.join(f'{r} {y} {units[refs.index(r)]}' for r, y in changes)
            lines.append('From the original circuit, change only ' + alternative + ' to meet the limits.')
            detail.extend(['Alternative · '+alternative, typical, bounds])
        else:
            lines.append('No fit in the checked series. Review the network on the schematic.')
    return PartComparison(ref, uuid, old, new, changes, '\n'.join(lines), '\n'.join(filter(None, detail)))


_BRIEF_MARKERS = ('Resistive attenuator  /', 'Input divider and low-pass filter',
                  'Operating tolerances: resistors', 'Loss relative to a direct connection')


def _verified_parts(raw, sheet, tree, board, parts, support, *, network=False):
    """Pin the actual populated PCB to this sheet before evaluating or copying it."""
    _, physical, power = transfer.sheet_parts(raw, sheet)
    identifiers = {p['lib_id'] for p in physical.values()}
    if (power or sx.children(tree, 'text_box') or set(physical) != set(parts)
            or (not 2 <= len(physical) <= 32 if network else len(physical) != 5)
            or not identifiers <= {'Connector_Generic:Conn_01x02','Device:R','Device:C'}):
        raise ValueError()
    items, libraries, _ = indicator.members(tree, inspect_junctions=True)
    stock = {sx.unquote(lib[1]): lib for lib in _symbols(support, identifiers)}
    if libraries != stock:
        raise ValueError()
    transfer._check_output_packages(board, parts)
    for fp in sx.children(board, 'footprint'):
        attr = sx.one(fp, 'attr')
        if attr not in (['attr','smd'], ['attr','through_hole']):
            raise ValueError()
    for ref, model in physical.items():
        obj = items[model['units'][1]['uuid']]
        if (set(model['units']) != {1} or sx.children(obj, 'variant')
                or sx.one(obj, 'exclude_from_sim') != ['exclude_from_sim','no']
                or indicator.fields._properties(obj)['Footprint'] != parts[ref]['library']):
            raise ValueError()
    return items, physical, libraries


def layout_copy_models(raw, sheet, board_bytes, parts, support):
    """Optional handoff after a checked passive change. Never relink a footprint.

    Keep the original PCB bytes. Only the flat stock exercises with ordinary
    copper and direct, installed model references qualify. The editor checks
    project settings, directory membership, notices and file pins separately.
    """
    try:
        tree = indicator.fields._tree(raw, 'open schematic', 'kicad_sch')
        if not any(sx.unquote(n[1]).startswith(_BRIEF_MARKERS) for n in sx.children(tree, 'text')):
            return {}
        board = indicator.fields._tree(board_bytes, 'saved PCB', 'kicad_pcb')
        _verified_parts(raw, sheet, tree, board, parts, support)
        return _model_dependencies(board, support)
    except (ValueError, OSError, KeyError, IndexError, TypeError, AttributeError):
        return {}


def _tighter_value(board, raw, placed, plan):
    """One literal change in the actual linked front footprint. Keep live PCB edits out of scope."""
    from . import footprint_placement as place
    ref, old, new = (plan[k] for k in ('reference','old','new'))
    fp = placed[ref]
    value, = [item for item in sx.children(fp,'property') if item[1] == '"Value"']
    single = transfer.single
    if (not re.fullmatch(indicator._MARKED, old) or not re.fullmatch(indicator._MARKED, new)
            or old.split()[0] != new.split()[0] or Decimal(new.split()[1][:-1]) >= Decimal(old.split()[1][:-1])
            or Decimal(new.split()[1][:-1]) <= 0 or sx.unquote(fp[1]) != RESISTOR
            or single(fp,'path') != '/' + plan['symbol_uuid'] or value[2] != '"'+old+'"'):
        raise ValueError('Check the original resistor, path and marking in KiCad.')
    uid = single(value,'uuid')
    if len(sx.children(board,'gr_rect')) != 1 or len(transfer._layout_edges(board)) != 1:
        raise ValueError('A single rectangular board edge is required for this marking change.')
    outline = transfer._addition_bounds(board)
    x, y, rotation = place._point(fp,'at',angle=True)
    dx, dy = place._rotate(place._point(value,'at',angle=True)[:2],rotation)
    result = sx.replace_atom(raw.decode(),board,value,2,'"'+new+'"').encode()
    # Bind the byte position independently of whitespace and UTF-8 elsewhere.
    at = next(i for i,(a,b) in enumerate(zip(raw,result)) if a!=b)
    offset = raw.rindex(b'"',0,at)+1
    marker = b'(property "Value" "'
    if (len(result)>512*1024 or not raw[:offset].endswith(marker)
            or raw[offset:offset+len(old)+1] != (old+'"').encode()
            or result != raw[:offset]+new.encode()+raw[offset+len(old):]):
        raise ValueError('Verify the original KiCad value field before exporting.')
    return result, uid, offset, (x+dx,y+dy), outline


def paired_power_copy(job, files, sheet, before, candidate, plan, old, new, cli, current):
    """Check both complete pairs. No intermediate mismatched sheet/PCB is a deliverable."""
    from . import schematic_check_worker as worker
    support = cli.parents[1]/'SharedSupport'
    board_name = sheet.with_suffix('.kicad_pcb').name
    original = files[board_name]
    board = original
    proof = {}
    reports = {}
    for phase, raw, reading in (('source',before,old), ('candidate',candidate,new)):
        current()
        folder = job/('layout-'+phase)
        binding = {**files, board_name:board, sheet.name:raw}
        staged = job/'native'/phase/sheet.name
        netlist = provenance.read_bytes(job/'native'/(phase+'-netlist.net'),worker.OUTPUT_LIMIT)
        layout, parts, placed, pin, ignored = worker._check_probe_board(
            folder,binding,staged,raw,netlist,cli,current,reports)
        if parts != reading['parts']:
            raise ValueError('The exported schematic parts changed.')
        tree = indicator.fields._tree(raw,'paired sheet','kicad_sch')
        _verified_parts(raw, staged, tree, layout, parts, support, network=True)
        models = _model_dependencies(layout, support)
        expected = {RESISTOR,HEADER}
        if not models or {p['library'] for p in parts.values()} != expected:
            raise ValueError('Review the stock resistor, header and 3D model assignments.')
        ref = plan['reference']
        fp = placed[ref]
        pad, = [row for row in sx.children(fp,'pad') if sx.unquote(row[1]) == '1']
        reading = dict(reference=ref, footprint_id=transfer.single(fp,'uuid'), number='1',
                       pad_id=transfer.single(pad,'uuid'), pcb=parts[ref])
        witness = transfer._passive_board_witness(layout,reading,parts[ref],'Device:R')
        if not witness:
            raise ValueError('Check locks, assembly fields and dependent markings on all layers.')
        proof[phase] = pin
        if phase == 'source':
            original_witness = witness
            board, field, offset, centre, outline = _tighter_value(layout,board,placed,plan)
            dependencies, disabled = models, ignored
        elif dependencies != models or disabled != ignored or original_witness != witness:
            raise ValueError('The 3D models, PCB field identity, pads or project checks changed.')
    phase_dir = job/'layout-candidate/native/source'
    plot, box = validation.measure_fab_value(phase_dir,cli,binding,board_name,plan['new'],centre,outline,current)
    current()
    if any(provenance.file_digest(path,limit)[0]!=pin for path,(limit,pin) in reports.items()):
        raise ValueError('The paired DRC evidence changed.')
    proof.update(value_field=field, offset=offset, after=indicator.sha(board), plot=plot)
    return dict(board=indicator.sha(original),models=models,marking=proof), disabled, box


def _supply_symbols(support, identifiers):
    """KiCad embeds this one pinned library alias as its resolved definition."""
    base = 'Regulator_Switching:TLV62568DBV'
    stock = {sx.unquote(row[1]): row for row in _symbols(support, identifiers | {base})}
    parent, alias = stock.pop(base), stock[SWITCHER]
    if sx.one(parent, 'extends') or sx.one(alias, 'extends') != ['extends', '"TLV62568DBV"']:
        raise ValueError()
    fields = {row[1]: row for row in sx.children(alias, 'property')}
    resolved = [*alias[:2], *(fields.pop(r[1], r) if r[0] == 'property' else r for r in parent[2:]),
                *fields.values()]
    for unit in sx.children(resolved, 'symbol'):
        unit[1] = unit[1].replace('TLV62568DBV', 'TLV62569DBV')
    stock[SWITCHER] = resolved
    return stock


def supply_layout_models(raw, sheet, board_bytes, parts, support):
    """Only copy the unchanged, fully paired layout. No new PCB value or output authority."""
    tree = indicator.fields._tree(raw, 'open schematic', 'kicad_sch')
    board = indicator.fields._tree(board_bytes, 'saved PCB', 'kicad_pcb')
    _, physical, flags = indicator._supply_parts(raw, sheet)
    items, libraries, _ = indicator.members(tree, inspect_junctions=True)
    identifiers = {p['lib_id'] for p in physical.values()}
    if (set(physical) != set(parts) or not {'Device:R','Device:L',SWITCHER} <= identifiers
            or not identifiers <= SUPPLY_PACKAGES.keys()
            or libraries != _supply_symbols(support, identifiers | flags)):
        return {}
    for ref, model in physical.items():
        obj = items[model['units'][1]['uuid']]
        if (model['footprint'] not in SUPPLY_PACKAGES[model['lib_id']]
                or model['footprint'] != parts[ref]['library']
                or sx.one(obj,'exclude_from_sim') != ['exclude_from_sim','no']):
            return {}
    bom, notes = transfer.check_flagged_layout(board, raw, parts)
    if (set(bom) != set(parts) or any(notes.values())
            or any(sx.one(fp,'attr') not in (['attr','smd'], ['attr','through_hole'])
                   for fp in sx.children(board,'footprint'))):
        return {}
    return _model_dependencies(board, support, supply=True)


def _model_dependencies(board, support, *, supply=False):
    from .pcb_route_worker import _walk
    records = {'version', 'generator', 'generator_version', 'layers', 'general', 'paper', 'setup',
               'gr_rect', 'gr_line', 'segment', 'via', 'footprint', 'embedded_fonts'}
    packages = {HEADER, RESISTOR, CAPACITOR}
    if supply:
        packages.update((LARGE_CAP, INDUCTOR, CONVERTER))
        records.add('title_block')
        title = sx.one(board,'title_block')
        if title is not None and (len(title) != 2 or title[1][:1] != ['title'] or len(title[1]) != 2
                or not re.fullmatch(r'[- A-Za-z0-9.,:()/+_]{1,120}', sx.unquote(title[1][1]))):
            return {}
    if (any(not isinstance(x, list) or x[0] not in records for x in board[1:])
            or sx.one(board, 'embedded_fonts') != ['embedded_fonts', 'no']):
        return {}
    # Require the complete stock model record, including orientation, in each
    # footprint. Never use a project string to construct a library path.
    models, pins = {}, {}
    for fp in sx.children(board, 'footprint'):
        key = sx.unquote(fp[1])
        if key not in packages:
            return {}
        if key not in models:
            lib, name = key.split(':')
            path = support / 'footprints' / (lib + '.pretty') / (name + '.kicad_mod')
            stock = sx.parse(_stock(path, key).decode())
            model, = sx.children(stock, 'model')
            suffix = f'{lib}.3dshapes/{name}.step'
            if sx.unquote(model[1]) != '${KICAD10_3DMODEL_DIR}/' + suffix:
                return {}
            member = '3dmodels/' + suffix
            path = support / member
            if path.resolve(strict=True) != path:
                return {}
            # CheckLayoutModels reads each stored STEP with PROJECT_COPY::LIMIT.
            pins[member] = provenance.file_digest(path, min(validation.LIBRARY_LIMIT, 512 * 1024))[0]
            models[key] = model
        if sx.children(fp, 'model') != [models[key]]:
            return {}
    seen = 0
    for row in _walk(board):
        if row[0] == 'model':
            seen += 1
        if row[0] == 'embedded_fonts' and row != ['embedded_fonts', 'no']:
            return {}
        if row[0] in ('embedded_files', 'image', 'group', 'font_file', 'face', 'file', 'data'):
            return {}
    return pins if seen == len(sx.children(board, 'footprint')) else {}


def written_limits(raw, sheet, board, parts, support, *, trial=None):
    """Match a saved brief to fresh KiCad terminals and the captured board. No edits or inference."""
    # Cheap negative path for arbitrary projects. Only distinctive brief
    # markers on the sheet can identify a supported set of design targets.
    if not any(marker.encode() in raw for marker in _BRIEF_MARKERS):
        return None
    tree = indicator.fields._tree(raw, 'saved schematic', 'kicad_sch')
    notes = [sx.unquote(obj[1]) for obj in sx.children(tree, 'text')]
    if not any(line.startswith(_BRIEF_MARKERS) for line in notes):
        return None
    try:
        if isinstance(board, bytes):
            board = indicator.fields._tree(board, 'open PCB', 'kicad_pcb')
        items, physical, libraries = _verified_parts(raw, sheet, tree, board, parts, support)
        if trial is not None:
            return _compare_part(trial, board, notes, items, parts, physical, libraries)
        calculate = _pad_limits if any(n.startswith(pad.TITLE) for n in notes) else _divider_limits
        return calculate(notes, items, parts, physical, libraries)
    except TrialClarification:
        raise
    except (ValueError, OSError, KeyError, IndexError, TypeError, AttributeError, ArithmeticError) as error:
        raise ValueError('Saved limits unverified. Check the complete operating notes, component values, '
                         'tolerances and terminal links in the schematic and PCB.') from error


def check_operating_notes(items, parts, physical, libraries):
    """An optional local explanation. Never treat clean ERC as compliance with the brief."""
    notes = [sx.unquote(obj[1]) for obj in items.values() if obj[0] == 'text']
    if any(note.startswith(pad.TITLE) for note in notes):
        try:
            return pad_report(notes, items, parts, physical, libraries)
        except (ValueError, TypeError, IndexError, KeyError, AttributeError, ArithmeticError):
            return 'Attenuator limits unchecked. Review notes, terminals, population and tolerances.', ''
    if 'Input divider and low-pass filter  /  design proposal' not in notes:
        return '', ''
    try:
        brief = _operating_brief(notes)
    except (ValueError, ArithmeticError):
        return 'Filter limits unchecked. Review the source, load and tolerance notes.', ''
    try:
        measured = evaluate_limits(brief, parts, physical, libraries, items)
    except (ValueError, TypeError, IndexError, KeyError, AttributeError, ArithmeticError):
        return 'Filter limits unchecked. Review the wiring, values, population and effective tolerances.', ''
    return operating_report(brief, *measured, parts=parts)


def operating_report(brief, refs, vals, assessment, *, proposed=False, parts=None):
    """Describe the exact assessment, keeping a preview distinct from the live drawing."""
    from .filtered_divider import bound
    gain, pole, draw, missed = assessment
    origin = 'Proposed sheet' if proposed else 'From the open sheet'
    headline = ('Outside the sheet limits · ' + ', '.join(missed) + '. See details.' if missed else
                'The divider meets the written DC and pole limits under the stated assumptions.')
    details = [
        f'{origin} · {refs[0]} {vals[0]} Ω in series, {refs[1]} {vals[1]} Ω and {refs[2]} {vals[2]} nF to return.',
        *(note for _, note in operating_notes(brief)[1:4]),
        f'DC gain {bound(gain[0]*100, False)}–{bound(gain[1]*100)}% · '
        f'pole {bound(pole[0], False)}–{bound(pole[1])} Hz · draw up to {bound(draw)} µA.',
    ]
    if missed:
        option = filtered_divider.substitution(brief, vals)
        if option:
            index, value = option
            units = 'nF' if index == 2 else 'Ω'
            details.append(f'With the same tolerances, {refs[index]} at {value} {units} would meet all three '
                           'limits with the other values unchanged. Review the actual part and recheck after editing.')
            if index < 2 and parts and not proposed:
                from . import component_review as reader
                ref = refs[index]
                prior = parts[ref]['value']
                # Mirror the literal command grammar. Never round a suggested
                # value or put arbitrary schematic text into an instruction.
                whole, fraction = divmod(value, 1000)
                mark = f'{whole}k{fraction:03d}'.rstrip('0')
                if (re.fullmatch(r'R[1-9][0-9]{0,5}', ref)
                        and indicator._CHANGE.fullmatch(f'Change {ref} from {prior} to {mark}')
                        and len(mark) <= len(prior) and reader._ohms(mark) == value
                        and set(parts[ref]['fields']) <= {'Effective tolerance','Description','Datasheet'}
                        and not any(parts[ref]['fields'].get(k) for k in ('Description','Datasheet'))):
                    details.append(f'With a matching saved PCB, select {ref} and ask “Set {ref} to {mark}” '
                                   'to check the change before approval.')
        else:
            details.append('No single E24 1–10 kΩ or E12 10–100 nF substitution meets all three limits.')
    details.append('Conditional calculation only. Confirm external wiring, drive, bias and ratings. No changes made.')
    return headline, '\n'.join(details)


def _ladder(circuit):
    # Lay out a three-branch ladder left to right on KiCad's 50 mil grid.
    poses, nodes, taps = {}, [['66.04 60.96']], []
    labels = ['INPUT']
    for i, ((_, end), x) in enumerate(zip(pad.ports(circuit), ('85.09', '105.41', '125.73')), 1):
        center = Decimal(x)
        if end == '/RETURN':
            poses[f'R{i}'] = (f'{x} 73.66 0', '', f'{center+Decimal("7.62")} 72.39',
                              f'{center+Decimal("7.62")} 74.93')
            nodes[-1].append(f'{x} 60.96')
            taps.append(x)
        else:
            poses[f'R{i}'] = (f'{x} 60.96 90', '', f'{x} 54.61', f'{x} 57.15')
            nodes[-1].append(f'{center-Decimal("3.81")} 60.96')
            nodes.append([f'{center+Decimal("3.81")} 60.96'])
            labels.append(end[1:])
    nodes[-1].append('143.51 60.96')
    labels.append('RETURN')
    nodes.append(['66.04 63.5', '71.12 63.5', '71.12 86.36', *(f'{x} 86.36' for x in taps),
                  '138.43 86.36', '138.43 63.5', '143.51 63.5'])
    return poses, nodes, labels, [row[0] for row in nodes[:-1]] + ['71.12 86.36'], taps


def _body(root, project, brief, choice):
    def uid(name):
        return f'(uuid "{indicator.fresh_id(root, name)}")'

    font = '(effects (font (size 1.27 1.27)))'
    # Position fields independently of pin direction, to leave the two buses clear.
    poses = {
        'J1': ('60.96 60.96 0', '(mirror y)', '60.96 53.34', '60.96 55.88'),
        'J2': ('148.59 60.96 0', '', '148.59 53.34', '148.59 55.88'),
        'R1': ('86.36 60.96 90', '', '86.36 54.61', '86.36 57.15'),
        'R2': ('105.41 73.66 0', '', '111.76 72.39', '111.76 74.93'),
        'C1': ('125.73 73.66 0', '', '132.08 72.39', '132.08 74.93'),
    }
    lines = (
        ('66.04 60.96', '82.55 60.96'),
        ('90.17 60.96', '105.41 60.96', '125.73 60.96', '143.51 60.96'),
        ('66.04 63.5', '71.12 63.5', '71.12 86.36', '105.41 86.36', '125.73 86.36',
         '138.43 86.36', '138.43 63.5', '143.51 63.5'),
    )
    labels = ('INPUT', 'FILTERED', 'RETURN')
    anchors = ('66.04 60.96', '105.41 60.96', '71.12 86.36')
    taps = ('105.41', '125.73')
    if isinstance(choice, pad.Choice):
        ladder, lines, labels, anchors, taps = _ladder(choice.circuit)
        poses.update(ladder)
        notes = pad.notes(brief, choice.circuit)
    else:
        notes = operating_notes(brief)

    for ref, (key, value, footprint) in components(choice).items():
        at, mirror, refpos, valpos = poses[ref]
        # KiCad applies the symbol's quarter turn to its text fields.
        field_angle = int(at.split()[2]) % 180
        hidden = {'Footprint': footprint, 'Datasheet': '', 'Description': ''}
        if ref[0] in 'RC':
            ppm = brief.resistor_ppm if ref[0] == 'R' else brief.capacitor_ppm
            hidden['Effective tolerance'] = f'+/-{ppm} ppm'
        extra = ' '.join(f'(property "{k}" "{v}" (at {at}) (hide yes) {font})' for k, v in hidden.items())
        yield sx.parse(f'''(symbol (lib_id "{key}") (at {at}) {mirror} (unit 1)
          (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no) {uid(ref)}
          (property "Reference" "{ref}" (at {refpos} {field_angle}) {font})
          (property "Value" "{value}" (at {valpos} {field_angle}) {font}) {extra}
          (pin "1" {uid(ref+'.1')}) (pin "2" {uid(ref+'.2')})
          (instances (project "{project}" (path "/{root}" (reference "{ref}") (unit 1)))))''')

    for label, line, pos in zip(labels, lines, anchors, strict=True):
        yield sx.parse(f'''(label "{label}" (at {pos} 0) (effects (font (size 1.27 1.27))
                           (justify left bottom)) {uid(label)})''')
        for a, b in zip(line, line[1:]):
            yield sx.parse(f'(wire (pts (xy {a})(xy {b})) (stroke (width 0)(type default)) {uid(a+b)})')
    for x in taps:
        for rail, tap in (('60.96', '69.85'), ('86.36', '77.47')):
            p = f'{x} {rail}'
            yield sx.parse(f'(junction (at {p})(diameter 0)(color 0 0 0 0){uid(p)})')
            yield sx.parse(f'(wire (pts (xy {p})(xy {x} {tap})) (stroke (width 0)(type default)) {uid(p+tap)})')

    for y, note in notes:
        yield sx.parse(f'(text "{note}" (exclude_from_sim no) (at 105 {y} 0) {font} {uid(str(y))})')


def propose(document: Path, template: bytes, support: Path, brief, resistors, capacitors, *, topology=None):
    """The project exists only as a proposed set of bytes. It grants no edit authority."""
    require(re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,47}\.kicad_sch', document.name),
            'Choose a simple name for the new project.')
    choice, count = (pad.select(brief, topology) if isinstance(brief, pad.Brief) else
                     filtered_divider.select(brief, resistors, capacitors))
    files = installed_entry.blank_project(document, template)
    tree = sx.parse(files[document.name].decode())
    root = indicator.object_id(tree)
    sx.one(tree, 'lib_symbols').extend(_symbols(support, {s for s, _, _ in components(choice).values()}))
    tree[-2:-2] = list(_body(root, document.stem, brief, choice))
    indicator.members(tree, inspect_junctions=True)
    raw = (sx.dump(tree)+'\n').encode()
    _, parts, power = transfer.sheet_parts(raw, document)
    require(not power and set(parts) == set(components(choice)), 'The proposed references are incomplete.')
    files[document.name] = raw
    return files, choice, count


def check_export(parts, choice):
    """Require an actual read through footprint_transfer.observations before transfer."""
    expected = components(choice)
    require(set(parts) == set(expected), 'The exported part list differs from the proposal.')
    observed = defaultdict(set)
    for ref, row in parts.items():
        _, value, library = expected[ref]
        require((row['value'], row['library']) == (value, library)
                and set(row['pads']) == {'1', '2'}, f'Check {ref} value, footprint and pins.')
        for pin, props in row['pads'].items():
            require(props['type'] == 'passive', f'Unexpected terminal type on {ref}.{pin}.')
            observed[props['net']].add((ref, pin))
    require(observed == nets(choice), 'The exported connections differ from the proposed network. Inspect every terminal.')


def readback(document, raw, netlist, erc, brief, resistors, capacitors, support, *, topology=None):
    """Recompute against the original brief, never infer ratings from symbols or a clean ERC."""
    choice, _ = (pad.select(brief, topology) if isinstance(brief, pad.Brief) else
                 filtered_divider.select(brief, resistors, capacitors))
    root, instances, parts = indicator._sheet_components(raw, document)
    tree = sx.parse(raw.decode())
    items, libraries, _ = indicator.members(tree, inspect_junctions=True)
    expected = components(choice)
    stock = {sx.unquote(lib[1]): lib for lib in _symbols(support, {s for s, _, _ in expected.values()})}
    require(libraries == stock, 'The cached library symbols changed. Verify the symbol definitions.')
    require(set(parts) == set(expected), 'The reference list changed. Review the schematic.')
    for ref, (symbol, value, footprint) in expected.items():
        part = parts[ref]
        require(part['lib_id'] == symbol and not part['alias'] and set(part['units']) == {1},
                f'Review the library identity for {ref}.')
        row = items[part['units'][1]['uuid']]
        props = indicator.fields._properties(row)
        require((props.get('Reference'), props.get('Value'), props.get('Footprint')) == (ref, value, footprint)
                and sx.one(row, 'in_bom') == ['in_bom', 'yes']
                and sx.one(row, 'exclude_from_sim') == ['exclude_from_sim', 'no'],
                f'Review {ref} and its value, footprint and inclusion settings.')
        if ref[0] in 'RC':
            ppm = brief.resistor_ppm if ref[0] == 'R' else brief.capacitor_ppm
            require(props.get('Effective tolerance') == f'+/-{ppm} ppm',
                    f'Review the effective tolerance for {ref}.')
    observed = transfer.observations(netlist, document, parts, instances)
    check_export(observed, choice)
    if isinstance(choice, pad.Choice):
        notes = [sx.unquote(obj[1]) for obj in items.values() if obj[0] == 'text']
        actual, refs, result = pad_observation(notes, items, observed, parts, libraries)
        require(actual == brief and refs == ('R1', 'R2', 'R3') and result == choice and not result.missed,
                'The actual attenuator does not match the reviewed brief.')
    report = indicator.reference.read_erc(document, erc, '/'+root)
    indicator.worker._complete_erc(report)
    return dict(parts=observed, erc=report)


def review_capacitor(brief, resistors, capacitors, listing):
    """The shunt capacitor sees the maximum loaded DC output. No transient rating implied."""
    from . import capacitor_review
    choice, _ = filtered_divider.select(brief, resistors, capacitors)
    spec = capacitor_review.Requirement(choice.c_nf*1000, brief.capacitor_ppm, 'EIA 0603',
                                       choice.output_mv, 'C1 · loaded-divider brief and DC corner calculation')
    return capacitor_review.review(spec, listing)
