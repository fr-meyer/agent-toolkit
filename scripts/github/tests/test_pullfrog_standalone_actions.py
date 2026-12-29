"""Offline HTTP-boundary tests of production action and journal logic."""
import base64
import copy
from pathlib import Path
import test_pullfrog_review_contract as legacy
import unittest
import test_pullfrog_standalone_controller as fixtures
import pullfrog_standalone_actions as actions
import pullfrog_standalone_controller as ctl
import pullfrog_standalone_contract as k
import pullfrog_standalone_decision as decision


class Client:
    def __init__(self, request, read_intent=None):
        self.read_intent = read_intent
        self.sent_effect = None
        self.triggering_actor_id = 88
        self.r = request
        self.attempt = 1
        self.status = 'in_progress'
        self.conclusion = None
        self.posts = []
        self.lost = False
        self.head = request['head_sha']
        author = legacy.identity()
        self.author = dict(id=author['author_account_id'], login=author['author_login'], type=author['author_type'])
    def get(self, path, **bounds):
        if bounds.get("before_send"):
            bounds["before_send"]()
        if '/jobs?' in path:
            return {'total_count':1,'jobs':[{'id':9,'run_id':7,'head_sha':self.head,'steps':getattr(self,'steps',[]),'conclusion':getattr(self,'job_conclusion','skipped')}]}
        if '/pulls/' in path:
            return dict(number=self.r['pr_number'], state='open', draft=False, user=copy.deepcopy(self.author),
                        head=dict(sha=self.head, ref=self.r['head_ref'], repo={'full_name':self.r['repository_slug']}),
                        base=dict(sha=self.r['base_sha'], ref=self.r['base_ref'], repo={'full_name':self.r['repository_slug']}))
        return dict(id=7, workflow_id=8, head_sha=self.head, repository={'full_name':self.r['repository_slug']},
                    head_repository={'full_name':self.r['repository_slug']}, event='pull_request',
                    triggering_actor={'id': self.triggering_actor_id}, run_attempt=self.attempt, status=self.status, conclusion=self.conclusion)
    def graphql(self, query, variables, **bounds):
        raise AssertionError('unused GraphQL')
    def paginated(self, path):
        return [{'id': 9, 'conclusion': 'timed_out'}]
    def post(self, path, payload, **bounds):
        if bounds.get("before_send"):
            bounds["before_send"]()
        self.posts.append((path,payload)); self.attempt += 1; self.status='in_progress'
        if self.read_intent:
            self.sent_effect = (self.read_intent()['effect_id'], self.attempt)
        if self.lost:
            raise TimeoutError()

    def verified_retry(self, effect_id, observation, *, timeout):
        if self.sent_effect != (effect_id, observation['run_attempt']) or timeout <= 0:
            return None
        proof = dict(schema='pullfrog-ci-retry-attestation.v1', causality='verified',
                     actor_id=88, effect_id=effect_id, observation_digest=observation['digest'])
        return dict(proof, digest=k.digest(proof))


