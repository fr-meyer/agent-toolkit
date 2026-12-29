# Included-entitlement worker boundary

`pullfrog_standalone_included_worker.IncludedWorker` consumes an existing
controller plan and returns a validated candidate to its owner. It cannot
publish, configure credentials, select a fallback or start a service. There is
no registered host. The separate runtime inventory still reports unavailable.
This module alone cannot prove the availability of a subscription, a hard cost
boundary or actual isolation.

## Binding an independently qualified host

The trusted runtime supplies `IncludedWorker(profile=..., host=..., cancel=...)`.
The profile, the `HostPorts` callbacks and the cancellation signal must come
from trusted host code outside the candidate. Never build them from task text,
repository configuration or an executor's assertions. Both account and model
inference stay in the native harness. The isolated candidate gets no provider,
publisher, repository or personal credentials.

The profile follows `execution_profile.context` and also pins an opaque
`account_ref`, `node_id`, maximum `pids` and `disk_bytes`. Both extra limits
are positive integers. The profile permits one job and exactly zero incremental
microdollars. Every other resource bound remains finite and positive.
The host must enforce these constraints independently before use and throughout
the operation, including across process loss. A zero in the profile is a
ceiling, never proof of a free entitlement.

Call `run(request, plan, guard=guard)` after the controller records its effect
reservation. The trusted no-argument guard checks that exact plan against
current authorization, destination, head, reservation and deadline, returning
integer UTC epoch seconds or raising. The worker also checks a host-owned
cancellation event, monotonic elapsed time and clock regression. Each object
is single-use. All callbacks must have externally enforced deadlines.

## HostPorts obligations

1. `verify(context)` independently checks the exact plan and context, immutable
   CLI, build, image and resolved model, selected account and current node
   policy. It must verify included-only use with no overage, credits, automatic
   purchase or paid fallback, a trusted validation recipe, private HOME, a
   sanitized environment, no personal mounts, no candidate egress, and all
   limits and cleanup capabilities. It returns the authenticated
   `context_digest`, complete `capabilities` list, unique `reservation_id`,
   combined `limits` including PID and disk bounds, and `expires_at` equal to
   the earlier of the context expiry and its start plus the seconds limit.
2. `claim(grant)` atomically consumes that entitlement and binds an owned
   cancellation handle before any execution. Its receipt consists of
   `context_digest`, `reservation_id` and `state` equal to `consumed`. The host
   must reject reuse by immutable plan and attempt across hosts, crashes and
   changes to the observation time. A lost acknowledgement requires
   reconciliation. Never allocate a replacement grant to test for success.
3. `execute(handle, task, check=check)` starts at most the owned job. Use
   `check()` before effects and during work. Neither this callable nor the
   control handle may enter the candidate process. Enforce cancellation and
   hard limits even when the caller is blocked or gone. Signal operational
   failures by raising. Executor output cannot attest to validation.
4. `reap(handle)` must stop owned descendants and remote activity and remove
   temporary resources. It runs on every path after a confirmed claim,
   including expiry or cancellation. Its cleanup authority grants no right to
   resume work. A failed reap keeps the attempt on hold.
5. `readback(handle)` independently authenticates the same handle, completed
   status, cancellation absence, quiescence, cleanup and exact measured usage
   for every resource. Return the trusted validator's candidate and its digest.
   The module checks observed usage, patch size, immutable scope, parent,
   recipe, tests and destination before returning the candidate. The executor
   cannot supply its own readback.

Unknown effects, missing usage, expiry or failed checks stop the operation
with `included_worker_reconciliation_required`. Retain the original effect
record and reservations. Do not automatically retry, refund or publish.

## Offline verification

Run `python3 -m unittest discover -s scripts/github/tests -p 'test_pullfrog_standalone_included_worker.py'`
from the repository root. These tests exercise only the host contract.
A live pilot still needs independent evidence from the actual host, worker,
validator and separate publisher.
