"""Private host only. No CLI, workflow credentials, subscription or provider.

A trusted service authenticates every grant, verifies the Actions run and sealed
artifact provenance, provides independent reads and durably consumes an effect.
Only this module holds a publisher installation token. Nothing returns it.
"""
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, dataclass
import http.client
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pullfrog_atomic_merge as protocol
import pullfrog_cloud_remediation as repair
from pullfrog_speculoos_app import _request
from pullfrog_speculoos_attestation import _timestamp

REPO = "fr-meyer/agent-toolkit"
PREFIX = "/repos/" + REPO
OWNER = 26621962
CONTENTS = {"contents": "write"}
PERMISSIONS = (CONTENTS, {**CONTENTS, "metadata": "read"})
EVENT_KINDS = {
    "check_run": "pullfrog_review_completed",
    "workflow_run": "required_evidence_completed",
    "workflow_dispatch": "workflow_dispatch",
}
Git = protocol.GitHubMergeClient  # Only stateless packet and pack helpers.


class Hold(RuntimeError):
    """Reconcile separately. No automatic retry."""


def _require(ok):
    if not ok:
        raise Hold("publisher_unconfirmed")


@dataclass(frozen=True)
class Installation:
    app_id: int
    installation_id: int
    repository_id: int


@dataclass(frozen=True)
class Approval:
    operator_id: int
    installation: Installation
    workflow_id: int
    serving_sha: str
    claim_digest: str
    candidate_digest: str
    plan_digest: str
    expires_at: int


def _positive(value):
    return type(value) is int and value > 0


def _match(value, expected):
    return _positive(value) and value == expected


def _installation(pin, jwt):
    app = _request("GET", "/app", jwt)
    install = _request("GET", PREFIX + "/installation", jwt)
    for row, owner in ((app, app["owner"]), (install, install["account"])):
        _require(_match(owner["id"], OWNER) and owner["login"] == "fr-meyer"
                 and owner["type"] == "User" and row["permissions"] in PERMISSIONS
                 and row["events"] == [])
    _require(_match(app["id"], pin.app_id) and _match(install["app_id"], pin.app_id)
             and _match(install["id"], pin.installation_id)
             and install["suspended_at"] is None and install["repository_selection"] == "selected")


def inspect_registration(pin, *, reader, sign):
    """Read-only registration check. Never mint a token or certify activation."""
    try:
        _require(type(pin) is Installation and all(map(_positive, asdict(pin).values())))
        repo = reader.get(PREFIX)
        _require(_match(repo["id"], pin.repository_id) and repo["full_name"] == REPO
                 and _match(repo["owner"]["id"], OWNER) and repo["default_branch"] == "main")
        _installation(pin, sign())
        return dict(registration_verified=True, publication_authorized=False)
    except Exception:
        raise Hold("publisher_registration_unconfirmed") from None


def _repository(rows, pin):
    _require(type(rows) is list and len(rows) == 1 and rows[0]["full_name"] == REPO
             and _match(rows[0]["id"], pin.repository_id))


def _exchange(token, *, body=None, before_send=None):
    """One fixed GitHub TLS destination. No credential in a subprocess or Git checkout."""
    suffix = "result" if body is not None else "advertisement"
    mime = "application/x-git-receive-pack-" + suffix
    headers = {"Authorization": Git._basic_git_authorization(token),
               "User-Agent": "agent-toolkit-remediation", "Accept": mime}
    path = "/" + REPO + ".git"
    with closing(http.client.HTTPSConnection("github.com", timeout=15)) as connection:
        connection.set_debuglevel(0)
        connection.connect()
        if body is None:
            connection.request("GET", path + "/info/refs?service=git-receive-pack", headers=headers)
        else:
            headers["Content-Type"] = "application/x-git-receive-pack-request"
            before_send()
            connection.request("POST", path + "/git-receive-pack", headers=headers, body=body)
        result = connection.getresponse()
        _require(result.status == 200 and result.getheader("Content-Type") == mime)
        return Git._bounded_protocol_output(result.read(protocol.MAX_GIT_PROTOCOL_BYTES + 1))


