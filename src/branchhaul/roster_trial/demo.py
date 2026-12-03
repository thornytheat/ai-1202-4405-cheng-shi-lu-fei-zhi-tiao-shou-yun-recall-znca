"""「夜班换班 + 别处漏车」完整试跑故事的可执行编排。

被 ``python -m branchhaul trial-demo`` 与 ``tests/test_roster_trial.py`` 共用，
顺序严格对应值班脚本：

1. 同一场试跑并发重试 5 次，判定只落一份；
2. 发布含问题批次的草稿并回滚名册；
3. 旧试跑在签发时被 ``trial_stale`` 拒绝；
4. 基于回滚后的世代用新游标重跑试跑，系统裁定夜班接替对一起生效、
   撤回北区分线的变更被扣留；
5. 签发安全子集并通过正式回执链路用原预约回读核对实际推荐。
"""

from concurrent.futures import ThreadPoolExecutor

from ..fixtures import load_trial_scenario, stage_initial
from ..storage import Problem


def _verdict_index(report):
    return {verdict['appointment_id']: verdict for verdict in report['verdicts']}


def _unit_brief(ruling):
    return [{'unit_id': unit['unit_id'], 'decision': unit['decision'],
             'kind': unit['kind'], 'paired': unit['paired'], 'coupling': unit['coupling'],
             'refs': unit['refs'], 'lines': unit['lines'],
             'lost_when_alone': unit.get('lost_when_alone', []),
             'restores_when_removed': unit.get('restores_when_removed', [])}
            for unit in ruling['units']]


