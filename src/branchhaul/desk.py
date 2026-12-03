from dataclasses import replace
from time import time

from .storage import HaulLedger, Problem, as_object, fingerprint, key, number, whole
from .waste_intake.service import WasteIntakeRewriter
from .hauler_rotas.service import HaulerRotasCatalog
from .load_acceptance.contracts import LoadAcceptanceDemand
from .load_acceptance.service import LoadAcceptanceRestrictions
from .haul_sources.service import HaulSourcesFinder
from .truck_payload.service import TruckPayloadObservations, freshness, selection_counts
from .collection_assignment.service import CollectionAssignmentDeskDecision
from .dispatch_note.contracts import DispatchNoteBinding
from .dispatch_note.service import DispatchNoteReceipts
from .roster_trial.service import RosterTrialService



class HaulDesk:
    def __init__(self, path, settings, clock=None):
        self.clock = clock or (lambda: int(time()))
        self.settings = settings
        self.ledger = HaulLedger(path)
        self.rewrite = WasteIntakeRewriter()
        self.catalog = HaulerRotasCatalog()
        self.policies = LoadAcceptanceRestrictions(settings)
        self.finder = HaulSourcesFinder(settings)
        self.features = TruckPayloadObservations(settings)
        self.decider = CollectionAssignmentDeskDecision(settings)
        self.receipts = DispatchNoteReceipts(settings)
        self.trials = RosterTrialService(self)
        self.experiments = None
        self.commands = {'stage': self.catalog.stage, 'publish': self.catalog.publish, 'restore': self.catalog.restore,
                         'lexicon': self.rewrite.update, 'restrictions': self.policies.update,
                         'observations': self.features.append,
                         'trial': self.trials.run_command,
                         'adjudicate': self.trials.adjudicate_command,
                         'issue': self.trials.issue_command,
                         'trial_read': self.trials.read_command,
                         'trial_readback': self.trials.verify_command}
        self.streams = ['catalog', 'lexicon', 'restrictions', 'observations']
        if self.experiments is not None:
            self.streams.append('experiments')
            self.commands['experiment'] = self.experiments.update

    def manage(self, action, dispatch_manifest_form):
        collection_endpoint = self.commands.get(action)
        if collection_endpoint is None:
            raise Problem('operation_missing', action, 404)
        with self.ledger.transaction(writing=True) as haul_roster_transaction:
            return collection_endpoint(haul_roster_transaction, as_object(dispatch_manifest_form, 'administrative document'))

    def editions(self):
        with self.ledger.transaction() as haul_roster_transaction:
            now = self.clock()
            return {truck_name: {'active': haul_roster_transaction.edition(truck_name, at=now).marker, 'head': haul_roster_transaction.edition(truck_name).marker}
                    for truck_name in self.streams}

    def _live(self, haul_roster_transaction, now):
        live = {truck_name: haul_roster_transaction.edition(truck_name, at=now).marker for truck_name in self.streams}
        return live | {'settings': fingerprint(self.settings)}

    def _request(self, dispatch_manifest_form, now):
        haul_roster_data = as_object(dispatch_manifest_form, 'query')
        conversion_permitted = {'text', 'scope', 'request_id', 'subject', 'at', 'amount', 'limit', 'district', 'category',
                   'branch_cm', 'from_request', 'experiment'}
        unknown = sorted(haul_roster_data.keys() - conversion_permitted)
        if unknown:
            raise Problem('unrecognized_query_field', ', '.join(unknown))
        load_result = {truck_name: key(haul_roster_data[truck_name], truck_name) for truck_name in ('scope', 'district', 'category', 'from_request', 'experiment') if truck_name in haul_roster_data}
        load_result['request_id'] = key(haul_roster_data.get('request_id'), 'request_id')
        load_result['subject'] = key(haul_roster_data.get('subject', load_result['request_id']), 'subject')
        load_result['text'] = key(haul_roster_data.get('text'), 'text', 420)
        load_result['limit'] = whole(haul_roster_data.get('limit', 4), 'limit', 1, self.settings['display_limit'])
        load_result['amount'] = whole(haul_roster_data.get('amount', 1), 'amount', 1, self.settings['max_request'])
        if 'branch_cm' in haul_roster_data:
            load_result['branch_cm'] = number(haul_roster_data['branch_cm'], 'branch_cm')
        if 'at' in haul_roster_data:
            load_result['at'] = whole(haul_roster_data['at'], 'at', high=now)
        return load_result

    def search(self, dispatch_manifest_form, loader):
        loader = key(loader, 'actor')
        with self.ledger.transaction(writing=True) as haul_roster_transaction:
            now = self.clock()
            collection = self._request(dispatch_manifest_form, now)
            digest = self.receipts.request_key(collection)
            collection.setdefault('at', now)
            live = self._live(haul_roster_transaction, now)
            existing = self.receipts.cached(haul_roster_transaction, loader, collection['request_id'], digest, live)
            if existing is not None:
                return self.receipts.recheck(haul_roster_transaction, existing, loader, now, self.catalog, self.policies)
            return self.execute(haul_roster_transaction, loader, collection, now, live, digest)

    def candidates_at(self, haul_roster_transaction, collection_demand, as_of, now):
        haul_roster_version, truck_entries = self.catalog.at(haul_roster_transaction, as_of)
        if as_of != now:
            # Grant history is usable only when the principal still has access.
            permitted = self.policies.covers(haul_roster_transaction, collection_demand.actor, truck_entries, now)
            truck_entries = tuple(item for item in truck_entries if item.haul_reference in permitted)
            if self.settings['citations']:
                clock_current = {item.haul_reference: item for item in self.catalog.at(haul_roster_transaction, now)[1]}
                truck_entries = tuple(item for item in truck_entries if clock_current.get(item.haul_reference) == item)
        return haul_roster_version, truck_entries

    def evaluate_pipeline(self, sql, user, inquiry, when, catalog_override, wall_time, context=()):
        """Run recall + acceptance + features + assignment without writing a receipt.

        ``catalog_override`` is ``(edition_marker, entries)`` for trial runs that
        must evaluate a staged draft snapshot instead of the published catalog.
        """
        collection = LoadAcceptanceDemand.read(inquiry, user)
        if catalog_override is None:
            base, documents = self.candidates_at(sql, collection, when, wall_time)
        else:
            base, documents = catalog_override
        words = self.rewrite.prepare(sql, inquiry, when, context)
        eligible = self.policies.apply(sql, documents, words, collection, when)
        payload_observed = {'catalog': base, 'lexicon': words.edition, 'restrictions': eligible.edition}
        combined = self.finder.search(words, eligible.accepted, payload_observed)
        as_index = {truck_record.haul_reference: truck_record for truck_record in eligible.accepted}
        shortlist = [as_index[item.haul_reference] for item in combined.matches]
        payload_observed['observations'], signals = self.features.at(sql, shortlist, when)
        live = self._live(sql, wall_time)
        offered = self.decide_live(sql, collection, inquiry, live, payload_observed, wall_time,
                                   words, combined, shortlist, signals)
        return {'decision': offered, 'words': words, 'eligible': eligible,
                'combined': combined, 'versions': payload_observed}

    def execute(self, sql, user, inquiry, wall_time, authority, signature):
        at = inquiry['at']
        context = ()
        reference = inquiry.get('from_request')
        if reference:
            saved = self.receipts.retrieve(sql,user,reference,authority)
            if saved['subject'] != inquiry['subject'] or saved['as_of'] > at:
                raise Problem('invalid_conversation','prior receipt is not in this decision history',409)
            context = self.receipts.recheck(sql,saved,user,wall_time,self.catalog,self.policies)['context_terms']
        evaluation = self.evaluate_pipeline(sql, user, inquiry, at, None, wall_time, context)
        proof = DispatchNoteBinding(evaluation['versions'], authority, evaluation['combined'].context_key)
        return self.receipts.write(sql,user,inquiry,signature,evaluation['words'],evaluation['combined'],
                                   evaluation['eligible'],evaluation['decision'],proof)

    def decide_live(self, haul_roster_transaction, collection_demand, collection, live, revisions, now, words, recall, truck_entries, values):
        when = collection['at']
        route_events = self.receipts.history(haul_roster_transaction, collection_demand.actor, collection['subject'], when)
        trial = self.experiments
        control = trial.assignment(haul_roster_transaction, collection, collection_demand, when, now) if trial else None
        picked = self.decider.choose(truck_entries,recall.matches,values,words,collection_demand,collection,when,route_events,control)
        if trial and picked.lines:
            revisions['experiments'] = live['experiments']
            trial.log_display(haul_roster_transaction,control,picked.details['routing'],now)
        picked.details['signal_summary'] = selection_counts(values)
        picked.details['signal_freshness'] = freshness(values,self.settings['feature_ttl'])
        return picked

    def receipt(self, loader, request_id):
        with self.ledger.transaction() as haul_roster_transaction:
            now = self.clock()
            load_result = self.receipts.retrieve(haul_roster_transaction, loader, key(request_id, 'request_id'), self._live(haul_roster_transaction, now))
            return self.receipts.recheck(haul_roster_transaction, load_result, loader, now, self.catalog, self.policies)

    def feedback(self, loader, dispatch_manifest_form):
        with self.ledger.transaction(writing=True) as haul_roster_transaction:
            now = self.clock()
            return self.receipts.feedback(haul_roster_transaction, loader, dispatch_manifest_form, now, self._live(haul_roster_transaction, now),
                                          lambda load_result: self.receipts.recheck(haul_roster_transaction, load_result, loader, now, self.catalog, self.policies))

    # ---- 绿废名册签发前试跑 ----

    def run_roster_trial(self, document):
        with self.ledger.transaction(writing=True) as haul_roster_transaction:
            return self.trials.run(haul_roster_transaction, document, self.clock())

    def adjudicate_roster_changes(self, document):
        with self.ledger.transaction(writing=True) as haul_roster_transaction:
            return self.trials.adjudicate(haul_roster_transaction, document, self.clock())

    def issue_roster(self, document):
        with self.ledger.transaction(writing=True) as haul_roster_transaction:
            return self.trials.issue(haul_roster_transaction, document, self.clock())

    def roster_trial_report(self, trial_id):
        with self.ledger.transaction() as haul_roster_transaction:
            return self.trials.report(haul_roster_transaction, trial_id, self.clock())

    def roster_trial_readback(self, trial_id):
        return self.trials.verify_with_receipts(trial_id)

    # 简短别名，便于按业务动词直接调用。
    def trial(self, document):
        return self.run_roster_trial(document)

    def adjudicate(self, document):
        return self.adjudicate_roster_changes(document)

    def issue(self, document):
        return self.issue_roster(document)

    def trial_report(self, trial_id):
        return self.roster_trial_report(trial_id)

    def trial_readback(self, trial_id):
        return self.roster_trial_readback(trial_id)
