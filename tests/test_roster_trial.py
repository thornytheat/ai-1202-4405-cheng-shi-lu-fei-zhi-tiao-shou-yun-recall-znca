from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import unittest

from branchhaul.desk import HaulDesk
from branchhaul.fixtures import load_settings, load_trial_scenario, stage_initial
from branchhaul.roster_trial.demo import run_trial_demo
from branchhaul.server import Service
from branchhaul.storage import Problem


def ask(site, route, body=None, token=None, method=None):
    headers = {'Content-Type': 'application/json'}
    if token is not None:
        headers['Authorization'] = 'Bearer ' + token
    data = json.dumps(body).encode() if body is not None else None
    request = Request(site + route, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=10) as result:
            return result.status, json.load(result)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


class TestRosterTrial(unittest.TestCase):
    def setUp(self):
        self.scenario = load_trial_scenario()
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / 'roster-trial.sqlite3'
        self.desk = HaulDesk(self.path, load_settings(), clock=lambda: self.scenario['clock'])
        self.assertTrue(stage_initial(self.desk, self.scenario['register']))
        self.doc1 = self.scenario['trial']
        self.doc2 = self.scenario['recovery_trial']

    def verdict(self, report, appointment_id):
        return next(item for item in report['verdicts'] if item['appointment_id'] == appointment_id)

    def test_trial_runs_same_batch_against_online_and_draft(self):
        report = self.desk.run_roster_trial(self.doc1)
        self.assertEqual(report['trial_id'], 'night-relief-01')
        self.assertEqual(report['anchor']['generation'], 1)
        self.assertEqual(report['draft']['base_generation'], 1)
        self.assertEqual(report['appointment_count'], 3)

        night = self.verdict(report, 'appt-night-01')
        self.assertEqual(night['online']['slot_ids'], ['haul-night-old'])
        self.assertEqual(night['online']['quantities'], {'haul-night-old': 4})
        self.assertEqual(night['draft']['slot_ids'], ['haul-night-new'])
        self.assertEqual(night['draft']['quantities'], {'haul-night-new': 4})
        self.assertFalse(night['regression'])
        self.assertEqual(night['classification'], 'rerouted')

        north = self.verdict(report, 'appt-north-01')
        self.assertEqual(north['online']['slot_ids'], ['haul-west'])
        self.assertTrue(north['online']['servable'])
        self.assertFalse(north['draft']['servable'])
        self.assertEqual(north['draft']['slot_ids'], [])
        self.assertEqual(north['draft']['recall_fallback'], 'all_candidates_filtered')
        self.assertTrue(north['regression'])
        self.assertEqual(north['classification'], 'regression_lost')

        central = self.verdict(report, 'appt-central-01')
        self.assertEqual(central['online']['slot_ids'], ['haul-central'])
        self.assertEqual(central['draft']['slot_ids'], ['haul-central'])
        self.assertEqual(central['classification'], 'unchanged')
        self.assertEqual(report['regressions'], [
            {'appointment_id': 'appt-north-01',
             'online_slot_ids': ['haul-west'], 'draft_slot_ids': []}])

    def test_concurrent_retries_do_not_add_verdicts(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            replies = list(pool.map(lambda _index: self.desk.run_roster_trial(self.doc1), range(5)))
        self.assertEqual(replies[0], replies[-1])
        self.assertTrue(all(report['trial_id'] == self.doc1['trial_id'] for report in replies))
        with self.desk.ledger.transaction() as tx:
            self.assertEqual(tx.sql.execute('SELECT COUNT(*) FROM roster_trials').fetchone()[0], 1)
            self.assertEqual(tx.roster_trial_verdict_count(self.doc1['trial_id']), 3)
            self.assertEqual(tx.sql.execute('SELECT COUNT(*) FROM roster_trial_verdicts').fetchone()[0], 3)

        # A repeated sequential retry returns the same persisted report.
        again = self.desk.run_roster_trial(self.doc1)
        self.assertEqual(again, replies[0])
        with self.desk.ledger.transaction() as tx:
            self.assertEqual(tx.roster_trial_verdict_count(self.doc1['trial_id']), 3)

    def test_single_query_shape_is_treated_as_one_appointment_batch(self):
        single = {
            'trial_id': 'single-query-north',
            'draft': 'night-relief-single',
            'expected_generation': 1,
            'changes': self.doc1['changes'],
            'query': self.doc1['appointments'][1],
        }
        report = self.desk.run_roster_trial(single)
        self.assertEqual(report['appointment_count'], 1)
        self.assertEqual(report['verdicts'][0]['appointment_id'], 'appt-north-01')
        self.assertTrue(report['verdicts'][0]['regression'])

    def test_same_trial_id_with_different_document_is_conflict(self):
        self.desk.run_roster_trial(self.doc1)
        with self.assertRaises(Problem) as error:
            self.desk.run_roster_trial(self.doc1 | {'at': self.doc1['at'] + 1})
        self.assertEqual(error.exception.code, 'trial_conflict')
        self.assertEqual(error.exception.status, 409)

    def test_rollback_invalidates_old_trial_and_issue_refuses_reuse(self):
        report = self.desk.run_roster_trial(self.doc1)
        self.assertEqual(report['anchor']['generation'], 1)
        self.desk.manage('publish', self.scenario['publish_draft'])
        rollback = self.desk.manage('restore', self.scenario['rollback'])
        self.assertEqual(rollback['edition']['generation'], 3)

        after = self.desk.roster_trial_report(self.doc1['trial_id'])
        self.assertFalse(after['binding_valid'])
        self.assertEqual(after['state'], 'stale')
        # The historical verdicts remain readable as a record, but are not reusable.
        self.assertEqual(len(after['verdicts']), 3)
        with self.desk.ledger.transaction() as tx:
            self.assertEqual(tx.roster_trial_verdict_count(self.doc1['trial_id']), 3)

        with self.assertRaises(Problem) as error:
            self.desk.issue_roster({**self.scenario['issue'], 'trial_id': self.doc1['trial_id']})
        self.assertEqual(error.exception.code, 'trial_stale')
        self.assertEqual(error.exception.status, 409)
        # The refused issuance must not have created an issuance record or edition.
        with self.desk.ledger.transaction() as tx:
            self.assertIsNone(tx.latest_roster_issuance(self.doc1['trial_id']))
            self.assertEqual(tx.edition('catalog').generation, 3)

    def test_full_draft_issuance_is_blocked_by_coverage_regression(self):
        self.desk.run_roster_trial(self.doc1)
        with self.assertRaises(Problem) as error:
            self.desk.issue_roster({'trial_id': self.doc1['trial_id'], 'mode': 'full',
                                    'effective_at': 1780000600})
        self.assertEqual(error.exception.code, 'coverage_regression')
        self.assertEqual(error.exception.status, 409)
        with self.desk.ledger.transaction() as tx:
            self.assertEqual(tx.edition('catalog').generation, 1)
            self.assertIsNone(tx.latest_roster_issuance(self.doc1['trial_id']))

    def test_adjudication_rules_night_pair_together_and_holds_collateral_change(self):
        report = self.desk.run_roster_trial(self.doc1)
        ruling = report['adjudication']
        self.assertEqual(ruling['decision'], 'partial_issue')
        units = {unit['unit_id']: unit for unit in ruling['units']}
        pair = units['pair:haul-night-old=>haul-night-new']
        self.assertEqual(pair['decision'], 'accept_together')
        self.assertTrue(pair['paired'])
        self.assertEqual(pair['coupling'], 'explicit_replaces')
        self.assertEqual(set(pair['refs']), {'haul-night-old', 'haul-night-new'})
        west = units['ref:haul-west']
        self.assertEqual(west['decision'], 'hold')
        self.assertEqual(west['reason'], 'coverage_regression')
        self.assertIn('appt-north-01', west['lost_when_alone'])
        self.assertIn('appt-north-01', west['restores_when_removed'])

        issuable = {(row['identifier'], row['operation']) for row in ruling['issuable_changes']}
        self.assertEqual(issuable, {('haul-night-new', 'upsert'), ('haul-night-old', 'withdraw')})
        excluded_refs = {item.get('identifier') for item in ruling['excluded']}
        self.assertIn('haul-west', excluded_refs)
        self.assertTrue(any(row['identifier'] == 'haul-bad-window' and row['reason'] == 'invalid_window'
                            for row in ruling['invalid_rows']))
        # The safe subset preserves every originally servable appointment.
        self.assertEqual(ruling['residual_regressions'], [])
        for appointment_id, coverage in ruling['coverage'].items():
            self.assertTrue(coverage['safe_subset']['servable'], appointment_id)

    def test_adjudicated_issue_and_receipt_readback_match_original_appointments(self):
        self.desk.run_roster_trial(self.doc1)
        issue_doc = {'trial_id': self.doc1['trial_id'], 'mode': 'adjudicated',
                     'effective_at': 1780000800}
        issuance = self.desk.issue_roster(issue_doc)
        self.assertEqual(issuance['edition']['generation'], 2)
        self.assertEqual(issuance['draft'], 'night-relief-01-safe')
        self.assertTrue(issuance['coverage_preserved']['ok'])

        # Re-issuing the same trial is idempotent and returns the stored issuance.
        duplicate = self.desk.issue_roster(issue_doc)
        self.assertTrue(duplicate['duplicate'])
        self.assertEqual(duplicate['edition']['generation'], 2)

        readback = self.desk.roster_trial_readback(self.doc1['trial_id'])
        self.assertTrue(readback['verified'], readback['checks'])
        actual = {check['appointment_id']: check['actual_slots'] for check in readback['checks']}
        self.assertEqual(actual['appt-night-01'], [('haul-night-new', 4)])
        self.assertEqual(actual['appt-north-01'], [('haul-west', 5)])
        self.assertEqual(actual['appt-central-01'], [('haul-central', 3)])

        # The canonical receipt readback path returns the issued edition's recommendation.
        receipt = self.desk.receipt('reader', 'appt-night-01')
        self.assertEqual(receipt['binding']['query_editions']['catalog']['generation'], 2)
        self.assertEqual([slot['identifier'] for slot in receipt['haul_slots']], ['haul-night-new'])
        self.assertEqual(receipt['haul_slots'][0]['quantity'], 4)

        # The transactional readback command (CLI `load trial_readback`) agrees.
        in_tx = self.desk.manage('trial_readback', {'trial_id': self.doc1['trial_id']})
        self.assertTrue(in_tx['verified'])
        self.assertTrue(all(check['matched'] for check in in_tx['checks']))

    def test_full_narrative_demo_runs_all_checks(self):
        # The demo owns its seeding, so give it a fresh database like the CLI does.
        demo_directory = TemporaryDirectory()
        self.addCleanup(demo_directory.cleanup)
        demo_desk = HaulDesk(Path(demo_directory.name) / 'demo.sqlite3', load_settings(),
                             clock=lambda: self.scenario['clock'])
        result = run_trial_demo(demo_desk, self.scenario)
        self.assertTrue(result['all_passed'], [c for c in result['checks'] if not c['passed']])
        self.assertEqual(result['stale_issue_rejected']['code'], 'trial_stale')
        self.assertTrue(result['readback']['verified'])
        self.assertEqual(result['concurrent']['verdict_rows'], 3)

    def test_http_trial_routes_require_operator_and_verify_readback(self):
        with Service(('127.0.0.1', 0), self.desk, 'terminal-operator',
                     {'staff': 'staff-roster-key'}) as service:
            thread = Thread(target=service.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                site = 'http://127.0.0.1:' + str(service.server_port)
                status, denied = ask(site, '/api/admin/trial', self.doc1)
                self.assertEqual(status, 401)
                self.assertEqual(denied['error'], 'unauthenticated')

                status, report = ask(site, '/api/admin/trial', self.doc1, token='terminal-operator')
                self.assertEqual(status, 200, report)
                self.assertEqual(report['trial_id'], 'night-relief-01')

                status, viewed = ask(site, '/api/admin/trials/night-relief-01', token='terminal-operator')
                self.assertEqual(status, 200, viewed)
                self.assertTrue(viewed['binding_valid'])

                status, issued = ask(site, '/api/admin/issue',
                                     {'trial_id': 'night-relief-01', 'mode': 'adjudicated',
                                      'effective_at': 1780000800},
                                     token='terminal-operator')
                self.assertEqual(status, 200, issued)
                self.assertEqual(issued['edition']['generation'], 2)

                status, readback = ask(site, '/api/admin/trials/night-relief-01/readback',
                                       token='terminal-operator', method='POST')
                self.assertEqual(status, 200, readback)
                self.assertTrue(readback['verified'], readback)

                status, wrong_key = ask(site, '/api/admin/trials/night-relief-01', token='staff-roster-key')
                self.assertEqual(status, 403)
            finally:
                service.shutdown()
                thread.join(timeout=2)

    def test_publish_with_trial_reference_also_refuses_after_rollback(self):
        # The canonical publish action honors a trial binding as the issuance gate too.
        self.desk.run_roster_trial(self.doc1)
        self.desk.manage('publish', self.scenario['publish_draft'])
        self.desk.manage('restore', self.scenario['rollback'])
        with self.assertRaises(Problem) as error:
            self.desk.manage('publish', {**self.scenario['publish_draft'],
                                         'trial_id': self.doc1['trial_id'],
                                         'effective_at': 1780000900})
        self.assertEqual(error.exception.code, 'trial_stale')

    def test_cli_trial_demo_is_self_contained(self):
        command = [sys.executable, '-m', 'branchhaul', 'trial-demo']
        env = os.environ | {'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}
        proc = subprocess.run(command, capture_output=True, text=True, env=env, timeout=40)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data['all_passed'])
        self.assertEqual(data['concurrent']['identical'], True)
        self.assertEqual(data['concurrent']['verdict_rows'], 3)
        self.assertEqual(data['stale_issue_rejected']['code'], 'trial_stale')
        self.assertTrue(data['readback']['verified'])


if __name__ == '__main__':
    unittest.main()
