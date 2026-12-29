"""Fixed GitHub/Actions ports, using existing authenticated get/post clients.

Policy is trusted runtime configuration, never PR/event/model data. No client,
credential or runner is created implicitly. External calls require host authority.
"""
import copy
import json
import re
import pullfrog_standalone_contract as k
import pullfrog_standalone_collector as collector
import pullfrog_trusted_author_policy as author_policy

PULLFROG_ACTION = 'pullfrog/pullfrog@25a837a2b078177c3acdce790506d1fd1acedd82'
# SHA-256 of the entire reviewed, non-pushing .github/workflows/pullfrog.yml.
# Changing the workflow requires independent source review and a new pin.
REVIEW_WORKFLOW_SHA256 = '673264730f9887f2fce75e2349fd264f9e4dd5ce4ba579e3a615668b3f3041dc'
REVIEW_PATH = '.github/workflows/pullfrog.yml'


def require(value, reason):
    if not value:
        raise k.ContractError(reason)


def mutation_author_digest(slug, pr):
    """Bind immutable author identity and the fixed policy, independent of the initiator."""
    try:
        policy = author_policy.load_policy(slug)
        decision = author_policy.evaluate_pull_request_authority(policy, slug, pr, pr)
    except author_policy.TrustedAuthorPolicyError:
        raise k.ContractError('pr_authority_unavailable') from None
    require(decision['mutation_authorized'] is True, 'pr_authority_denied')
    author = decision['identity']['author']
    # The request separately pins the refs and initial SHA. Keep this digest
    # stable across an independently verified successor head. Exclude node_id.
    return k.digest(dict(author={key: author[key] for key in ('account_id', 'login', 'type')},
                         policy=decision['policy']))


def _digest(value):
    return type(value) is str and re.fullmatch('[0-9a-f]{64}', value) is not None


def _validate_review_source(source):
    require(type(source) is dict and set(source) == {'ref', 'sha', 'workflow_path', 'workflow_id',
            'workflow_sha256', 'repository_slug', 'dispatch_actor_id', 'pullfrog_identity'}
            and source['repository_slug'] == 'fr-meyer/agent-toolkit'
            and source['workflow_path'] == REVIEW_PATH and source['workflow_sha256'] == REVIEW_WORKFLOW_SHA256
            and k._int(source['workflow_id'], 1) and k._int(source['dispatch_actor_id'], 1)
            and k._sha(source['sha']) and type(source['ref']) is str
            and source['ref'].startswith('tags/') and k._valid_branch(source['ref'][5:])
            and not source['ref'][5:].startswith(('heads/', 'refs/', 'tags/'))
            and source['ref'][5:] != 'HEAD' and not re.fullmatch('[0-9a-fA-F]{40}', source['ref'][5:]),
            'invalid_review_source')
    identity = source['pullfrog_identity']
    require(type(identity) is dict and set(identity) == {'account_id', 'app_id', 'login', 'type', 'app_slug'}
            and k._int(identity['account_id'], 1) and k._int(identity['app_id'], 1)
            and identity['login'] == 'pullfrog[bot]' and identity['type'] == 'Bot'
            and identity['app_slug'] == 'pullfrog', 'invalid_review_identity')


def validate_review_receipt(intent, receipt):
    """Recheck persisted bindings. Only a trusted verifier may issue a receipt."""
    source = intent.get('review_source')
    _validate_review_source(source)
    require(intent.get('action') == 'request_review'
            and intent.get('effect_id') == k.digest({key: v for key, v in intent.items() if key != 'effect_id'})
            and type(receipt) is dict and set(receipt) == {'schema', 'binding', 'effect_id', 'source',
                'run_id', 'run_attempt', 'review_id', 'review_digest', 'causality', 'digest'}
            and receipt['schema'] == 'pullfrog-review-dispatch-receipt.v1'
            and receipt['causality'] == 'verified' and receipt['effect_id'] == intent['effect_id']
            and k.digest(receipt['binding']) == k.digest(intent['binding'])
            and k.digest(receipt['source']) == k.digest(source)
            and k._int(receipt['run_id'], 1) and k._int(receipt['run_attempt'], 1, 1)
            and k._int(receipt['review_id'], 1) and k._int(intent.get('prior_review_id'), 0)
            and receipt['review_id'] > intent['prior_review_id'] and _digest(receipt['review_digest'])
            and receipt['review_digest'] != intent.get('prior_review_digest')
            and receipt['digest'] == k.digest({key: v for key, v in receipt.items() if key != 'digest'}),
            'review_dispatch_unverified')


