"""变更批次的相容性裁定。

裁定不看变更行的「表面意图」，而是以同一批预约在各反事实名册快照上的真实召回
结果为准：

* 结构非法或同序号冲突的行沿用 M2 的隔离结论，判 ``reject_invalid``；
* 「旧车退班 + 新车接替」这类互补变更被识别为一个必须一起生效的单元
  （显式 ``replaces`` 字段，或同片区同类别同服务标签的退/补配对）；
* 对每个单元做「只应用该单元」与「从全量草稿中撤下该单元」两次反事实试跑，
  若它会让线上原本有车的预约变得无车可派，则判 ``hold``，不得随签发生效；
* 其余单元判 ``accept`` / ``accept_together``，组成可一起签发的安全子集。
"""

from dataclasses import asdict
from itertools import groupby
import re

from ..storage import many
from ..hauler_rotas.changes import change_feed, consolidate

NIGHT_CUE = re.compile(r'夜班|晚班|夜班|night|overnight', re.IGNORECASE)
REPLACEMENT_FIELDS = ('replaces', 'replaces_identifier', 'supersedes', 'successor_of')
REPLACED_BY_FIELDS = ('replaced_by', 'successor', 'new_identifier', 'takes_over')


def _raw_by_line(changes):
    return {line: row for line, row in enumerate(many(changes, 'changes'), 1) if isinstance(row, dict)}


def _entry_state(change):
    if change.entry is None:
        return None
    return asdict(change.entry)


def _winning_refs(changes, committed_refs):
    """Mirror consolidate's per-identifier newest-sequence selection."""
    accepted, _rejects = change_feed(changes)
    ordered = sorted((change for feed in accepted.values() for change in feed),
                      key=lambda change: (change.haul_reference, -change.sequence, change.row))
    winning = {}
    for reference, batch in groupby(ordered, key=lambda change: change.haul_reference):
        sequence_groups = groupby(batch, key=lambda change: change.sequence)
        serial, newest = next(sequence_groups)
        rows = list(newest)
        winning[reference] = {'sequence': serial, 'rows': rows}
    return winning


def _footprint(entry):
    if not entry:
        return None
    tags = set(entry.get('waste_codes') or ()) | set(entry.get('vehicle_equipment') or ())
    text = ' '.join([entry.get('rota_caption') or '', entry.get('loading_notes') or ''] + list(tags))
    return {
        'district': entry.get('pickup_zone'),
        'category': entry.get('load_type'),
        'tags': set(entry.get('waste_codes') or ()),
        'night': bool(NIGHT_CUE.search(text)),
    }


def _same_footprint(old_entry, new_entry):
    old = _footprint(old_entry)
    new = _footprint(new_entry)
    if not old or not new:
        return False
    if old['district'] != new['district'] or old['category'] != new['category']:
        return False
    if old['tags'] & new['tags']:
        return True
    return old['night'] and new['night']


def _link_reason(withdraw_raw, upsert_raw, withdraw_ref, upsert_ref, base_entry, new_entry):
    for field in REPLACEMENT_FIELDS:
        if isinstance(upsert_raw.get(field), str) and upsert_raw[field].strip() == withdraw_ref:
            return 'explicit_replaces'
    for field in REPLACED_BY_FIELDS:
        if isinstance(withdraw_raw.get(field), str) and withdraw_raw[field].strip() == upsert_ref:
            return 'explicit_replaced_by'
    if _same_footprint(base_entry, new_entry):
        return 'same_footprint'
    return None


def _singleton_unit(reference, info, raw_by_line):
    rows = info['rows']
    first = rows[0]
    raw_rows = [raw_by_line[row.row] for row in rows if row.row in raw_by_line]
    operation = 'withdraw' if first.entry is None else 'upsert'
    state = {'sequence': info['sequence'], 'entry': _entry_state(first)}
    return {
        'unit_id': f'ref:{reference}',
        'kind': 'single_change',
        'paired': False,
        'coupling': None,
        'refs': [reference],
        'lines': sorted(row.row for row in rows),
        'operations': {reference: operation},
        'rows': raw_rows,
        'states': {reference: state},
    }