def run_trial_demo(desk, scenario=None, concurrency=5):
    scenario = scenario or load_trial_scenario()
    checks = []

    def check(name, condition, detail=None):
        checks.append({'check': name, 'passed': bool(condition), 'detail': detail})
        if not condition:
            raise RuntimeError(f'trial demo check failed: {name} ({detail})')

    check('seed_register', stage_initial(desk, scenario['register']))

    first_doc = scenario['trial']
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        replies = list(pool.map(lambda _index: desk.run_roster_trial(first_doc), range(concurrency)))
    first = replies[0]
    check('concurrent_replies_identical', all(report == first for report in replies),
          {'replies': len(replies)})
    with desk.ledger.transaction() as tx:
        trial_rows = tx.sql.execute('SELECT COUNT(*) AS total FROM roster_trials').fetchone()['total']
        verdict_rows = tx.roster_trial_verdict_count(first_doc['trial_id'])
    check('single_trial_row', trial_rows == 1, {'trial_rows': trial_rows})
    check('verdicts_not_duplicated', verdict_rows == len(first_doc['appointments']),
          {'verdict_rows': verdict_rows, 'appointments': len(first_doc['appointments'])})

    before = _verdict_index(first)
    check('night_appointment_follows_replacement',
         before['appt-night-01']['online']['slot_ids'] == ['haul-night-old']
         and before['appt-night-01']['draft']['slot_ids'] == ['haul-night-new'],
         {'online': before['appt-night-01']['online']['slot_ids'],
          'draft': before['appt-night-01']['draft']['slot_ids']})
    check('north_appointment_regresses_in_full_draft',
         before['appt-north-01']['online']['slot_ids'] == ['haul-west']
         and before['appt-north-01']['draft']['servable'] is False
         and before['appt-north-01']['regression'] is True)
    check('central_appointment_unchanged',
         before['appt-central-01']['online']['slot_ids'] == ['haul-central']
         and before['appt-central-01']['draft']['slot_ids'] == ['haul-central'])
    check('first_ruling_partial', first['adjudication']['decision'] == 'partial_issue',
          {'decision': first['adjudication']['decision']})

    publication = desk.manage('publish', scenario['publish_draft'])
    rollback = desk.manage('restore', scenario['rollback'])
    check('rollback_advanced_generation', rollback['edition']['generation'] == 3,
          {'rollback': rollback})

    stale_rejection = None
    try:
        desk.issue_roster({**scenario['issue'], 'trial_id': first_doc['trial_id']})
    except Problem as error:
        stale_rejection = {'code': error.code, 'status': error.status, 'detail': str(error)}
    check('stale_trial_rejected_at_issue', stale_rejection is not None
          and stale_rejection['code'] == 'trial_stale', stale_rejection)

    first_report_after = desk.roster_trial_report(first_doc['trial_id'])
    check('old_trial_binding_invalid_after_rollback',
          first_report_after['binding_valid'] is False
          and first_report_after['state'] == 'stale',
          {'binding_valid': first_report_after['binding_valid'], 'state': first_report_after['state']})

    recovery_doc = scenario['recovery_trial']
    recovery = desk.run_roster_trial(recovery_doc)
    ruling = recovery['adjudication']
    check('recovery_ruling_partial', ruling['decision'] == 'partial_issue',
          {'decision': ruling['decision']})
    pair_units = [unit for unit in ruling['units'] if unit['kind'] == 'replacement_pair']
    check('night_pair_ruled_together',
          len(pair_units) == 1 and pair_units[0]['decision'] == 'accept_together'
          and set(pair_units[0]['refs']) == {'haul-night-old', 'haul-night-new'},
          _unit_brief(ruling))
    held = [unit for unit in ruling['units'] if unit['decision'] == 'hold']
    check('west_withdraw_held_for_missed_trips',
          len(held) == 1 and held[0]['refs'] == ['haul-west']
          and 'appt-north-01' in held[0]['lost_when_alone'], _unit_brief(ruling))
    issuable_ids = sorted({row['identifier'] for row in ruling['issuable_changes']})
    check('safe_subset_contains_night_pair_only',
          issuable_ids == ['haul-night-new', 'haul-night-old'], {'issuable_ids': issuable_ids})
    check('invalid_window_row_rejected',
          any(row['identifier'] == 'haul-bad-window' and row['reason'] == 'invalid_window'
              for row in ruling['invalid_rows']), ruling['invalid_rows'])

    issuance = desk.issue_roster(scenario['issue'])
    check('issuance_edition_generation', issuance['edition']['generation'] == 4,
          {'edition': issuance['edition']})
    check('issuance_coverage_preserved', issuance['coverage_preserved']['ok'] is True,
          issuance['coverage_preserved'])

    readback = desk.roster_trial_readback(recovery_doc['trial_id'])
    check('readback_verified_against_original_appointments', readback['verified'] is True,
          readback['checks'])
    actual = {check['appointment_id']: check['actual_slots'] for check in readback['checks']}
    check('readback_night_uses_new_truck', actual['appt-night-01'] == [('haul-night-new', 4)], actual)
    check('readback_north_keeps_west', actual['appt-north-01'] == [('haul-west', 5)], actual)
    check('readback_central_unchanged', actual['appt-central-01'] == [('haul-central', 3)], actual)

    return {
        'story': scenario.get('story'),
        'checks': checks,
        'all_passed': all(item['passed'] for item in checks),
        'concurrent': {'replies': concurrency, 'trial_rows': trial_rows, 'verdict_rows': verdict_rows,
                       'identical': all(report == first for report in replies)},
        'first_trial': {
            'trial_id': first['trial_id'],
            'anchor': first['anchor'],
            'classification_counts': first['classification_counts'],
            'regressions': first['regressions'],
            'units': _unit_brief(first['adjudication']),
        },
        'rollback': {'publish': publication, 'restore': rollback},
        'stale_issue_rejected': stale_rejection,
        'recovery_trial': {
            'trial_id': recovery['trial_id'],
            'classification_counts': recovery['classification_counts'],
            'decision': ruling['decision'],
            'units': _unit_brief(ruling),
            'issuable_changes': ruling['issuable_changes'],
            'excluded': ruling['excluded'],
        },
        'issuance': {key: issuance[key] for key in (
            'issuance_id', 'trial_id', 'mode', 'draft', 'edition', 'effective_at',
            'adjudication_decision', 'ruling_summary', 'coverage_preserved')},
        'readback': readback,
    }
