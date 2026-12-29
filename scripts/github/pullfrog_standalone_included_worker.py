"""Opt-in, included-entitlement coding boundary. No default host or publisher.

Only trusted, independently qualified host code may supply HostPorts. The
candidate process never receives these objects, an account, or any credential.
"""
import copy
import threading
import time
from dataclasses import dataclass
from typing import Callable

import pullfrog_standalone_execution_profile as profiles
import pullfrog_standalone_worker as worker
from pullfrog_standalone_contract import digest


CAPABILITIES = profiles.CAPABILITIES | {
    'included_only', 'no_overage_or_fallback', 'node_policy', 'native_auth_separation',
    'private_home', 'sanitized_environment', 'no_personal_mounts', 'no_credentials',
    'no_egress', 'pid_and_disk_limits', 'owned_cancellation', 'independent_usage',
    'trusted_validation', 'quiescence_and_cleanup',
}


@dataclass(frozen=True)
class HostPorts:
    """Fixed control-plane ports. No invocation of task-supplied callbacks."""
    verify: Callable       # verify(context) -> authenticated entitlement and grant
    claim: Callable        # claim(grant) -> durable consumed handle, once per plan
    execute: Callable      # execute(handle, task, *, check) -> no trusted output
    reap: Callable         # reap(handle) -> stop owned jobs and clean up on all paths
    readback: Callable     # readback(handle) -> independent usage and validator receipt


def _require(condition):
    if not condition:
        raise worker.WorkerError('included_worker_reconciliation_required')


def _identifier(value):
    return type(value) is str and 0 < len(value) <= 200 and value.isprintable()


def _limits(profile):
    limits = profile['limits']
    _require(limits['cost_microusd'] == 0 and limits['remote_jobs'] == 1)
    _require(all(_identifier(profile[k]) for k in ('account_ref', 'node_id')))
    extra = {k: profile[k] for k in ('pids', 'disk_bytes')}
    _require(all(type(v) is int and v > 0 for v in extra.values()))
    return {**limits, **extra}


class IncludedWorker:
    def __init__(self, *, profile, host, cancel):
        self._profile = copy.deepcopy(profile)
        self._host, self._cancel = host, cancel
        self._lock = threading.Lock()
        self._used = False

    def run(self, request, plan, *, guard):
        """Return independently validated candidate evidence, never publish.

        guard refreshes the exact plan's live head, destination, actor, effect
        reservation and deadline, returning integer epoch seconds or raising.
        A raised error never permits a retry, fallback, refund or new claim.
        """
        with self._lock:
            _require(not self._used)
            self._used = True
        try:
            return self._run(copy.deepcopy(request), copy.deepcopy(plan), guard)
        except Exception:
            # Do not expose account, task, transport or private validator details.
            pass
        raise worker.WorkerError('included_worker_reconciliation_required')

    def _run(self, request, plan, guard):
        host = self._host
        _require(type(host) is HostPorts and all(callable(f) for f in (
            host.verify, host.claim, host.execute, host.reap, host.readback, guard)))
        _require(callable(getattr(self._cancel, 'is_set', None)))
        _require(self._cancel.is_set() is False)
        entered = time.monotonic()
        start = guard()
        head = plan['binding']['head_sha']
        ctx = profiles.context(request, plan, self._profile, current_head_sha=head, now=start)
        config = plan['execution']
        actors = [config[key] for key in ('executor_id', 'validator_id', 'publisher_id')]
        _require(all(map(_identifier, actors)) and len(set(actors)) == 3)
        _require(config['worker_write_credentials'] is False and plan['merge_allowed'] is False)
        _require(plan['allowed_paths'] == request['allowed_paths'] and config['required_tests'])
        limits = _limits(ctx['profile'])
        deadline = min(ctx['expires_at'], start + limits['seconds'])
        previous = start

        def check():
            nonlocal previous
            now = guard()
            _require(self._cancel.is_set() is False and type(now) is int and previous <= now < deadline)
            _require(0 <= time.monotonic() - entered < limits['seconds'])
            previous = now
            return now

        # Verification is independent of executor output. The authenticated
        # grant pins the complete profile, plan, request, destination and time.
        check()
        grant = copy.deepcopy(host.verify(copy.deepcopy(ctx)))
        context_digest = digest(ctx)
        _require(type(grant) is dict and _identifier(grant['reservation_id']))
        _require(grant['context_digest'] == context_digest)
        _require(sorted(grant['capabilities']) == sorted(CAPABILITIES))
        _require(digest(grant['limits']) == digest(limits))
        _require(type(grant['expires_at']) is int and grant['expires_at'] == deadline)
        check()
        claimed = host.claim(copy.deepcopy(grant))
        handle = dict(context_digest=context_digest, reservation_id=grant['reservation_id'],
                      state='consumed')
        _require(type(claimed) is dict and claimed == handle)
        try:
            check()
            task = dict(task=request['task'], allowed_paths=list(plan['allowed_paths']),
                        source_head_sha=head, recipe_id=config['recipe_id'])
            # Host-side only. The executor cannot certify its own candidate.
            host.execute(copy.deepcopy(handle), task, check=check)
            check()
        finally:
            # Cleanup is scoped to the original consumed handle, even after
            # cancellation, lost acknowledgement or expiry of effect authority.
            host.reap(copy.deepcopy(handle))
        check()
        record = copy.deepcopy(host.readback(copy.deepcopy(handle)))
        _require(type(record) is dict and record['handle'] == handle)
        _require(record['status'] == 'completed' and record['quiescent'] is True
                 and record['cleaned'] is True and record['cancelled'] is False)
        usage = record['usage']
        _require(type(usage) is dict and set(usage) == set(limits))
        _require(all(type(usage[k]) is int and 0 <= usage[k] <= cap for k, cap in limits.items()))
        _require(usage['remote_jobs'] == 1)
        candidate = record['candidate']
        _require(type(candidate) is dict and record['candidate_digest'] == digest(candidate))
        _require(candidate['cost_microusd'] == usage['cost_microusd'])
        _require(candidate['seal']['patch_bytes'] <= usage['output_bytes'])
        worker.validate_candidate(request, plan, candidate, current_head_sha=head, now=check())
        check()
        return candidate