def _pack(workspace, claim, candidate, plan):
    """Bind the sole parent, actual patch and path list before requesting any App authority."""
    repair._validate_publish_plan(plan, claim, candidate)
    old, new = plan["source_head_sha"], plan["result_head_sha"]
    _require(repair._git_text(workspace, "rev-list", "--parents", "-1", "HEAD") == f"{new} {old}")
    patch = repair._run_git(workspace, "diff", "--binary", "--full-index", "--no-renames", old, new, "--").stdout
    _require(repair._bytes_digest(patch) == candidate["patch_digest"] and len(patch) == candidate["patch_bytes"])
    names = repair._run_git(workspace, "diff", "--name-only", "--no-renames", "-z", old, new, "--").stdout
    paths = sorted(p.decode("utf-8") for p in names.split(b"\0") if p)
    _require(paths == candidate["changed_paths"])
    identity = claim["identity"]
    destination = repair._guard_identity(identity, claim["destination_policy"])
    target = dict(destination_repository_slug=REPO, destination_ref=identity["head_ref"], destination_sha=old)
    guard = repair.destination_guard.evaluate_guard(dict(
        schema=repair.destination_guard.INPUT_SCHEMA, expected=destination, observed=destination,
        request=dict(target, attempt=claim["attempt_number"], changed_paths=paths), first_attempt=target))
    _require(guard["status"] == "allowed" and guard == plan["destination_guard"] == candidate["destination_guard"])
    return Git._pack_objects(workspace, new, old)