def validate_retry_receipt(intent, receipt):
    """Check the independent host's attribution against the original observation."""
    actor = intent.get('retry_actor_id')
    proof = receipt.get('retry_attestation')
    observed = {key: value for key, value in receipt.items() if key not in ('digest', 'retry_attestation')}
    require(intent.get('action') == 'retry_ci' and k._int(actor, 1)
            and intent.get('effect_id') == k.digest({key: v for key, v in intent.items() if key != 'effect_id'})
            and k._int(observed.get('triggering_actor_id'), 1) and observed['triggering_actor_id'] == actor
            and type(proof) is dict and set(proof) == {'schema', 'effect_id', 'actor_id', 'observation_digest',
                'causality', 'digest'}
            and proof['schema'] == 'pullfrog-ci-retry-attestation.v1' and proof['causality'] == 'verified'
            and proof['effect_id'] == intent['effect_id'] and k._int(proof['actor_id'], 1) and proof['actor_id'] == actor
            and proof['observation_digest'] == k.digest(observed)
            and proof['digest'] == k.digest({key: v for key, v in proof.items() if key != 'digest'}),
            'retry_causality_unverified')


class Actions:
    def __init__(self, client, policy, *, review_runner=None, review_host=None, retry_host=None):
        self.retry_host = retry_host
        self.client, self.policy, self.review_runner = client, copy.deepcopy(policy), review_runner
        if review_runner is None and self.policy.get('review_workflow_id') and review_host is not None:
            self.review_runner = PullfrogWorkflowRunner(client, trusted_ref=self.policy['review_trusted_ref'], trusted_sha=self.policy['review_trusted_sha'],
                repository_slug='fr-meyer/agent-toolkit', workflow_id=self.policy['review_workflow_id'],
                dispatch_actor_id=self.policy['review_dispatch_actor_id'], pullfrog_identity=self.policy['pullfrog_identity'],
                host=review_host)

    def current(self, request, head, *, mutation=False):
        pr = self.client.get(f"/repos/{request['repository_slug']}/pulls/{request['pr_number']}")
        require(pr.get('state') == 'open' and pr.get('number') == request['pr_number']
                and type(pr.get('number')) is int
                and pr.get('head', {}).get('ref') == request['head_ref']
                and pr.get('base', {}).get('ref') == request['base_ref']
                and pr.get('head', {}).get('sha') == head
                and pr.get('base', {}).get('sha') == request['base_sha']
                and all(pr.get(side, {}).get('repo', {}).get('full_name') == request['repository_slug']
                        for side in ('head', 'base')), 'live_destination_drift')
        if mutation:
            require(request.get('pr_authority_digest') == mutation_author_digest(request['repository_slug'], pr),
                    'pr_authority_drift')
        return pr

    def ci(self, request, head, run_id):
        require(type(run_id) is int and run_id > 0, 'invalid_ci_run')
        self.current(request, head)
        prefix = f"/repos/{request['repository_slug']}"
        run = self.client.get(f'{prefix}/actions/runs/{run_id}')
        workflow = self.policy['ci_workflow_id']
        require(k._int(workflow, 1) and k._int(run.get('workflow_id'), 1) and run['workflow_id'] == workflow
                and k._int(run.get('id'), 1) and run['id'] == run_id and run.get('head_sha') == head
                and run.get('repository', {}).get('full_name') == request['repository_slug']
                and run.get('head_repository', {}).get('full_name') == request['repository_slug']
                and run.get('event') in ('pull_request', 'push')
                and type(run.get('run_attempt')) is int and run['run_attempt'] > 0,
                'ci_identity_mismatch')
        jobs = []
        total = None
        for page in range(1, 11):
            response = self.client.get(f"{prefix}/actions/runs/{run_id}/attempts/{run['run_attempt']}/jobs?per_page=100&page={page}")
            require(type(response) is dict and type(response.get('jobs')) is list
                    and type(response.get('total_count')) is int and 0 <= response['total_count'] <= 1000
                    and (total is None or total == response['total_count'])
                    and len(response['jobs']) <= 100, 'incomplete_ci_jobs')
            total = response['total_count']
            for job in response['jobs']:
                require(type(job) is dict and type(job.get('id')) is int and job['id'] > 0
                        and type(job.get('run_id')) is int and job.get('run_id') == run_id and job.get('head_sha') == head
                        and type(job.get('steps')) is list and len(job['steps']) <= 200, 'ci_job_identity_mismatch')
                require(all(type(step) is dict and type(step.get('number')) is int and step['number'] > 0
                            and type(step.get('name')) is str and len(step['name']) <= 1000
                            for step in job['steps'])
                        and len({step['number'] for step in job['steps']}) == len(job['steps']), 'ci_step_evidence_invalid')
            jobs.extend(response['jobs'])
            if len(jobs) == response['total_count']:
                break
        require(len(jobs) == response['total_count'] and len({j.get('id') for j in jobs}) == len(jobs), 'incomplete_ci_jobs')
        # A generic timed_out can be a hung test/code path. Only the API's
        # explicit startup_failure before any step executes is positive evidence.
        transient = (run.get('status') == 'completed' and run.get('conclusion') == 'startup_failure'
                     and all(j.get('conclusion') == 'skipped' and not j['steps'] for j in jobs))
        support = [dict(id=j['id'], run_id=j['run_id'], head_sha=j['head_sha'],
                        conclusion=j.get('conclusion'), steps=[{key: step.get(key) for key in
                        ('number', 'name', 'status', 'conclusion')} for step in j['steps']]) for j in jobs]
        self.current(request, head)
        value = dict(schema='pullfrog-ci-observation.v1', binding=k.binding(request, head_sha=head),
                     run_id=run_id, workflow_id=workflow, run_attempt=run['run_attempt'], event=run['event'],
                     status=run.get('status'), conclusion=run.get('conclusion'), transient=transient,
                     jobs=support, classification='github-startup-failure-before-steps.v1' if transient else 'unclassified')
        actor = run.get('triggering_actor')
        if type(actor) is dict and k._int(actor.get('id'), 1):
            value['triggering_actor_id'] = actor['id']
        require(len(json.dumps(value).encode()) <= 60000, 'ci_evidence_overflow')
        value['digest'] = k.digest(value)
        return value

    def review(self, request, head):
        return collector.collect(request, self.client, current_head_sha=head,
                                 trusted_pullfrog_identity=self.policy['pullfrog_identity'])

    def _retry_available(self):
        return (k._int(self.policy.get('ci_retry_actor_id'), 1)
                and callable(getattr(self.retry_host, 'verified_retry', None)))

    def _retry_intent(self, request, intent):
        k.validate_binding(intent['binding'], request, head_sha=intent['binding']['head_sha'])
        require(self._retry_available(), 'retry_causality_unavailable')
        require(k._int(intent.get('retry_actor_id'), 1) and intent['retry_actor_id'] == self.policy['ci_retry_actor_id']
                and intent.get('effect_id') == k.digest({key: v for key, v in intent.items() if key != 'effect_id'}),
                'retry_intent_drift')

    def eligible(self, request, head, ci, published):
        actions = ['no_action', 'ask_human']
        if ci and ci['status'] != 'completed':
            return ['wait']
        if ci and ci['transient'] and self._retry_available() and ci['run_attempt'] <= self.policy.get('max_ci_retries', 0):
            actions.append('retry_ci')
        if ci and ci['conclusion'] == 'success' and published and isinstance(self.review_runner, PullfrogWorkflowRunner):
            actions.append('request_review')
        # CI success is not task completion or review certification. Admission
        # and guarded worker preparation still enforce scope/state/budget.
        actions.append('implement_fix')
        return actions

    def bounded(self, guard):
        from pullfrog_standalone_effect_guard import BoundedClient
        port = copy.copy(self)
        port.client = BoundedClient(self.client, guard)
        if isinstance(self.review_runner, PullfrogWorkflowRunner):
            port.review_runner = copy.copy(self.review_runner)
            port.review_runner.client = port.client
        elif self.review_runner is not None:
            raise k.ContractError('bounded_review_runner_required')
        return port

    def execute(self, request, intent):
        """Intent must already be durable. Response is never effect proof."""
        from pullfrog_standalone_effect_guard import BoundedClient
        require(isinstance(self.client, BoundedClient), "bounded_effect_guard_required")
        self.current(request, intent['binding']['head_sha'], mutation=True)
        if intent['action'] == 'retry_ci':
            self._retry_intent(request, intent)
            ci = self.ci(request, intent['binding']['head_sha'], intent['ci']['run_id'])
            require(ci == intent['ci'] and ci['transient']
                    and ci['run_attempt'] <= self.policy.get('max_ci_retries', 0), 'retry_not_eligible')
            self.client.post(f"/repos/{request['repository_slug']}/actions/runs/{ci['run_id']}/rerun-failed-jobs", {},
                verify_source=lambda: self.current(request, intent['binding']['head_sha'], mutation=True))
        elif intent['action'] == 'request_review':
            require(self.review_runner is not None, 'review_runner_unavailable')
            self._review_intent(request, intent)
            ci = self.ci(request, intent['binding']['head_sha'], intent['ci']['run_id'])
            require(ci == intent['ci'] and ci['status'] == 'completed' and ci['conclusion'] == 'success', 'review_ci_changed')
            # Host port invokes the existing pinned review-only action, not a
            # caller-selected workflow or model command. Credential lease/revoke
            # remains owned by its existing trusted host runner.
            self.review_runner(action=PULLFROG_ACTION, request=copy.deepcopy(request),
                               head_sha=intent['binding']['head_sha'], effect_id=intent['effect_id'],
                               push='disabled', shell='restricted', progress_comments='disabled')
        else:
            raise k.ContractError('unknown_fixed_action')

    def _review_intent(self, request, intent):
        k.validate_binding(intent['binding'], request, head_sha=intent['binding']['head_sha'])
        require(intent.get('action') == 'request_review' and isinstance(self.review_runner, PullfrogWorkflowRunner)
                and k.digest(intent.get('review_source')) == k.digest(self.review_runner.source_identity())
                and intent['effect_id'] == k.digest({key: v for key, v in intent.items() if key != 'effect_id'})
                and intent['review_source']['repository_slug'] == request['repository_slug']
                and k.digest(self.policy.get('pullfrog_identity')) == k.digest(intent['review_source']['pullfrog_identity']),
                'review_intent_drift')

    def readback(self, request, intent):
        head = intent['binding']['head_sha']
        if intent['action'] == 'retry_ci':
            observed = self.ci(request, head, intent['ci']['run_id'])
            if not (observed['run_attempt'] == intent['ci']['run_attempt'] + 1
                    and observed['workflow_id'] == intent['ci']['workflow_id']
                    and observed['event'] == intent['ci'].get('event')):
                return None
            from pullfrog_standalone_effect_guard import BoundedClient
            require(isinstance(self.client, BoundedClient), 'bounded_effect_guard_required')
            self._retry_intent(request, intent)
            require(observed.get('triggering_actor_id') == intent['retry_actor_id'], 'retry_actor_mismatch')
            # A matching rerun, even by the same actor, cannot establish a send.
            # The independent host must correlate the effect with its own audit.
            guard = self.client.guard
            proof = copy.deepcopy(self.retry_host.verified_retry(intent['effect_id'], copy.deepcopy(observed),
                                                                 timeout=guard.check()))
            guard.check()
            require(proof is not None, 'retry_causality_unavailable')
            receipt = dict(observed, retry_attestation=proof)
            validate_retry_receipt(intent, receipt)
            receipt.pop('digest')
            receipt['digest'] = k.digest(receipt)
            return receipt
        self._review_intent(request, intent)
        observed = self.review(request, head)
        review_id = observed.get('review_identity', {}).get('review_id')
        if not (observed.get('status') in ('clean', 'findings') and k._int(review_id, 1)
                and review_id > intent['prior_review_id']
                and observed.get('evidence_digest') != intent['prior_review_digest']):
            return None
        require(observed.get('schema') == 'pullfrog-standalone-review.v1'
                and k.digest(observed.get('binding')) == k.digest(intent['binding'])
                and observed['evidence_digest'] == k.digest({key: v for key, v in observed.items() if key != 'evidence_digest'})
                and observed.get('blockers') == [] and observed.get('dispatch_causality') == 'unavailable',
                'review_observation_invalid')
        identity = self.policy['pullfrog_identity']
        require(k.digest(observed['review_identity']) == k.digest(dict(review_id=review_id,
                head_sha=head, app_id=identity['app_id'], account_id=identity['account_id'], login=identity['login'])),
                'review_observer_identity_changed')
        return self.review_runner.receipt(intent, observed)


