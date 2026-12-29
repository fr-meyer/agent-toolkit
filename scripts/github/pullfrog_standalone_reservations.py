"""Local, non-refundable Runtime reservations on a single SQLite journal.

This port cannot qualify a checkpoint or authorize a hosted effect. Only a
trusted host supplies a checkpoint, cancellation command, request and clock.
Inspection never creates storage or restores a previous process's permit.
"""
import os
import re
import sqlite3
import time

import pullfrog_standalone_contract as contract
import pullfrog_standalone_decision as decision
from pullfrog_standalone_sqlite import SQLiteBackend
from pullfrog_standalone_store import StoreError, canonical, digest, parse, require


def _sha(value):
    return type(value) is str and re.fullmatch('[0-9a-f]{64}', value) is not None


def _subject(doc):
    artifacts = doc['artifacts']
    if doc['phase'] == 'decision_started':
        evidence = artifacts['evidence']
        return 'decision', dict(schema=decision.V2_INPUT_SCHEMA, request=doc['request'],
            binding=doc['binding'], rubric_version=decision.V2_RUBRIC_VERSION, rubric=decision.V2_RUBRIC,
            evidence=evidence, evidence_digest=evidence['evidence_digest'],
            eligible_actions=artifacts['eligible_actions'])
    if doc['phase'] == 'worker_ready':
        return 'coding', artifacts['worker_plan']
    if doc['phase'] == 'publication_pending':
        return 'publication', artifacts['publication_plan']
    if doc['phase'] == 'action_pending':
        intent = artifacts['action_intent']
        require(intent['action'] in ('retry_ci', 'request_review'), 'invalid_action')
        return intent['action'], intent
    raise StoreError('no_reservable_effect')


def _validate_outcome(outcome, claim):
    require(type(outcome) is dict and set(outcome) == {
        'effect_id', 'payload_digest', 'response_sha256', 'post_started',
        'cost_microusd', 'retry_allowed', 'usage'} and claim.get('kind') == 'decision'
        and outcome['payload_digest'] == claim['subject_digest']
        and (outcome['response_sha256'] is None or _sha(outcome['response_sha256']))
        and type(outcome['post_started']) is bool and outcome['cost_microusd'] is None
        and outcome['retry_allowed'] is False and type(outcome['usage']) is dict
        and set(outcome['usage']) == {'input_tokens', 'output_tokens'}
        and all(v is None or contract._int(v, 0) for v in outcome['usage'].values()),
        'invalid_decision_outcome')


