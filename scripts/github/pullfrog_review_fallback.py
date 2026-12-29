#!/usr/bin/env python3
"""Bounded Pullfrog review-model fallback controller.

The controller recognizes one exact OpenAI cybersecurity-policy refusal from a
trusted Pullfrog primary review run, proves that no complete exact-head verdict
exists, and authorizes at most one Astra fallback for the unchanged PR head and
base. Raw provider and review text never reaches its sanitized receipts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import pullfrog_review_contract as review_contract  # noqa: E402

SNAPSHOT_SCHEMA = "pullfrog-review-fallback-snapshot.v2"
RECEIPT_SCHEMA = "pullfrog-review-fallback-receipt.v2"
RESULT_SCHEMA = "pullfrog-review-fallback-result.v1"
RESULT_RECEIPT_SCHEMA = "pullfrog-review-fallback-result-receipt.v2"
REREVIEW_RESULT_SCHEMA = "pullfrog-exact-head-rereview-result.v1"
REREVIEW_RECEIPT_SCHEMA = "pullfrog-exact-head-rereview-receipt.v2"
PRIMARY_RESULT_SCHEMA = "pullfrog-primary-review-result.v1"
REVIEW_DRAFT_SCHEMA = "pullfrog-review-draft.v2"
REREVIEW_RECONCILIATION_SCHEMA = "pullfrog-rereview-thread-reconciliation.v2"
CONTROLLER_HANDOFF_SCHEMA = "pullfrog-controller-handoff.v2"
TOKEN_LEASE_SCHEMA = "pullfrog-review-fallback-token-lease.v1"
TOKEN_REVOCATION_SCHEMA = "pullfrog-review-fallback-token-revocation.v1"
PRIMARY_MODEL = "openai/gpt-sol"
PRIMARY_RESOLVED_MODEL = "gpt-6.1-sol"
FALLBACK_MODEL = "openai/gpt-astra"
FALLBACK_RESOLVED_MODEL = "gpt-6-astra"
EFFORT = "xhigh"
PULLFROG_APP = review_contract.PULLFROG_APP
PULLFROG_LOGIN = review_contract.PULLFROG_LOGIN
PRIMARY_CHECK_NAME = review_contract.PULLFROG_CHECK
PRIMARY_WORKFLOW_PATH = ".github/workflows/pullfrog.yml"
FALLBACK_WORKFLOW_PATH = ".github/workflows/pullfrog-review-fallback.yml"
CONTROLLER_WORKFLOW_FILE = "pullfrog-cloud-remediation-loop.yml"
GATE_CHECK_NAME = review_contract.GATE_NAME
GATE_APP = review_contract.GATE_APP
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_OUTCOME_BYTES = 4096
MAX_PAGES = 5
MAX_ITEMS = 500
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REPOSITORY_SLUG_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}[A-Za-z0-9])?/[A-Za-z0-9._-]{1,100}$"
)
INSTALLATION_TOKEN_RE = re.compile(r"^[A-Za-z0-9_]{20,512}$")
RUN_ID_RE = re.compile(r"/actions/runs/(?P<run_id>[1-9][0-9]*)(?:/|$)")
REVIEW_MARKER = review_contract.REVIEW_MARKER
PULLFROG_TOKEN_ENDPOINT = "https://pullfrog.com/api/github/installation-token"
PULLFROG_OIDC_AUDIENCE = "pullfrog-api"
REVIEW_TOKEN_PERMISSIONS = {
    "contents": "read",
    "pull_requests": "write",
}
REVIEW_DRAFT_SEVERITIES = {"blocker", "high", "medium", "low"}
REVIEW_DRAFT_MAX_FINDINGS = 50
REVIEW_DRAFT_MAX_SUMMARY_CHARS = 12_000
REVIEW_DRAFT_MAX_BODY_CHARS = 4_000
REVIEW_DRAFT_DIGEST_MARKER = "PULLFROG_REVIEW_DRAFT_DIGEST"
REVIEW_MARKDOWN_SPECIALS = frozenset("\\`*_{}[]<>()#+-.!|>~")

RESOLVE_REVIEW_THREAD_MUTATION = """
mutation ResolvePullfrogReviewThread($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) {
    thread { id isResolved }
  }
}
"""

# Keep this narrow. Any wording change is a fail-closed policy update, not a
# fuzzy retry. The two entries differ only in the apostrophe GitHub may render.
CYBER_REFUSAL_MESSAGES = {
    "action failed: provider error: This content was flagged for possible cybersecurity risk. If this seems wrong, try rephrasing your request. If you’re doing authorized security work that requires more cyber permissive safeguards, apply for Daybreak access via https://platform.openai.com/settings/organization/status-and-access before retrying.",
    "action failed: provider error: This content was flagged for possible cybersecurity risk. If this seems wrong, try rephrasing your request. If you're doing authorized security work that requires more cyber permissive safeguards, apply for Daybreak access via https://platform.openai.com/settings/organization/status-and-access before retrying.",
}


class FallbackError(Exception):
    """Sanitized stable error code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _integer(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _load_bytes(path: Path, max_bytes: int, error_code: str) -> bytes:
    try:
        if path.stat().st_size > max_bytes:
            raise FallbackError(error_code)
        raw = path.read_bytes()
    except OSError as exc:
        raise FallbackError(error_code) from exc
    if len(raw) > max_bytes:
        raise FallbackError(error_code)
    return raw


def _load_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(
            _load_bytes(path, MAX_RESPONSE_BYTES, "invalid_json_file").decode("utf-8")
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FallbackError("invalid_json_file") from exc
    if not isinstance(value, dict):
        raise FallbackError("invalid_json_root")
    return value


def _load_outcome(path: Path) -> str:
    try:
        return _load_bytes(path, MAX_OUTCOME_BYTES, "invalid_outcome_file").decode(
            "utf-8"
        ).strip()
    except UnicodeDecodeError as exc:
        raise FallbackError("invalid_outcome_file") from exc


def _write_object(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _bounded_json_response(
    request: urllib.request.Request,
    error_code: str,
) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
        raise FallbackError(error_code) from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise FallbackError(error_code)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FallbackError(error_code) from exc
    if not isinstance(value, dict):
        raise FallbackError(error_code)
    return value


def mint_review_token(
    oidc_request_url: str,
    oidc_request_token: str,
    repository_slug: str,
) -> tuple[str, dict[str, Any]]:
    """Mint one Pullfrog App token limited to review publication authority."""

    if not REPOSITORY_SLUG_RE.fullmatch(repository_slug):
        raise FallbackError("invalid_token_repository")
    if not oidc_request_url or not oidc_request_token:
        raise FallbackError("missing_oidc_credentials")
    try:
        parsed = urllib.parse.urlsplit(oidc_request_url)
    except ValueError as exc:
        raise FallbackError("invalid_oidc_request_url") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        raise FallbackError("invalid_oidc_request_url")
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query = [(key, value) for key, value in query if key != "audience"]
    query.append(("audience", PULLFROG_OIDC_AUDIENCE))
    audience_url = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(query), parsed.fragment)
    )
    oidc_request = urllib.request.Request(
        audience_url,
        method="GET",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {oidc_request_token}",
            "User-Agent": "agent-toolkit-pullfrog-review-fallback",
        },
    )
    oidc_response = _bounded_json_response(oidc_request, "oidc_token_request_failed")
    oidc_token = _text(oidc_response.get("value"))
    if not oidc_token or len(oidc_token) > 16_384 or any(character.isspace() for character in oidc_token):
        raise FallbackError("invalid_oidc_token")

    repository_name = repository_slug.split("/", 1)[1]
    endpoint = PULLFROG_TOKEN_ENDPOINT + "?" + urllib.parse.urlencode({"repos": repository_name})
    payload = json.dumps(
        {"permissions": REVIEW_TOKEN_PERMISSIONS},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    token_request = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {oidc_token}",
            "Content-Type": "application/json",
            "User-Agent": "agent-toolkit-pullfrog-review-fallback",
        },
    )
    token_response = _bounded_json_response(token_request, "review_token_request_failed")
    credential = _text(token_response.get("token"))
    expires_at = _text(token_response.get("expires_at"))
    if not INSTALLATION_TOKEN_RE.fullmatch(credential) or not expires_at:
        raise FallbackError("invalid_review_token_response")
    return credential, {
        "schema": TOKEN_LEASE_SCHEMA,
        "status": "active",
        "repository": repository_slug,
        "permissions": REVIEW_TOKEN_PERMISSIONS,
        "expires_at": expires_at,
        "actor": PULLFROG_LOGIN,
        "raw_token_included": False,
    }


def _append_secret_output(path: Path, credential: str, expires_at: str) -> None:
    if not INSTALLATION_TOKEN_RE.fullmatch(credential):
        raise FallbackError("invalid_review_token_output")
    print(f"::add-mask::{credential}")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"credential={credential}\n")
        handle.write(f"expires_at={expires_at}\n")


