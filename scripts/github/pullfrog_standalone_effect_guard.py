"""Trusted host-owned live policy/deadline guard, never model/event authority."""
import inspect
import math
import pullfrog_standalone_admission as admission
import pullfrog_standalone_contract as k


class EffectGuard:
    def __init__(self, request, state, binding, *, policy_loader, now, clock):
        self.request, self.state, self.binding = request, state, binding
        self.policy_loader, self.clock = policy_loader, clock
        self.start = clock()
        self.now = now
        self.deadline = min(request['expires_at'], state['started_at'] + request['budget']['max_seconds'])
        self.last = 0

    def elapsed(self):
        value = self.clock() - self.start
        if not math.isfinite(value) or value < self.last:
            raise k.ContractError('effect_clock_invalid')
        self.last = value
        return value

    def check(self):
        policy = self.policy_loader()
        if not admission._authorized(self.request['initiator'], policy, self.request):
            raise k.ContractError('authority_revoked')
        if (self.binding != k.binding(self.request, head_sha=self.state['current_head'])
                or self.state['terminal'] or self.state['seconds'] >= self.request['budget']['max_seconds']
                or self.state['attempts'] > self.request['budget']['max_attempts']
                or self.state['cost_microusd'] > self.request['budget']['max_cost_microusd']):
            raise k.ContractError('effect_binding_or_budget_invalid')
        left = self.deadline - self.now - self.elapsed()
        if left <= 0:
            raise k.ContractError('effect_deadline_exhausted')
        return min(30, left)


class BoundedClient:
    def __init__(self, client, guard):
        self.client, self.guard = client, guard
        # Explicit supported interface only; no TypeError fallback that might
        # repeat a request or silently use the old constant timeout.
        for name in ('get', 'post', 'graphql'):
            parameters = inspect.signature(getattr(client, name)).parameters.values()
            if not any(p.kind == p.VAR_KEYWORD for p in parameters):
                names = {p.name for p in parameters}
                if not {'timeout', 'before_send'} <= names:
                    raise k.ContractError('bounded_github_transport_required')

    def _call(self, name, *args):
        timeout = self.guard.check()
        result = getattr(self.client, name)(*args, timeout=timeout, before_send=self.guard.check)
        self.guard.check()
        return result

    def get(self, path):
        return self._call('get', path)

    def post(self, path, payload, *, verify_source=None):
        if verify_source is None:
            return self._call('post', path, payload)

        def before_send():
            self.guard.check()
            verify_source()
            return self.guard.check()

        timeout = before_send()
        result = self.client.post(path, payload, timeout=timeout, before_send=before_send)
        self.guard.check()
        return result

    def graphql(self, query, variables):
        return self._call('graphql', query, variables)


