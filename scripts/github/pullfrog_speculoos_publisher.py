"""Trusted-host, one-shot publisher for a signed Speculoos shadow check.

No credential discovery, workflow trigger, PR mutation, or merge surface.
Trusted ports own authentication, bounded I/O and the operator authorization.
"""
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
import math
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Callable, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pullfrog_speculoos_attestation as evidence  # noqa: E402

PREFIX = "/repos/" + evidence.REPO


@dataclass(frozen=True)
class Approval:
    """Independent, short-lived operator pins. Never derive these from the ZIP."""
    operator_id: int
    app_id: int
    installation_id: int
    repository_id: int
    pr_number: int
    head_sha: str
    base_sha: str
    source_sha: str
    run_id: int
    run_attempt: int
    artifact_id: int
    expires_at: float


class ChecksWriter(Protocol):
    """Single installation transport. The POST must never follow redirects or retry."""
    def installation_context(self) -> dict: ...
    def create_check_run(self, path: str, payload: dict, *, context: dict,
                         before_send: Callable[[Callable[[], object]], None]) -> dict: ...


def _require(valid, code):
    if not valid:
        raise evidence.EvidenceError(code)


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _future(value, now):
    return type(value) in (int, float) and math.isfinite(value) and value > now


def _database(path):
    _require(path.is_absolute() and path.is_file() and path.resolve(strict=True) == path
             and path.stat().st_nlink == 1,
             "publisher_ledger_unavailable")
    return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)


def initialize_ledger(path: Path) -> None:
    """One-time provisioning on the trusted host. Never reset an existing ledger."""
    _require(path.is_absolute() and path.parent.resolve(strict=True) == path.parent,
             "invalid_ledger_path")
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(_database(path)) as db, db:
        db.execute("""CREATE TABLE attempts (
            repository INTEGER, app INTEGER, head TEXT, binding TEXT NOT NULL,
            PRIMARY KEY(repository, app, head))""")