def revoke_review_token(api_url: str, credential: str, repository_slug: str) -> dict[str, Any]:
    if not api_url.startswith("https://") or not REPOSITORY_SLUG_RE.fullmatch(repository_slug):
        raise FallbackError("invalid_token_revocation_configuration")
    if not INSTALLATION_TOKEN_RE.fullmatch(credential):
        raise FallbackError("invalid_review_token")
    request = urllib.request.Request(
        api_url.rstrip("/") + "/installation/token",
        method="DELETE",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {credential}",
            "User-Agent": "agent-toolkit-pullfrog-review-fallback",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status not in {200, 204}:
                raise FallbackError("review_token_revocation_failed")
            response.read(MAX_RESPONSE_BYTES + 1)
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
        raise FallbackError("review_token_revocation_failed") from exc
    return {
        "schema": TOKEN_REVOCATION_SCHEMA,
        "status": "revoked",
        "repository": repository_slug,
        "raw_token_included": False,
    }


def _identity(repository_slug: str, pr: dict[str, Any]) -> dict[str, Any]:
    try:
        canonical = review_contract.identity_from_pull_request(repository_slug, pr)
    except review_contract.trusted_author_policy.TrustedAuthorPolicyError as exc:
        raise FallbackError(exc.code) from exc
    return {
        **canonical,
        "state": _text(pr.get("state")),
        "draft": pr.get("draft"),
        "identity_digest": review_contract.identity_digest(canonical),
    }


def _identity_digest_or_empty(identity: Any) -> str:
    try:
        return review_contract.identity_digest(identity)
    except review_contract.ReviewContractError:
        return ""


def _event_pr(check_run: dict[str, Any]) -> dict[str, Any]:
    prs = [_mapping(item) for item in _list(check_run.get("pull_requests"))]
    if len(prs) != 1:
        raise FallbackError("primary_check_pr_cardinality")
    return prs[0]


def _gate_external_id(
    identity: dict[str, Any],
    evidence_profile: str,
    evidence_digest: str,
) -> str:
    return review_contract.gate_external_id(
        identity,
        evidence_profile,
        evidence_digest,
    )


def _valid_complete_review(review: dict[str, Any], head_sha: str) -> bool:
    return review_contract.valid_complete_review(review, head_sha)


def _selected_complete_review(reviews: list[Any], head_sha: str) -> dict[str, Any]:
    return review_contract.select_complete_review(reviews, head_sha)


def _selected_gate(check_runs: list[Any], external_id: str, head_sha: str) -> dict[str, Any]:
    eligible: list[dict[str, Any]] = []
    for raw in check_runs:
        item = _mapping(raw)
        if (
            _text(item.get("name")) == GATE_CHECK_NAME
            and _text(_mapping(item.get("app")).get("slug")) == GATE_APP
            and _text(item.get("head_sha")) == head_sha
            and _text(item.get("external_id")) == external_id
            and (_integer(item.get("id")) or 0) > 0
        ):
            eligible.append(item)
    return max(eligible, key=lambda item: _integer(item.get("id")) or 0) if eligible else {}


def _identity_gates(
    check_runs: list[Any],
    identity: dict[str, Any],
) -> list[dict[str, Any]]:
    try:
        prefix = review_contract.gate_identity_prefix(identity)
    except review_contract.ReviewContractError:
        return []
    return [
        item
        for item in (_mapping(raw) for raw in check_runs)
        if _text(item.get("name")) == GATE_CHECK_NAME
        and _text(_mapping(item.get("app")).get("slug")) == GATE_APP
        and _text(item.get("head_sha")) == identity.get("head_sha")
        and _text(item.get("external_id")).startswith(prefix)
        and (_integer(item.get("id")) or 0) > 0
    ]


def _selected_fallback_attempt_gate(
    check_runs: list[Any],
    identity: dict[str, Any],
) -> dict[str, Any]:
    eligible = [
        item
        for item in _identity_gates(check_runs, identity)
        if not (
            _text(item.get("status")) == "completed"
            and _text(item.get("conclusion")) == "action_required"
        )
    ]
    return max(eligible, key=lambda item: _integer(item.get("id")) or 0) if eligible else {}


def _refusal_evidence(jobs: list[Any], annotations: list[Any]) -> tuple[bool, dict[str, Any], list[str]]:
    blockers: list[str] = []
    pullfrog_jobs = [item for item in (_mapping(raw) for raw in jobs) if _text(item.get("name")) == "pullfrog"]
    if len(pullfrog_jobs) != 1:
        return False, {}, ["primary_job_cardinality"]
    job = pullfrog_jobs[0]
    if _text(job.get("status")) != "completed" or _text(job.get("conclusion")) != "failure":
        blockers.append("primary_job_not_failed")
    steps = [_mapping(item) for item in _list(job.get("steps"))]
    action_steps = [item for item in steps if _text(item.get("name")) == "Run review-only agent"]
    if len(action_steps) != 1 or _text(action_steps[0].get("conclusion")) != "failure":
        blockers.append("primary_action_step_not_failed")
    failed_steps = [item for item in steps if _text(item.get("conclusion")) == "failure"]
    if len(failed_steps) != 1 or not action_steps or failed_steps[0] is not action_steps[0]:
        blockers.append("additional_primary_failed_step")
    job_id = _integer(job.get("id"))
    job_annotations = [
        _mapping(raw)
        for raw in annotations
        if _integer(_mapping(raw).get("job_id")) == job_id
    ]
    failures = [item for item in job_annotations if _text(item.get("annotation_level")) == "failure"]
    matched = [
        item
        for item in failures
        if _text(item.get("message")) in CYBER_REFUSAL_MESSAGES
    ]
    if len(matched) != 1:
        blockers.append("cyber_refusal_signature_mismatch")
    if len(failures) != 1:
        blockers.append("additional_primary_failure_annotation")
    evidence = {
        "job_id": job_id,
        "job_conclusion": _text(job.get("conclusion")),
        "failure_annotation_count": len(failures),
        "matched_refusal_count": len(matched),
        "refusal_digest": _digest(_text(matched[0].get("message"))) if matched else "",
    }
    return not blockers, evidence, blockers


def evaluate_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    blockers: list[str] = []
    if snapshot.get("schema") != SNAPSHOT_SCHEMA:
        raise FallbackError("invalid_snapshot_schema")

    repository_slug = _text(snapshot.get("repository_slug"))
    repository = _mapping(snapshot.get("repository"))
    check_run = _mapping(snapshot.get("primary_check"))
    workflow_run = _mapping(snapshot.get("primary_workflow_run"))
    expected = _mapping(snapshot.get("expected_identity"))
    observed = _identity(repository_slug, _mapping(snapshot.get("observed_pull_request")))
    head_sha = _text(observed.get("head_sha"))
    base_sha = _text(observed.get("base_sha"))
    pr_number = _integer(observed.get("pr_number"))

    if not repository_slug or _text(repository.get("full_name")) != repository_slug:
        blockers.append("repository_identity_mismatch")
    if not pr_number or not SHA_RE.fullmatch(head_sha) or not SHA_RE.fullmatch(base_sha):
        blockers.append("invalid_live_pr_identity")
    if expected != observed:
        blockers.append("pull_request_identity_drift")
    if _text(observed.get("state")) != "open":
        blockers.append("pull_request_not_open")
    if observed.get("draft") is not False:
        blockers.append("pull_request_is_draft")
    if _text(observed.get("head_repository_slug")) != repository_slug:
        blockers.append("fork_head_forbidden")
    if _text(observed.get("base_repository_slug")) != repository_slug:
        blockers.append("base_repository_mismatch")

    if _text(check_run.get("name")) != PRIMARY_CHECK_NAME:
        blockers.append("wrong_primary_check_name")
    if _text(_mapping(check_run.get("app")).get("slug")) != PULLFROG_APP:
        blockers.append("wrong_primary_check_app")
    if _text(check_run.get("head_sha")) != head_sha:
        blockers.append("primary_check_head_mismatch")
    if _text(check_run.get("status")) != "completed":
        blockers.append("primary_check_not_completed")
    source_workflow_path = _text(workflow_run.get("path"))
    fallback_source_run = source_workflow_path == FALLBACK_WORKFLOW_PATH
    if not fallback_source_run:
        if source_workflow_path != PRIMARY_WORKFLOW_PATH:
            blockers.append("wrong_primary_workflow_path")
        if _text(workflow_run.get("event")) != "workflow_dispatch":
            blockers.append("wrong_primary_workflow_event")
        if _text(_mapping(workflow_run.get("actor")).get("login")) != PULLFROG_LOGIN:
            blockers.append("wrong_primary_workflow_actor")

    reviews = _list(snapshot.get("reviews"))
    complete_review = _selected_complete_review(reviews, head_sha)
    contract_receipt = review_contract.evaluate_contract(
        {
            "schema": review_contract.SNAPSHOT_SCHEMA,
            "expected_identity": expected,
            "observed_identity": observed,
            "reviews": reviews,
            "review_comments": _list(snapshot.get("review_comments")),
            "review_threads": _list(snapshot.get("review_threads")),
            "check_runs": _list(snapshot.get("check_runs")),
        }
    )
    partial_review_count = _integer(
        _mapping(contract_receipt.get("review")).get("partial_review_count")
    ) or 0
    comments = [
        _mapping(raw)
        for raw in _list(snapshot.get("review_comments"))
        if _text(_mapping(raw).get("commit_id")) == head_sha
        and _text(_mapping(_mapping(raw).get("user")).get("login")) == PULLFROG_LOGIN
    ]

    try:
        external_id = _gate_external_id(
            observed,
            _text(contract_receipt.get("evidence_profile")),
            _text(contract_receipt.get("evidence_digest")),
        )
    except review_contract.ReviewContractError:
        external_id = ""
    prior_gate = _selected_fallback_attempt_gate(
        _list(snapshot.get("check_runs")),
        observed,
    )
    conclusion = _text(check_run.get("conclusion"))
    refusal_ok, refusal, refusal_blockers = _refusal_evidence(
        _list(snapshot.get("primary_jobs")), _list(snapshot.get("primary_annotations"))
    )

    status = "stopped"
    authorized = False
    if fallback_source_run:
        # A Pullfrog check emitted by this workflow is evidence for this run's
        # finalizer, never a new primary failure and never a recursive retry.
        status = "ignored_fallback_run"
        blockers = []
    elif blockers:
        pass
    elif conclusion == "success":
        if contract_receipt.get("status") == "clean":
            status = "primary_valid"
        elif contract_receipt.get("status") == "findings":
            blockers.append("primary_verdict_has_findings")
        else:
            blockers.extend(
                _text(item) for item in _list(contract_receipt.get("blockers"))
            )
    elif conclusion == "failure":
        blockers.extend(refusal_blockers)
        if complete_review:
            blockers.append("complete_primary_verdict_already_exists")
        if prior_gate:
            blockers.append("fallback_already_attempted_for_head")
        if not blockers and refusal_ok:
            status = "fallback_ready"
            authorized = True
    else:
        blockers.append("primary_check_not_success_or_failure")

    review_id = _integer(complete_review.get("id")) or 0
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "status": status,
        "authorized_fallback": authorized,
        "repository": repository_slug,
        "pr_number": pr_number,
        "base_ref": _text(observed.get("base_ref")),
        "base_sha": base_sha,
        "head_ref": _text(observed.get("head_ref")),
        "head_sha": head_sha,
        "identity": review_contract.normalize_identity(observed),
        "identity_digest": review_contract.identity_digest(observed),
        "primary": {
            "model": PRIMARY_MODEL,
            "resolved_model": PRIMARY_RESOLVED_MODEL,
            "effort": EFFORT,
            "check_run_id": _integer(check_run.get("id")),
            "check_conclusion": conclusion,
            "workflow_run_id": _integer(workflow_run.get("id")),
            "complete_review_id": review_id,
            "partial_review_count": partial_review_count,
            "exact_head_comment_count": len(comments),
            "review_contract_status": _text(contract_receipt.get("status")),
            "review_contract_digest": _text(contract_receipt.get("evidence_digest")),
            "refusal": refusal,
        },
        "fallback": {
            "model": FALLBACK_MODEL,
            "resolved_model": FALLBACK_RESOLVED_MODEL,
            "effort": EFFORT,
            "attempt_limit_per_head": 1,
            "prior_gate_check_run_id": _integer(prior_gate.get("id")),
        },
        "gate": {
            "name": GATE_CHECK_NAME,
            "external_id": external_id,
            "initial_conclusion": (
                "success" if status == "primary_valid" else "in_progress" if status == "fallback_ready" else "failure"
            ),
        },
        "blockers": sorted(set(blockers)),
        "evidence_digest": _digest(
            {
                "expected": expected,
                "observed": observed,
                "check_run_id": _integer(check_run.get("id")),
                "workflow_run_id": _integer(workflow_run.get("id")),
                "review_id": review_id,
                "comment_ids": sorted(_integer(item.get("id")) or 0 for item in comments),
                "refusal": refusal,
            }
        ),
        "raw_text_included": False,
    }
    return receipt


class GitHubClient:
    def __init__(self, api_url: str, token: str, repository_slug: str):
        if not api_url.startswith("https://") or not token or not repository_slug:
            raise FallbackError("invalid_github_client_configuration")
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.repository_slug = repository_slug

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: float = 30, before_send=None) -> Any:
        if type(timeout) not in (int, float) or not 0 < timeout <= 30:
            raise FallbackError("invalid_github_timeout")
        url = self.api_url + path
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "User-Agent": "agent-toolkit-pullfrog-review-fallback",
                "X-GitHub-Api-Version": "2022-11-28",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        if before_send is not None:
            remaining = before_send()
            if type(remaining) not in (int, float) or not 0 < remaining <= 30:
                raise FallbackError("invalid_github_timeout")
            timeout = min(timeout, remaining)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
            raise FallbackError("github_api_request_failed") from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise FallbackError("github_api_response_too_large")
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FallbackError("github_api_invalid_json") from exc

    def get(self, path: str, **bounds) -> Any:
        return self.request("GET", path, **bounds)

    def post(self, path: str, payload: dict[str, Any], **bounds) -> Any:
        return self.request("POST", path, payload, **bounds)

    def graphql(self, query: str, variables: dict[str, Any], **bounds) -> dict[str, Any]:
        value = self.request("POST", "/graphql", {"query": query, "variables": variables}, **bounds)
        if not isinstance(value, dict) or value.get("errors"):
            raise FallbackError("github_graphql_invalid_response")
        return value

    def patch(self, path: str, payload: dict[str, Any]) -> Any:
        return self.request("PATCH", path, payload)

    def paginated(self, path: str) -> list[Any]:
        result: list[Any] = []
        separator = "&" if "?" in path else "?"
        for page in range(1, MAX_PAGES + 1):
            payload = self.get(f"{path}{separator}per_page=100&page={page}")
            items = _list(payload)
            result.extend(items)
            if len(result) > MAX_ITEMS:
                raise FallbackError("github_api_item_limit")
            if len(items) < 100:
                return result
        raise FallbackError("github_api_page_limit")


