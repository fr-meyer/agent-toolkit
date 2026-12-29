# Local remediation reservations

`scripts/github/pullfrog_remediation_reservations.py` supplies the
[remediation publisher](pullfrog-remediation-publisher.md) with a one-use
`reserve` callback. It has no GitHub client, credential source, workflow
trigger or recovery permission. Its offline tests establish local behavior.
Hosted operation still requires independent custody, authenticated approval,
rollback protection and an end-to-end qualification.

## Provisioning and custody

Use one persistent local SQLite ledger per publisher across all attempts and
workers. Keep it outside every checkout in a private directory owned by the
service, with an absolute canonical path, no links and no group or other
access. The directory should use mode `0700` and the file `0600`. Use a local
filesystem with reliable locking and sync. The adapter checks the full ledger
and stops at 10,000 reservations. Plan a reviewed migration before capacity.

For first provisioning only, call `initialize(path)` and independently store
the returned empty checkpoint exactly once. A trusted authority outside the
ledger's rollback domain must supply two bounded, authenticated operations.

- `current()` returns the independently retained checkpoint for this ledger.
- `advance(prior, following)` atomically compares the stored value with
  `prior`, durably replaces it with `following` and returns exactly `True`
  only for the successful update. Reject stale writers and ambiguous outcomes.

Never bootstrap a checkpoint from a restored file. A second file on the same
machine, as used by the offline tests, cannot provide independent custody.

## Publisher integration

Create one `Reservation` per invocation on one thread. Compute the binding
from the independently approved objects. Keep the publisher's full live
evidence collection and grant checks in place.

```python
from dataclasses import asdict
import pullfrog_cloud_remediation as repair
import pullfrog_remediation_reservations as reservations
import pullfrog_remediation_publisher as publisher

attempt = claim["attempt_id"]
binding = repair._digest(asdict(approval))
with reservations.Reservation(path, current=current, advance=advance) as hold:
    def fresh_receipt():
        receipt = collect_current_evidence()
        hold.check(attempt, binding)
        return receipt

    result = publisher.publish(
        workspace=workspace, reader=reader, claim=claim, candidate=candidate,
        plan=plan, approval=approval, sign=sign, current_grant=current_grant,
        fresh_receipt=fresh_receipt, reserve=hold.reserve)
```

The initial check requires an unused attempt. The publisher consumes the
attempt before requesting an installation token. SQLite commits first.
The adapter then advances the external checkpoint and verifies both stores.
Only this invocation can pass the second check with its own reservation.
An approval renewal cannot reopen an attempt.

## Recovery

A crash between commits, a lost response or a checkpoint disagreement stops
publication. Retain both histories. Use `inspect(path, attempt)` for local
observation only. Independently confirm the reservation, original grant,
remote commit, PR and credential revocation. A missing local row grants no
retry. Never reset the ledger, reissue an acknowledgement or replay the
push during recovery. Escalate disagreements to the custody service operator.

Run `python3 -IB scripts/github/tests/test_pullfrog_remediation_reservations.py -v`
for the isolated SQLite and local Git tests.