class PullfrogWorkflowRunner:
    """Concrete adapter for the existing pullfrog.yml workflow_dispatch inputs.

    Serving ref must be an immutable, independently qualified trusted source SHA.
    This does not enable a workflow, provision auth or assert cost qualification.
    """
    def __init__(self, client, *, trusted_ref, trusted_sha, repository_slug, workflow_id,
                 dispatch_actor_id, pullfrog_identity, host):
        self.client, self.ref, self.sha, self.slug, self.workflow_id = client, trusted_ref, trusted_sha, repository_slug, workflow_id
        self.dispatch_actor_id = dispatch_actor_id
        self.identity = copy.deepcopy(pullfrog_identity)
        self.source_identity()
        require(all(callable(getattr(host, name, None)) for name in ('verified_controls', 'verified_dispatch')),
                'review_host_unqualified')
        self.host = host

    def source_identity(self):
        source = dict(ref=self.ref, sha=self.sha, repository_slug=self.slug, workflow_id=self.workflow_id,
                      workflow_path=REVIEW_PATH, workflow_sha256=REVIEW_WORKFLOW_SHA256,
                      dispatch_actor_id=self.dispatch_actor_id, pullfrog_identity=copy.deepcopy(self.identity))
        _validate_review_source(source)
        return source

    def _controls(self, source, effect_id):
        # The host independently authenticates the effective rules and their
        # bypass policy. A matching tag, an event flag or a digest is not proof.
        guard = self.client.guard
        remaining = guard.check()
        evidence = self.host.verified_controls(copy.deepcopy(source), effect_id, timeout=remaining)
        guard.check()
        require(type(evidence) is dict and evidence.get('schema') == 'pullfrog-review-controls.v1'
                and k.digest(evidence.get('source')) == k.digest(source) and evidence.get('effect_id') == effect_id
                and evidence.get('tag_update') == evidence.get('tag_delete') == 'forbidden'
                and evidence.get('same_named_branch_creation') == 'forbidden' and evidence.get('bypass') == 'none'
                and k._int(evidence.get('verified_at'), 0) and k._int(evidence.get('valid_until'), 1)
                and guard.now <= evidence['verified_at'] <= guard.now + guard.elapsed() < evidence['valid_until']
                and evidence['valid_until'] <= guard.deadline, 'review_protection_unverified')

    def receipt(self, intent, observed):
        from pullfrog_standalone_effect_guard import BoundedClient
        require(isinstance(self.client, BoundedClient), 'bounded_effect_guard_required')
        guard = self.client.guard
        # Only the independent host can link the effect to a run and review.
        # Never substitute a matching display title or an HTTP response.
        receipt = copy.deepcopy(self.host.verified_dispatch(intent['effect_id'], timeout=guard.check()))
        guard.check()
        if receipt is None:
            raise k.ContractError('dispatch_causality_unavailable')
        validate_review_receipt(intent, receipt)
        require(receipt['review_id'] == observed['review_identity']['review_id']
                and receipt['review_digest'] == observed['evidence_digest'], 'review_dispatch_mismatch')
        run = self.client.get(f"/repos/{self.slug}/actions/runs/{receipt['run_id']}")
        collector.verify_review_run(run, intent['review_source'], intent['effect_id'], receipt['run_id'])
        return copy.deepcopy(receipt)

    def __call__(self, *, action, request, head_sha, effect_id, push, shell, progress_comments):
        from pullfrog_standalone_effect_guard import BoundedClient
        require(isinstance(self.client, BoundedClient), 'bounded_effect_guard_required')
        require(action == PULLFROG_ACTION and push == 'disabled' and shell == 'restricted'
                and progress_comments == 'disabled' and request['repository_slug'] == self.slug,
                'review_operation_forbidden')
        source = self.source_identity()
        require(_digest(effect_id), 'invalid_review_effect')
        collector.verify_review_source(self.client, source)
        # The fixed text comes solely from validated immutable bindings, not task
        # prose/model output. Existing workflow already pins non-pushing action.
        require(k._sha(head_sha) and k._sha(request['base_sha']) and type(request['pr_number']) is int,
                'invalid_review_binding')
        prompt = (f"Review pull request #{request['pr_number']} in {self.slug} at exact head {head_sha} "
                  f"against exact base {request['base_sha']}. Re-read live identity and stop on drift. "
                  "Review the complete diff and submit one complete Pullfrog review containing the required divider marker. "
                  "Do not modify, commit, push, approve, merge, dispatch, release, deploy, change settings, "
                  "resolve threads or delete branches.")

        def verify_source():
            Actions(self.client, {}).current(request, head_sha, mutation=True)
            self._controls(source, effect_id)

        return self.client.post(f'/repos/{self.slug}/actions/workflows/{self.workflow_id}/dispatches',
                                {'ref': self.ref.removeprefix('tags/'), 'inputs': {'prompt': prompt, 'name': 'standalone-review-' + effect_id}},
                                verify_source=verify_source)
