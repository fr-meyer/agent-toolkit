# Independent remediation publisher

This optional host module has no entry point in Actions. It can publish one
approved repair to an existing feature branch of `fr-meyer/agent-toolkit`
targeting `dev`. It cannot approve reviews, change checks, dispatch a job,
merge, create a branch or promote a release. Keep the existing unconfigured
preflight closed until the separate handoff below has been reviewed and tested.

## Registration

1. Register a dedicated **private** GitHub App owned by `fr-meyer`. Verify the owner
   account ID is 26621962. Disable webhooks, user authorization and event
   subscriptions. Grant only repository contents read and write plus implicit
   metadata read. Leave Actions, checks, pull requests, workflows,
   administration, organization and account permissions ungranted.
2. Install it only on the selected repository `fr-meyer/agent-toolkit`. Record
   the numeric App ID, installation ID and repository ID independently of the
   candidate. Confirm the installation inventory consists of exactly that
   repository. Never give this App a branch-protection or ruleset bypass.
   Confirm the deployed rules protect stable, default and authority refs.
   Suspend the installation immediately after setup and whenever idle.
   Confirm suspension independently. Resume only for an explicitly authorized,
   bounded qualification or publication window. The host must arrange an
   independent suspension deadline that survives process failure. This module
   requires an active installation and cannot resume or suspend one.
3. Keep the private key in a dedicated, access-controlled host signer outside
   GitHub Actions. Confine signer access to the reviewed publisher service.
   A separate read-only client supplies PR, check, Actions and artifact
   evidence. No other App needs broader permissions.
4. Verify the private registration and owner independently. Call
   `inspect_registration(Installation(app_id, installation_id, repository_id), reader=reader, sign=sign)`
   from trusted source. This makes read-only metadata checks with a host-signed
   App JWT. The result grants no authority to publish. It does not establish
   private visibility, exclusive key custody or effective branch protections.

A contents-write installation alone cannot bind a credential to the one
approved branch. The independent host enforces that boundary. Never put an App
key, personal token or installation token in repository secrets. A conventional
environment approval may support supervised operation, but access to a named
environment alone does not prove the exact workflow revision or patch. Do not
share credentials with the separate checks-only or review publishers.

## Host contract

Run reviewed, pinned source in a dedicated process with a bounded lifetime,
no co-tenants, a sanitized environment, trusted Git configuration and no
candidate hooks, filters, commands or replace refs. Never execute PR code in
the publisher. All callbacks belong to the trusted host. Never deserialize a
callback, CLI selection, approval or input location from an Actions payload.

- A trusted, authenticated host collects the original run, attempt, source,
  artifact IDs, claim, candidate, binary patch, validation and review evidence.
  Require one live run of the exact registered workflow on the approved
  current `main` revision, first attempt, with the independently pinned workflow
  and repository IDs. Require an actual trusted review, admissible findings,
  complete ledger including all other attempts, matching CI, legacy Speculoos,
  destination and author decisions, and all existing policy holds cleared.
  A signed shadow check alone cannot replace legacy Speculoos.
- Rebuild in a new credential-free workspace at the exact original head.
  Run the existing `verify_exact_head` and `apply_candidate` from the trusted
  controller. Independently validate the resulting patch and tests. Keep
  exclusive custody of that workspace until the trusted publisher has packed
  the exact commit. Neither the private key nor the installation token enters Git.
- `current_grant()` independently retrieves the current operator-approved
  `Approval` from trusted storage. Bind the verified host installation,
  operator ID, workflow ID, trusted serving SHA, and exact canonical
  `pullfrog_cloud_remediation._digest` values of the claim, candidate and
  publish plan. The plan commits to the expected parent, result, patch and
  target. Limit validity to five minutes. Revoke on cancellation or policy
  drift. A grant copied from the request has no authority.
