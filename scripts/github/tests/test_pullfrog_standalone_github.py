"""Hosted adapter fake-client and static workflow tests, never network calls."""
import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pullfrog_standalone_github as gh
import pullfrog_standalone_contract as contract

ROOT = Path(__file__).resolve().parents[3]

class GitHubAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.actor = {'id': 123, 'login': 'fixture', 'type': 'User'}
        self.policy = {'enabled': True, 'repository_slug': 'fr-meyer/agent-toolkit',
            'initiators': [{'account_id': 123, 'login': 'fixture', 'type': 'User'}],
            'allowed_paths': ['src'], 'protected_refs': ['dev', 'main'],
            'budget': {'max_attempts': 2, 'max_seconds': 500, 'max_cost_microusd': 0}}
        self.pr = {'number': 1, 'state': 'open', 'title': 'Fix fixture', 'body': 'Scoped task',
            'draft': False, 'user': {'id': 26621962, 'login': 'fr-meyer', 'type': 'User'},
            'base': {'ref': 'dev', 'sha': 'a'*40, 'repo': {'full_name': 'fr-meyer/agent-toolkit'}},
            'head': {'ref': 'fix/example', 'sha': 'b'*40, 'repo': {'full_name': 'fr-meyer/agent-toolkit'}}}
        self.event = {'action': 'created', 'sender': self.actor, 'repository': {'full_name': 'fr-meyer/agent-toolkit'},
            'issue': {'number': 1, 'pull_request': {}},
            'comment': {'id': 44, 'created_at': '1970-01-01T00:01:40Z', 'body': '/pr-automation run'}}
        self.calls = []
        owner = self
        class Client:
            def get(self, path):
                owner.calls.append(path)
                if path == '/repos/fr-meyer/agent-toolkit': return {'full_name': 'fr-meyer/agent-toolkit', 'default_branch': 'main'}
                if path == '/repos/fr-meyer/agent-toolkit/pulls/1': return copy.deepcopy(owner.pr)
                if path == '/repos/fr-meyer/agent-toolkit/actions/runs/99': return {'id': 99, 'event': 'workflow_dispatch', 'path': '.github/workflows/pullfrog-standalone-admission.yml', 'created_at': '1970-01-01T00:01:40Z'}
                raise RuntimeError('unexpected request')
        self.client = Client()

    def build(self, kind='issue_comment', now=110, *, for_execution=False):
        return gh.build_bundle(self.event, kind, self.policy, self.client, run_id=99, now=now,
                               for_execution=for_execution)

    def test_effectful_ingress_requires_the_pr_author_independently_of_initiator(self):
        request = self.build(for_execution=True)['request']
        self.assertRegex(request['pr_authority_digest'], r'^[0-9a-f]{64}$')
        self.assertNotEqual(request['initiator']['account_id'], self.pr['user']['id'])
        self.pr['user']['id'] += 1
        with self.assertRaisesRegex(contract.ContractError, 'pr_authority_denied'):
            self.build(for_execution=True)
        self.assertNotIn('pr_authority_digest', self.build()['request'])

    def test_exact_authorized_comment_stable_scope(self):
        a, b = self.build(), self.build(now=120)
        self.assertEqual(a['request'], b['request'])
        self.assertEqual(a['request']['request_id'], 'comment:44')
        self.assertEqual(a['request']['expires_at'], 600)
        self.assertNotIn('speculoos', a['policy']['policy_modes'])
        self.assertEqual(a['request']['allowed_paths'], ['src'])

    def test_ordinary_or_spoofed_comment_stops_before_network(self):
        self.event['comment']['body'] = 'ordinary discussion'
        with self.assertRaises(contract.ContractError): self.build()
        self.assertEqual(self.calls, [])
        self.event['comment']['body'] = '/pr-automation run'
        self.actor['id'] = 124
        with self.assertRaises(contract.ContractError): self.build()
        self.assertEqual(self.calls, [])

    def test_disabled_and_missing_exact_repository(self):
        self.policy['enabled'] = False
        with self.assertRaises(contract.ContractError): self.build()
        self.assertEqual(self.calls, [])
        self.policy['enabled'] = True
        self.event['repository']['full_name'] = 'other/repo'
        with self.assertRaises(contract.ContractError): self.build()

    def test_fork_closed_and_protected_destination(self):
        for mutate in (lambda p: p['head']['repo'].update(full_name='fork/repo'),
                       lambda p: p.update(state='closed'), lambda p: p['head'].update(ref='main')):
            original = copy.deepcopy(self.pr); mutate(self.pr)
            with self.assertRaises(contract.ContractError): self.build()
            self.pr = original

    def test_manual_uses_original_authenticated_run_creation(self):
        self.event['inputs'] = {'pr_number': '1', 'task': 'Explicit task'}
        a, b = self.build('workflow_dispatch'), self.build('workflow_dispatch', now=120)
        self.assertEqual(a['request'], b['request'])
        self.assertEqual(a['request']['issued_at'], 100)
        self.assertEqual(a['request']['request_id'], 'dispatch:99')
        self.assertEqual(a['request']['task'], 'Explicit task')

    def test_expired_replay_never_remints_authority(self):
        with self.assertRaisesRegex(contract.ContractError, 'fresh'):
            self.build(now=601)

    def test_incomplete_protection_and_bool_identity(self):
        self.policy['protected_refs'] = ['dev']
        with self.assertRaises(contract.ContractError): self.build()
        self.policy['protected_refs'] = ['dev', 'main']
        self.event['issue']['number'] = True
        with self.assertRaises(contract.ContractError): self.build()

    def run_diagnostic(self, root, kind='issue_comment'):
        policy, event = root / 'policy.json', root / 'event.json'
        policy.write_text(json.dumps(self.policy))
        event.write_text(json.dumps(self.event))
        env = {'GITHUB_REPOSITORY': 'fr-meyer/agent-toolkit', 'GITHUB_EVENT_PATH': str(event),
               'GITHUB_EVENT_NAME': kind, 'GITHUB_RUN_ID': '99'}
        logs = io.StringIO()
        with patch.dict(os.environ, env, clear=True), patch.object(gh.time, 'time', return_value=110), \
                patch.object(gh.cloud, 'GitHubReadClient', return_value=self.client), \
                patch.object(tempfile, 'tempdir', str(root)), redirect_stdout(logs), redirect_stderr(logs):
            code = gh.main(['--policy', str(policy), '--summary-file', str(root / 'summary.json')])
        # Include hidden files and journal locks in the assertion.
        self.assertEqual(sorted(p.name for p in root.iterdir() if p not in (event, policy)),
                         ['summary.json'] if code == 0 else [])
        self.assertNotIn('fixture', logs.getvalue())
        self.assertNotIn('private marker', logs.getvalue())
        return code, json.loads(logs.getvalue())

    def test_only_allowlisted_summary_survives_success(self):
        self.pr['body'] = 'private marker in PR body'
        self.event['inputs'] = {'pr_number': '1', 'task': 'private marker in manual request'}
        for kind in ('issue_comment', 'workflow_dispatch'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                code, summary = self.run_diagnostic(root, kind)
                self.assertEqual(code, 0, summary)
                self.assertEqual(summary, json.loads((root / 'summary.json').read_text()))
                self.assertEqual(set(summary), {'schema', 'status', 'head_sha', 'journal_digest',
                    'live_execution_allowed', 'merge_allowed', 'remaining_gates'})
                self.assertEqual(summary['status'], 'admitted')
                self.assertEqual(summary['head_sha'], self.pr['head']['sha'])
                self.assertRegex(summary['journal_digest'], r'^[0-9a-f]{64}$')
                self.assertIs(summary['live_execution_allowed'], False)
                self.assertIs(summary['merge_allowed'], False)

    def test_no_artifact_or_raw_error_when_admission_fails(self):
        self.policy['enabled'] = False
        with tempfile.TemporaryDirectory() as tmp:
            code, error = self.run_diagnostic(Path(tmp))
            self.assertEqual(code, 2)
            self.assertEqual(error['status'], 'stopped')
            self.assertEqual(self.calls, [])
        self.policy['enabled'] = True
        self.pr['body'] = 'private marker in request'
        original = gh.controller.advance
        written = []

        def fail_after_commit(journal, *args, **kwargs):
            original(journal, *args, **kwargs)
            written.append('private marker' in journal.path.read_text())
            raise contract.ContractError('private marker in exception')

        with tempfile.TemporaryDirectory() as tmp, patch.object(gh.controller, 'advance', side_effect=fail_after_commit):
            code, error = self.run_diagnostic(Path(tmp))
            self.assertEqual(written, [True])
            self.assertEqual(code, 2)
            self.assertEqual(error, {'status': 'stopped', 'reason': 'diagnostic_unavailable',
                                     'live_execution_allowed': False, 'merge_allowed': False})

    def test_non_admission_and_unbound_results_are_not_exported(self):
        original = gh.controller.advance
        for mutation in ('ignored', 'mismatched_binding', 'unknown_digest'):
            def change_result(*args, **kwargs):
                result = original(*args, **kwargs)
                if mutation == 'ignored':
                    result['output']['status'] = 'ignored'
                elif mutation == 'mismatched_binding':
                    result['output']['binding']['initiator'] = 'private marker'
                else:
                    result['journal_digest'] = 'private marker'
                return result

            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(gh.controller, 'advance', side_effect=change_result):
                code, error = self.run_diagnostic(Path(tmp))
                self.assertEqual(code, 2)
                self.assertEqual(error['status'], 'stopped')


class HostedWorkflowPolicyTests(unittest.TestCase):
    def setUp(self):
        self.source = ROOT/'templates/starter-workflows/pullfrog-standalone-admission.yml'
        self.text = self.source.read_text()

    def test_manifest_owns_byte_identical_materialization(self):
        self.assertEqual(self.source.read_bytes(), (ROOT/'.github/workflows/pullfrog-standalone-admission.yml').read_bytes())
        manifest = json.loads((ROOT/'templates/repo-workflow-materialization-manifest.json').read_text())
        self.assertIn({'source': str(self.source.relative_to(ROOT)), 'target': '.github/workflows/pullfrog-standalone-admission.yml'}, manifest['workflows'])

    def test_read_only_immutable_disabled_no_provider_or_publication(self):
        self.assertIn("vars.STANDALONE_PR_ADMISSION_DIAGNOSTIC == 'true'", self.text)
        self.assertIn('ref: \u0024{{ vars.STANDALONE_PR_CONTROLLER_SHA }}'.replace('\u0024', '$'), self.text)
        self.assertIn('persist-credentials: false', self.text)
        self.assertIn('cancel-in-progress: false', self.text)
        self.assertNotIn(': write', self.text)
        self.assertNotIn('secrets.', self.text)
        self.assertNotIn('pull_request_target:', self.text)
        self.assertNotIn('pull_request:', self.text)
        self.assertNotIn('inputs.task }}', self.text)
        config = json.loads((ROOT/'scripts/github/pullfrog_standalone_policy.json').read_text())
        self.assertFalse(config['enabled']); self.assertEqual(config['initiators'], [])
        self.assertEqual(config['budget']['max_cost_microusd'], 0)

    def test_actions_pinned_and_no_pr_checkout(self):
        import re
        uses = re.findall(r'uses: ([^\s#]+)', self.text)
        self.assertTrue(uses)
        for action in uses:
            self.assertRegex(action, r'^[\w/-]+@[0-9a-f]{40}$')
        self.assertNotIn('ref: \u0024{{ github.event.pull_request'.replace('\u0024', '$'), self.text)


    def test_uploads_one_versioned_summary_only_on_success(self):
        self.assertIn('--summary-file "$RUNNER_TEMP/standalone-summary-v2.json"', self.text)
        self.assertNotIn('--out-dir', self.text)
        self.assertNotIn('always()', self.text)
        self.assertEqual(self.text.count('uses: actions/upload-artifact@'), 1)
        self.assertIn('if: success()\n        uses: actions/upload-artifact@', self.text)
        self.assertIn('          path: $' + '{{ runner.temp }}/standalone-summary-v2.json\n'
                      '          if-no-files-found: error\n          retention-days: 1\n', self.text)
        self.assertNotIn('artifacts/standalone-admission', self.text)


if __name__ == '__main__': unittest.main()