def observe_late_action(snapshot, *, expected_digest, effect_id, reader, grant_loader, now, clock=None):
    """Observe one held effect without receiving a journal handle or write port.

    The host independently authenticates a short-lived read grant and supplies
    a separately authorized GET client. There is no fallback to dispatch policy.
    Neither the grant nor this report is a controller action receipt.
    """
    import copy
    import time
    import pullfrog_standalone_actions as actions
    import pullfrog_standalone_collector as collector
    import pullfrog_review_contract as review

    require = actions.require
    clock = clock or time.monotonic
    started = clock()
    prior = copy.deepcopy(snapshot)
    require(type(prior) is dict and k.digest(prior) == expected_digest
            and prior.get('schema') == 'pullfrog-standalone-journal.v1'
            and prior.get('phase') == 'action_started' and k._int(now, 0), 'held_journal_required')
    request, state = prior['request'], prior['state']
    intent = prior['artifacts']['action_intent']
    binding = k.validate_binding(intent['binding'], request, head_sha=state['current_head'])
    require(k.digest(prior['binding']) == k.digest(binding) and k.digest(state['request']) == k.digest(request)
            and state['in_flight'] is True and intent['action'] in ('retry_ci', 'request_review')
            and intent['effect_id'] == effect_id
            and effect_id == k.digest({name: value for name, value in intent.items() if name != 'effect_id'}),
            'held_effect_mismatch')
    deadline = min(request['expires_at'], state['started_at'] + request['budget']['max_seconds'])
    require(callable(grant_loader) and callable(getattr(reader, 'get', None))
            and not any(callable(getattr(reader, method, None)) for method in
                        ('request', 'post', 'put', 'patch', 'delete', 'graphql')),
            'independent_reader_required')
    grant = copy.deepcopy(grant_loader(expected_digest, effect_id))
    require(type(grant) is dict and set(grant) == {'schema', 'scope', 'effect_id', 'journal_digest',
                'reason', 'authority_id', 'valid_from', 'expires_at', 'run_id', 'review_id', 'targets'}
            and grant['schema'] == 'pullfrog-late-observation-grant.v1'
            and grant['scope'] == 'observation_only' and grant['effect_id'] == effect_id
            and grant['journal_digest'] == expected_digest
            and (grant['reason'] == 'write_authority_revoked'
                 or (grant['reason'] == 'deadline_elapsed' and now >= deadline))
            and k._int(grant['authority_id'], 1) and k._int(grant['run_id'], 1)
            and k._int(grant['valid_from'], 0) and k._int(grant['expires_at'], 1)
            and grant['valid_from'] <= now < grant['expires_at'] <= grant['valid_from'] + 30,
            'invalid_observation_grant')

    slug = binding['repository_slug']
    prefix = '/repos/' + slug
    run_id, review_id = grant['run_id'], grant['review_id']
    targets = [f'{prefix}/actions/runs/{run_id}']
    if intent['action'] == 'request_review':
        source = intent['review_source']
        actions._validate_review_source(source)
        require(source['repository_slug'] == slug and k._int(review_id, 1)
                and review_id > intent['prior_review_id'], 'invalid_observation_review')
        targets.append(f"{prefix}/pulls/{binding['pr_number']}/reviews/{review_id}")
    else:
        ci = intent['ci']
        require(review_id is None and run_id == ci['run_id'] and k._int(ci['run_id'], 1)
                and ci['transient'] is True and ci.get('event') in ('pull_request', 'push')
                and ci['digest'] == k.digest({key: v for key, v in ci.items() if key != 'digest'})
                and k.digest(ci['binding']) == k.digest(binding), 'invalid_observation_ci')
    require(grant['targets'] == targets, 'observation_target_mismatch')

    last = 0
    def check():
        nonlocal last
        require(k.digest(grant_loader(expected_digest, effect_id)) == k.digest(grant),
                'observation_grant_changed')
        elapsed = clock() - started
        require(math.isfinite(elapsed) and elapsed >= last, 'observation_clock_invalid')
        last = elapsed
        left = grant['expires_at'] - now - elapsed
        require(left > 0, 'observation_grant_expired')
        return left

    def get(index):
        sent = False
        def before_send():
            nonlocal sent
            require(not sent, 'observation_repeat_forbidden')
            sent = True
            return check()
        try:
            value = reader.get(targets[index], timeout=check(), before_send=before_send)
        except k.ContractError:
            raise
        except Exception:
            raise k.ContractError('observation_unavailable') from None
        require(sent, 'observation_transport_unverified')
        check()
        return value

    run = get(0)
    if intent['action'] == 'request_review':
        collector.verify_review_run(run, source, effect_id, run_id)
        observed = get(1)
        identity = source['pullfrog_identity']
        require(type(observed) is dict and k._int(observed.get('id'), 1) and observed['id'] == review_id
                and review.valid_complete_review(observed, binding['head_sha'])
                and observed.get('state') in ('COMMENTED', 'APPROVED', 'CHANGES_REQUESTED')
                and k._int(observed['user'].get('id'), 1)
                and observed['user']['id'] == identity['account_id']
                and observed['user'].get('type') == identity['type'], 'observation_review_mismatch')
    else:
        require(type(run) is dict and k._int(run.get('id'), 1) and run['id'] == run_id
                and k._int(run.get('run_attempt'), 1) and run['run_attempt'] == ci['run_attempt'] + 1
                and k._int(run.get('workflow_id'), 1) and run['workflow_id'] == ci['workflow_id']
                and run.get('event') == ci['event'] and run.get('head_sha') == binding['head_sha']
                and all(type(run.get(key)) is dict and run[key].get('full_name') == slug
                        for key in ('repository', 'head_repository')), 'observation_run_mismatch')
    result = dict(schema='pullfrog-late-observation.v1', status='observation_only',
                  journal_digest=expected_digest, effect_id=effect_id, grant_digest=k.digest(grant),
                  authority_id=grant['authority_id'], original_deadline=deadline,
                  run_id=run_id, run_attempt=run['run_attempt'], review_id=review_id,
                  run_digest=k.digest(run), review_digest=k.digest(observed) if review_id else None,
                  dispatch_causality='unavailable', hold_preserved=True, replay_allowed=False,
                  merge_allowed=False, write_allowed=False)
    check()
    result['digest'] = k.digest(result)
    return result