class ReviewClient(Client):
    """Local workflow bytes and synthetic trusted-host attestations only."""
    def __init__(self, request):
        super().__init__(request)
        self.status, self.conclusion = 'completed', 'success'
        self.review_id = 10
        self.proof = None
        self.protection_checks = 0
        self.identity = dict(app_id=123, account_id=456, login='pullfrog[bot]', type='Bot', app_slug='pullfrog')
        self.workflow = (Path(__file__).resolve().parents[3] / actions.REVIEW_PATH).read_bytes()
        self.namespace = dict(nameWithOwner=request['repository_slug'], branch=None,
            tag=dict(prefix='refs/tags/', name='qualified-source', target={'__typename':'Commit', 'oid':'a'*40}))
        self.run = dict(id=222, run_attempt=1, workflow_id=42, event='workflow_dispatch', path=actions.REVIEW_PATH,
            head_branch='qualified-source', head_sha='a'*40, status='completed', conclusion='success',
            actor={'id':88}, triggering_actor={'id':88}, repository={'full_name':request['repository_slug']},
            head_repository={'full_name':request['repository_slug']})

    def port(self):
        return actions.Actions(self, dict(ci_run_id=7, ci_workflow_id=8, max_ci_retries=1,
            review_workflow_id=42, review_trusted_ref='tags/qualified-source', review_trusted_sha='a'*40,
            review_dispatch_actor_id=88, pullfrog_identity=self.identity), review_host=self)

    def get(self, path, **bounds):
        if bounds:
            bounds['before_send']()
        if '/contents/' in path:
            assert path.endswith('/contents/' + actions.REVIEW_PATH + '?ref=' + 'a'*40)
            return dict(type='file', path=actions.REVIEW_PATH, encoding='base64',
                        content=base64.b64encode(self.workflow).decode(), size=len(self.workflow))
        if '/actions/workflows/' in path:
            return dict(id=42, path=actions.REVIEW_PATH, state='active')
        if path.endswith('/actions/runs/222'):
            return copy.deepcopy(self.run)
        if '/reviews?' in path or '/reviews/' in path:
            item = legacy.review(review_id=self.review_id)
            item['user'].update(id=456, type='Bot')
            return [item] if '/reviews?' in path else item
        if '/comments?' in path:
            return []
        if '/check-runs?' in path:
            checks = legacy.snapshot()['check_runs']
            for item in checks:
                item['app']['id'] = 123
            return {'total_count': 2, 'check_runs': checks}
        return super().get(path)

    def graphql(self, query, variables, **bounds):
        if bounds:
            bounds['before_send']()
        if 'StandaloneReviewRef' in query:
            assert variables['tag'] == 'refs/tags/qualified-source' and variables['branch'] == 'refs/heads/qualified-source'
            return dict(data=dict(repository=copy.deepcopy(self.namespace)))
        return dict(data=dict(repository=dict(pullRequest=dict(reviewThreads=dict(
            nodes=[], pageInfo=dict(hasNextPage=False, endCursor=None))))))

    def post(self, path, payload, **bounds):
        bounds['before_send']()
        self.posts.append((path,payload))
        self.run['display_title'] = payload['inputs']['name']

    def verified_controls(self, source, effect_id, *, timeout):
        self.protection_checks += 1
        return dict(schema='pullfrog-review-controls.v1', source=source, effect_id=effect_id,
            tag_update='forbidden', tag_delete='forbidden', same_named_branch_creation='forbidden',
            bypass='none', verified_at=112, valid_until=150)

    def verified_dispatch(self, effect_id, *, timeout):
        return self.proof

    def attest(self, intent, observation):
        self.proof = dict(schema='pullfrog-review-dispatch-receipt.v1', effect_id=intent['effect_id'],
            source=copy.deepcopy(intent['review_source']), binding=copy.deepcopy(intent['binding']),
            review_id=self.review_id, review_digest=observation['evidence_digest'],
            run_id=222, run_attempt=1, causality='verified')
        self.proof['digest'] = k.digest(self.proof)


