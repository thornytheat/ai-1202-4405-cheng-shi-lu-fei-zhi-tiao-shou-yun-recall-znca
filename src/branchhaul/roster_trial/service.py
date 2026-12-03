"""名册试跑服务：双版本召回对比、幂等判定、失效拦截、裁定签发与回读核对。

所有写操作都在调用方提供的单个 SQLite 写事务内完成（``HaulDesk.manage`` 或
``HaulDesk`` 的包装方法会开启 ``BEGIN IMMEDIATE``），因此同一场试跑的并发重试
会在主键与 ``roster_trial_verdicts`` 上串行去重，不会新增判定。
"""

import json
from collections import Counter

from ..storage import Problem, as_object, encoded, fingerprint, key, many, whole
from ..hauler_rotas.changes import entries_from_snapshot
from .contracts import Appointment, build_verdict, side_view
from .adjudication import adjudicate_batch


class RosterTrialService:
    def __init__(self, desk):
        self.desk = desk

    # ---- 供 HaulDesk.manage 注册的 (transaction, document) 命令适配器 ----

    def run_command(self, tx, form):
        return self.run(tx, form, self.desk.clock())

    def adjudicate_command(self, tx, form):
        return self.adjudicate(tx, form, self.desk.clock())

    def issue_command(self, tx, form):
        return self.issue(tx, form, self.desk.clock())

    def read_command(self, tx, form):
        return self.report(tx, key(form.get('trial_id'), 'trial_id'), self.desk.clock())

    def verify_command(self, tx, form):
        return self.verify_in_tx(tx, key(form.get('trial_id'), 'trial_id'), self.desk.clock())

    # ---- 目标草稿解析 ----

    def _resolve_target(self, tx, document, trial_id):
        catalog_document = document.get('catalog') if isinstance(document.get('catalog'), dict) else None
        changes = document.get('changes') if isinstance(document.get('changes'), list) else (
            catalog_document or {}).get('changes')
        draft_id = key(document.get('draft') or (catalog_document or {}).get('draft') or f'trial-{trial_id}',
                       'draft')
        if changes is not None:
            expected = document.get('expected_generation', (catalog_document or {}).get('expected_generation'))
            cursor = whole(expected if expected is not None else tx.edition('catalog').generation,
                           'expected_generation')
            staged = self.desk.catalog.stage(tx, {
                'draft': draft_id, 'expected_generation': cursor, 'changes': changes})
            _base, draft_body, _promoted = tx.prepared(draft_id)
            return draft_id, staged['base'], draft_body['snapshot'], changes
        if 'draft' not in document and catalog_document is None:
            raise Problem('trial_target_missing',
                          'provide appointment batch with inline changes/catalog, or reference a staged draft', 422)
        base_generation, draft_body, _promoted = tx.prepared(draft_id)
        return draft_id, base_generation, draft_body['snapshot'], None

    @staticmethod
    def _changes_from_snapshot(base_snapshot, snapshot):
        """把「仅引用已暂存草稿」的快照差异反解成变更行，供裁定与安全子集签发。"""
        rows = []
        for reference in sorted(set(base_snapshot or {}) | set(snapshot or {})):
            before = (base_snapshot or {}).get(reference) or {}
            after = (snapshot or {}).get(reference) or {}
            if before == after:
                continue
            state = after or {'sequence': before.get('sequence', 1), 'entry': None}
            if state.get('entry') is None:
                rows.append({'operation': 'withdraw', 'sequence': state.get('sequence', 1),
                             'identifier': reference})
                continue
            entry = state['entry']
            rows.append({
                'operation': 'upsert', 'sequence': state.get('sequence', 1), 'identifier': reference,
                'title': entry['rota_caption'], 'detail': entry['loading_notes'], 'source': entry['source'],
                'district': entry['pickup_zone'], 'category': entry['load_type'],
                'tags': list(entry.get('waste_codes') or ()),
                'audience': list(entry.get('registered_carriers') or ()),
                'opens': entry['load_from'], 'closes': entry['load_until'],
                'capacity': entry['kilograms'], 'branch_cm': entry['max_branch_cm'],
                'fallback': entry['reserved_payload'], 'quality': entry['driver_reliability'],
                'flags': list(entry.get('vehicle_equipment') or ()), 'partner': entry['dispatch_partner'],
            })
        return rows

    # ---- 流水线评估（不落回执） ----

    def _evaluate(self, tx, appointment, catalog_override, now):
        evaluation = self.desk.evaluate_pipeline(
            tx, appointment.actor, appointment.query, appointment.query['at'], catalog_override, now)
        return side_view(evaluation)

    def _snapshot_override(self, snapshot, base_generation, draft_id):
        marker = {'generation': base_generation, 'starts': None,
                  'digest': fingerprint(snapshot), 'draft': draft_id}
        return marker, entries_from_snapshot(snapshot)

    # ---- 试跑 ----

    def run(self, tx, document, now):
        document = as_object(document, 'trial document')
        trial_id = key(document.get('trial_id') or 'trial-' + fingerprint(document)[:16], 'trial_id')
        request_digest = fingerprint(document)
        existing = tx.roster_trial(trial_id)
        if existing is not None:
            if existing['request_digest'] != request_digest:
                raise Problem('trial_conflict',
                              f'trial {trial_id} was already started with a different document', 409)
            # 同一场试跑的并发/重复重试：原样回读首次判定，不新增任何判定。
            return json.loads(existing['report'])

        settings = self.desk.settings
        default_at = whole(document.get('at', now), 'at', high=now)
        actor_default = key(document.get('actor', 'reader'), 'actor')
        raw_appointments = document.get('appointments')
        if not isinstance(raw_appointments, list) and isinstance(document.get('query'), dict):
            # 兼容登记册样例里的单个 query 对象：把它当作只有一条预约的批次。
            raw_appointments = [document['query']]
        appointments = [
            Appointment.read(raw, default_at, now, actor_default, settings)
            for raw in many(raw_appointments, 'appointments', 500)
        ]
        if not appointments:
            raise Problem('empty_trial', 'at least one pending collection appointment is required', 422)

        draft_id, base_generation, snapshot, changes = self._resolve_target(tx, document, trial_id)
        head = tx.edition('catalog')
        base_snapshot = tx.edition('catalog', generation=base_generation).value or {}
        if changes is None:
            changes = self._changes_from_snapshot(base_snapshot, snapshot)

        online_views = [self._evaluate(tx, appointment, None, now) for appointment in appointments]
        draft_override = self._snapshot_override(snapshot, base_generation, draft_id)
        draft_views = [self._evaluate(tx, appointment, draft_override, now) for appointment in appointments]
        verdicts = [build_verdict(appointment, online, draft)
                    for appointment, online, draft in zip(appointments, online_views, draft_views)]

        appointment_ids = [appointment.appointment_id for appointment in appointments]

        def evaluate_snapshot(candidate):
            override = self._snapshot_override(candidate, base_generation, draft_id)
            return [self._evaluate(tx, appointment, override, now) for appointment in appointments]

        ruling = adjudicate_batch(changes, base_snapshot, appointment_ids, evaluate_snapshot)

        regressions = [
            {'appointment_id': verdict['appointment_id'],
             'online_slot_ids': verdict['online']['slot_ids'],
             'draft_slot_ids': verdict['draft']['slot_ids']}
            for verdict in verdicts if verdict['regression']
        ]
        counts = Counter(verdict['classification'] for verdict in verdicts)
        report = {
            'trial_id': trial_id,
            'state': 'completed',
            'created_at': now,
            'completed_at': now,
            'actor': actor_default,
            'at': default_at,
            'draft': {'draft_id': draft_id, 'base_generation': base_generation,
                      'digest': fingerprint(snapshot)},
            'anchor': head.marker,
            'appointment_count': len(appointments),
            'appointments': [appointment.to_record() for appointment in appointments],
            'verdicts': verdicts,
            'regressions': regressions,
            'classification_counts': dict(sorted(counts.items())),
            'adjudication': ruling,
        }
        tx.save_roster_trial(
            trial_id=trial_id, request_digest=request_digest, draft_id=draft_id, actor=actor_default,
            at_value=default_at, anchor_generation=head.generation, anchor_digest=head.digest,
            draft_digest=fingerprint(snapshot), state='completed',
            created_at=now, updated_at=now, report=report)
        for position, verdict in enumerate(verdicts, 1):
            tx.save_roster_trial_verdict(trial_id, verdict['appointment_id'], position,
                                          verdict['classification'], verdict)
        return json.loads(encoded(report))

    def adjudicate(self, tx, document, now):
        report = self.run(tx, document, now)
        ruling = report['adjudication']
        return {
            'trial_id': report['trial_id'],
            'decision': ruling['decision'],
            'regressions': report['regressions'],
            'classification_counts': report['classification_counts'],
            'adjudication': ruling,
        }

    def report(self, tx, trial_id, now):
        row = tx.roster_trial(trial_id)
        if row is None:
            raise Problem('trial_missing', trial_id, 404)
        report = json.loads(row['report'])
        head = tx.edition('catalog')
        binding_valid = head.generation == row['anchor_generation']
        if row['state'] == 'issued':
            effective_state = 'issued'
        elif not binding_valid:
            # 名册回滚或换版后，旧试跑判定在读取时即标记失效。
            effective_state = 'stale'
        else:
            effective_state = row['state']
        return {
            **report,
            'state': effective_state,
            'persisted_state': row['state'],
            'catalog_head': head.marker,
            # 试跑锚定的目录世代与当前名册头一致才仍然可用于签发；
            # 回滚、恢复或新签发都会推进世代，旧判定随即失效。
            'binding_valid': binding_valid,
            'issued_generation': row['issued_generation'],
        }

    # ---- 签发（拒绝沿用失效试跑 / 红线回归） ----

    def _expected_for(self, tx, appointment_records, catalog_override, now):
        expected = []
        for record in appointment_records:
            appointment = Appointment.from_record(record)
            view = self._evaluate(tx, appointment, catalog_override, now)
            expected.append({
                'appointment_id': appointment.appointment_id,
                'actor': appointment.actor,
                'servable': view['servable'],
                'outcome': view['outcome'],
                'slot_ids': view['slot_ids'],
                'quantities': view['quantities'],
                'slots': view['slots'],
            })
        return expected

    @staticmethod
    def _coverage_preserved(report, expected):
        expected_by = {item['appointment_id']: item for item in expected}
        lost = [verdict['appointment_id'] for verdict in report['verdicts']
                if verdict['online']['servable']
                and not expected_by[verdict['appointment_id']]['servable']]
        return {'ok': not lost, 'lost_appointments': lost}

    def issue(self, tx, document, now):
        document = as_object(document, 'issuance document')
        trial_id = key(document.get('trial_id'), 'trial_id')
        row = tx.roster_trial(trial_id)
        if row is None:
            raise Problem('trial_missing', trial_id, 404)
        report = json.loads(row['report'])

        # 已成功签发的试跑重复提交时回读同一份签发结果，不重复发布。
        if row['state'] == 'issued':
            prior = tx.latest_roster_issuance(trial_id)
            if prior is not None:
                record = json.loads(prior['record'])
                record['duplicate'] = True
                return record

        head = tx.edition('catalog')
        if head.generation != row['anchor_generation']:
            # 本次签发事务随后整体回滚；失效状态以回读时的世代比对为准。
            raise Problem(
                'trial_stale',
                f'trial {trial_id} is bound to catalog generation {row["anchor_generation"]} '
                f'but the roster head is generation {head.generation}; a rollback or newer edition '
                f'invalidated the trial verdicts, so reusing them at issuance is refused. '
                f'Re-run the trial against the current roster and adjudicate again.', 409)

        mode = key(document.get('mode', 'adjudicated'), 'mode')
        if mode not in ('adjudicated', 'full'):
            raise Problem('unknown_issue_mode', 'mode must be adjudicated or full', 422)
        effective_at = whole(document.get('effective_at', now), 'effective_at')
        if effective_at < head.starts:
            raise Problem('regressed_effective_time',
                           f'effective_at {effective_at} precedes current roster starts {head.starts}', 409)

        ruling = report.get('adjudication') or {}
        if mode == 'full':
            if report.get('regressions') and not document.get('allow_regressions'):
                ids = ', '.join(item['appointment_id'] for item in report['regressions'])
                raise Problem(
                    'coverage_regression',
                    f'the pending draft leaves previously servable appointments without a vehicle '
                    f'after the edition change: {ids}; issue mode=adjudicated to publish only the '
                    f'compatible subset ruled by the system, or repair the batch and re-run the trial.', 409)
            draft_id = report['draft']['draft_id']
            publication = self.desk.catalog.publish(tx, {'draft': draft_id, 'effective_at': effective_at})
        else:
            if ruling.get('decision') == 'blocked' or ruling.get('residual_regressions'):
                raise Problem('no_safe_subset',
                               'the adjudication found interacting changes that still lose coverage; '
                               'no compatible subset can be issued for this trial', 409)
            issuable = ruling.get('issuable_changes') or []
            if not issuable:
                raise Problem('no_issuable_changes',
                               'the adjudication ruled every change in the batch out; nothing compatible to issue', 409)
            safe_draft = key(document.get('safe_draft') or f'{trial_id}-safe', 'safe_draft')
            staged = self.desk.catalog.stage(tx, {
                'draft': safe_draft, 'expected_generation': head.generation, 'changes': issuable})
            if staged['rejected']:
                raise Problem('adjudicated_changes_rejected',
                               encoded(staged['rejected']), 409)
            publication = self.desk.catalog.publish(tx, {'draft': safe_draft, 'effective_at': effective_at})
            draft_id = safe_draft

        generation = publication['edition']['generation']
        published = tx.edition('catalog', generation=generation)
        override = (published.marker, self.desk.catalog.snapshots.load(published))
        expected = self._expected_for(tx, report['appointments'], override, now)
        coverage = self._coverage_preserved(report, expected)
        if not coverage['ok']:
            raise Problem('coverage_regression',
                           'issued edition still loses coverage for: ' + ', '.join(coverage['lost_appointments']), 409)

        issuance_id = key(document.get('issuance_id') or f'iss-{trial_id}-{generation}', 'issuance_id')
        record = {
            'issuance_id': issuance_id,
            'trial_id': trial_id,
            'mode': mode,
            'draft': draft_id,
            'edition': publication['edition'],
            'effective_at': effective_at,
            'issued_at': now,
            'adjudication_decision': ruling.get('decision'),
            'ruling_summary': {
                'units': [
                    {'unit_id': unit['unit_id'], 'kind': unit['kind'], 'decision': unit['decision'],
                     'paired': unit['paired'], 'coupling': unit['coupling'], 'refs': unit['refs'],
                     'lines': unit['lines']}
                    for unit in ruling.get('units', [])
                ],
                'excluded': ruling.get('excluded', []),
                'lost_in_full_draft': ruling.get('lost_appointments_in_full_draft', []),
                'residual_regressions': ruling.get('residual_regressions', []),
            },
            'expected': expected,
            'coverage_preserved': coverage,
        }
        tx.save_roster_issuance(
            issuance_id=issuance_id, trial_id=trial_id, draft_id=draft_id, mode=mode,
            generation=generation, effective_at=effective_at, issued_at=now, record=record)
        tx.update_roster_trial_state(trial_id, 'issued', now, issued_generation=generation)
        return json.loads(encoded(record))

    # ---- 回读核对 ----

    def _load_issuance(self, tx, trial_id):
        row = tx.roster_trial(trial_id)
        if row is None:
            raise Problem('trial_missing', trial_id, 404)
        issuance_row = tx.latest_roster_issuance(trial_id)
        if issuance_row is None:
            raise Problem('issuance_missing', f'trial {trial_id} has no issuance result to read back', 404)
        return row, json.loads(issuance_row['record'])

    @staticmethod
    def _pairs(view_or_slots, from_slots=False):
        if from_slots:
            return [(item['identifier'], int(item['quantity'])) for item in view_or_slots]
        return [(slot['identifier'], int(slot['quantity'])) for slot in view_or_slots['slots']]

    def verify_in_tx(self, tx, trial_id, now):
        row, record = self._load_issuance(tx, trial_id)
        report = json.loads(row['report'])
        expected_by = {item['appointment_id']: item for item in record['expected']}
        checks = []
        for appointment_record in report['appointments']:
            appointment = Appointment.from_record(appointment_record)
            view = self._evaluate(tx, appointment, None, now)
            expected = expected_by[appointment.appointment_id]
            expected_pairs = self._pairs(expected['slots'], from_slots=True)
            actual_pairs = self._pairs(view)
            checks.append({
                'appointment_id': appointment.appointment_id,
                'matched': actual_pairs == expected_pairs,
                'expected_slots': expected_pairs,
                'actual_slots': actual_pairs,
                'actual_outcome': view['outcome'],
                'receipt_request_id': appointment.appointment_id,
            })
        return {
            'trial_id': trial_id,
            'issuance_id': record['issuance_id'],
            'edition': record['edition'],
            'mode': record['mode'],
            'readback': 'pipeline',
            'verified': all(check['matched'] for check in checks),
            'coverage_preserved': record.get('coverage_preserved'),
            'checks': checks,
        }

    def verify_with_receipts(self, trial_id):
        """通过正式查询/回执回读链路核对：用原预约重新查询并回读签发回执。"""
        with self.desk.ledger.transaction() as tx:
            row, record = self._load_issuance(tx, trial_id)
            report = json.loads(row['report'])
            appointment_records = report['appointments']
            expected_by = {item['appointment_id']: item for item in record['expected']}

        checks = []
        for appointment_record in appointment_records:
            appointment = Appointment.from_record(appointment_record)
            # 与线上同一条查询链路：写入（或命中）以原预约编号为键的正式回执。
            self.desk.search(dict(appointment.query), appointment.actor)
            receipt = self.desk.receipt(appointment.actor, appointment.appointment_id)
            actual_pairs = [(line['identifier'], int(line['quantity']))
                            for line in receipt['haul_slots']]
            expected = expected_by[appointment.appointment_id]
            expected_pairs = [(line['identifier'], int(line['quantity'])) for line in expected['slots']]
            checks.append({
                'appointment_id': appointment.appointment_id,
                'subject': appointment.query['subject'],
                'matched': actual_pairs == expected_pairs,
                'expected_slots': expected_pairs,
                'actual_slots': actual_pairs,
                'receipt_request_id': appointment.appointment_id,
                'receipt_outcome': receipt['outcome'],
                'receipt_catalog_generation': receipt['binding']['query_editions']['catalog']['generation'],
            })
        return {
            'trial_id': trial_id,
            'issuance_id': record['issuance_id'],
            'edition': record['edition'],
            'mode': record['mode'],
            'readback': 'receipt',
            'verified': all(check['matched'] for check in checks),
            'coverage_preserved': record.get('coverage_preserved'),
            'checks': checks,
        }
