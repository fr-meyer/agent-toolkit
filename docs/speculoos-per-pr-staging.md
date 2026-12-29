# Per-PR Speculoos evidence staging

The default `speculoos` workflow follows
`.speculoos/manifest.yaml` `current_task` and validates that task's complete
publication packet. A separate draft canary uses its own packet under
`specs/<task>/` instead of changing the repository-wide current task. The
legacy check therefore reports a packet mismatch for that canary; its failure
must not be reinterpreted as approval.

`speculoos_per_pr_contract.py` uses NUL-delimited changed paths and literal
committed-blob lookups.
Its `per-pr` mode selects exactly one newly added task packet on
the PR, requires a same-repository head and matching changed-file inventory,
and rejects changes to governed workflow or policy paths. Its `manifest` mode
continues to require an explicit task matching the global pointer and checks
the candidate checkout's existing `speculoos.yml` source-to-live mapping.
Invalid UTF-8 input
returns a blocked report.

## Registered caption task

The existing `speculoos` job accepts one separately reviewed registration on
the exact `dev` revision introducing `.speculoos/registered-caption.json`.
The first parent must match the registered parent and lack the registration.
An advance of `dev` expires the registration. The global manifest stays on
`registered-caption-pilot` throughout the caption PR.

Only the same-repository branch `fix/caption-short-times-20261229` uses this
route. The workflow loads its validator from the checked base commit. It
requires an exact base ancestor, a new `specs/caption-short-times-20261229/`
packet containing `task.yaml`, `pr-body.md` and `commit-message.txt`, and
modifications to the archive parser and its existing test file. It rejects
additional changes, links and mode changes. The task names the full base SHA
and requires `stop_after_review`. A failed registration stops validation.

## Registered caption entity tasks

The owner can propose a new caption entity task through a reviewed setup PR
into `dev`. The setup selects `cloud-caption-registration` or
`cloud-review-event-scope` in the manifest and adds or replaces `.speculoos/registered-cloud-caption.json`. The file
names one exact `task`, its `branch` and the full `parent` commit of `dev`
before the merge. The first task is `caption-entity-20261229` on
`fix/caption-entity-20261229`. Future registrations use the same prefix
and an eight-digit date suffix. The event routing setup replaces that
registration with `caption-entity-20261230` to check literal angle brackets.
A branch name alone grants no access.

The setup must merge with two parents. The second parent must descend from
the first and have the same tree as the merge. Each registration expires
when `dev` advances. A new registration requires a new reviewed setup merge.
The earlier short-timestamp pilot keeps its original branch and base rules.

For `fix/caption-entity-*`, Speculoos loads the validator from the verified
base and checks the PR author's numeric owner ID from the GitHub event. It
rejects forks, other authors, other bases, stale or mismatched registrations
and changes to the registration itself. The same five-file inventory and
mandatory `stop_after_review` policy apply as for the short-timestamp pilot.
The initial parser docstring and a later repair both count as modifications
of the same file. The contract checks paths and modes. The repair controller
must separately check the proposed edit and its tests.

Archive skill changes also trigger the provider-free PR automation checks
on non-stable bases. These checks and the registration confer no authority
to execute a repair, write to the branch or merge.

All other branches retain manifest validation. The existing checks for
private data, publication scope, actors, workflow materialization and
release wording still run. The coordinator continues to inspect the full
diff. The registration grants no execution, publication or merge authority.
The restricted signing workflow is separate.

## Signed shadow run

The owner-only Actions event policy covers only
`.github/workflows/speculoos-trusted-canary.yml` on `pull_request_target`.
Open a shadow PR from a same-repository `test/speculoos-shadow-*` branch
into `dev`. Choose a task ID beginning with `speculoos-shadow-` and add
`specs/<task-id>/task.yaml` with the matching ID. Keep `pr-body.md` and
`commit-message.txt` in that directory. PR #108 uses
`specs/speculoos-shadow-canary-20261106/task.yaml`.

The event filter selects changes to `specs/speculoos-shadow-*/task.yaml`.
An ordinary caption repair falls outside this filter. A matching path
alone grants no authority. The validator job still checks the repository
and branch, and the signing and verification code requires a shadow task ID.
An absent canary run supplies no signed evidence.

