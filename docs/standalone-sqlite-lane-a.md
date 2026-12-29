# Lane A: local transactional SQLite journal

Source: scripts/github/pullfrog_standalone_sqlite.py. Python standard library only.
The file and memory adapters exercise local source behavior. These tests
do not qualify a production host, provider, billing arrangement or deployment.

## API

Import SQLiteBackend, Store and ControllerAdapter from
pullfrog_standalone_sqlite (with scripts/github on the Python import path).

- SQLiteBackend(path, repository, pr_number, create=False): one exact PR slot
  per file. create=True exclusively provisions a new 0600 file. Existing files
  cannot be reprovisioned. Opening a missing file, failed provision, absent
  schema, corrupt bytes or inconsistent identity refuses. Parent directories
  must already exist and be trusted. read() returns the latest receipt or None
  for a positively provisioned empty slot. records returns a validated detached
  full history snapshot, never a mutable backend collection.
- Store(backend, trusted_reducers=(), generation=1).transaction(expected_digest,
  transform): identical reducer contract to the existing Store. Only explicitly
  registered exact Python callable identities are accepted. These are trusted,
  synchronous, in-process pure reducers, not a wire protocol or sandbox.
- Both implementations of `ControllerAdapter(backend, generation=1)` expose
  `advance`, `decide`, `bind_publication`, `reconcile`, `route`, `dispatch_action`,
  `reconcile_action` and `complete_ci`. A private proxy ties each reducer to
  its operation and closes on success or exception. The public API accepts
  neither arbitrary transactions nor operation names.
- acknowledge results retain the existing journal_digest/output/changed/ack
  shape. durability is local_sqlite_full, hosted_effect_allowed is always
  False. authorize_hosted_effect always raises hosted_store_unqualified.
- lose_next_ack is a test-only fault switch: the next completed transaction
  commits to the actual file but withholds output and raises
  ambiguous_ack_reconcile_required. It never creates qualification evidence.

## Integrity and mutation design

Each transaction uses a fresh independent connection, BEGIN IMMEDIATE, and
synchronous=FULL. Only SQLite delete or WAL journaling modes are accepted.
Rows contain the original canonical receipt bytes, including complete document,
sequence, previous digest, generation and slot-bound acknowledgement identity.
The slot and latest canonical receipt are stored separately in metadata. Reads
use one snapshot and validate the entire chain, acknowledgements, canonical
encoding, slot identities and retained head before any reducer runs.

Under the database write lock the bridge loads an exact FixtureBackend and
invokes the real existing Store.transaction. It does not copy or weaken the
validation/reducer rules. Only a successful changed result appends one immutable
receipt and updates the retained head in the same SQL transaction. No-op outputs
still require the existing durable receipt and matching fence. Capacity remains
1024 retained records with no expiry, compaction or reset endpoint. Controller
scope is the existing private operation capability, so valid second-attempt
artifact transitions pass the same restrictions as the original adapter.

COMMIT precedes acknowledgement/output release, followed by validated readback.
Commit errors are ambiguous holds. Every other storage/readback exception also
withholds output; callers must treat all such failures as stop/reconcile, never
as permission to retry an effect. Concurrent advancement after commit can cause
readback mismatch and an intentionally conservative ambiguous hold. Restart uses
persisted generation, original request/budget and history, not an inferred fresh
request. The API has no automatic provider/publication retry on ambiguity.

## Restart and v2 action handling

The file journal, memory fixture and SQLite adapter read a detached snapshot
before collecting external evidence. Transactional adapters check the complete
receipt chain, the expected digest and the caller's generation. The controller
checks the current phase, request, head binding and active claim. Collection,
policy reloads, Decision calls, dispatch and readback all run outside database
write transactions. Each subsequent write compares the expected digest again.
A competing cancellation or newer writer invalidates a stale observation.

A Decision reservation precedes any provider call. A successful wait, no-action
or human escalation can release the current claim through the matching route.
A failed or interrupted call cannot free its reservation for another attempt.
Retry and review intents retain the original binding and decision digest.
An authorized cancellation can stop an unstarted intent. Once dispatch has
reserved the effect, only independent readback can confirm it. Reopening an
unknown effect calls `reconcile_action`, which never sends a second POST.
Ambiguous acknowledgements release no output. Expired or revoked operations
stay on hold and cannot use ordinary reconciliation to extend the deadline.

`complete_ci` checks the exact run, event, workflow and attempt retained in the
journal. A successful retry must advance exactly one attempt. Review completion
instead requires a receipt binding the exact dispatch, source, run and review
to the observed evidence. A green CI run cannot stand in for a requested review.
Later attempts keep their full predecessor documents, including old decisions,
plans, intents and receipts. The adapters deny hosted effects throughout.