class SQLiteReservations:
    """Bind one trusted process to one journal generation and request.

    Without an independently retained checkpoint this is an observer only.
    For first provisioning the host may explicitly inventory the new empty
    file. Never derive restart authority from the file being recovered.
    """

    def __init__(self, backend, request, *, generation, expected_checkpoint=None,
                 now=lambda: int(time.time())):
        require(type(backend) is SQLiteBackend and contract._int(generation, 1), 'invalid_backend_or_fence')
        self.backend, self.generation, self.now = backend, generation, now
        self.request = contract.validate_request(request)
        require(all(self.request[k] == v for k, v in backend.slot.items()), 'slot_mismatch')
        self._pid, self._issued = os.getpid(), set()
        self._anchor = self._prior = None
        view = self.inventory()
        if expected_checkpoint is not None:
            require(view['checkpoint'] == expected_checkpoint, 'recovery_checkpoint_mismatch')
            self._anchor = view['ledger_digest']
            self._prior = view

    def _load(self, db):
        journal = self.backend._load(db)
        current = journal.read()
        if current:
            require(digest(current['document']['request']) == digest(self.request), 'request_mismatch')
            require(current['generation'] == self.generation, 'stale_fence')
        row = db.execute('SELECT ledger, digest FROM reservations WHERE id=1').fetchone()
        require(row is not None, 'reservation_history_missing')
        ledger = parse(row[0])
        require(type(ledger) is dict and set(ledger) == {'slot', 'claims', 'outcomes', 'cancelled'}
                and canonical(ledger) == row[0] and digest(ledger) == row[1]
                and ledger['slot'] == self.backend.slot and type(ledger['cancelled']) is bool
                and type(ledger['claims']) is dict and type(ledger['outcomes']) is dict,
                'reservation_history_corrupt')
        for key, claim in ledger['claims'].items():
            require(_sha(key) and type(claim) is dict and set(claim) == {
                    'kind', 'ack_id', 'sequence', 'subject_digest', 'deadline', 'consumed_at', 'envelope_digest'}
                    and _sha(claim['envelope_digest'])
                    and contract._int(claim['deadline'], 1, self.request['expires_at'])
                    and contract._int(claim['consumed_at'], self.request['issued_at'], claim['deadline'] - 1)
                    and contract._int(claim.get('sequence'), 1, len(journal.records)),
                    'reservation_history_corrupt')
            reserved = journal.records[claim['sequence'] - 1]
            doc = reserved['document']
            kind, subject = _subject(doc)
            require(claim['ack_id'] == reserved['ack_id'] and kind == claim['kind']
                    and claim['subject_digest'] == contract.digest(subject)
                    and key == digest(dict(kind=kind, binding=doc['binding'],
                        attempt=doc['state']['attempts'], subject_digest=claim['subject_digest'])),
                    'reservation_checkpoint_mismatch')
        for key, outcome in ledger['outcomes'].items():
            _validate_outcome(outcome, ledger['claims'].get(key, {}))
            require(key == outcome['effect_id'], 'outcome_identity_mismatch')
        return current, ledger

    def _read(self):
        with self.backend._connection() as db:
            db.execute('BEGIN')
            return self._load(db)

    def inventory(self):
        record, ledger = self._read()
        identity = dict(request_digest=digest(self.request), generation=self.generation,
                        ack_id=record['ack_id'] if record else None, ledger_digest=digest(ledger))
        return dict(**identity, checkpoint=digest(identity), cancelled=ledger['cancelled'],
                    phase=record['document']['phase'] if record else 'new_empty',
                    claims=ledger['claims'], outcomes=ledger['outcomes'],
                    retry_allowed=False, hosted_effect_allowed=False)

    def _change(self, update, *, stop_or_account=False):
        require(self._anchor is not None and os.getpid() == self._pid, 'reservation_checkpoint_required')
        with self.backend._connection() as db:
            db.execute('BEGIN IMMEDIATE')
            record, ledger = self._load(db)
            require(record is not None, 'missing_admission')
            if stop_or_account:
                # Cancellation can race consumption. Late accounting survives
                # cancellation. Neither operation can grant a new permit.
                require(not self._prior['cancelled'] or ledger['cancelled'], 'reservation_history_changed')
                for name in ('claims', 'outcomes'):
                    require(all(ledger[name].get(k) == v for k, v in self._prior[name].items()),
                            'reservation_history_changed')
            else:
                require(digest(ledger) == self._anchor, 'reservation_history_changed')
            result = update(record, ledger)
            checksum = digest(ledger)
            db.execute('UPDATE reservations SET ledger=?, digest=? WHERE id=1',
                       (canonical(ledger), checksum))
            try:
                db.commit()
            except sqlite3.Error as exc:
                raise StoreError('ambiguous_ack_reconcile_required') from exc
            if self.backend.lose_next_ack:
                self.backend.lose_next_ack = False
                raise StoreError('ambiguous_ack_reconcile_required')
            db.execute('BEGIN')
            current, persisted = self._load(db)
            require(current == record and digest(persisted) == checksum, 'ambiguous_ack_reconcile_required')
            self._anchor = checksum
            self._prior = persisted
            return result

    def is_set(self):
        """Persistent cancellation signal. An unavailable history stops work."""
        try:
            return self._read()[1]['cancelled']
        except StoreError:
            return True

    def cancel(self):
        def stop(record, ledger):
            ledger['cancelled'] = True
            return True
        return self._change(stop, stop_or_account=True)

    def consume(self, envelope):
        def reserve(record, ledger):
            doc, budget = record['document'], self.request['budget']
            state = doc['state']
            require(not ledger['cancelled'] and not state['terminal'] and state['in_flight']
                    and _sha(self.request.get('pr_authority_digest')), 'inactive_request')
            contract.validate_binding(doc['binding'], self.request, head_sha=state['current_head'])
            kind, subject = _subject(doc)
            deadline = min(self.request['expires_at'], state['started_at'] + budget['max_seconds'])
            if kind in ('coding', 'publication'):
                deadline = min(deadline, doc['artifacts']['worker_plan']['deadline'])
            usage = {k: state[k] for k in ('attempts', 'seconds', 'cost_microusd')}
            now = self.now()
            require(contract._int(now, state['started_at'], deadline - 1)
                    and now >= state['started_at'] + usage['seconds'] - 1
                    and 1 <= usage['attempts'] <= budget['max_attempts']
                    and usage['cost_microusd'] <= budget['max_cost_microusd'], 'reservation_exhausted')
            identity = dict(kind=kind, binding=doc['binding'], attempt=state['attempts'],
                            subject_digest=contract.digest(subject))
            key = digest(identity)
            ack = {k: record[k] for k in ('digest', 'ack_id', 'generation', 'sequence', 'previous_digest')}
            expected = dict(effect_id=key, identity=identity, checkpoint=ack, deadline=deadline,
                            usage=usage, budget=budget)
            require(type(envelope) is dict and set(envelope) == set(expected) | {'disclosure'}
                    and digest({k: envelope[k] for k in expected}) == digest(expected),
                    'reservation_envelope_mismatch')
            disclosure = envelope['disclosure']
            require((kind != 'decision' and disclosure is None) or
                    (kind == 'decision' and type(disclosure) is dict
                     and disclosure.get('payload_digest') == identity['subject_digest']),
                    'reservation_disclosure_mismatch')
            require(key not in ledger['claims'], 'already_consumed')
            # The runtime verifies the trusted disclosure, which contains
            # fractional clock readings. Keep only its envelope digest here.
            checksum = contract.digest(envelope)
            ledger['claims'][key] = dict(kind=kind, ack_id=record['ack_id'], sequence=record['sequence'],
                subject_digest=identity['subject_digest'], deadline=deadline,
                consumed_at=now, envelope_digest=checksum)
            return dict(effect_id=key, envelope_digest=checksum, status='consumed')
        receipt = self._change(reserve)
        self._issued.add(digest(receipt))
        return receipt

    def active(self, claim):
        if os.getpid() != self._pid or digest(claim) not in self._issued:
            return False
        current, ledger = self._read()
        saved = ledger['claims'].get(claim['effect_id'])
        if (not saved or not current or ledger['cancelled'] or digest(ledger) != self._anchor
                or claim['effect_id'] in ledger['outcomes']
                or not contract._int(self.now(), saved['consumed_at'], saved['deadline'] - 1)):
            return False
        if current['ack_id'] == saved['ack_id']:
            return True
        # Runtime reserves before the controller persists action_started.
        doc = current['document']
        return (saved['kind'] in ('retry_ci', 'request_review')
                and current['sequence'] == saved['sequence'] + 1
                and doc['phase'] == 'action_started' and doc['state']['in_flight']
                and not doc['state']['terminal']
                and digest(doc['artifacts']['action_intent']) == saved['subject_digest'])

    def record_outcome(self, outcome):
        def retain(record, ledger):
            require(type(outcome) is dict and _sha(outcome.get('effect_id')), 'invalid_decision_outcome')
            key = outcome['effect_id']
            _validate_outcome(outcome, ledger['claims'].get(key, {}))
            require(key not in ledger['outcomes'], 'outcome_already_recorded')
            ledger['outcomes'][key] = outcome
            return digest(outcome)
        return self._change(retain, stop_or_account=True)