def _merge_pair(withdraw_unit, upsert_unit, coupling, line_of):
    wref = withdraw_unit['refs'][0]
    uref = upsert_unit['refs'][0]
    lines = sorted(withdraw_unit['lines'] + upsert_unit['lines'])
    rows = sorted(withdraw_unit['rows'] + upsert_unit['rows'], key=lambda raw: line_of.get(id(raw), 1 << 30))
    return {
        'unit_id': f'pair:{wref}=>{uref}',
        'kind': 'replacement_pair',
        'paired': True,
        'coupling': coupling,
        'refs': [wref, uref],
        'lines': lines,
        'operations': {**withdraw_unit['operations'], **upsert_unit['operations']},
        'rows': rows,
        'states': {**withdraw_unit['states'], **upsert_unit['states']},
    }


def build_units(changes, base_snapshot):
    raw_by_line = _raw_by_line(changes)
    line_of = {id(raw): line for line, raw in raw_by_line.items()}
    _feed, feed_rejects = change_feed(changes)
    full_snapshot, faults, committed = consolidate(changes, base_snapshot or {})
    winning = _winning_refs(changes, committed)

    conflict_lines = {fault['row'] for fault in faults if fault['reason'] == 'conflicting_change'}
    units = []
    for reference in committed:
        info = winning.get(reference)
        if info is None or any(row.row in conflict_lines for row in info['rows']):
            continue
        units.append(_singleton_unit(reference, info, raw_by_line))

    # Pair retiring withdraws with their successor upserts.
    withdraws = [unit for unit in units if unit['operations'][unit['refs'][0]] == 'withdraw']
    upserts = [unit for unit in units if unit['operations'][unit['refs'][0]] == 'upsert']
    merged = set()
    pairs = []
    used_upserts = set()
    for withdraw in sorted(withdraws, key=lambda unit: min(unit['lines'])):
        wref = withdraw['refs'][0]
        base_entry = (base_snapshot or {}).get(wref, {}).get('entry')
        w_raw = withdraw['rows'][0] if withdraw['rows'] else {}
        for upsert in sorted(upserts, key=lambda unit: min(unit['lines'])):
            if upsert['unit_id'] in used_upserts:
                continue
            uref = upsert['refs'][0]
            u_raw = upsert['rows'][0] if upsert['rows'] else {}
            new_entry = upsert['states'][uref]['entry']
            coupling = _link_reason(w_raw, u_raw, wref, uref, base_entry, new_entry)
            if coupling is None:
                continue
            pair = _merge_pair(withdraw, upsert, coupling, line_of)
            pairs.append(pair)
            merged.add(withdraw['unit_id'])
            merged.add(upsert['unit_id'])
            used_upserts.add(upsert['unit_id'])
            break
    units = pairs + [unit for unit in units if unit['unit_id'] not in merged]
    units.sort(key=lambda unit: (min(unit['lines']), unit['unit_id']))

    invalid = []
    for rejection in sorted(feed_rejects + faults, key=lambda item: (item['row'], item['reason'])):
        raw = raw_by_line.get(rejection['row'], {})
        invalid.append({
            'row': rejection['row'],
            'identifier': raw.get('identifier'),
            'reason': rejection['reason'],
            'decision': 'reject_invalid',
        })
    return units, invalid, full_snapshot


def apply_states(snapshot, state_groups):
    revised = dict(snapshot or {})
    for states in state_groups:
        for reference, state in states.items():
            revised[reference] = dict(state)
    return revised


def revert_unit(full_snapshot, unit, base_snapshot):
    revised = dict(full_snapshot)
    for reference in unit['refs']:
        if reference in (base_snapshot or {}):
            revised[reference] = dict(base_snapshot[reference])
        else:
            revised.pop(reference, None)
    return revised


