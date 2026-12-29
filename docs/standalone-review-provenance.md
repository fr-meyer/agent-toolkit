# Review provenance and late observations

## What a review proves

A normalized review binds the PR, its exact head, the reviewed base, the
Pullfrog account and app, and the complete collection of native checks,
reviews, comments and threads. Its `dispatch_causality` remains `unavailable`.
A separate submission on the same commit could produce the same evidence.
The controller keeps the action held until the host independently links the
specific dispatch to a completed run and that review.

## Source and dispatch checks

The host supplies the existing authorized GitHub client and a separate
`review_host` to `Actions`. The default configuration supplies neither an
attestation service nor dispatch authority. The policy pins the repository's
review workflow ID, trusted lightweight tag, commit SHA, dispatch actor ID,
and Pullfrog account and app identities. The controller includes this source
identity in the journaled intent and its effect ID before any dispatch.

1. The collector checks the active workflow ID and path and retrieves the
   workflow bytes at the trusted commit. The decoded file must match the
   complete SHA-256 pin in `pullfrog_standalone_actions.py`. A source change
   requires a separate review before replacing the pin.
2. A namespace query must find a lightweight tag pointing to the approved
   commit and explicitly show no branch with the same short name. An
   incomplete query, annotated tag or ambiguous branch stops dispatch.
3. The host's `verified_controls(source, effect_id, timeout=...)` must
   independently authenticate the effective protections. Its short-lived
   `pullfrog-review-controls.v1` record binds the exact source and effect.
   It must rule out tag changes, tag deletion, same-name branch creation
   and bypasses. The client repeats the check at the HTTP send boundary.
   A missing verifier disables the action. No tag or rule is created.
4. After collection the host's `verified_dispatch(effect_id, timeout=...)`
   retrieves the independently verified `pullfrog-review-dispatch-receipt.v1`.
   It must bind the admitted request, source, effect, run and first attempt,
   and the newer review ID and normalized digest. The collector separately
   reads the run and verifies repository, workflow, event, name, source tag
   and SHA, actor, triggering actor, attempt and successful completion.
   The run executes the trusted workflow commit. The review must concern
   the admitted PR head. A missing link leaves the effect held.

These host methods require a trusted implementation outside PR code. Neither
an echoed dictionary nor a checksum authenticates host evidence. Offline
tests use local fixtures and do not qualify the hosting service. Existing
unattributed effects remain on hold.

## Observation after expiry or revocation

`pullfrog_standalone_effect_guard.observe_late_action` accepts a snapshot
of one held `action_started` journal, its expected digest, the exact effect
ID, a separate GET-only reader, a trusted grant loader and the current time.
The ordinary execution deadline and write checks remain in force.

The host authenticates an independent `pullfrog-late-observation-grant.v1`
with `scope=observation_only`, authority ID, journal digest, effect ID, reason,
validity interval of at most 30 seconds, run ID, optional review ID and exact
ordered target paths. It must establish either expiry of the original deadline
or withdrawal of write authority. The reader receives only the exact run path
and, for a review, the exact PR review path. The grant must remain identical
before transmission, after each GET and at completion.

The report records the observed IDs and digests, the original deadline and the
continuing hold. It excludes task text, review text and raw service responses.
It cannot substitute for a dispatch receipt, mutate the journal, clear a
reservation, issue a retry or authorize any write. The host must separately
qualify a real observation route before use.

## Offline verification

Run from the repository root using Python 3.11 or later.

```sh
python3 -m unittest discover -s scripts/github/tests -p 'test_pullfrog_standalone_actions.py'
python3 -m unittest discover -s scripts/github/tests -p 'test_pullfrog_standalone_late_observation.py'
python3 -m unittest discover -s scripts/github/tests -p 'test_pullfrog_standalone_collector.py'
python3 -m unittest discover -s scripts/github/tests -p 'test_pullfrog_standalone_review.py'
```