The workflow checks its own ref and SHA against the public
remote's current symbolic HEAD on `main` before loading the trusted validator.
It fetches PR and base Git objects into a separate bare repository. No step
executes a script from the PR or installs its dependencies.

The validator receives `--trusted-repo` and `--expected-trusted-sha` separately.
The signing job checks default-branch authority again and signs the binding
file with GitHub provenance. Check the run, attempt, artifact, all twelve
contract checks, head, base and trusted revision before accepting shadow
evidence. An earlier eleven-check report cannot satisfy this contract.

The existing `speculoos` check still governs publication. A signed shadow
artifact cannot replace that check, publish an App-authenticated check or
authorize a merge.

## Publishing an independent check

`scripts/github/pullfrog_speculoos_publisher.py` is a trusted-host library.
It has no automatic trigger or credential setup. Run it only from reviewed
code outside the candidate workspace. The sole permitted write is one
`POST /repos/fr-meyer/agent-toolkit/check-runs` for `speculoos-exact-head`.
The legacy `speculoos` requirement stays in force.

The operator supplies a short-lived `Approval` independently of the artifact.
Pin the operator, App, installation and repository IDs, PR, head SHA, current
`dev` and `main` SHAs, run ID, attempt, artifact ID and expiry in Unix seconds.
On a trusted host, provision one persistent private SQLite file with
`initialize_ledger(absolute_path)`. All workers for that App and repository
must share the same local ledger. Keep it outside the checkout and preserve
it across restarts. Never recreate it to clear an ambiguous attempt.

Call `publish_check(reader, download, writer, approval=approval, ledger=path)`
with three trusted ports.

- `reader.get(path)` returns fresh GitHub JSON. The reader needs access to the
  repository, refs, PR, Actions evidence and checks. `download(artifact_id)`
  returns the original bounded ZIP. Enforce timeouts, restrict redirects and
  strip authorization before redirecting. The host's independent
  `gh attestation verify` must be available.
- `writer.installation_context()` obtains current authenticated facts without
  reading the approval. It returns only `operator_id`, `app_id`, `installation_id`,
  `active`, `repository_ids`, `permissions` and `expires_at` in Unix seconds.
  Require one repository, checks write and at most the implicit metadata read.
- `writer.create_check_run(path, payload, context=..., before_send=...)`
  must bind the same installation and authorization through transmission.
  Invoke `before_send(assert_current_grant)` after connecting and immediately
  before the POST. The callback must raise on revocation or expiry. Return
  the created check object. Disable redirects and automatic retries.

The publisher verifies signed evidence, records a single attempt per App,
repository and head, then rechecks the signature, check history, refs and
revision before sending. It requires fresh signed readback even after a
successful response. A timeout can reconcile to one matching check. Missing,
ambiguous or changed evidence blocks confirmation. A crash after reservation
can consume the attempt without a write. Investigate independently and never
retry the POST. GitHub cannot atomically compare both refs during check
creation, so consumers must reverify the live revision before using evidence.
A verified receipt grants no merge authority.

### Opt-in GitHub.com App transport

A trusted host can call `pullfrog_speculoos_app.publish_with_app(reader,
download, approval=approval, ledger=path, app_jwt=sign, current_grant=grant)`.
Use a dedicated private GitHub App installed on selected repositories with
only checks write and implicit metadata read. Verify private registration
during provisioning. Keep the App key outside this code. The host's `sign()`
returns a fresh signed App JWT. Its independent `grant()` must authenticate
the operator and fetch the exact current, expiring `Approval` each time,
failing closed on revocation. Never echo a request parameter as a grant.

The client verifies the App and active installation, requests a checks-only
token scoped to the approved repository ID and verifies effective repository
access and expiry with GitHub. It checks the grant again after connecting
and before transmission. Requests use direct TLS without redirects or
automatic retries. On exit it revokes the installation token. An unconfirmed
revocation requires operator investigation even if the check exists. If the
mint response is lost or the process dies, an issued token may remain valid
until GitHub expires it. Never log HTTP headers, bodies or exception locals.