def publish(*, workspace: Path, reader, claim, candidate, plan, approval: Approval,
            sign, current_grant, fresh_receipt, reserve):
    """Trusted host injects every port. Only the original validated plan is eligible.

    reserve(attempt_id, approval_digest) must be an externally fenced, one-use
    durable claim. The trusted receipt collector must refresh checks, review,
    history, policy and all destination paths, including the current claim.
    """
    token = None
    wall, start = time.time(), time.monotonic()

    def now():
        return max(time.time(), wall + time.monotonic() - start)

    def authorized():
        fresh = current_grant()
        _require(type(fresh) is Approval and type(fresh.installation) is Installation
                 and repair._digest(asdict(fresh)) == approval_digest and 0 < approval.expires_at - now() <= 300)

    def active_run():
        repository = reader.get(PREFIX)
        _require(_match(repository["id"], pin.repository_id) and repository["full_name"] == REPO
                 and _match(repository["owner"]["id"], OWNER) and repository["default_branch"] == "main")
        run = reader.get(PREFIX + "/actions/runs/" + claim["run_id"])
        _require(run["path"] == repair.WORKFLOW_PATH and _match(run["id"], int(claim["run_id"]))
                 and _match(run["workflow_id"], approval.workflow_id) and run["head_branch"] == "main"
                 and run["head_sha"] == approval.serving_sha and _match(run["run_attempt"], 1)
                 and _match(run["repository"]["id"], pin.repository_id) and run["status"] == "in_progress"
                 and run.get("conclusion") is None and run["event"] in EVENT_KINDS)
        kind = EVENT_KINDS[run["event"]]
        _require(reader.get(PREFIX + "/git/ref/heads/main")["object"]["sha"] == approval.serving_sha)
        return kind

    def recheck():
        authorized()
        kind = active_run()
        receipt = deepcopy(fresh_receipt())
        _require(receipt["event"]["kind"] == kind
                 and receipt["event"]["delivery_id_digest"] == claim["delivery_id_digest"])
        if kind == "workflow_dispatch":
            _require(claim["delivery_id_digest"] == repair._digest("workflow-dispatch:" + claim["run_id"]))
        repair._require_current_mutation_authority(receipt, identity)
        for check, expected in (("ci", "dogfood / Provider-free PR automation contract"),
                                ("speculoos", "speculoos")):
            row, = receipt["checks"][check]
            _require(row["name"] == expected and row["app_slug"] == "github-actions"
                     and row["head_sha"] == identity["head_sha"] and row["status"] == "success")
        review = receipt["cycle_decision"]["review"]
        _require(receipt["schema"] == repair.coordinator.RECEIPT_SCHEMA and receipt["mode"] == "dry-run"
                 and receipt["status"] == "remediation_ready" and receipt["would_action"] == "start_remediation"
                 and receipt["coordinator_blockers"] == [] and receipt["cycle_decision"]["blockers"] == []
                 and receipt["destination_guard"]["status"] == "allowed"
                 and receipt["identity"]["identity_digest"] == claim["identity_digest"]
                 and receipt["destination_policy"] == claim["destination_policy"]
                 and receipt["cycle_decision"]["cycle"]["claim_key"] == claim["claim_key"]
                 and review["review_id"] == str(claim["review_id"])
                 and all(review[k] == claim[k] for k in ("finding_set_digest", "output_digest", "finding_count")))
        repair.verify_exact_head(reader, claim)
        # The evidence and live PR reads can outlast a cancellation or serving-ref change.
        _require(active_run() == kind)
        authorized()

    try:
        claim, candidate, plan = deepcopy((claim, candidate, plan))
        _require(type(approval) is Approval and type(approval.installation) is Installation)
        pin = approval.installation
        approval_digest = repair._digest(asdict(approval))
        _require(all(map(_positive, (*asdict(pin).values(), approval.workflow_id, approval.expires_at)))
                 and _match(approval.operator_id, OWNER)
                 and repair.SHA_RE.fullmatch(approval.serving_sha)
                 and approval.claim_digest == repair._digest(claim)
                 and approval.candidate_digest == repair._digest(candidate)
                 and approval.plan_digest == repair._digest(plan))
        identity = repair._validate_claim(claim)["identity"]
        _require(identity["repository_slug"] == identity["head_repository_slug"] == REPO
                 and identity["base_ref"] == "dev" and claim["run_attempt"] == 1
                 and claim["destination_policy"]["default_branch"] == "main")
        authorized()
        pack = _pack(workspace, claim, candidate, plan)
        recheck()
        jwt = sign()
        _installation(pin, jwt)
        authorized()
        _require(reserve(claim["attempt_id"], approval_digest) == {
            "attempt_id": claim["attempt_id"], "approval_digest": approval_digest, "state": "consumed"})
        issued = _request("POST", f"/app/installations/{pin.installation_id}/access_tokens", jwt,
                          body={"repository_ids": [pin.repository_id], "permissions": CONTENTS}, guard=authorized)
        token = issued["token"]
        expiry = _timestamp(issued["expires_at"])
        _require(issued["permissions"] in PERMISSIONS and issued["repository_selection"] == "selected"
                 and 0 < expiry - now() <= 3600)
        if "repositories" in issued:
            _repository(issued["repositories"], pin)
        inventory = _request("GET", "/installation/repositories?per_page=2", token)
        _require(_match(inventory["total_count"], 1))
        _repository(inventory["repositories"], pin)
        ref = "refs/heads/" + identity["head_ref"]
        old, new = plan["source_head_sha"], plan["result_head_sha"]
        _require(Git._advertised_ref(_exchange(token), ref)[0] == old)
        body = Git._pkt_line(f"{old} {new} {ref}\0report-status ofs-delta\n".encode("ascii")) + b"0000" + pack

        def final():
            _installation(pin, sign())
            recheck()
            _require(expiry > now())

        result = _exchange(token, body=body, before_send=final)
        _require(protocol._strict_status_packets(result) == [b"unpack ok\n", f"ok {ref}\n".encode("ascii")])
        # Independent observation binds the approved branch and author to the new exact head.
        pr = reader.get(PREFIX + "/pulls/" + str(identity["pr_number"]))
        observed = repair._valid_identity(repair.coordinator._identity_from_pr(
            REPO, pr, "main", claim["destination_policy"]["protected_refs"]))
        _require(pr["state"] == "open" and pr["draft"] is False and observed == dict(identity, head_sha=new))
        return repair.terminal_receipt(claim, "pushed", "exact_head_publish_verified",
                                       result_head_sha=new, publish_plan=plan)
    except Exception:
        raise Hold("publisher_unconfirmed") from None
    finally:
        if token is not None:
            try:
                _request("DELETE", "/installation/token", token)
            except Exception:
                raise Hold("publisher_revocation_unconfirmed") from None
