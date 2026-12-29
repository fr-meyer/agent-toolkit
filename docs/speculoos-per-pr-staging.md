# Per-PR Speculoos evidence staging

The current `speculoos` workflow deliberately follows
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

## Signed shadow run

The owner-only Actions event policy covers only
`.github/workflows/speculoos-trusted-canary.yml` on `pull_request_target`.
The workflow accepts only a same-repository `test/speculoos-shadow-*` branch
targeting `dev`. It checks its own workflow ref and SHA against the public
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