def _sanitized_review_text(value: Any, *, maximum: int, error: str) -> str:
    text = _text(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if (
        not text
        or len(text) > maximum
        or REVIEW_MARKER in text
        or REVIEW_DRAFT_DIGEST_MARKER in text
        or any(
            unicodedata.category(character) in {"Cc", "Cf", "Cs"}
            and character != "\n"
            for character in text
        )
    ):
        raise FallbackError(error)
    return text


def _render_untrusted_review_text(text: str) -> str:
    """Render provider text as inert Markdown without mentions or active markup."""

    rendered: list[str] = []
    for character in text:
        if character == "@":
            rendered.append("@\u200b")
        elif character in REVIEW_MARKDOWN_SPECIALS:
            rendered.append("\\" + character)
        else:
            rendered.append(character)
    return "".join(rendered)


def _validated_review_draft(
    draft: dict[str, Any],
    *,
    repository: str,
    pr_number: int,
    base_sha: str,
    head_sha: str,
    model: str,
    effort: str,
) -> dict[str, Any]:
    required = {
        "schema",
        "status",
        "repository",
        "pr_number",
        "base_sha",
        "head_sha",
        "model",
        "effort",
        "verdict",
        "finding_count",
        "summary",
        "findings",
    }
    if set(draft) != required:
        raise FallbackError("invalid_review_draft_shape")
    expected = {
        "schema": REVIEW_DRAFT_SCHEMA,
        "status": "review_ready",
        "repository": repository,
        "pr_number": pr_number,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "model": model,
        "effort": effort,
    }
    for key, value in expected.items():
        if draft.get(key) != value:
            raise FallbackError(f"review_draft_{key}_mismatch")

    summary = _sanitized_review_text(
        draft.get("summary"),
        maximum=REVIEW_DRAFT_MAX_SUMMARY_CHARS,
        error="invalid_review_draft_summary",
    )
    verdict = _text(draft.get("verdict"))
    finding_count = _integer(draft.get("finding_count"))
    raw_findings = _list(draft.get("findings"))
    if finding_count is None or finding_count != len(raw_findings):
        raise FallbackError("review_draft_finding_count_mismatch")
    if len(raw_findings) > REVIEW_DRAFT_MAX_FINDINGS:
        raise FallbackError("review_draft_finding_limit")
    if verdict == "clean" and raw_findings:
        raise FallbackError("clean_review_draft_has_findings")
    if verdict == "findings" and not raw_findings:
        raise FallbackError("finding_review_draft_has_no_findings")
    if verdict not in {"clean", "findings"}:
        raise FallbackError("invalid_review_draft_verdict")

    findings: list[dict[str, Any]] = []
    fingerprints: set[tuple[str, int, str, str]] = set()
    for raw in raw_findings:
        finding = _mapping(raw)
        if set(finding) != {"severity", "path", "line", "side", "body"}:
            raise FallbackError("invalid_review_draft_finding_shape")
        severity = _text(finding.get("severity"))
        path = _text(finding.get("path"))
        line = _integer(finding.get("line"))
        side = _text(finding.get("side"))
        body = _sanitized_review_text(
            finding.get("body"),
            maximum=REVIEW_DRAFT_MAX_BODY_CHARS,
            error="invalid_review_draft_finding_body",
        )
        if severity not in REVIEW_DRAFT_SEVERITIES:
            raise FallbackError("invalid_review_draft_finding_severity")
        if (
            not review_contract.valid_path(path)
            or line is None
            or line < 1
            or side not in {"LEFT", "RIGHT"}
        ):
            raise FallbackError("invalid_review_draft_finding_location")
        fingerprint = (path, line, side, " ".join(body.split()).casefold())
        if fingerprint in fingerprints:
            raise FallbackError("duplicate_review_draft_finding")
        fingerprints.add(fingerprint)
        findings.append(
            {"severity": severity, "path": path, "line": line, "side": side, "body": body}
        )
    findings.sort(key=lambda item: (item["path"], item["line"], item["side"], item["body"]))
    return {
        **expected,
        "verdict": verdict,
        "finding_count": len(findings),
        "summary": summary,
        "findings": findings,
    }


def publish_review_draft(
    client: GitHubClient,
    *,
    pr_number: int,
    expected_head_sha: str,
    expected_base_sha: str,
    identity_preflight: dict[str, Any],
    model: str,
    resolved_model: str,
    effort: str,
    result_schema: str,
    draft: dict[str, Any],
) -> dict[str, Any]:
    if (
        pr_number < 1
        or not SHA_RE.fullmatch(expected_head_sha)
        or not SHA_RE.fullmatch(expected_base_sha)
        or effort != EFFORT
        or model not in {PRIMARY_MODEL, FALLBACK_MODEL}
        or resolved_model
        != (FALLBACK_RESOLVED_MODEL if model == FALLBACK_MODEL else PRIMARY_RESOLVED_MODEL)
        or result_schema
        not in {PRIMARY_RESULT_SCHEMA, RESULT_SCHEMA, REREVIEW_RESULT_SCHEMA}
        or (result_schema == RESULT_SCHEMA) != (model == FALLBACK_MODEL)
    ):
        raise FallbackError("invalid_review_publication_configuration")
    normalized = _validated_review_draft(
        draft,
        repository=client.repository_slug,
        pr_number=pr_number,
        base_sha=expected_base_sha,
        head_sha=expected_head_sha,
        model=model,
        effort=effort,
    )

    prefix = f"/repos/{client.repository_slug}"
    pull_request = _mapping(client.get(f"{prefix}/pulls/{pr_number}"))
    observed_head = _text(_mapping(pull_request.get("head")).get("sha"))
    observed_base = _text(_mapping(pull_request.get("base")).get("sha"))
    observed_base_repo = _text(
        _mapping(_mapping(pull_request.get("base")).get("repo")).get("full_name")
    )
    observed_head_repo = _text(
        _mapping(_mapping(pull_request.get("head")).get("repo")).get("full_name")
    )
    current_identity = _identity(client.repository_slug, pull_request)
    expected_preflight = {
        "schema": "pullfrog-review-fallback-identity.v1",
        "status": "valid",
        **current_identity,
    }
    if (
        _integer(pull_request.get("number")) != pr_number
        or _text(pull_request.get("state")) != "open"
        or pull_request.get("draft") is not False
        or observed_head != expected_head_sha
        or observed_base != expected_base_sha
        or observed_base_repo != client.repository_slug
        or observed_head_repo != client.repository_slug
        or identity_preflight != expected_preflight
    ):
        raise FallbackError("review_publication_identity_drift")

    draft_digest = _digest(normalized)
    digest_marker = f"<!-- {REVIEW_DRAFT_DIGEST_MARKER}:{draft_digest} -->"
    reviews = client.paginated(f"{prefix}/pulls/{pr_number}/reviews")
    matching = [
        item
        for item in (_mapping(raw) for raw in reviews)
        if _text(item.get("commit_id")) == expected_head_sha
        and _text(_mapping(item.get("user")).get("login")).casefold()
        == PULLFROG_LOGIN
        and digest_marker in _text(item.get("body"))
    ]
    other_complete = [
        item
        for item in (_mapping(raw) for raw in reviews)
        if _valid_complete_review(item, expected_head_sha) and item not in matching
    ]
    if len(matching) > 1 or other_complete:
        raise FallbackError("review_publication_conflict")

    if normalized["verdict"] == "clean":
        opener = "> ✅ No new issues found."
    else:
        opener = (
            "> [!IMPORTANT]\n"
            f"> Pullfrog found {normalized['finding_count']} issue(s) requiring attention."
        )
    body = (
        f"{opener}\n\n{_render_untrusted_review_text(normalized['summary'])}\n\n"
        f"Using `{resolved_model}` with `{effort}`.\n\n"
        f"<!-- {REVIEW_MARKER} -->\n{digest_marker}"
    )
    comments = [
        {
            "path": item["path"],
            "line": item["line"],
            "side": item["side"],
            "body": (
                f"**{item['severity']}**: "
                f"{_render_untrusted_review_text(item['body'])}"
            ),
        }
        for item in normalized["findings"]
    ]
    if matching:
        review = matching[0]
    else:
        review = _mapping(
            client.post(
                f"{prefix}/pulls/{pr_number}/reviews",
                {
                    "commit_id": expected_head_sha,
                    "event": "COMMENT",
                    "body": body,
                    "comments": comments,
                },
            )
        )
        review_id = _integer(review.get("id"))
        if review_id:
            review = _mapping(
                client.get(f"{prefix}/pulls/{pr_number}/reviews/{review_id}")
            )
    review_id = _integer(review.get("id"))
    if not review_id or not _valid_complete_review(review, expected_head_sha):
        raise FallbackError("invalid_published_review")
    if digest_marker not in _text(review.get("body")):
        raise FallbackError("published_review_digest_mismatch")
    return {
        "schema": result_schema,
        "status": "review_submitted",
        "repository": client.repository_slug,
        "pr_number": pr_number,
        "base_sha": expected_base_sha,
        "head_sha": expected_head_sha,
        "model": model,
        "effort": effort,
        "review_id": review_id,
        "verdict": normalized["verdict"],
        "finding_count": normalized["finding_count"],
    }


def _resolve_primary_check_for_event(
    client: GitHubClient,
    prefix: str,
    event_check: dict[str, Any],
) -> dict[str, Any]:
    if _text(event_check.get("name")) == PRIMARY_CHECK_NAME:
        return event_check
    if (
        _text(event_check.get("name")) != review_contract.PULLFROG_APPROVAL_CHECK
        or _text(_mapping(event_check.get("app")).get("slug")) != PULLFROG_APP
        or _text(event_check.get("status")) != "completed"
    ):
        return event_check

    head_sha = _text(event_check.get("head_sha"))
    check_suite_id = _integer(_mapping(event_check.get("check_suite")).get("id"))
    if not SHA_RE.fullmatch(head_sha) or not check_suite_id:
        raise FallbackError("invalid_approval_check_identity")
    checks_payload = _mapping(
        client.get(f"{prefix}/commits/{head_sha}/check-runs?per_page=100")
    )
    check_runs = _list(checks_payload.get("check_runs"))
    if (_integer(checks_payload.get("total_count")) or len(check_runs)) != len(
        check_runs
    ):
        raise FallbackError("check_run_collection_truncated")
    candidates = [
        item
        for item in (_mapping(raw) for raw in check_runs)
        if _text(item.get("name")) == PRIMARY_CHECK_NAME
        and _text(_mapping(item.get("app")).get("slug")) == PULLFROG_APP
        and _text(item.get("head_sha")) == head_sha
        and _integer(_mapping(item.get("check_suite")).get("id")) == check_suite_id
        and (_integer(item.get("id")) or 0) > 0
    ]
    if len(candidates) != 1:
        raise FallbackError("approval_primary_check_cardinality")
    return candidates[0]


def collect_snapshot(
    client: GitHubClient,
    check_run_id: int,
    expected_pr_number: int | None = None,
    expected_head_sha: str = "",
    expected_base_sha: str = "",
) -> dict[str, Any]:
    prefix = f"/repos/{client.repository_slug}"
    repository = _mapping(client.get(prefix))
    event_check = _mapping(client.get(f"{prefix}/check-runs/{check_run_id}"))
    check_run = _resolve_primary_check_for_event(client, prefix, event_check)
    event_pr = _event_pr(check_run)
    pr_number = _integer(event_pr.get("number"))
    if not pr_number:
        raise FallbackError("invalid_primary_check_pr")
    observed_pr = _mapping(client.get(f"{prefix}/pulls/{pr_number}"))
    expected_identity = _identity(client.repository_slug, observed_pr)

    event_head = _mapping(event_pr.get("head"))
    event_base = _mapping(event_pr.get("base"))
    if _text(event_head.get("sha")) != expected_identity["head_sha"]:
        raise FallbackError("event_head_drift")
    if _text(event_base.get("sha")) != expected_identity["base_sha"]:
        raise FallbackError("event_base_drift")
    if expected_pr_number is not None and pr_number != expected_pr_number:
        raise FallbackError("dispatch_pr_mismatch")
    if expected_head_sha and expected_identity["head_sha"] != expected_head_sha:
        raise FallbackError("dispatch_head_mismatch")
    if expected_base_sha and expected_identity["base_sha"] != expected_base_sha:
        raise FallbackError("dispatch_base_mismatch")

    run_match = RUN_ID_RE.search(_text(check_run.get("details_url")))
    if not run_match:
        raise FallbackError("missing_primary_workflow_run_id")
    run_id = int(run_match.group("run_id"))
    workflow_run = _mapping(client.get(f"{prefix}/actions/runs/{run_id}"))
    jobs_payload = _mapping(client.get(f"{prefix}/actions/runs/{run_id}/jobs?per_page=100"))
    jobs = _list(jobs_payload.get("jobs"))
    if (_integer(jobs_payload.get("total_count")) or len(jobs)) != len(jobs):
        raise FallbackError("primary_job_collection_truncated")
    annotations: list[dict[str, Any]] = []
    for job in jobs:
        job_id = _integer(_mapping(job).get("id"))
        if not job_id:
            raise FallbackError("invalid_primary_job_id")
        for annotation in client.paginated(f"{prefix}/check-runs/{job_id}/annotations"):
            item = dict(_mapping(annotation))
            item["job_id"] = job_id
            annotations.append(item)

    reviews = client.paginated(f"{prefix}/pulls/{pr_number}/reviews")
    comments = client.paginated(f"{prefix}/pulls/{pr_number}/comments")
    review_threads = review_contract.collect_review_threads(client, expected_identity)
    check_payload = _mapping(client.get(f"{prefix}/commits/{expected_identity['head_sha']}/check-runs?per_page=100"))
    check_runs = _list(check_payload.get("check_runs"))
    if (_integer(check_payload.get("total_count")) or len(check_runs)) != len(check_runs):
        raise FallbackError("check_run_collection_truncated")
    if _text(event_check.get("name")) == review_contract.PULLFROG_APPROVAL_CHECK:
        event_check_id = _integer(event_check.get("id"))
        check_runs = [
            item
            for item in check_runs
            if _integer(_mapping(item).get("id")) != event_check_id
        ] + [event_check]
    observed_after = _mapping(client.get(f"{prefix}/pulls/{pr_number}"))
    if _identity(client.repository_slug, observed_after) != expected_identity:
        raise FallbackError("pull_request_changed_during_collection")

    return {
        "schema": SNAPSHOT_SCHEMA,
        "repository_slug": client.repository_slug,
        "repository": repository,
        "expected_identity": expected_identity,
        "observed_pull_request": observed_after,
        "primary_check": check_run,
        "primary_workflow_run": workflow_run,
        "primary_jobs": jobs,
        "primary_annotations": annotations,
        "reviews": reviews,
        "review_comments": comments,
        "review_threads": review_threads,
        "check_runs": check_runs,
    }


def verify_live_identity(
    client: GitHubClient,
    pr_number: int,
    expected_head_sha: str,
    expected_base_sha: str,
    run_attempt: int,
) -> dict[str, Any]:
    if run_attempt != 1:
        raise FallbackError("fallback_run_attempt_consumed")
    if pr_number < 1 or not SHA_RE.fullmatch(expected_head_sha) or not SHA_RE.fullmatch(expected_base_sha):
        raise FallbackError("invalid_expected_identity")
    pr = _mapping(client.get(f"/repos/{client.repository_slug}/pulls/{pr_number}"))
    identity = _identity(client.repository_slug, pr)
    if identity.get("state") != "open":
        raise FallbackError("pull_request_not_open")
    if identity.get("head_repository_slug") != client.repository_slug:
        raise FallbackError("fork_head_forbidden")
    if identity.get("base_repository_slug") != client.repository_slug:
        raise FallbackError("base_repository_mismatch")
    if identity.get("head_sha") != expected_head_sha:
        raise FallbackError("live_head_sha_drift")
    if identity.get("base_sha") != expected_base_sha:
        raise FallbackError("live_base_sha_drift")
    return identity


def _append_outputs(path: Path, receipt: dict[str, Any]) -> None:
    values = {
        "status": receipt.get("status"),
        "authorized_fallback": str(bool(receipt.get("authorized_fallback"))).lower(),
        "repository": receipt.get("repository"),
        "pr_number": receipt.get("pr_number"),
        "head_sha": receipt.get("head_sha"),
        "base_sha": receipt.get("base_sha"),
        "gate_external_id": _mapping(receipt.get("gate")).get("external_id"),
    }
    with path.open("a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def verify_fallback_result(
    client: GitHubClient,
    coordinator: dict[str, Any],
    outcome: str,
    result: dict[str, Any],
    token_lease: dict[str, Any],
    token_revocation: dict[str, Any],
    token_revocation_outcome: str,
) -> dict[str, Any]:
    blockers: list[str] = []
    if coordinator.get("schema") != RECEIPT_SCHEMA or coordinator.get("status") != "fallback_ready":
        raise FallbackError("invalid_fallback_coordinator_receipt")
    if outcome != "success":
        blockers.append("fallback_action_failed")
    expected_token_lease = {
        "schema": TOKEN_LEASE_SCHEMA,
        "status": "active",
        "repository": coordinator.get("repository"),
        "permissions": REVIEW_TOKEN_PERMISSIONS,
        "actor": PULLFROG_LOGIN,
        "raw_token_included": False,
    }
    for key, expected in expected_token_lease.items():
        if token_lease.get(key) != expected:
            blockers.append(f"invalid_review_token_lease_{key}")
    if not _text(token_lease.get("expires_at")):
        blockers.append("invalid_review_token_lease_expiry")
    expected_revocation = {
        "schema": TOKEN_REVOCATION_SCHEMA,
        "status": "revoked",
        "repository": coordinator.get("repository"),
        "raw_token_included": False,
    }
    for key, expected in expected_revocation.items():
        if token_revocation.get(key) != expected:
            blockers.append(f"invalid_review_token_revocation_{key}")
    if token_revocation_outcome != "success":
        blockers.append("review_token_revocation_failed")
    required = {
        "schema",
        "status",
        "repository",
        "pr_number",
        "base_sha",
        "head_sha",
        "model",
        "effort",
        "review_id",
        "verdict",
        "finding_count",
    }
    if set(result) != required:
        blockers.append("invalid_fallback_result_shape")
    expected_pairs = {
        "schema": RESULT_SCHEMA,
        "status": "review_submitted",
        "repository": coordinator.get("repository"),
        "pr_number": coordinator.get("pr_number"),
        "base_sha": coordinator.get("base_sha"),
        "head_sha": coordinator.get("head_sha"),
        "model": FALLBACK_MODEL,
        "effort": EFFORT,
    }
    for key, expected in expected_pairs.items():
        if result.get(key) != expected:
            blockers.append(f"fallback_result_{key}_mismatch")
    review_id = _integer(result.get("review_id"))
    finding_count = _integer(result.get("finding_count"))
    verdict = _text(result.get("verdict"))
    if not review_id or finding_count is None or finding_count < 0:
        blockers.append("invalid_fallback_result_values")
    if verdict == "clean" and finding_count != 0:
        blockers.append("clean_fallback_has_findings")
    elif verdict == "findings" and (finding_count is None or finding_count < 1):
        blockers.append("finding_fallback_has_no_findings")
    elif verdict not in {"clean", "findings"}:
        blockers.append("invalid_fallback_verdict")

    prefix = f"/repos/{client.repository_slug}"
    pr = _mapping(client.get(f"{prefix}/pulls/{coordinator['pr_number']}"))
    identity = _identity(client.repository_slug, pr)
    for key in ("repository_slug", "pr_number", "base_sha", "head_sha"):
        expected = coordinator.get("repository") if key == "repository_slug" else coordinator.get(key)
        if identity.get(key) != expected:
            blockers.append(f"live_{key}_drift")
    if (
        review_contract.normalize_identity(coordinator.get("identity"))
        != review_contract.normalize_identity(identity)
        or coordinator.get("identity_digest") != identity.get("identity_digest")
    ):
        blockers.append("live_author_or_policy_drift")

    review: dict[str, Any] = {}
    comments: list[Any] = []
    contract_receipt: dict[str, Any] = {}
    if review_id:
        review = _mapping(client.get(f"{prefix}/pulls/{coordinator['pr_number']}/reviews/{review_id}"))
        all_comments = client.paginated(f"{prefix}/pulls/{coordinator['pr_number']}/comments")
        comments = [
            _mapping(item)
            for item in all_comments
            if _integer(_mapping(item).get("pull_request_review_id")) == review_id
        ]
        if not _valid_complete_review(review, _text(coordinator.get("head_sha"))):
            blockers.append("invalid_exact_head_fallback_review")
        body = _text(review.get("body"))
        if f"Using `{FALLBACK_RESOLVED_MODEL}`" not in body:
            blockers.append("fallback_review_model_unverified")
        if verdict == "clean" and "No new issues found" not in body:
            blockers.append("clean_fallback_verdict_unverified")
        if any(
            _text(item.get("commit_id")) != coordinator.get("head_sha")
            or _text(_mapping(item.get("user")).get("login")) != PULLFROG_LOGIN
            for item in comments
        ):
            blockers.append("invalid_exact_head_fallback_comment")
        checks_payload = _mapping(
            client.get(
                f"{prefix}/commits/{coordinator['head_sha']}/check-runs?per_page=100"
            )
        )
        check_runs = _list(checks_payload.get("check_runs"))
        if (_integer(checks_payload.get("total_count")) or len(check_runs)) != len(check_runs):
            blockers.append("fallback_check_collection_truncated")
        review_threads = review_contract.collect_review_threads(client, identity)
        contract_receipt = review_contract.evaluate_contract(
            {
                "schema": review_contract.SNAPSHOT_SCHEMA,
                "expected_identity": identity,
                "observed_identity": identity,
                "reviews": [review],
                "review_comments": all_comments,
                "review_threads": review_threads,
                "check_runs": check_runs,
            },
            review_contract.REVIEW_ONLY_EVIDENCE_PROFILE,
        )
        expected_contract_statuses = (
            {"clean", "reconciliation_required"}
            if verdict == "clean"
            else {"findings"}
        )
        if contract_receipt.get("status") not in expected_contract_statuses:
            blockers.append("fallback_review_contract_mismatch")
        if _integer(_mapping(contract_receipt.get("review")).get("finding_count")) != finding_count:
            blockers.append("fallback_finding_count_mismatch")

    return {
        "schema": RESULT_RECEIPT_SCHEMA,
        "status": "valid" if not blockers else "invalid",
        "repository": coordinator.get("repository"),
        "pr_number": coordinator.get("pr_number"),
        "base_sha": coordinator.get("base_sha"),
        "head_sha": coordinator.get("head_sha"),
        "identity_digest": identity.get("identity_digest", ""),
        "model": FALLBACK_MODEL,
        "resolved_model": FALLBACK_RESOLVED_MODEL,
        "effort": EFFORT,
        "review_id": review_id or 0,
        "verdict": verdict,
        "finding_count": finding_count if finding_count is not None else -1,
        "review_comment_count": len(comments),
        "review_contract_status": _text(contract_receipt.get("status")),
        "review_contract_digest": _text(contract_receipt.get("evidence_digest")),
        "blockers": sorted(set(blockers)),
        "result_digest": _digest(result),
        "raw_text_included": False,
    }


def verify_exact_head_rereview_result(
    client: GitHubClient,
    expected_pr_number: int,
    expected_head_sha: str,
    expected_base_sha: str,
    outcome: str,
    result: dict[str, Any],
    token_lease: dict[str, Any],
    token_revocation: dict[str, Any],
    token_revocation_outcome: str,
) -> dict[str, Any]:
    """Validate one Sol re-review and the complete exact-head contract.

    This verifier is deliberately independent from fallback authorization: a
    successful bounded remediation always gets one Sol re-review attempt, while
    Astra remains reserved for the separately gated refusal fallback.
    """

    blockers: list[str] = []
    if (
        expected_pr_number < 1
        or not SHA_RE.fullmatch(expected_head_sha)
        or not SHA_RE.fullmatch(expected_base_sha)
    ):
        raise FallbackError("invalid_expected_rereview_identity")
    if outcome != "success":
        blockers.append("rereview_action_failed")

    expected_token_lease = {
        "schema": TOKEN_LEASE_SCHEMA,
        "status": "active",
        "repository": client.repository_slug,
        "permissions": REVIEW_TOKEN_PERMISSIONS,
        "actor": PULLFROG_LOGIN,
        "raw_token_included": False,
    }
    for key, expected in expected_token_lease.items():
        if token_lease.get(key) != expected:
            blockers.append(f"invalid_rereview_token_lease_{key}")
    if not _text(token_lease.get("expires_at")):
        blockers.append("invalid_rereview_token_lease_expiry")
    expected_revocation = {
        "schema": TOKEN_REVOCATION_SCHEMA,
        "status": "revoked",
        "repository": client.repository_slug,
        "raw_token_included": False,
    }
    for key, expected in expected_revocation.items():
        if token_revocation.get(key) != expected:
            blockers.append(f"invalid_rereview_token_revocation_{key}")
    if token_revocation_outcome != "success":
        blockers.append("rereview_token_revocation_failed")

    required = {
        "schema",
        "status",
        "repository",
        "pr_number",
        "base_sha",
        "head_sha",
        "model",
        "effort",
        "review_id",
        "verdict",
        "finding_count",
    }
    if set(result) != required:
        blockers.append("invalid_rereview_result_shape")
    expected_pairs = {
        "schema": REREVIEW_RESULT_SCHEMA,
        "status": "review_submitted",
        "repository": client.repository_slug,
        "pr_number": expected_pr_number,
        "base_sha": expected_base_sha,
        "head_sha": expected_head_sha,
        "model": PRIMARY_MODEL,
        "effort": EFFORT,
    }
    for key, expected in expected_pairs.items():
        if result.get(key) != expected:
            blockers.append(f"rereview_result_{key}_mismatch")
    review_id = _integer(result.get("review_id"))
    finding_count = _integer(result.get("finding_count"))
    verdict = _text(result.get("verdict"))
    if not review_id or finding_count is None or finding_count < 0:
        blockers.append("invalid_rereview_result_values")
    if verdict == "clean" and finding_count != 0:
        blockers.append("clean_rereview_has_findings")
    elif verdict == "findings" and (finding_count is None or finding_count < 1):
        blockers.append("finding_rereview_has_no_findings")
    elif verdict not in {"clean", "findings"}:
        blockers.append("invalid_rereview_verdict")

    prefix = f"/repos/{client.repository_slug}"
    pr = _mapping(client.get(f"{prefix}/pulls/{expected_pr_number}"))
    identity = _identity(client.repository_slug, pr)
    expected_identity = {
        "repository_slug": client.repository_slug,
        "pr_number": expected_pr_number,
        "base_sha": expected_base_sha,
        "head_sha": expected_head_sha,
    }
    for key, expected in expected_identity.items():
        if identity.get(key) != expected:
            blockers.append(f"live_{key}_drift")
    if identity.get("state") != "open":
        blockers.append("pull_request_not_open")
    if identity.get("head_repository_slug") != client.repository_slug:
        blockers.append("fork_head_forbidden")
    if identity.get("base_repository_slug") != client.repository_slug:
        blockers.append("base_repository_mismatch")

    comments: list[Any] = []
    contract_receipt: dict[str, Any] = {}
    if review_id:
        review = _mapping(
            client.get(
                f"{prefix}/pulls/{expected_pr_number}/reviews/{review_id}"
            )
        )
        reviews = client.paginated(f"{prefix}/pulls/{expected_pr_number}/reviews")
        all_comments = client.paginated(
            f"{prefix}/pulls/{expected_pr_number}/comments"
        )
        comments = [
            _mapping(item)
            for item in all_comments
            if _integer(_mapping(item).get("pull_request_review_id")) == review_id
        ]
        if not _valid_complete_review(review, expected_head_sha):
            blockers.append("invalid_exact_head_rereview")
        body = _text(review.get("body"))
        if f"Using `{PRIMARY_RESOLVED_MODEL}`" not in body:
            blockers.append("rereview_model_unverified")
        if verdict == "clean" and "No new issues found" not in body:
            blockers.append("clean_rereview_verdict_unverified")
        if any(
            _text(item.get("commit_id")) != expected_head_sha
            or _text(_mapping(item.get("user")).get("login")) != PULLFROG_LOGIN
            for item in comments
        ):
            blockers.append("invalid_exact_head_rereview_comment")
        checks_payload = _mapping(
            client.get(
                f"{prefix}/commits/{expected_head_sha}/check-runs?per_page=100"
            )
        )
        check_runs = _list(checks_payload.get("check_runs"))
        if (_integer(checks_payload.get("total_count")) or len(check_runs)) != len(
            check_runs
        ):
            blockers.append("rereview_check_collection_truncated")
        review_threads = review_contract.collect_review_threads(client, identity)
        contract_receipt = review_contract.evaluate_contract(
            {
                "schema": review_contract.SNAPSHOT_SCHEMA,
                "expected_identity": identity,
                "observed_identity": identity,
                "reviews": reviews,
                "review_comments": all_comments,
                "review_threads": review_threads,
                "check_runs": check_runs,
            },
            review_contract.REVIEW_ONLY_EVIDENCE_PROFILE,
        )
        expected_contract_statuses = (
            {"clean", "reconciliation_required"}
            if verdict == "clean"
            else {"findings"}
        )
        if contract_receipt.get("status") not in expected_contract_statuses:
            blockers.append("rereview_contract_mismatch")
        if (
            contract_receipt.get("status") == "reconciliation_required"
            and contract_receipt.get("blockers")
            != ["unresolved_pullfrog_review_threads"]
        ):
            blockers.append("invalid_rereview_reconciliation_state")
        if _integer(_mapping(contract_receipt.get("review")).get("review_id")) != review_id:
            blockers.append("rereview_not_authoritative_complete_review")
        if (
            _integer(_mapping(contract_receipt.get("review")).get("finding_count"))
            != finding_count
        ):
            blockers.append("rereview_finding_count_mismatch")

    return {
        "schema": REREVIEW_RECEIPT_SCHEMA,
        "status": "valid" if not blockers else "invalid",
        "repository": client.repository_slug,
        "pr_number": expected_pr_number,
        "base_sha": expected_base_sha,
        "head_sha": expected_head_sha,
        "identity_digest": identity.get("identity_digest", ""),
        "model": PRIMARY_MODEL,
        "resolved_model": PRIMARY_RESOLVED_MODEL,
        "effort": EFFORT,
        "review_id": review_id or 0,
        "verdict": verdict,
        "finding_count": finding_count if finding_count is not None else -1,
        "review_comment_count": len(comments),
        "review_contract_status": _text(contract_receipt.get("status")),
        "review_contract_digest": _text(contract_receipt.get("evidence_digest")),
        "blockers": sorted(set(blockers)),
        "result_digest": _digest(result),
        "raw_text_included": False,
    }


def _rereview_source_summary(receipt: dict[str, Any]) -> dict[str, Any]:
    verdict = _text(receipt.get("verdict"))
    finding_count = _integer(receipt.get("finding_count"))
    contract_status = _text(receipt.get("review_contract_status"))
    contract_digest = _text(receipt.get("review_contract_digest"))
    valid = bool(
        receipt.get("schema") == REREVIEW_RECEIPT_SCHEMA
        and receipt.get("status") == "valid"
        and receipt.get("model") == PRIMARY_MODEL
        and receipt.get("resolved_model") == PRIMARY_RESOLVED_MODEL
        and receipt.get("effort") == EFFORT
        and (_integer(receipt.get("review_id")) or 0) > 0
        and receipt.get("blockers") == []
        and receipt.get("raw_text_included") is False
        and re.fullmatch(r"[0-9a-f]{64}", _text(receipt.get("identity_digest")))
        and re.fullmatch(r"[0-9a-f]{64}", contract_digest)
        and (
            (
                verdict == "clean"
                and finding_count == 0
                and contract_status in {"clean", "reconciliation_required"}
            )
            or (
                verdict == "findings"
                and (finding_count or 0) > 0
                and contract_status == "findings"
            )
        )
    )
    return {
        "valid": valid,
        "verdict": verdict,
        "finding_count": finding_count if finding_count is not None else -1,
        "contract_status": contract_status,
        "contract_digest": contract_digest,
        "identity_digest": _text(receipt.get("identity_digest")),
    }


def reconcile_rereview_threads(
    client: GitHubClient,
    rereview_receipt: dict[str, Any],
) -> dict[str, Any]:
    """Resolve only stale Pullfrog-owned threads after a valid clean re-review.

    The caller has no provider credential. All candidates are re-read and
    validated before the first mutation, then the complete exact-head contract
    is re-evaluated after the bounded mutations.
    """

    blockers: list[str] = []
    source_review = _rereview_source_summary(rereview_receipt)
    if rereview_receipt.get("schema") != REREVIEW_RECEIPT_SCHEMA:
        raise FallbackError("invalid_rereview_reconciliation_receipt")
    if (
        rereview_receipt.get("status") != "valid"
        or rereview_receipt.get("verdict") != "clean"
        or _integer(rereview_receipt.get("finding_count")) != 0
        or rereview_receipt.get("blockers") != []
    ):
        raise FallbackError("rereview_not_clean_for_reconciliation")

    pr_number = _integer(rereview_receipt.get("pr_number")) or 0
    base_sha = _text(rereview_receipt.get("base_sha"))
    head_sha = _text(rereview_receipt.get("head_sha"))
    review_id = _integer(rereview_receipt.get("review_id")) or 0
    if (
        rereview_receipt.get("repository") != client.repository_slug
        or pr_number < 1
        or review_id < 1
        or not SHA_RE.fullmatch(base_sha)
        or not SHA_RE.fullmatch(head_sha)
    ):
        raise FallbackError("invalid_rereview_reconciliation_identity")

    prefix = f"/repos/{client.repository_slug}"
    pr = _mapping(client.get(f"{prefix}/pulls/{pr_number}"))
    identity = _identity(client.repository_slug, pr)
    expected_identity = {
        "repository_slug": client.repository_slug,
        "pr_number": pr_number,
        "base_sha": base_sha,
        "head_sha": head_sha,
    }
    for key, expected in expected_identity.items():
        if identity.get(key) != expected:
            blockers.append(f"live_{key}_drift")
    if identity.get("identity_digest") != rereview_receipt.get("identity_digest"):
        blockers.append("live_author_or_policy_drift")
    if identity.get("state") != "open":
        blockers.append("pull_request_not_open")
    if identity.get("head_repository_slug") != client.repository_slug:
        blockers.append("fork_head_forbidden")
    if identity.get("base_repository_slug") != client.repository_slug:
        blockers.append("base_repository_mismatch")

    reviews = client.paginated(f"{prefix}/pulls/{pr_number}/reviews")
    comments = client.paginated(f"{prefix}/pulls/{pr_number}/comments")
    checks_payload = _mapping(
        client.get(f"{prefix}/commits/{head_sha}/check-runs?per_page=100")
    )
    check_runs = _list(checks_payload.get("check_runs"))
    if (_integer(checks_payload.get("total_count")) or len(check_runs)) != len(
        check_runs
    ):
        blockers.append("rereview_check_collection_truncated")
    threads_before = review_contract.collect_review_threads(client, identity)
    contract_before = review_contract.evaluate_contract(
        {
            "schema": review_contract.SNAPSHOT_SCHEMA,
            "expected_identity": identity,
            "observed_identity": identity,
            "reviews": reviews,
            "review_comments": comments,
            "review_threads": threads_before,
            "check_runs": check_runs,
        },
        review_contract.REVIEW_ONLY_EVIDENCE_PROFILE,
    )
    before_status = _text(contract_before.get("status"))
    before_review = _mapping(contract_before.get("review"))
    if _integer(before_review.get("review_id")) != review_id:
        blockers.append("rereview_authority_drift")
    if _integer(before_review.get("finding_count")) != 0:
        blockers.append("rereview_findings_present")
    if before_status not in {"clean", "reconciliation_required"}:
        blockers.append("rereview_contract_not_reconcilable")
    if (
        before_status == "reconciliation_required"
        and contract_before.get("blockers")
        != ["unresolved_pullfrog_review_threads"]
    ):
        blockers.append("invalid_rereview_reconciliation_state")
    if (
        before_status == "reconciliation_required"
        and _text(rereview_receipt.get("review_contract_digest"))
        != _text(contract_before.get("evidence_digest"))
    ):
        blockers.append("rereview_contract_digest_drift")

    unresolved = review_contract.unresolved_pullfrog_threads(threads_before)
    if len(unresolved) > 100:
        blockers.append("rereview_thread_reconciliation_limit")
    node_ids = [_text(item.get("node_id")) for item in unresolved]
    if len(set(node_ids)) != len(node_ids):
        blockers.append("duplicate_rereview_thread_id")
    for item in unresolved:
        if not review_contract.THREAD_NODE_ID_RE.fullmatch(_text(item.get("node_id"))):
            blockers.append("invalid_rereview_thread_id")
        if (_integer(item.get("review_id")) or 0) < 1:
            blockers.append("invalid_rereview_thread_review")
        if not review_contract.valid_path(_text(item.get("path"))):
            blockers.append("invalid_rereview_thread_path")
        if (_integer(item.get("line")) or 0) < 1:
            blockers.append("invalid_rereview_thread_line")
        if _integer(item.get("review_id")) == review_id:
            blockers.append("current_rereview_thread_not_reconcilable")

    resolved_count = 0
    if not blockers:
        for node_id in node_ids:
            payload = client.graphql(
                RESOLVE_REVIEW_THREAD_MUTATION,
                {"threadId": node_id},
            )
            thread = _mapping(
                _mapping(_mapping(payload.get("data")).get("resolveReviewThread")).get(
                    "thread"
                )
            )
            if thread.get("id") != node_id or thread.get("isResolved") is not True:
                blockers.append("rereview_thread_resolution_unconfirmed")
                break
            resolved_count += 1

    contract_after: dict[str, Any] = {}
    if not blockers:
        pr_after = _mapping(client.get(f"{prefix}/pulls/{pr_number}"))
        identity_after = _identity(client.repository_slug, pr_after)
        for key, expected in expected_identity.items():
            if identity_after.get(key) != expected:
                blockers.append(f"post_reconciliation_{key}_drift")
        if identity_after.get("identity_digest") != identity.get("identity_digest"):
            blockers.append("post_reconciliation_author_or_policy_drift")
        reviews_after = client.paginated(f"{prefix}/pulls/{pr_number}/reviews")
        comments_after = client.paginated(f"{prefix}/pulls/{pr_number}/comments")
        checks_after_payload = _mapping(
            client.get(f"{prefix}/commits/{head_sha}/check-runs?per_page=100")
        )
        checks_after = _list(checks_after_payload.get("check_runs"))
        if (
            _integer(checks_after_payload.get("total_count")) or len(checks_after)
        ) != len(checks_after):
            blockers.append("post_reconciliation_check_collection_truncated")
        threads_after = review_contract.collect_review_threads(client, identity_after)
        contract_after = review_contract.evaluate_contract(
            {
                "schema": review_contract.SNAPSHOT_SCHEMA,
                "expected_identity": identity_after,
                "observed_identity": identity_after,
                "reviews": reviews_after,
                "review_comments": comments_after,
                "review_threads": threads_after,
                "check_runs": checks_after,
            },
            review_contract.REVIEW_ONLY_EVIDENCE_PROFILE,
        )
        if (
            contract_after.get("status") != "clean"
            or contract_after.get("blockers") != []
            or _integer(_mapping(contract_after.get("review")).get("review_id"))
            != review_id
            or _integer(
                _mapping(contract_after.get("threads")).get(
                    "unresolved_pullfrog_count"
                )
            )
            != 0
        ):
            blockers.append("post_reconciliation_contract_not_clean")

    return {
        "schema": REREVIEW_RECONCILIATION_SCHEMA,
        "status": "clean" if not blockers else "invalid",
        "repository": client.repository_slug,
        "pr_number": pr_number,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "identity_digest": identity.get("identity_digest", ""),
        "review_id": review_id,
        "source_review": source_review,
        "resolved_thread_count": resolved_count,
        "before_contract_status": before_status,
        "before_contract_digest": _text(contract_before.get("evidence_digest")),
        "after_contract_status": _text(contract_after.get("status")),
        "after_contract_digest": _text(contract_after.get("evidence_digest")),
        "blockers": sorted(set(blockers)),
        "raw_text_included": False,
    }


def _skipped_native_gate(head_sha: str) -> dict[str, Any]:
    return {
        "schema": review_contract.GATE_SCHEMA,
        "operation": "skipped",
        "check_run_id": None,
        "status": "skipped",
        "conclusion": "",
        "head_sha": head_sha,
        "external_id": "",
    }


def _publish_gate_check(
    client: GitHubClient,
    *,
    head_sha: str,
    external_id: str,
    details_url: str,
    title: str,
    summary: str,
    check_status: str,
    conclusion: str,
    native_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    prefix = f"/repos/{client.repository_slug}"
    payload: dict[str, Any] = {
        "name": GATE_CHECK_NAME,
        "head_sha": head_sha,
        "external_id": external_id,
        "details_url": details_url,
        "status": check_status,
        "output": {"title": title, "summary": summary},
    }
    if check_status == "completed":
        payload["conclusion"] = conclusion
    checks_payload = _mapping(
        client.get(f"{prefix}/commits/{head_sha}/check-runs?per_page=100")
    )
    existing = _selected_gate(
        _list(checks_payload.get("check_runs")), external_id, head_sha
    )
    if native_identity is not None:
        # An approval event may finish after a merge or a new push. Check
        # again after collecting evidence, immediately before either write.
        pr = _mapping(client.get(f"{prefix}/pulls/{native_identity['pr_number']}"))
        live = _identity(client.repository_slug, pr)
        revision = {"head_sha", "base_sha", "head_ref", "base_ref"}
        if any(live[key] != value for key, value in native_identity.items() if key not in revision):
            raise FallbackError("live_review_gate_identity_drift")
        obsolete = (
            live["state"] == "closed"
            or pr.get("merged") is True
            or any(live[key] != native_identity[key] for key in revision)
        )
        if obsolete and conclusion in {"success", "failure"}:
            return _skipped_native_gate(head_sha)
        # A successful initial gate job can unlock the fallback runner.
        if obsolete or live["draft"] is not False:
            raise FallbackError("live_review_gate_identity_drift")
    if existing:
        check_id = _integer(existing.get("id"))
        update_payload = dict(payload)
        update_payload.pop("head_sha", None)
        response = _mapping(
            client.patch(f"{prefix}/check-runs/{check_id}", update_payload)
        )
        operation = "updated"
    else:
        response = _mapping(client.post(f"{prefix}/check-runs", payload))
        operation = "created"
    check_id = _integer(response.get("id"))
    if not check_id:
        raise FallbackError("gate_check_publish_failed")
    return {
        "schema": review_contract.GATE_SCHEMA,
        "operation": operation,
        "check_run_id": check_id,
        "status": check_status,
        "conclusion": conclusion,
        "head_sha": head_sha,
        "external_id": external_id,
    }


def _collect_live_contract(
    client: GitHubClient,
    *,
    pr_number: int,
    base_sha: str,
    head_sha: str,
    evidence_profile: str,
) -> dict[str, Any]:
    prefix = f"/repos/{client.repository_slug}"
    pr = _mapping(client.get(f"{prefix}/pulls/{pr_number}"))
    identity = _identity(client.repository_slug, pr)
    if (
        identity.get("repository_slug") != client.repository_slug
        or identity.get("pr_number") != pr_number
        or identity.get("state") != "open"
        or identity.get("base_sha") != base_sha
        or identity.get("head_sha") != head_sha
        or identity.get("base_repository_slug") != client.repository_slug
        or identity.get("head_repository_slug") != client.repository_slug
    ):
        raise FallbackError("live_review_gate_identity_drift")
    reviews = client.paginated(f"{prefix}/pulls/{pr_number}/reviews")
    comments = client.paginated(f"{prefix}/pulls/{pr_number}/comments")
    checks_payload = _mapping(
        client.get(f"{prefix}/commits/{head_sha}/check-runs?per_page=100")
    )
    check_runs = _list(checks_payload.get("check_runs"))
    if (_integer(checks_payload.get("total_count")) or len(check_runs)) != len(
        check_runs
    ):
        raise FallbackError("live_review_gate_check_collection_truncated")
    threads = review_contract.collect_review_threads(client, identity)
    return review_contract.evaluate_contract(
        {
            "schema": review_contract.SNAPSHOT_SCHEMA,
            "expected_identity": identity,
            "observed_identity": identity,
            "reviews": reviews,
            "review_comments": comments,
            "review_threads": threads,
            "check_runs": check_runs,
        },
        evidence_profile,
    )


def publish_rereview_gate(
    client: GitHubClient,
    receipt: dict[str, Any],
    details_url: str,
) -> dict[str, Any]:
    if receipt.get("schema") != REREVIEW_RECONCILIATION_SCHEMA:
        raise FallbackError("invalid_rereview_gate_reconciliation_receipt")
    required = {
        "schema",
        "status",
        "repository",
        "pr_number",
        "base_sha",
        "head_sha",
        "identity_digest",
        "review_id",
        "source_review",
        "resolved_thread_count",
        "before_contract_status",
        "before_contract_digest",
        "after_contract_status",
        "after_contract_digest",
        "blockers",
        "raw_text_included",
    }
    if set(receipt) != required or receipt.get("raw_text_included") is not False:
        raise FallbackError("invalid_rereview_gate_reconciliation_shape")
    identity = {
        "repository_slug": receipt.get("repository"),
        "pr_number": receipt.get("pr_number"),
        "base_sha": receipt.get("base_sha"),
        "head_sha": receipt.get("head_sha"),
    }
    if (
        identity["repository_slug"] != client.repository_slug
        or not _integer(identity["pr_number"])
        or not SHA_RE.fullmatch(_text(identity["base_sha"]))
        or not SHA_RE.fullmatch(_text(identity["head_sha"]))
    ):
        raise FallbackError("invalid_rereview_gate_identity")
    resolved_count = _integer(receipt.get("resolved_thread_count"))
    before_status = _text(receipt.get("before_contract_status"))
    before_digest = _text(receipt.get("before_contract_digest"))
    after_digest = _text(receipt.get("after_contract_digest"))
    source_review = _mapping(receipt.get("source_review"))
    source_shape_valid = set(source_review) == {
        "valid",
        "verdict",
        "finding_count",
        "contract_status",
        "contract_digest",
        "identity_digest",
    }
    clean = (
        source_shape_valid
        and source_review.get("valid") is True
        and source_review.get("verdict") == "clean"
        and _integer(source_review.get("finding_count")) == 0
        and source_review.get("contract_status")
        in {"clean", "reconciliation_required"}
        and source_review.get("contract_digest") == before_digest
        and source_review.get("identity_digest") == receipt.get("identity_digest")
        and receipt.get("status") == "clean"
        and receipt.get("after_contract_status") == "clean"
        and receipt.get("blockers") == []
        and (_integer(receipt.get("review_id")) or 0) > 0
        and resolved_count is not None
        and resolved_count >= 0
        and before_status in {"clean", "reconciliation_required"}
        and bool(re.fullmatch(r"[0-9a-f]{64}", before_digest))
        and bool(re.fullmatch(r"[0-9a-f]{64}", after_digest))
        and not (before_status == "clean" and resolved_count != 0)
        and not (before_status == "reconciliation_required" and resolved_count < 1)
    )
    live_contract: dict[str, Any] = {}
    try:
        live_contract = _collect_live_contract(
            client,
            pr_number=_integer(identity["pr_number"]) or 0,
            base_sha=_text(identity["base_sha"]),
            head_sha=_text(identity["head_sha"]),
            evidence_profile=review_contract.REVIEW_ONLY_EVIDENCE_PROFILE,
        )
    except FallbackError:
        clean = False
    live_digest = _text(live_contract.get("evidence_digest"))
    live_identity = _mapping(live_contract.get("identity"))
    live_identity_digest = _identity_digest_or_empty(live_identity)
    if (
        live_contract.get("status") != "clean"
        or live_contract.get("blockers") != []
        or _integer(_mapping(live_contract.get("review")).get("review_id"))
        != _integer(receipt.get("review_id"))
        or live_digest != after_digest
        or live_identity_digest != receipt.get("identity_digest")
    ):
        clean = False
    findings_authorized = bool(
        source_shape_valid
        and source_review.get("valid") is True
        and source_review.get("verdict") == "findings"
        and (_integer(source_review.get("finding_count")) or 0) > 0
        and source_review.get("contract_status") == "findings"
        and source_review.get("contract_digest") == live_digest
        and source_review.get("identity_digest") == live_identity_digest
        and live_identity_digest == receipt.get("identity_digest")
        and live_contract.get("status") == "findings"
        and live_contract.get("blockers") == []
        and _integer(_mapping(live_contract.get("review")).get("review_id"))
        == _integer(receipt.get("review_id"))
    )
    publication_digest = (
        live_digest
        if clean or findings_authorized
        else _digest({"invalid_receipt": receipt, "live_contract": live_contract})
    )
    gate_identity = _mapping(live_contract.get("identity"))
    if not gate_identity:
        live_pr = _mapping(
            client.get(f"/repos/{client.repository_slug}/pulls/{identity['pr_number']}")
        )
        gate_identity = _identity(client.repository_slug, live_pr)
    return _publish_gate_check(
        client,
        head_sha=_text(identity["head_sha"]),
        external_id=review_contract.gate_external_id(
            gate_identity,
            review_contract.REVIEW_ONLY_EVIDENCE_PROFILE,
            publication_digest,
        ),
        details_url=details_url,
        title=(
            "Pullfrog exact-head re-review produced a clean valid verdict"
            if clean
            else "Pullfrog exact-head re-review produced valid findings"
            if findings_authorized
            else "Pullfrog exact-head re-review failed closed"
        ),
        summary=(
            "The bounded Sol re-review and live exact-head evidence were validated."
            if clean
            else "Validated exact-head findings may enter bounded remediation only."
            if findings_authorized
            else "The bounded Sol re-review did not match current clean exact-head evidence."
        ),
        check_status="completed",
        conclusion="success" if clean else "failure",
    )


def publish_gate(
    client: GitHubClient,
    coordinator: dict[str, Any],
    details_url: str,
    enabled: bool,
    result_receipt: dict[str, Any] | None,
) -> dict[str, Any]:
    if coordinator.get("schema") != RECEIPT_SCHEMA:
        raise FallbackError("invalid_gate_coordinator_receipt")
    status = _text(coordinator.get("status"))
    identity = review_contract.normalize_identity(coordinator.get("identity"))
    if (
        _identity_digest_or_empty(identity) != coordinator.get("identity_digest")
        or identity.get("repository_slug") != coordinator.get("repository")
        or identity.get("pr_number") != coordinator.get("pr_number")
        or identity.get("base_ref") != coordinator.get("base_ref")
        or identity.get("base_sha") != coordinator.get("base_sha")
        or identity.get("head_ref") != coordinator.get("head_ref")
        or identity.get("head_sha") != coordinator.get("head_sha")
    ):
        raise FallbackError("invalid_gate_coordinator_identity")
    evidence_profile = review_contract.NATIVE_EVIDENCE_PROFILE
    evidence_digest = _text(
        _mapping(coordinator.get("primary")).get("review_contract_digest")
    )
    authoritative_review_id = _integer(
        _mapping(coordinator.get("primary")).get("complete_review_id")
    )
    title = "Pullfrog review gate failed closed"
    summary = "The exact-head Pullfrog review evidence did not authorize a valid review verdict."
    check_status = "completed"
    conclusion = "failure"
    require_live_clean = False
    live_contract: dict[str, Any] = {}
    if result_receipt is not None:
        if (
            result_receipt.get("schema") != RESULT_RECEIPT_SCHEMA
            or result_receipt.get("identity_digest")
            != coordinator.get("identity_digest")
        ):
            raise FallbackError("invalid_gate_result_receipt")
        evidence_profile = review_contract.REVIEW_ONLY_EVIDENCE_PROFILE
        authoritative_review_id = _integer(result_receipt.get("review_id"))
        valid_result = result_receipt.get("status") == "valid"
        if valid_result:
            evidence_digest = _text(result_receipt.get("review_contract_digest"))
        else:
            evidence_digest = _digest(
                {
                    "invalid_result_receipt": result_receipt,
                    "coordinator_evidence_digest": _text(
                        coordinator.get("evidence_digest")
                    ),
                }
            )
        if (
            valid_result
            and result_receipt.get("review_contract_status") == "clean"
            and _integer(result_receipt.get("finding_count")) == 0
        ):
            title = "Pullfrog Astra fallback produced a clean valid verdict"
            summary = "One clean structured exact-head Astra fallback verdict was validated."
            require_live_clean = True
        elif valid_result:
            title = "Pullfrog Astra fallback produced findings"
            summary = "The exact-head fallback verdict is complete but contains findings."
        else:
            title = "Pullfrog Astra fallback failed closed"
            summary = "The single authorized fallback did not produce a valid structured exact-head verdict."
    elif status == "primary_valid":
        title = "Pullfrog primary review produced a valid verdict"
        summary = "The exact-head Sol review completed with a valid Pullfrog verdict."
        require_live_clean = True
    elif status == "fallback_ready" and enabled:
        title = "Pullfrog Astra fallback in progress"
        summary = "One exact-head Astra fallback was authorized after the recognized Sol policy refusal."
        check_status = "in_progress"
        conclusion = ""
    elif status == "fallback_ready":
        title = "Pullfrog fallback activation required"
        summary = "A fallback is eligible, but the repository fallback activation flag is disabled."
        conclusion = "action_required"

    if require_live_clean:
        try:
            live_contract = _collect_live_contract(
                client,
                pr_number=_integer(identity["pr_number"]) or 0,
                base_sha=_text(identity["base_sha"]),
                head_sha=_text(identity["head_sha"]),
                evidence_profile=evidence_profile,
            )
        except FallbackError:
            live_contract = {}
        live_digest = _text(live_contract.get("evidence_digest"))
        if (
            live_contract.get("status") == "clean"
            and live_contract.get("blockers") == []
            and live_digest == evidence_digest
            and _integer(_mapping(live_contract.get("review")).get("review_id"))
            == authoritative_review_id
        ):
            conclusion = "success"
            evidence_digest = live_digest
        else:
            conclusion = "failure"
            title = "Pullfrog review gate failed live revalidation"
            summary = "Saved review evidence no longer matches the current exact-head contract."
            evidence_digest = _digest(
                {
                    "live_revalidation_failed": True,
                    "saved_evidence_digest": evidence_digest,
                    "result_receipt": result_receipt or {},
                    "coordinator_evidence_digest": _text(
                        coordinator.get("evidence_digest")
                    ),
                    "live_contract": live_contract,
                }
            )

    if not re.fullmatch(r"[0-9a-f]{64}", evidence_digest):
        evidence_digest = _digest(
            {
                "coordinator": coordinator,
                "result_receipt": result_receipt or {},
                "live_contract": live_contract,
            }
        )
    external_id = review_contract.gate_external_id(
        identity,
        evidence_profile,
        evidence_digest,
    )
    return _publish_gate_check(
        client,
        head_sha=_text(identity["head_sha"]),
        external_id=external_id,
        details_url=details_url,
        title=title,
        summary=summary,
        check_status=check_status,
        conclusion=conclusion,
        native_identity=identity if result_receipt is None else None,
    )


def dispatch_controller_after_gate(
    client: GitHubClient,
    source_receipt: dict[str, Any],
    gate_receipt: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch one exact-head evaluation after a deliverable review gate.

    GitHub suppresses ``check_run`` events for checks created by GitHub Actions.
    The trusted gate publisher therefore performs an explicit
    ``workflow_dispatch`` handoff, but only after reconstructing the live
    contract addressed by the completed gate. Invalid or in-progress gates are
    terminal and do not create a no-op controller run.
    """

    if source_receipt.get("schema") not in {
        RECEIPT_SCHEMA,
        REREVIEW_RECONCILIATION_SCHEMA,
    }:
        raise FallbackError("invalid_controller_handoff_source")
    if gate_receipt.get("schema") != review_contract.GATE_SCHEMA:
        raise FallbackError("invalid_controller_handoff_gate")

    repository_slug = _text(source_receipt.get("repository"))
    pr_number = _integer(source_receipt.get("pr_number"))
    base_sha = _text(source_receipt.get("base_sha"))
    head_sha = _text(source_receipt.get("head_sha"))
    check_run_id = _integer(gate_receipt.get("check_run_id"))
    external_id = _text(gate_receipt.get("external_id"))
    if (
        repository_slug != client.repository_slug
        or pr_number is None
        or pr_number < 1
        or not SHA_RE.fullmatch(base_sha)
        or not SHA_RE.fullmatch(head_sha)
        or gate_receipt.get("head_sha") != head_sha
    ):
        raise FallbackError("invalid_controller_handoff_identity")
    if (
        source_receipt["schema"] == RECEIPT_SCHEMA
        and source_receipt.get("status") in {"primary_valid", "stopped"}
        and source_receipt.get("authorized_fallback") is False
        and gate_receipt == _skipped_native_gate(head_sha)
    ):
        return {
            "schema": CONTROLLER_HANDOFF_SCHEMA,
            "status": "not_deliverable",
            "repository": repository_slug,
            "pr_number": pr_number,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "raw_text_included": False,
        }
    if check_run_id is None or check_run_id < 1:
        raise FallbackError("invalid_controller_handoff_identity")

    prefix = f"/repos/{repository_slug}"
    live_pr = _mapping(client.get(f"{prefix}/pulls/{pr_number}"))
    identity = _identity(repository_slug, live_pr)
    if (
        identity.get("repository_slug") != repository_slug
        or identity.get("pr_number") != pr_number
        or identity.get("state") != "open"
        or identity.get("base_sha") != base_sha
        or identity.get("head_sha") != head_sha
        or identity.get("base_repository_slug") != repository_slug
        or identity.get("head_repository_slug") != repository_slug
        or identity.get("identity_digest") != source_receipt.get("identity_digest")
    ):
        raise FallbackError("controller_handoff_identity_drift")

    live_gate = _mapping(client.get(f"{prefix}/check-runs/{check_run_id}"))
    if (
        _integer(live_gate.get("id")) != check_run_id
        or live_gate.get("name") != GATE_CHECK_NAME
        or _text(_mapping(live_gate.get("app")).get("slug")) != GATE_APP
        or live_gate.get("head_sha") != head_sha
        or live_gate.get("external_id") != external_id
        or _text(live_gate.get("status")) != _text(gate_receipt.get("status"))
        or _text(live_gate.get("conclusion"))
        != _text(gate_receipt.get("conclusion"))
    ):
        raise FallbackError("controller_handoff_gate_drift")

    identity_prefix = review_contract.gate_identity_prefix(identity)
    suffix = external_id.removeprefix(identity_prefix)
    parts = suffix.split(":") if external_id.startswith(identity_prefix) else []
    evidence_profile = parts[0] if len(parts) == 2 else ""
    evidence_digest = parts[1] if len(parts) == 2 else ""
    deliverable = bool(
        gate_receipt.get("status") == "completed"
        and gate_receipt.get("conclusion") in {"success", "failure"}
        and evidence_profile in review_contract.EVIDENCE_PROFILES
        and re.fullmatch(r"[0-9a-f]{64}", evidence_digest)
    )
    live_contract: dict[str, Any] = {}
    if deliverable:
        try:
            live_contract = _collect_live_contract(
                client,
                pr_number=pr_number,
                base_sha=base_sha,
                head_sha=head_sha,
                evidence_profile=evidence_profile,
            )
        except FallbackError:
            deliverable = False
    contract_status = _text(live_contract.get("status"))
    expected_conclusion = (
        "success"
        if contract_status == "clean"
        else "failure"
        if contract_status == "findings"
        else ""
    )
    if (
        contract_status not in {"clean", "findings"}
        or live_contract.get("blockers") != []
        or live_contract.get("evidence_digest") != evidence_digest
        or gate_receipt.get("conclusion") != expected_conclusion
    ):
        deliverable = False

    repository = _mapping(client.get(prefix))
    default_branch = _text(repository.get("default_branch"))
    if not review_contract.valid_branch(default_branch):
        raise FallbackError("invalid_controller_handoff_default_branch")

    status = "not_deliverable"
    if deliverable:
        client.post(
            f"{prefix}/actions/workflows/{CONTROLLER_WORKFLOW_FILE}/dispatches",
            {
                "ref": default_branch,
                "inputs": {
                    "pr_number": str(pr_number),
                    "expected_head_sha": head_sha,
                },
            },
        )
        status = "dispatched"
    return {
        "schema": CONTROLLER_HANDOFF_SCHEMA,
        "status": status,
        "repository": repository_slug,
        "pr_number": pr_number,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "identity_digest": identity.get("identity_digest", ""),
        "gate_check_run_id": check_run_id,
        "gate_external_id": external_id,
        "contract_status": contract_status,
        "controller_workflow": CONTROLLER_WORKFLOW_FILE,
        "controller_ref": default_branch,
        "raw_text_included": False,
    }


def _summary(path: Path, value: dict[str, Any]) -> None:
    lines = [
        "## Pullfrog review model fallback",
        "",
        f"- Status: `{value.get('status', 'unknown')}`",
        f"- PR: `#{value.get('pr_number', 0)}`",
        f"- Head: `{value.get('head_sha', '')}`",
        f"- Primary: `{PRIMARY_MODEL}` at `{EFFORT}`",
        f"- Fallback: `{FALLBACK_MODEL}` at `{EFFORT}`",
    ]
    blockers = _list(value.get("blockers"))
    if blockers:
        lines.append("- Blockers: " + ", ".join(f"`{item}`" for item in blockers))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    evaluate = sub.add_parser("evaluate-github")
    evaluate.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    evaluate.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    evaluate.add_argument("--repository", required=True)
    evaluate.add_argument("--primary-check-run-id", required=True, type=int)
    evaluate.add_argument("--expected-pr-number", type=int)
    evaluate.add_argument("--expected-head-sha", default="")
    evaluate.add_argument("--expected-base-sha", default="")
    evaluate.add_argument("--out", required=True)
    evaluate.add_argument("--github-output")

    fixture = sub.add_parser("evaluate-snapshot")
    fixture.add_argument("--snapshot", required=True)
    fixture.add_argument("--out", required=True)

    identity = sub.add_parser("verify-identity")
    identity.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    identity.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    identity.add_argument("--repository", required=True)
    identity.add_argument("--pr-number", required=True, type=int)
    identity.add_argument("--expected-head-sha", required=True)
    identity.add_argument("--expected-base-sha", required=True)
    identity.add_argument("--run-attempt", required=True, type=int)
    identity.add_argument("--out", required=True)

    mint = sub.add_parser("mint-review-token")
    mint.add_argument("--repository", required=True)
    mint.add_argument("--github-output", required=True)
    mint.add_argument("--out", required=True)

    revoke = sub.add_parser("revoke-review-token")
    revoke.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    revoke.add_argument("--repository", required=True)
    revoke.add_argument("--token-env", default="PULLFROG_REVIEW_TOKEN")
    revoke.add_argument("--out", required=True)

    publish_draft = sub.add_parser("publish-review-draft")
    publish_draft.add_argument(
        "--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com")
    )
    publish_draft.add_argument(
        "--token", default=os.environ.get("PULLFROG_REVIEW_TOKEN", "")
    )
    publish_draft.add_argument("--repository", required=True)
    publish_draft.add_argument("--pr-number", required=True, type=int)
    publish_draft.add_argument("--expected-head-sha", required=True)
    publish_draft.add_argument("--expected-base-sha", required=True)
    publish_draft.add_argument("--identity-preflight", required=True)
    publish_draft.add_argument("--model", required=True)
    publish_draft.add_argument("--resolved-model", required=True)
    publish_draft.add_argument("--effort", required=True)
    publish_draft.add_argument(
        "--result-schema",
        choices=(PRIMARY_RESULT_SCHEMA, RESULT_SCHEMA, REREVIEW_RESULT_SCHEMA),
        required=True,
    )
    publish_draft.add_argument("--draft", required=True)
    publish_draft.add_argument("--out", required=True)

    verify = sub.add_parser("verify-fallback-result")
    verify.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    verify.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    verify.add_argument("--repository", required=True)
    verify.add_argument("--coordinator", required=True)
    verify.add_argument("--action-outcome-file", required=True)
    verify.add_argument("--action-result-file", required=True)
    verify.add_argument("--token-lease-file", required=True)
    verify.add_argument("--token-revocation-file", required=True)
    verify.add_argument("--token-revocation-outcome-file", required=True)
    verify.add_argument("--out", required=True)

    verify_rereview = sub.add_parser("verify-rereview-result")
    verify_rereview.add_argument(
        "--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com")
    )
    verify_rereview.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    verify_rereview.add_argument("--repository", required=True)
    verify_rereview.add_argument("--pr-number", required=True, type=int)
    verify_rereview.add_argument("--expected-head-sha", required=True)
    verify_rereview.add_argument("--expected-base-sha", required=True)
    verify_rereview.add_argument("--action-outcome-file", required=True)
    verify_rereview.add_argument("--action-result-file", required=True)
    verify_rereview.add_argument("--token-lease-file", required=True)
    verify_rereview.add_argument("--token-revocation-file", required=True)
    verify_rereview.add_argument("--token-revocation-outcome-file", required=True)
    verify_rereview.add_argument("--out", required=True)

    reconcile_rereview = sub.add_parser("reconcile-rereview-threads")
    reconcile_rereview.add_argument(
        "--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com")
    )
    reconcile_rereview.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    reconcile_rereview.add_argument("--repository", required=True)
    reconcile_rereview.add_argument("--receipt", required=True)
    reconcile_rereview.add_argument("--out", required=True)

    publish = sub.add_parser("publish-gate")
    publish.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    publish.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    publish.add_argument("--repository", required=True)
    publish.add_argument("--coordinator", required=True)
    publish.add_argument("--details-url", required=True)
    publish.add_argument("--enabled", choices=("true", "false"), required=True)
    publish.add_argument("--result-receipt")
    publish.add_argument("--out", required=True)

    publish_rereview = sub.add_parser("publish-rereview-gate")
    publish_rereview.add_argument(
        "--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com")
    )
    publish_rereview.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    publish_rereview.add_argument("--repository", required=True)
    publish_rereview.add_argument("--receipt", required=True)
    publish_rereview.add_argument("--details-url", required=True)
    publish_rereview.add_argument("--out", required=True)

    handoff = sub.add_parser("handoff-controller")
    handoff.add_argument(
        "--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com")
    )
    handoff.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    handoff.add_argument("--repository", required=True)
    handoff.add_argument("--source-receipt", required=True)
    handoff.add_argument("--gate-receipt", required=True)
    handoff.add_argument("--out", required=True)

    summarize = sub.add_parser("summarize")
    summarize.add_argument("--receipt", required=True)
    summarize.add_argument("--github-step-summary", required=True)

    args = parser.parse_args()
    try:
        if args.command == "evaluate-snapshot":
            receipt = evaluate_snapshot(_load_object(Path(args.snapshot)))
            _write_object(Path(args.out), receipt)
            return 0
        if args.command == "evaluate-github":
            client = GitHubClient(args.api_url, args.token, args.repository)
            snapshot = collect_snapshot(
                client,
                args.primary_check_run_id,
                args.expected_pr_number,
                args.expected_head_sha,
                args.expected_base_sha,
            )
            receipt = evaluate_snapshot(snapshot)
            _write_object(Path(args.out), receipt)
            if args.github_output:
                _append_outputs(Path(args.github_output), receipt)
            return 0
        if args.command == "verify-identity":
            client = GitHubClient(args.api_url, args.token, args.repository)
            identity_receipt = {
                "schema": "pullfrog-review-fallback-identity.v1",
                "status": "valid",
                **verify_live_identity(
                    client,
                    args.pr_number,
                    args.expected_head_sha,
                    args.expected_base_sha,
                    args.run_attempt,
                ),
            }
            _write_object(Path(args.out), identity_receipt)
            return 0
        if args.command == "mint-review-token":
            credential, token_receipt = mint_review_token(
                os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", ""),
                os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", ""),
                args.repository,
            )
            _write_object(Path(args.out), token_receipt)
            _append_secret_output(
                Path(args.github_output),
                credential,
                _text(token_receipt.get("expires_at")),
            )
            return 0
        if args.command == "revoke-review-token":
            credential = os.environ.get(args.token_env, "")
            receipt = revoke_review_token(args.api_url, credential, args.repository)
            _write_object(Path(args.out), receipt)
            return 0
        if args.command == "publish-review-draft":
            client = GitHubClient(args.api_url, args.token, args.repository)
            result = publish_review_draft(
                client,
                pr_number=args.pr_number,
                expected_head_sha=args.expected_head_sha,
                expected_base_sha=args.expected_base_sha,
                identity_preflight=_load_object(Path(args.identity_preflight)),
                model=args.model,
                resolved_model=args.resolved_model,
                effort=args.effort,
                result_schema=args.result_schema,
                draft=_load_object(Path(args.draft)),
            )
            _write_object(Path(args.out), result)
            return 0
        if args.command == "verify-fallback-result":
            coordinator = _load_object(Path(args.coordinator))
            outcome = _load_outcome(Path(args.action_outcome_file))
            result = _load_object(Path(args.action_result_file))
            token_lease = _load_object(Path(args.token_lease_file))
            token_revocation = _load_object(Path(args.token_revocation_file))
            token_revocation_outcome = _load_outcome(Path(args.token_revocation_outcome_file))
            client = GitHubClient(args.api_url, args.token, args.repository)
            receipt = verify_fallback_result(
                client,
                coordinator,
                outcome,
                result,
                token_lease,
                token_revocation,
                token_revocation_outcome,
            )
            _write_object(Path(args.out), receipt)
            return 0 if receipt["status"] == "valid" else 2
        if args.command == "verify-rereview-result":
            outcome = _load_outcome(Path(args.action_outcome_file))
            result = _load_object(Path(args.action_result_file))
            token_lease = _load_object(Path(args.token_lease_file))
            token_revocation = _load_object(Path(args.token_revocation_file))
            token_revocation_outcome = _load_outcome(
                Path(args.token_revocation_outcome_file)
            )
            client = GitHubClient(args.api_url, args.token, args.repository)
            receipt = verify_exact_head_rereview_result(
                client,
                args.pr_number,
                args.expected_head_sha,
                args.expected_base_sha,
                outcome,
                result,
                token_lease,
                token_revocation,
                token_revocation_outcome,
            )
            _write_object(Path(args.out), receipt)
            return 0 if receipt["status"] == "valid" else 2
        if args.command == "reconcile-rereview-threads":
            rereview_receipt = _load_object(Path(args.receipt))
            client = GitHubClient(args.api_url, args.token, args.repository)
            reconciliation = reconcile_rereview_threads(client, rereview_receipt)
            _write_object(Path(args.out), reconciliation)
            return 0 if reconciliation["status"] == "clean" else 2
        if args.command == "publish-gate":
            coordinator = _load_object(Path(args.coordinator))
            result_receipt = _load_object(Path(args.result_receipt)) if args.result_receipt else None
            client = GitHubClient(args.api_url, args.token, args.repository)
            receipt = publish_gate(
                client,
                coordinator,
                args.details_url,
                args.enabled == "true",
                result_receipt,
            )
            _write_object(Path(args.out), receipt)
            return 0
        if args.command == "publish-rereview-gate":
            receipt = _load_object(Path(args.receipt))
            client = GitHubClient(args.api_url, args.token, args.repository)
            publication = publish_rereview_gate(client, receipt, args.details_url)
            _write_object(Path(args.out), publication)
            return 0
        if args.command == "handoff-controller":
            source_receipt = _load_object(Path(args.source_receipt))
            gate_receipt = _load_object(Path(args.gate_receipt))
            client = GitHubClient(args.api_url, args.token, args.repository)
            handoff_receipt = dispatch_controller_after_gate(
                client,
                source_receipt,
                gate_receipt,
            )
            _write_object(Path(args.out), handoff_receipt)
            return 0
        if args.command == "summarize":
            _summary(Path(args.github_step_summary), _load_object(Path(args.receipt)))
            return 0
    except FallbackError as exc:
        if args.command == "verify-fallback-result":
            try:
                coordinator = _load_object(Path(args.coordinator))
            except FallbackError:
                coordinator = {}
            failure = {
                "schema": RESULT_RECEIPT_SCHEMA,
                "status": "invalid",
                "repository": coordinator.get("repository", ""),
                "pr_number": coordinator.get("pr_number", 0),
                "base_sha": coordinator.get("base_sha", ""),
                "head_sha": coordinator.get("head_sha", ""),
                "model": FALLBACK_MODEL,
                "resolved_model": FALLBACK_RESOLVED_MODEL,
                "effort": EFFORT,
                "review_id": 0,
                "verdict": "",
                "finding_count": -1,
                "review_comment_count": 0,
                "blockers": [exc.code],
                "result_digest": "",
                "raw_text_included": False,
            }
            _write_object(Path(args.out), failure)
        elif args.command == "verify-rereview-result":
            failure = {
                "schema": REREVIEW_RECEIPT_SCHEMA,
                "status": "invalid",
                "repository": args.repository,
                "pr_number": args.pr_number,
                "base_sha": args.expected_base_sha,
                "head_sha": args.expected_head_sha,
                "model": PRIMARY_MODEL,
                "resolved_model": PRIMARY_RESOLVED_MODEL,
                "effort": EFFORT,
                "review_id": 0,
                "verdict": "",
                "finding_count": -1,
                "review_comment_count": 0,
                "review_contract_status": "",
                "review_contract_digest": "",
                "blockers": [exc.code],
                "result_digest": "",
                "raw_text_included": False,
            }
            _write_object(Path(args.out), failure)
        elif args.command == "reconcile-rereview-threads":
            try:
                source_receipt = _load_object(Path(args.receipt))
            except FallbackError:
                source_receipt = {}
            failure = {
                "schema": REREVIEW_RECONCILIATION_SCHEMA,
                "status": "invalid",
                "repository": args.repository,
                "pr_number": _integer(source_receipt.get("pr_number")) or 0,
                "base_sha": _text(source_receipt.get("base_sha")),
                "head_sha": _text(source_receipt.get("head_sha")),
                "review_id": _integer(source_receipt.get("review_id")) or 0,
                "source_review": _rereview_source_summary(source_receipt),
                "resolved_thread_count": 0,
                "before_contract_status": "",
                "before_contract_digest": "",
                "after_contract_status": "",
                "after_contract_digest": "",
                "blockers": [exc.code],
                "raw_text_included": False,
            }
            _write_object(Path(args.out), failure)
        print(exc.code, file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