## Local effect reservations and recovery

`pullfrog_standalone_reservations.SQLiteReservations` implements the Runtime
reservation port and a persistent cancellation signal. Pass the same SQLite
backend, trusted request and controller generation to every operation. Supply
the port as both `reservations` and `cancel`. Existing hosted checkpoint
refusals still apply.

1. Exclusive database provisioning creates the empty reservation ledger with
   the journal. Older databases without the ledger remain readable by the
   journal adapter. Reservation recovery refuses missing or damaged history.
2. Construct the port without `expected_checkpoint` for inspection only.
   `inventory()` reports the phase, acknowledgement, consumed effect IDs,
   cancellation, bounded outcomes and a combined checkpoint. For a positively
   provisioned new file, retain the initial checkpoint independently. Pass a
   trusted checkpoint to a new port before admitting work.
3. Every consumption validates the current journal inside a SQLite write
   transaction and binds the original deadline, attempt, request, evidence or
   plan, and journal acknowledgement. It returns a receipt only after commit
   and readback. Only the issuing process and port can use that receipt.
   Cancellation is one-way. An authorized host can call `cancel()` during an
   active claim. Late Decision accounting remains possible and costs stay
   unknown. No operation deletes a reservation or refunds an attempt.
4. Independently retain the combined checkpoint after each transition. On
   restart compare against that trusted inventory. Never take a checkpoint
   from a recovered file as proof of its own freshness. On divergence,
   uncertain outcome or missing acknowledgement, hold the effect and
   reconcile independently. Reopening cannot revive an old permit.

This local port supplies neither a trusted checkpoint inventory nor a billing
limit, lease service, scheduler or process supervisor. A host must authenticate
cancellation, stop and reap work, enforce spending and retain rollback evidence
outside this file. A cancellation signal alone cannot establish quiescence.

## Tests and evidence

Focused tests use actual temporary files, real Store validation and actual
controller reducers. Coverage includes independent-connection CAS contention,
canonical bytes, reopen, wrong repository/PR, missing/reprovision refusal,
generation takeover, budget/time-origin retention, untrusted reducer denial,
corruption/truncation, reducer rollback, failed SQL head update atomic rollback,
process exit during an uncommitted SQL mutation, process exit after real Store
commit, ambiguous acknowledgement before Decision and after completion, unknown
publication holds, and two complete attempts with retained first-attempt history.
Controller fixtures/providers remain offline test code, not runtime evidence.

Run:

    python3 -m unittest discover -s scripts/github/tests -p test_pullfrog_standalone_store.py -v
    python3 -m unittest discover -s scripts/github/tests -p test_pullfrog_standalone_sqlite.py -v
    python3 -m unittest discover -s scripts/github/tests -p test_pullfrog_standalone_reservations.py -v
    python3 -m unittest discover -s scripts/github/tests -p 'test_pullfrog_standalone*.py'

## Explicit remaining qualification gaps

The existing core Store accepts only exact FixtureBackend and unconditionally
denies hosted effects. This module composes that Store under a real SQLite
transaction rather than monkeypatching it, subclass-spoofing its fixture type,
or minting a hosted-qualified class property. It is not accepted by a hosted
registry and does not authorize any live effect. Parent integration must retain
that refusal until independently qualified storage/effect authority exists.

SQLite FULL and process tests do not prove machine power-loss survival, durable
host volume semantics, backup retention, disaster recovery, replicated storage,
filesystem locking across network mounts, or external anti-rollback. The parent
must establish those on the actual host and trusted storage before qualification.
In particular a coherent whole-database rollback/replacement, or a matching
rollback of both journal and metadata, cannot be detected without an independent
monotonic checkpoint/backup inventory. File/directory access control is part of
the trust boundary; this is not tamper-proof storage against a privileged writer.
Do not restore an old database and resume effects. Hold, compare independent
checkpoints and reconcile external identities/effects first. Local transactions
and redundant head metadata only detect incomplete/truncated local history,
not a coherent adversarial historical snapshot. No backup or hosting mechanism
was fabricated to conceal this limitation.

Provisioning is explicit and leaves failed files for diagnosis. If the file is
missing on restart, do not pass create=True: that would be an operator-authorized
new slot, not recovery evidence. Host provisioning and backup must independently
retain slot existence even across filesystem loss. Hardware/OS synchronization
and directory persistence remain host-qualification requirements.

## Historical lane evidence (2026-11-17, before v2 integration)

- Focused SQLite integration suite: 20 tests passed.
- All standalone suites: 207 tests passed.
- Python compilation and staged whitespace validation passed.
- Tests are source/local file evidence only. No host runtime, billing,
  backup, power-failure, provider or publication qualification is claimed.
- Only this new adapter, its focused test module and this lane report changed.