def _claim(path, pin, digest):
    # Commit before any possible POST. Competing processes and restarts may
    # reconcile but never retry, even if the process died before sending.
    key = (pin.repository_id, pin.app_id, pin.head_sha)
    with closing(_database(path)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        result = db.execute("INSERT INTO attempts VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                            (*key, digest))
        row = db.execute("SELECT binding FROM attempts WHERE repository=? AND app=? AND head=?",
                         key).fetchone()
        _require(row == (digest,), "head_already_bound")
        return result.rowcount == 1


class _Reader:
    def __init__(self, reader, pin):
        self.reader = reader
        self.checks_path = f"{PREFIX}/commits/{pin.head_sha}/check-runs?per_page=100"
        self.pin = pin

    def _repository(self, repo):
        _require(_positive(repo["id"]) and repo["id"] == self.pin.repository_id
                 and repo["full_name"] == evidence.REPO, "repository_identity_changed")
        return dict(id=repo["id"], full_name=repo["full_name"])

    def get(self, path):
        if path == f"{PREFIX}/actions/runs/{self.pin.run_id}":
            run = deepcopy(self.reader.get(path))
            run["repository"] = self._repository(run["repository"])
            if "head_repository" in run:
                run["head_repository"] = self._repository(run["head_repository"])
            return run
        if path == f"{PREFIX}/pulls/{self.pin.pr_number}":
            # GitHub embeds mutable repository statistics on both sides. Only
            # compare the live revision and identity, including during readback.
            pull = self.reader.get(path)
            revision = {key: pull[key] for key in ("number", "state")}
            for name in ("head", "base"):
                side = pull[name]
                revision[name] = dict(ref=side["ref"], sha=side["sha"],
                                      repo=self._repository(side["repo"]))
            return revision
        if path == self.checks_path:
            # The API's default 'latest' filter can hide duplicate runs.
            path += f"&filter=all&check_name={evidence.CHECK_NAME}"
            result = deepcopy(self.reader.get(path))
            rows = result.get("check_runs") if isinstance(result, dict) else None
            _require(isinstance(rows, list) and type(result.get("total_count")) is int
                     and result["total_count"] == len(rows) <= 1, "check_inventory_ambiguous")
            for row in rows:
                _require(isinstance(row, dict) and row.get("name") == evidence.CHECK_NAME
                         and row.get("head_sha") == self.pin.head_sha
                         and isinstance(row.get("app"), dict) and _positive(row["app"].get("id"))
                         and row["app"]["id"] == self.pin.app_id, "untrusted_head_check")
            return result
        return deepcopy(self.reader.get(path))


def _snapshot(client, pin):
    run = client.get(f"{PREFIX}/actions/runs/{pin.run_id}")
    artifact = client.get(f"{PREFIX}/actions/artifacts/{pin.artifact_id}")
    repo = client.get(PREFIX)
    _require(repo.get("full_name") == evidence.REPO and _positive(repo.get("id"))
             and repo["id"] == pin.repository_id and repo.get("default_branch") == "main",
             "repository_identity_changed")
    for branch, sha in (("main", pin.source_sha), ("dev", pin.base_sha)):
        ref = client.get(f"{PREFIX}/git/ref/heads/{branch}")
        _require(ref.get("ref") == f"refs/heads/{branch}" and ref["object"].get("type") == "commit"
                 and ref["object"].get("sha") == sha, "live_ref_changed")
    pr = client.get(f"{PREFIX}/pulls/{pin.pr_number}")
    _require(run.get("id") == pin.run_id and run.get("run_attempt") == pin.run_attempt
             and artifact.get("id") == pin.artifact_id and pr.get("number") == pin.pr_number
             and pr["head"]["sha"] == pin.head_sha and pr["base"]["sha"] == pin.base_sha,
             "approved_revision_changed")
    return dict(run=run, artifact=artifact, pr=pr, repository_id=pin.repository_id,
                expected_source_sha=pin.source_sha)


def _authority(writer, pin, now):
    context = deepcopy(writer.installation_context())
    _require(isinstance(context, dict) and set(context) == {
        "app_id", "installation_id", "operator_id", "active", "repository_ids",
        "permissions", "expires_at"}, "invalid_installation_context")
    for name in ("app_id", "installation_id", "operator_id"):
        _require(_positive(context.get(name)) and context[name] == getattr(pin, name),
                 "publisher_identity_changed")
    _require(context.get("active") is True and context.get("repository_ids") == [pin.repository_id]
             and _positive(context["repository_ids"][0])
             and context.get("permissions") in ({"checks": "write"},
                                                {"checks": "write", "metadata": "read"})
             and _future(context.get("expires_at"), now()) and _future(pin.expires_at, now()),
             "publisher_authority_unavailable")
    return context


def publish_check(reader, download, writer: ChecksWriter, *, approval: Approval, ledger: Path) -> dict:
    """Create at most once. Only independent signed readback can return success."""
    try:
        _require(type(approval) is Approval, "invalid_publication_approval")
        return _publish(_Reader(reader, approval), download, writer, approval, ledger)
    except evidence.EvidenceError:
        raise
    except Exception:
        # No raw transport bodies, token-bearing redirects or filesystem diagnostics.
        raise evidence.EvidenceError("publisher_unavailable") from None


def _publish(client, download, writer, pin, ledger):
    start, wall = time.monotonic(), time.time()

    def now():
        return max(time.time(), wall + max(0.0, time.monotonic() - start))

    _require(all(_positive(value) for value in (pin.operator_id, pin.app_id, pin.installation_id,
                 pin.repository_id, pin.pr_number, pin.run_id, pin.run_attempt, pin.artifact_id))
             and all(isinstance(value, str) and evidence.SHA.fullmatch(value)
                     for value in (pin.head_sha, pin.base_sha, pin.source_sha))
             and _future(pin.expires_at, now()), "invalid_publication_approval")
    _authority(writer, pin, now)
    snapshot = _snapshot(client, pin)
    raw = download(pin.artifact_id)
    _require(type(raw) is bytes and len(raw) <= evidence.MAX_ARCHIVE, "artifact_download_invalid")
    source = evidence.verify_source_bundle(raw, **snapshot, now=now())
    existing = client.get(client.checks_path)["check_runs"]
    check_id = None
    if existing:
        check_id = evidence._verify_head_check(source, existing[0], pin.app_id)["check_run_id"]
    claimed = _claim(ledger, pin, source["binding_digest"])
    delivery = "existing" if existing else "reconciled"
    if claimed and not existing:
        # Build the payload locally and reverify the signed bytes in this process.
        intent = evidence.prepare_head_check_intent(raw, **snapshot, now=now())
        existing = client.get(client.checks_path)["check_runs"]
        if existing:
            check_id = evidence._verify_head_check(source, existing[0], pin.app_id)["check_run_id"]
        else:
            latest = _snapshot(client, pin)
            _require(latest == snapshot, "evidence_changed_before_publication")
            context = _authority(writer, pin, now)

            def before_send(assert_current_grant):
                # The installation refresh and TLS handshake can both block.
                # Recheck live facts here, then expiry after the last grant read.
                _require(not client.get(client.checks_path)["check_runs"], "check_already_present")
                current = _snapshot(client, pin)
                _require(current == snapshot, "evidence_changed_before_publication")
                assert_current_grant()
                fresh, _ = evidence._source_bundle_parts(raw, **current, now=now())
                _require(fresh == source and _future(context["expires_at"], now())
                         and _future(pin.expires_at, now()), "publication_window_closed")

            try:
                created = writer.create_check_run(PREFIX + "/check-runs", intent, context=context,
                                                  before_send=before_send)
            except Exception:
                # Ambiguous transport outcome. The committed claim remains spent.
                pass
            else:
                check_id = evidence._verify_head_check(source, created, pin.app_id)["check_run_id"]
                delivery = "created"

    receipt = evidence.collect_verified(
        client, download, pr_number=pin.pr_number, run_id=pin.run_id,
        artifact_id=pin.artifact_id, repository_id=pin.repository_id,
        trusted_app_id=pin.app_id, expected_source_sha=pin.source_sha, now=now())
    context = _authority(writer, pin, now)
    final_checks = client.get(client.checks_path)["check_runs"]
    _require(len(final_checks) == 1, "published_check_missing")
    latest = _snapshot(client, pin)
    _require(latest == snapshot, "evidence_changed_after_publication")
    fresh, _ = evidence._source_bundle_parts(raw, **latest, now=now())
    _require(receipt == evidence._verify_head_check(fresh, final_checks[0], pin.app_id)
             and (check_id is None or check_id == receipt["check_run_id"])
             and _future(context["expires_at"], now())
             and _future(pin.expires_at, now()), "publication_readback_changed")
    return {**receipt, "app_id": pin.app_id, "installation_id": pin.installation_id,
            "delivery": delivery, "merge_allowed": False}
