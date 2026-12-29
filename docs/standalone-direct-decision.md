# Direct Decision adapter

`scripts/github/pullfrog_standalone_openai.py` implements the optional
`provider` callable for v2 routing. Importing the module performs no provider
or credential lookup. A host must explicitly supply the provider to
`ControllerAdapter.route`. The diagnostic workflow does not enable this route.

## Host contract

Use Python 3.11 or later and a host-managed HTTPX dependency. The adapter uses
a synchronous entry point and owns its asyncio loop. Invoke it outside a running
event loop. The isolated regression suite has no HTTPX or network dependency.

Construct one `OpenAIDecisions` instance per admitted operation. All arguments
are keyword-only.

| Argument | Required host input |
| --- | --- |
| `expected_payload_digest` | Independent `contract.digest` pin of the exact v2 input including the original request, current head, evidence and ordered eligible actions |
| `deadline_monotonic` | Absolute deadline in this process's monotonic clock domain, bounded by the original operation |
| `cancel` | Host-owned cancellation signal with `is_set()` |
| `host_identity` | Host identifier verified independently of repository text |
| `pre_post` | Trusted admission callback described below |
| `api_key` | Host-managed provider credential, never an event field or workflow input |

The host checks destination and disclosure authority before supplying any
context. The adapter validates the payload against v2 routing rules and
prepares a single fixed-endpoint request. Its receipt binds the payload hash,
wire hash, endpoint, model, host and deadlines. The admission callback receives
a separate copy with request binding, request budget and byte limits.

Before returning exactly `True`, the host must verify the current actor,
source and task, live policy, destination, provider entitlement and price,
remaining time and cancellation. It must exclusively consume the applicable
reservation and durably acknowledge intent in the existing ledger. A callback
must have its own bounded execution time. The adapter cannot enforce a spending
limit on behalf of the host. Missing authority or unconfirmed admission must
stop dispatch. Never retry, refund or assume the reservation was released
because an acknowledgement was lost.

The adapter checks wall-clock expiry and monotonic limits again after
admission and while reading the response. It returns a recommendation only
after transport cleanup and a final cancellation and deadline check. A refusal,
timeout, invalid response or cancellation never selects an action. A successful
choice must be offered, have maximal probability and belong to a normalized
distribution. Confidence is checked separately. The controller retains
responsibility for any subsequent effect.

## Reconciliation and testing

The instance is single-use even after failure. Once `post_started` is true,
the operation remains reserved with unknown cost, including on cancellation or
an HTTP error. Recorded token usage cannot establish an invoice. Keep
`provider.receipt` private. It may contain response bytes, usage and host
information. Persist only approved evidence in controlled storage, and never
include raw receipts or credentials in CI artifacts, reviews or public logs.

Run the offline regression suite from the repository root.

```sh
python3 -m unittest discover -s scripts/github/tests -p 'test_pullfrog_standalone_openai.py'
```

These tests cover request identity, admission order, cancellation, expiry,
response validation and single-use semantics. They provide no proof of live
entitlement, billing enforcement, provider acceptance or hosted deployment.