class ActionTests(unittest.TestCase):
    setUp = fixtures.ControllerTests.setUp
    load = fixtures.ControllerTests.load
    admit = fixtures.ControllerTests.admit
    def port(self):
        self.client = Client(self.request, lambda: self.load()['artifacts']['action_intent'])
        return actions.Actions(self.client, dict(ci_run_id=7, ci_workflow_id=8, max_ci_retries=1,
            ci_retry_actor_id=88), retry_host=self.client)
    def route(self, digest, port, action=None):
        def provider(p):
            value={key:copy.deepcopy(p[key]) for key in ('binding','evidence_digest','rubric_version')}
            value.update(schema=decision.V2_PROVIDER_SCHEMA,status='ok',next_action=action,
                         provenance={'provider':'isolated','model':'boundary'})
            return value
        return ctl.route(self.journal,self.policy,self.context,self.execution,self.destination,
                         expected_digest=digest,now=111,provider=provider,clock=lambda:0,actions_port=port)
    def test_ci_completion_required_regression_resumes_same_request_once(self):
        port=self.port(); first=self.admit(); waiting=self.route(first['journal_digest'],port)
        self.client.status='completed'; self.client.conclusion='success'
        complete=ctl.complete_ci(self.journal,self.policy,port,expected_digest=waiting['journal_digest'],now=112)
        self.assertEqual(complete['output']['action'],'decide')
        self.assertEqual(self.load()['phase'],'admitted')
        self.assertEqual(self.load()['state']['attempts'],2)
        with self.assertRaises(k.ContractError):
            ctl.complete_ci(self.journal,self.policy,port,expected_digest=complete['journal_digest'],now=113)
        decided=self.route(complete['journal_digest'],port,'no_action')
        self.assertIsNone(decided['output']['worker_plan'])
        self.assertEqual(self.load()['state']['reason'],'decision_no_action')
    def test_unknown_retry_effect_readback_no_duplicate(self):
        port=self.port(); self.client.status='completed'; self.client.conclusion='startup_failure'
        first=self.admit(); routed=self.route(first['journal_digest'],port,'retry_ci')
        self.client.lost=True
        started=ctl.dispatch_action(self.journal,self.policy,port,expected_digest=routed['journal_digest'],now=112)
        self.assertEqual(started['status'],'reconcile_required')
        with self.assertRaises(k.ContractError):
            ctl.dispatch_action(self.journal,self.policy,port,expected_digest=started['journal_digest'],now=113)
        observed=ctl.reconcile_action(self.journal,port,expected_digest=started['journal_digest'],now=113,policy=self.policy)
        self.assertEqual(observed['output']['status'],'observed')
        self.assertEqual(len(self.client.posts),1)
        self.assertTrue(self.client.posts[0][0].endswith('/actions/runs/7/rerun-failed-jobs'))
    def test_retry_requires_host_and_pinned_actor_before_sending(self):
        port, routed = self.retry_intent()
        intent = self.load()['artifacts']['action_intent']
        self.assertEqual(intent['retry_actor_id'], 88)
        for actor, host in ((True, self.client), (None, self.client), (88, None)):
            with self.subTest(actor=actor, host=host):
                port.policy['ci_retry_actor_id'], port.retry_host = actor, host
                self.assertNotIn('retry_ci', port.eligible(self.request, self.client.head, intent['ci'], False))
        port.policy['ci_retry_actor_id'], port.retry_host = 89, self.client
        held = ctl.dispatch_action(self.journal, self.policy, port, expected_digest=routed['journal_digest'], now=112)
        self.assertEqual(held['output']['reason'], 'retry_intent_drift')
        self.assertEqual(self.client.posts, [])

    def test_retry_attestation_requires_exact_effect_observation_and_actor(self):
        port, routed = self.retry_intent()
        original = self.client.verified_retry
        self.client.verified_retry = lambda *a, **kw: None
        held = ctl.dispatch_action(self.journal, self.policy, port, expected_digest=routed['journal_digest'], now=112)
        self.assertEqual(held['output']['reason'], 'retry_causality_unavailable')
        for field, replacement in (('effect_id', 'f'*64), ('observation_digest', 'a'*64), ('actor_id', 89),
                                   ('causality', 'unknown'), ('extra', True)):
            with self.subTest(field=field):
                def mismatch(*args, **kwargs):
                    proof = original(*args, **kwargs)
                    proof[field] = replacement
                    proof.pop('digest')
                    return dict(proof, digest=k.digest(proof))
                self.client.verified_retry = mismatch
                held = ctl.reconcile_action(self.journal, port, expected_digest=held['journal_digest'],
                                            now=113, policy=self.policy)
                self.assertEqual(held['output']['reason'], 'retry_causality_unverified')
                self.assertTrue(self.load()['state']['in_flight'])
        self.client.verified_retry = original
        for actor in (89, True, None):
            self.client.triggering_actor_id = actor
            held = ctl.reconcile_action(self.journal, port, expected_digest=held['journal_digest'],
                                        now=114, policy=self.policy)
            self.assertEqual(held['output']['reason'], 'retry_actor_mismatch')
        self.client.triggering_actor_id = 88
        observed = ctl.reconcile_action(self.journal, port, expected_digest=held['journal_digest'],
                                        now=115, policy=self.policy)
        self.assertEqual(observed['output']['status'], 'observed')
        self.assertEqual(len(self.client.posts), 1)
        intent = self.load()['artifacts']['action_intent']
        receipt = observed['output']['receipt']
        for key in ('retry_attestation', 'jobs'):
            changed = {name: value for name, value in receipt.items() if name not in (key, 'digest')}
            with self.assertRaisesRegex(k.ContractError, 'retry_causality_unverified'):
                ctl.validate_action_receipt(intent, dict(changed, digest=k.digest(changed)))

    def test_stale_and_revoked_dispatch_no_write(self):
        port=self.port(); self.client.status='completed'; self.client.conclusion='startup_failure'
        first=self.admit(); routed=self.route(first['journal_digest'],port,'retry_ci')
        self.client.head='f'*40
        held=ctl.dispatch_action(self.journal,self.policy,port,expected_digest=routed['journal_digest'],now=112)
        self.assertEqual(held['status'],'reconcile_required')
        self.client.head=self.request['head_sha']; self.policy['initiators']=[]
        with self.assertRaises(k.ContractError):
            ctl.dispatch_action(self.journal,self.policy,port,expected_digest=routed['journal_digest'],now=112)
        self.assertEqual(self.client.posts,[])
    def test_code_failure_never_eligible_for_infra_retry(self):
        port=self.port(); self.client.status='completed'; self.client.conclusion='failure'
        self.client.job_conclusion='failure'
        observed=port.ci(self.request,self.request['head_sha'],7)
        self.assertNotIn('retry_ci',port.eligible(self.request,self.request['head_sha'],observed,False))
    def test_retry_allowance_exhausted(self):
        port=self.port(); self.client.status='completed'; self.client.conclusion='startup_failure'; self.client.attempt=2
        observed=port.ci(self.request,self.request['head_sha'],7)
        self.assertNotIn('retry_ci',port.eligible(self.request,self.request['head_sha'],observed,False))

    def test_budget_blocks_dispatch_before_write(self):
        port=self.port(); self.client.status='completed'; self.client.conclusion='startup_failure'
        first=self.admit(); routed=self.route(first['journal_digest'],port,'retry_ci')
        with self.assertRaises(k.ContractError):
            ctl.dispatch_action(self.journal,self.policy,port,expected_digest=routed['journal_digest'],now=2000)
        self.assertEqual(self.client.posts,[])

    def request_review(self):
        self.client = ReviewClient(self.request)
        port = self.client.port()
        first = self.admit()
        def published(state):
            state['artifacts']['publication_receipt']={'result_head_sha':self.request['head_sha']}
            return state, {}
        marked = self.journal.transaction(first['journal_digest'], published)
        routed = self.route(marked['journal_digest'], port, 'request_review')
        return port, routed

    def dispatch_review(self, port, routed):
        return ctl.dispatch_action(self.journal, self.policy, port,
            expected_digest=routed['journal_digest'], now=112, clock=lambda:0)

    def test_review_request_uses_fixed_action_and_independent_readback(self):
        port, routed = self.request_review()
        result = self.dispatch_review(port, routed)
        self.assertEqual(result['output']['status'], 'reconcile_required')
        self.assertEqual(len(self.client.posts), 1, result)
        self.client.review_id += 1
        review = port.review(self.request, self.client.head)
        self.assertEqual(review['status'], 'clean', review)
        self.assertEqual(review['dispatch_causality'], 'unavailable')
        held = ctl.reconcile_action(self.journal, port, expected_digest=result['journal_digest'], now=113, policy=self.policy)
        self.assertEqual(held['output']['reason'], 'dispatch_causality_unavailable')
        self.assertEqual(self.load()['phase'], 'action_started')
        self.client.attest(self.load()['artifacts']['action_intent'], review)
        receipt = ctl.reconcile_action(self.journal, port, expected_digest=held['journal_digest'], now=114, policy=self.policy)
        self.assertEqual(receipt['output']['status'], 'observed', receipt)
        self.assertEqual(receipt['output']['receipt'], self.client.proof)
        with self.assertRaises(k.ContractError):
            ctl.dispatch_action(self.journal, self.policy, port, expected_digest=receipt['journal_digest'], now=115)
        self.assertEqual(len(self.client.posts), 1)

    def test_concrete_review_adapter_dispatches_existing_fixed_interface(self):
        port, routed = self.request_review()
        intent = self.load()['artifacts']['action_intent']
        self.assertEqual(intent['review_source'], port.review_runner.source_identity())
        result = self.dispatch_review(port, routed)
        self.assertEqual(len(self.client.posts), 1, result)
        path, payload = self.client.posts[0]
        self.assertTrue(path.endswith('/actions/workflows/42/dispatches'))
        self.assertEqual(payload['ref'], 'qualified-source')
        self.assertEqual(set(payload['inputs']), {'prompt', 'name'})
        self.assertEqual(payload['inputs']['name'], 'standalone-review-' + intent['effect_id'])
        self.assertIn(self.request['head_sha'], payload['inputs']['prompt'])
        self.assertNotIn(self.request['task'], payload['inputs']['prompt'])
        self.assertEqual(self.client.protection_checks, 2)

    def test_review_workflow_and_namespace_are_checked_before_dispatch(self):
        port, routed = self.request_review()
        intent = self.load()['artifacts']['action_intent']
        from pullfrog_standalone_effect_guard import EffectGuard
        guard = EffectGuard(self.request, self.load()['state'], intent['binding'],
                            policy_loader=lambda:self.policy, now=112, clock=lambda:0)
        for case in ('bytes', 'branch', 'tag', 'annotated', 'no_branch_field', 'bypass', 'expired', 'boolean', 'late_revocation'):
            with self.subTest(case=case):
                client = ReviewClient(self.request)
                if case == 'bytes': client.workflow += b' '
                if case == 'branch': client.namespace['branch'] = {'name':'qualified-source'}
                if case == 'tag': client.namespace['tag']['target']['oid'] = 'b'*40
                if case == 'annotated': client.namespace['tag']['target']['__typename'] = 'Tag'
                if case == 'no_branch_field': client.namespace.pop('branch')
                original = client.verified_controls
                def controls(*args, **kwargs):
                    value = original(*args, **kwargs)
                    if case == 'bypass': value['bypass'] = 'maintainer'
                    if case == 'expired': value['valid_until'] = 112
                    if case == 'boolean': return True
                    if case == 'late_revocation' and client.protection_checks == 2: value['tag_update'] = 'allowed'
                    return value
                client.verified_controls = controls
                with self.assertRaises(k.ContractError):
                    client.port().bounded(guard).execute(self.request, intent)
                self.assertEqual(client.posts, [])

    def test_dispatch_and_review_proof_are_both_bound(self):
        port, routed = self.request_review()
        self.dispatch_review(port, routed)
        intent = self.load()['artifacts']['action_intent']
        self.client.review_id += 1
        self.client.attest(intent, port.review(self.request, self.client.head))
        from pullfrog_standalone_effect_guard import EffectGuard
        guard = EffectGuard(self.request, self.load()['state'], intent['binding'],
                            policy_loader=lambda:self.policy, now=113, clock=lambda:0)
        bounded = port.bounded(guard)
        for value, changes in (
            (self.client.run, dict(actor={'id':True}, triggering_actor={'id':89}, repository={'full_name':'other/repo'},
                id=333, workflow_id=43, event='push', path='other.yml', head_branch='other', head_sha=self.client.head,
                display_title='standalone-review-wrong', run_attempt=2, status='queued', conclusion='failure')),
            (self.client.proof, dict(causality='unavailable', effect_id='0'*64, review_id=12, run_attempt=True,
                review_digest='1'*64, binding={}, source={}))):
            for key, change in changes.items():
                with self.subTest(key=key):
                    original = copy.deepcopy(value)
                    value[key] = change
                    if value is self.client.proof:
                        value.pop('digest')
                        value['digest'] = k.digest(value)
                    with self.assertRaises(k.ContractError):
                        bounded.readback(self.request, intent)
                    value.clear()
                    value.update(original)
        self.assertEqual(bounded.readback(self.request, intent), self.client.proof)
        self.assertEqual(len(self.client.posts), 1)

    def test_unqualified_host_cannot_offer_review_dispatch(self):
        port = ReviewClient(self.request).port()
        disabled = actions.Actions(port.client, port.policy)
        self.assertNotIn('request_review', disabled.eligible(self.request, self.request['head_sha'],
            dict(status='completed', conclusion='success', transient=False), True))
        for bad in ('heads/source', 'tags/', 'tags/.', 'tags/../source', 'tags/refs/heads/source'):
            with self.subTest(ref=bad), self.assertRaises(k.ContractError):
                actions.Actions(port.client, dict(port.policy, review_trusted_ref=bad), review_host=port.client)

    def test_ambiguous_attempt_jump_cannot_confirm_retry(self):
        port=self.port(); self.client.status='completed'; self.client.conclusion='startup_failure'
        observed=port.ci(self.request,self.request['head_sha'],7)
        intent=dict(action='retry_ci',binding=k.binding(self.request),ci=observed)
        self.client.attempt=3
        self.assertIsNone(port.readback(self.request,intent))

    def test_changed_evidence_same_review_id_is_not_new_review(self):
        port, routed = self.request_review()
        intent = self.load()['artifacts']['action_intent']
        port.review = lambda r,h:dict(status='clean', evidence_digest='changed', review_identity={'review_id':10})
        self.assertIsNone(port.readback(self.request, intent))

    def retry_intent(self):
        port=self.port(); self.client.status='completed'; self.client.conclusion='startup_failure'
        first=self.admit()
        routed=self.route(first['journal_digest'],port,'retry_ci')
        return port,routed

    def test_author_rechecked_at_retry_send_boundary(self):
        port, routed = self.retry_intent()
        post = self.client.post
        def drift(path, payload, **bounds):
            self.client.author['id'] += 1
            return post(path, payload, **bounds)
        self.client.post = drift
        held = ctl.dispatch_action(self.journal, self.policy, port,
                                   expected_digest=routed['journal_digest'], now=112)
        self.assertEqual(held['output']['reason'], 'pr_authority_denied')
        self.assertTrue(self.load()['state']['in_flight'])
        self.assertEqual(self.client.posts, [])

    def test_revoked_during_last_read_never_posts(self):
        port,routed=self.retry_intent()
        raw=self.client.get
        reads=[0]
        def get(path,**bounds):
            result=raw(path,**bounds)
            if '/pulls/' in path:
                reads[0]+=1
                if reads[0] == 3:
                    self.policy['initiators']=[]
            return result
        self.client.get=get
        result=ctl.dispatch_action(self.journal,self.policy,port,expected_digest=routed['journal_digest'],now=112)
        self.assertEqual(self.client.posts,[])
        self.assertEqual(result['status'],'reconcile_required')
        self.assertEqual(self.load()['phase'],'action_started')

    def test_deadline_consumed_by_prerequisite_reads_no_post_and_charged(self):
        port,routed=self.retry_intent(); tick=[0.0]
        raw=self.client.get
        def get(path,**bounds):
            result=raw(path,**bounds)
            if '/jobs?' in path:
                tick[0]=2000.0
            return result
        self.client.get=get
        result=ctl.dispatch_action(self.journal,self.policy,port,expected_digest=routed['journal_digest'],now=112,clock=lambda:tick[0])
        self.assertEqual(self.client.posts,[])
        self.assertEqual(result['status'],'reconcile_required')
        self.assertGreaterEqual(self.load()['state']['seconds'],2002)

    def test_repository_test_timeout_is_not_infrastructure(self):
        port=self.port();self.client.status='completed';self.client.conclusion='timed_out'
        self.client.job_conclusion='timed_out'
        self.client.steps=[dict(number=1,name='Run repository tests',status='completed',conclusion='timed_out')]
        observed=port.ci(self.request,self.request['head_sha'],7)
        self.assertFalse(observed['transient'])
        self.assertEqual(observed['jobs'][0]['steps'][0]['name'],'Run repository tests')
        first=self.admit();result=self.route(first['journal_digest'],port,'retry_ci')
        self.assertEqual(result['output']['decision']['status'],'error')
        self.assertEqual(self.client.posts,[])

    def test_equal_sha_base_and_head_ref_drift_blocked(self):
        port=self.port();raw=self.client.get
        for side in ('base','head'):
            def get(path,**bounds):
                result=raw(path,**bounds)
                if '/pulls/' in path:
                    result[side]['ref']='unexpected-ref'
                return result
            self.client.get=get
            with self.assertRaisesRegex(k.ContractError,'live_destination_drift'):
                port.current(self.request,self.request['head_sha'])
        self.assertEqual(self.client.posts,[])

    def test_timeout_unsupported_transport_refused_before_effect(self):
        port,routed=self.retry_intent()
        self.client.post=lambda path,payload: self.fail('unsupported transport must not be invoked')
        with self.assertRaisesRegex(k.ContractError,'bounded_github_transport_required'):
            ctl.dispatch_action(self.journal,self.policy,port,expected_digest=routed['journal_digest'],now=112)
        self.assertEqual(self.load()['phase'],'action_pending')

    def test_existing_github_client_propagates_timeout_and_pre_send_revocation(self):
        from unittest.mock import patch
        from pullfrog_review_fallback import GitHubClient
        client=GitHubClient('https://api.github.com','boundary-only','fr-meyer/agent-toolkit')
        class Response:
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,limit): return b'{}'
        with patch('urllib.request.urlopen',return_value=Response()) as http:
            client.post('/repos/fr-meyer/agent-toolkit/actions/runs/7/rerun-failed-jobs',{},timeout=3,before_send=lambda:2)
            self.assertEqual(http.call_args.kwargs['timeout'],2)
        def revoke(): raise k.ContractError('authority_revoked')
        with patch('urllib.request.urlopen') as http:
            with self.assertRaises(k.ContractError):
                client.post('/repos/fr-meyer/agent-toolkit/actions/runs/7/rerun-failed-jobs',{},timeout=3,before_send=revoke)
            http.assert_not_called()

    def test_ci_job_identity_rejects_wrong_run(self):
        port=self.port();raw=self.client.get
        def get(path,**bounds):
            result=raw(path,**bounds)
            if '/jobs?' in path: result['jobs'][0]['run_id']=999
            return result
        self.client.get=get
        with self.assertRaisesRegex(k.ContractError,'ci_job_identity_mismatch'):
            port.ci(self.request,self.request['head_sha'],7)

    def test_ci_job_collection_count_drift_rejected(self):
        port=self.port();raw=self.client.get;pages=[0]
        def get(path,**bounds):
            result=raw(path,**bounds)
            if '/jobs?' in path:
                pages[0]+=1
                result['total_count']=2 if pages[0]==1 else 1
            return result
        self.client.get=get
        with self.assertRaisesRegex(k.ContractError,'incomplete_ci_jobs'):
            port.ci(self.request,self.request['head_sha'],7)

    def test_post_and_readback_elapsed_time_is_conserved(self):
        port,routed=self.retry_intent();tick=[0.0];raw=self.client.post
        def post(path,payload,**bounds):
            result=raw(path,payload,**bounds);tick[0]=4.5;return result
        self.client.post=post
        result=ctl.dispatch_action(self.journal,self.policy,port,expected_digest=routed['journal_digest'],now=112,clock=lambda:tick[0])
        self.assertEqual(result['output']['status'],'observed')
        self.assertGreaterEqual(self.load()['state']['seconds'],7)

    def test_green_ci_does_not_erase_scoped_task_implementation(self):
        port=self.port(); self.client.status='completed'; self.client.conclusion='success'
        first=self.admit()
        # Explicit admitted work can remain even when repository CI is green.
        self.context['remaining_review_findings']=['scoped current-head repair']
        result=self.route(first['journal_digest'],port,'implement_fix')
        self.assertIsNotNone(result['output']['worker_plan'])
        self.assertEqual(self.load()['phase'],'worker_ready')
        self.assertEqual(result['output']['worker_plan']['binding']['head_sha'],self.request['head_sha'])

    def test_authorized_pending_cancel_blocks_late_dispatch_with_zero_effects(self):
        port,routed=self.retry_intent()
        event=dict(kind='cancel',delivery_id='cancel-before-post',head_sha=self.request['head_sha'],actor=self.request['initiator'])
        cancelled=ctl.advance(self.journal,self.request,event,self.policy,expected_digest=routed['journal_digest'],now=112)
        self.assertEqual(self.load()['phase'],'terminal')
        self.assertEqual(self.load()['state']['reason'],'cancelled')
        self.assertFalse(self.load()['state']['in_flight'])
        self.assertIn('action_cancelled',self.load()['artifacts'])
        reopened=ctl.Journal(self.path)
        with self.assertRaises(k.ContractError):
            ctl.dispatch_action(reopened,self.policy,port,expected_digest=cancelled['journal_digest'],now=113)
        self.assertEqual(self.client.posts,[])

    def test_unauthorized_pending_cancel_cannot_terminalize(self):
        port,routed=self.retry_intent()
        event=dict(kind='cancel',delivery_id='unauthorized-cancel',head_sha=self.request['head_sha'],actor={'login':'outsider','id':12})
        ctl.advance(self.journal,self.request,event,self.policy,expected_digest=routed['journal_digest'],now=112)
        self.assertEqual(self.load()['phase'],'action_pending')
        self.assertFalse(self.load()['state']['terminal'])

    def test_started_effect_cancel_requires_reconciliation(self):
        port,routed=self.retry_intent();self.client.lost=True
        started=ctl.dispatch_action(self.journal,self.policy,port,expected_digest=routed['journal_digest'],now=112)
        event=dict(kind='cancel',delivery_id='cancel-after-start',head_sha=self.request['head_sha'],actor=self.request['initiator'])
        with self.assertRaisesRegex(k.ContractError,'effect_requires_reconciliation'):
            ctl.advance(self.journal,self.request,event,self.policy,expected_digest=started['journal_digest'],now=113)
        self.assertEqual(self.load()['phase'],'action_started')
        self.assertEqual(len(self.client.posts),1)
