"""Read-only explicit-request admission adapter for the gated hosted diagnostic.

No CLI/provider, publication, merge, settings or credential mutation is possible.
A diagnostic journal is not proof of a live distributed/durable claim.
"""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import time

import pullfrog_cloud_coordinator as cloud
import pullfrog_standalone_contract as contract
import pullfrog_standalone_controller as controller
import pullfrog_standalone_worker as worker


def _epoch(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        controller.require(parsed.tzinfo is not None, 'invalid_creation_time')
        return int(parsed.timestamp())
    except (TypeError, ValueError, AttributeError):
        raise contract.ContractError('invalid_creation_time')


def build_bundle(event, kind, policy, client, *, run_id, now, for_execution=False):
    controller.require(policy.get('enabled') is True, 'policy_not_enabled')
    slug = policy.get('repository_slug')
    controller.require(type(slug) is str and event.get('repository', {}).get('full_name', '').casefold() == slug, 'repository_mismatch')
    actor = event.get('sender', {})
    identity = {'account_id': actor.get('id'), 'login': actor.get('login'), 'type': actor.get('type')}
    controller.require(any(contract.digest(identity) == contract.digest(a) for a in policy.get('initiators', [])), 'unauthorized_initiator')
    if kind == 'issue_comment':
        issue, comment = event.get('issue', {}), event.get('comment', {})
        controller.require(event.get('action') == 'created' and type(issue.get('pull_request')) is dict
            and comment.get('body') == '/pr-automation run', 'explicit_request_required')
        controller.require(type(comment.get('id')) is int and comment['id'] > 0, 'invalid_comment_id')
        number, issued, rid = issue.get('number'), _epoch(comment.get('created_at')), 'comment:' + str(comment['id'])
        task = None
    elif kind == 'workflow_dispatch':
        inputs = event.get('inputs', {})
        raw_number = inputs.get('pr_number', '')
        controller.require(type(raw_number) is str and raw_number.isascii() and raw_number.isdigit(), 'invalid_pr_number')
        number = int(raw_number)
        controller.require(type(run_id) is int and run_id > 0, 'invalid_run_id')
        run = client.get(f'/repos/{slug}/actions/runs/{run_id}')
        controller.require(type(run) is dict and type(run.get('id')) is int and run['id'] == run_id, 'run_identity_mismatch')
        controller.require(run.get('path', '').split('@')[0] == '.github/workflows/pullfrog-standalone-admission.yml'
            and run.get('event') == 'workflow_dispatch', 'untrusted_run_identity')
        issued, rid = _epoch(run.get('created_at')), 'dispatch:' + str(run_id)
        task = inputs.get('task')
    else:
        raise contract.ContractError('unsupported_initial_event')
    controller.require(type(number) is int and number > 0, 'invalid_pr_number')
    prefix = f'/repos/{slug}'
    repository = client.get(prefix)
    pr = client.get(f'{prefix}/pulls/{number}')
    controller.require(type(repository) is dict and repository.get('full_name', '').casefold() == slug, 'repository_mismatch')
    controller.require(type(pr) is dict and type(pr.get('number')) is int and pr['number'] == number and pr.get('state') == 'open', 'invalid_open_pr')
    head, base = pr.get('head', {}), pr.get('base', {})
    controller.require(head.get('repo', {}).get('full_name', '').casefold() == slug
        and base.get('repo', {}).get('full_name', '').casefold() == slug, 'fork_or_repository_mismatch')
    if task is None:
        task = pr.get('body') or pr.get('title')
    controller.require(type(task) is str, 'missing_task')
    task = task.strip()
    request = {'schema': contract.SCHEMA, 'repository_slug': slug, 'pr_number': number, 'request_id': rid,
        'initiator': identity, 'base_ref': base.get('ref'), 'base_sha': base.get('sha'),
        'head_ref': head.get('ref'), 'head_sha': head.get('sha'), 'task': task,
        'allowed_paths': policy.get('allowed_paths'), 'issued_at': issued,
        'expires_at': issued + policy['budget']['max_seconds'], 'policy_mode': 'standalone', 'budget': policy['budget']}
    if for_execution:
        from pullfrog_standalone_actions import mutation_author_digest
        request['pr_authority_digest'] = mutation_author_digest(slug, pr)
    contract.validate_request(request, now=now)
    protected = policy.get('protected_refs', [])
    controller.require(type(protected) is list and base.get('ref') in protected
        and repository.get('default_branch') in protected, 'incomplete_protected_refs')
    destination = {'slug': slug, 'head_repository_slug': slug, 'pr_number': number,
        'base_ref': base.get('ref'), 'base_sha': base.get('sha'), 'head_ref': head.get('ref'), 'head_sha': head.get('sha'),
        'default_branch': repository.get('default_branch'), 'protected_refs': protected}
    controller.require(worker.guard.evaluate_destination(destination)['status'] == 'destination_allowed', 'destination_blocked')
    event_input = {'kind': kind, 'delivery_id': rid, 'actor': identity, 'head_sha': head.get('sha')}
    event_input.update({'command': '/pr-automation run'} if kind == 'issue_comment' else {'task': task})
    return {'request': request, 'event': event_input, 'policy': {'initiators': policy['initiators'],
        'repositories': [slug], 'policy_modes': ['standalone']}, 'destination': destination}


def admit_authenticated_delivery(delivery, *, ingress, runtime, client, policy):
    """Only a host-authenticated event can initialize a new durable request.

    The disabled diagnostic below never constructs this runtime. The host
    verifies repository provenance and delivery authenticity before returning
    an event, and owns the separate, immutable scope and policy configuration.
    """
    trusted = ingress.authenticate(delivery)
    bundle = build_bundle(trusted['event'], trusted['kind'], policy, client,
                          run_id=trusted['run_id'], now=runtime.now(), for_execution=True)
    controller.require(contract.digest(bundle['request']) == contract.digest(runtime.request),
                       'ingress_request_drift')
    return runtime.admit(bundle['event'])


def _diagnostic(bundle, now):
    # Exercise the real controller but never put its request-bearing journal
    # (or its lock and temporary files) inside a published directory.
    with tempfile.TemporaryDirectory(prefix='standalone-admission-') as directory:
        journal = controller.Journal(Path(directory) / 'journal.json')
        result = controller.advance(journal, bundle['request'], bundle['event'],
            bundle['policy'], expected_digest=None, now=now)
        output = result['output']
        controller.require(result['changed'] is True and output['status'] == 'admitted'
            and output['action'] == 'decide', 'admission_not_confirmed')
        binding = contract.validate_binding(output['binding'], bundle['request'])
        digest = contract.digest(controller._read(journal.path))
        controller.require(digest == result['journal_digest'], 'journal_digest_mismatch')

    # Only fixed labels, a validated SHA and a locally computed checksum may
    # cross the diagnostic boundary. Never serialize a controller result here.
    return {'schema': 'pullfrog-standalone-hosted-diagnostic.v2', 'status': 'admitted',
        'head_sha': binding['head_sha'], 'journal_digest': digest,
        'live_execution_allowed': False, 'merge_allowed': False,
        'remaining_gates': ['hosted_durable_claim_store', 'decision_transport_qualification',
            'coding_cli_isolation_and_billing_hard_stop', 'separate_publisher_qualification']}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', required=True)
    parser.add_argument('--summary-file', required=True)
    args = parser.parse_args(argv)
    try:
        event = controller._read(Path(os.environ['GITHUB_EVENT_PATH']))
        policy = controller._read(Path(args.policy))
        controller.require(os.environ.get('GITHUB_REPOSITORY', '').casefold() == policy.get('repository_slug'), 'repository_mismatch')
        client = cloud.GitHubReadClient(os.environ.get('GITHUB_API_URL', 'https://api.github.com'),
            os.environ.get('GITHUB_TOKEN', ''), policy['repository_slug'])
        now = int(time.time())
        bundle = build_bundle(event, os.environ.get('GITHUB_EVENT_NAME'), policy, client,
            run_id=int(os.environ.get('GITHUB_RUN_ID', '0')), now=now)
        encoded = json.dumps(_diagnostic(bundle, now), sort_keys=True)
        with Path(args.summary_file).open('x', encoding='utf-8') as stream:
            stream.write(encoded + '\n')
        print(encoded)
        return 0
    except Exception:
        # The log is public too. A client, invalid input or a journal failure
        # can include sensitive values in its exception message or code.
        print(json.dumps({'status': 'stopped', 'reason': 'diagnostic_unavailable',
            'live_execution_allowed': False, 'merge_allowed': False}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