def _coverage_map(appointment_ids, views):
    return {aid: view for aid, view in zip(appointment_ids, views)}


def adjudicate_batch(changes, base_snapshot, appointment_ids, evaluate):
    """Return the system ruling over a change batch.

    ``evaluate(snapshot)`` runs the full recall pipeline for every appointment and
    returns :func:`side_view` dicts in ``appointment_ids`` order.
    """
    units, invalid_rows, full_snapshot = build_units(changes, base_snapshot)

    base_views = _coverage_map(appointment_ids, evaluate(base_snapshot))
    full_views = _coverage_map(appointment_ids, evaluate(full_snapshot))
    lost_in_full = [aid for aid in appointment_ids
                    if base_views[aid]['servable'] and not full_views[aid]['servable']]

    for unit in units:
        alone_snapshot = apply_states(base_snapshot, [unit['states']])
        alone_views = _coverage_map(appointment_ids, evaluate(alone_snapshot))
        unit['lost_when_alone'] = [aid for aid in appointment_ids
                                   if base_views[aid]['servable'] and not alone_views[aid]['servable']]
        minus_snapshot = revert_unit(full_snapshot, unit, base_snapshot)
        minus_views = _coverage_map(appointment_ids, evaluate(minus_snapshot))
        unit['restores_when_removed'] = [aid for aid in lost_in_full if minus_views[aid]['servable']]
        if unit['lost_when_alone']:
            unit['decision'] = 'hold'
            unit['reason'] = 'coverage_regression'
        else:
            unit['decision'] = 'accept_together' if unit['paired'] else 'accept'
            unit['reason'] = ('replacement_pair_covers' if unit['paired'] else 'coverage_preserved')

    safe_units = [unit for unit in units if unit['decision'] in ('accept', 'accept_together')]
    safe_snapshot = apply_states(base_snapshot, [unit['states'] for unit in safe_units])
    safe_views = _coverage_map(appointment_ids, evaluate(safe_snapshot))
    residual = [aid for aid in appointment_ids if base_views[aid]['servable'] and not safe_views[aid]['servable']]

    issuable_changes = []
    seen_rows = set()
    for unit in sorted(safe_units, key=lambda item: min(item['lines'])):
        for row in unit['rows']:
            marker = (row.get('identifier'), row.get('operation'), row.get('sequence'),
                       tuple(sorted(row.keys())))
            if marker in seen_rows:
                continue
            seen_rows.add(marker)
            issuable_changes.append(row)

    excluded = list(invalid_rows)
    for unit in units:
        if unit['decision'] == 'hold':
            excluded.append({
                'unit_id': unit['unit_id'],
                'lines': unit['lines'],
                'refs': unit['refs'],
                'identifier': unit['refs'][0],
                'reason': unit['reason'],
                'lost_appointments': unit['lost_when_alone'],
                'restores_appointments': unit['restores_when_removed'],
                'decision': 'hold',
            })

    if residual:
        decision = 'blocked'
    elif excluded:
        decision = 'partial_issue'
    else:
        decision = 'ready'

    coverage = {}
    for aid in appointment_ids:
        coverage[aid] = {
            'base': {'servable': base_views[aid]['servable'], 'slot_ids': base_views[aid]['slot_ids']},
            'draft_full': {'servable': full_views[aid]['servable'], 'slot_ids': full_views[aid]['slot_ids']},
            'safe_subset': {'servable': safe_views[aid]['servable'], 'slot_ids': safe_views[aid]['slot_ids']},
        }

    return {
        'decision': decision,
        'units': units,
        'invalid_rows': invalid_rows,
        'excluded': excluded,
        'issuable_changes': issuable_changes,
        'safe_unit_ids': [unit['unit_id'] for unit in safe_units],
        'held_unit_ids': [unit['unit_id'] for unit in units if unit['decision'] == 'hold'],
        'lost_appointments_in_full_draft': lost_in_full,
        'residual_regressions': residual,
        'coverage': coverage,
    }