- `fresh_receipt()` must independently collect and evaluate current complete
  GitHub evidence using the pinned production rules and original delivery
  context. Match the delivery digest to the original claim and the coordinator
  event kind to the authenticated run event. The host must verify the original
  triggering check or workflow run ID independently. Recheck the live run and
  serving revision after evidence and PR collection. Before reservation, require
  the original claim to be the sole unspent publication candidate. At the send
  boundary require this invocation's exact in-flight reservation. A restarted
  worker or another owner cannot reuse it. Reproduce the pre-claim history only
  after verifying all subsequent ledger entries. Any conflicting claim,
  terminal, veto, approval change or ambiguity must stop publication.
- `reserve(attempt_id, approval_digest)` atomically consumes that attempt in
  externally fenced, rollback-protected durable storage before App token
  issuance. Return exactly `attempt_id`, `approval_digest` and
  `state="consumed"` only on the first successful transaction. Keep the hold
  across expiry, lost responses, cancellation, crashes and changed approvals.
  The optional local reservation adapter is described in
  `docs/pullfrog-remediation-reservations.md`. Host custody and rollback
  protection still require independent qualification.
- `sign()` returns a fresh App JWT for the same installation owner. Never log
  HTTP traffic, raw exceptions or local variables. Independently bound
  callback duration, server requests and total elapsed time.
- Call `publish(workspace=..., reader=..., claim=..., candidate=..., plan=..., approval=..., sign=..., current_grant=..., fresh_receipt=..., reserve=...)`.
  The host mints one short-lived token scoped to the repository ID and
  contents write, verifies effective access and checks the active run, policy,
  review, source, authorship and head again before transmission. Only one Git
  ref update is permitted. Its old object ID must equal the approved parent.
  The transmitted commit must be the immediate child with the exact sealed
  patch. The host re-reads the PR through the independent reader and revokes
  the installation token before returning a successful terminal receipt.

The Git operation protects the feature ref against competing writes. Other
refs and review state can change concurrently. Recheck the full policy after
publication. Any uncertain effect, missing response, lost mint or failed
revocation requires independent investigation. Keep the original reservation,
reconcile the exact remote commit and PR, and never replay the push. A token
whose mint response was lost may survive until expiry. Do not publish a
successful terminal on an unconfirmed revocation.

## Controlled rollout

The current cloud workflow still depends on a repository secret. Keep that
secret absent. This host library does not activate or replace a job by itself.

1. Review the new code and policy changes in an ordinary feature PR. Keep
   separate stable promotion, independent review and existing checks intact.
2. In a separately reviewed workflow change, replace the secret-presence
   probe with a short-lived, independently authenticated readiness assertion
   from the host. The host should pull verified GitHub run metadata and
   artifact bytes through its own reader. A job may request polling for an
   opaque run ID only. No job should receive a signing key or installation
   token. Authenticate the delivery and exact reviewed workflow, job, run,
   original operator and serving SHA independently. Reject other workflows,
   arbitrary refs, replays and untrusted artifacts.
3. Keep the current claim, analysis, validation and independent re-review
   boundaries. Replace the privileged checkout and push with a bounded wait
   for the authenticated terminal receipt tied to the exact claim and plan.
   Require durable handoff, current-head readback, credential revocation and
   normal fresh CI, Speculoos and Pullfrog events. Keep publication disabled
   when the broker is unreachable or an approval has expired.
4. Qualify one genuine eligible repair with an expiring host authorization.
   Verify the resulting GitHub actor, branch, changed files, exact head,
   re-review, gate handoff, duplicate handling and cancellation. Neither a
   local Git receipt nor registration evidence proves production readiness.
5. On completion, cancellation, failure or expiry, deny new host grants and
   token minting, retire readiness and immediately suspend the installation.
   Check suspension independently. Retain the ledger and reconcile in-flight
   writes and revocations. Do not remove
   history or reset a spent attempt. If a corrective change is needed, use
   the ordinary reviewed PR route.

Run offline tests with
`python3 -I -B scripts/github/tests/test_pullfrog_remediation_publisher.py -v`.
Tests use synthetic App metadata, isolated Git repositories and no network.
