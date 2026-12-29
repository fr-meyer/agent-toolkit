#!/usr/bin/env python3
"""Zero-secret hosted validation for this repository's Speculoos PR contract."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
REQUIRED_EVIDENCE = {
    "pullfrog",
    "pullfrog-approval",
    "ci",
    "speculoos",
    "destination-guard",
}
SECRET_PATTERNS = {
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    "github_token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    "aws_access_key": re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "literal_bearer": re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}\b"),
    "credentialed_url": re.compile(r"https?://[^\s/@:]+:[^\s/@]+@"),
}


class ContractError(RuntimeError):
    pass


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _regular_text(repo: Path, relative: str) -> str:
    path = repo / relative
    if not path.is_file() or path.is_symlink():
        raise ContractError(f"missing or unsafe file: {relative}")
    return path.read_text(encoding="utf-8")


def _top_level_scalar(text: str, key: str, *, optional: bool = False) -> str | None:
    """Read one identity field in the repository's single-line task format."""
    pattern = re.compile(r"""^['"]?""" + re.escape(key) + r"""['"]?[ \t]*:""")
    fields = [line for line in text.splitlines() if pattern.match(line)]
    if not fields:
        if optional:
            return None
        raise ContractError(f"missing top-level field: {key}")
    if len(fields) != 1 or not fields[0].startswith(key + ":"):
        raise ContractError(f"ambiguous top-level field: {key}")
    value = fields[0].split(":", 1)[1].strip()
    if value and value[0] in {"'", '"'}:
        if len(value) < 2 or value[-1] != value[0]:
            raise ContractError(f"invalid top-level field: {key}")
        value = value[1:-1]
    if not value or value.startswith("#"):
        raise ContractError(f"empty top-level field: {key}")
    return value


def _task_delivery_mode(task: str) -> str | None:
    """Accept a single, unambiguous block in the repository's task format."""
    lines = task.splitlines()
    starts = [i for i, line in enumerate(lines)
              if re.match(r"""^['"]?delivery_policy['"]?[ \t]*:""", line)]
    if len(starts) != 1 or lines[starts[0]].rstrip() != "delivery_policy:":
        return None
    fields: dict[str, str] = {}
    for line in lines[starts[0] + 1:]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            break
        field = re.fullmatch(r"  (mode|reason): +(.*)", line)
        if not field or field[1] in fields:
            return None
        value = field[2].strip()
        if value.startswith(('"', "'")):
            if len(value) < 2 or value[0] != value[-1]:
                return None
            value = value[1:-1].strip()
        else:
            value = value.split(" #", 1)[0].strip()
            if value.startswith(("#", "|", ">", "{", "[", "&", "*", "!")):
                return None
        fields[field[1]] = value

    mode = fields.get("mode")
    if mode == "inherit_branch_policy":
        return mode
    if mode == "stop_after_review" and fields.get("reason", "").casefold() not in {
        "", "null", "~", "true", "false",
    }:
        return mode
    return None


def _markdown_section(text: str, heading: str) -> list[str] | None:
    wanted = heading.strip().casefold()
    lines: list[str] = []
    active = False
    for line in text.splitlines():
        if line.startswith("#"):
            normalized = line.lstrip("#").strip().rstrip(":").casefold()
            if active and normalized != wanted:
                break
            if normalized == wanted:
                active = True
                continue
        elif active:
            lines.append(line)
    return lines if active else None


def _packet_changed_files(text: str) -> list[str]:
    section = _markdown_section(text, "Changed Files For Publish")
    if section is None:
        raise ContractError("publication packet lacks Changed Files For Publish")
    paths: list[str] = []
    for line in section:
        stripped = line.strip()
        if not stripped.startswith(("- ", "* ")):
            continue
        value = stripped[2:].strip().strip("`'\" ")
        if value and not value.startswith(("http://", "https://")):
            paths.append(value)
    return sorted(set(paths))


def _changed_files(repo: Path, base_ref: str) -> list[str]:
    output = _git(repo, "diff", "--name-only", "--diff-filter=ACMRD", f"origin/{base_ref}...HEAD").stdout
    return sorted({line for line in output.splitlines() if line})


def _added_diff(repo: Path, base_ref: str) -> str:
    output = _git(repo, "diff", "--no-ext-diff", "--no-color", "--unified=0", f"origin/{base_ref}...HEAD").stdout
    return "\n".join(
        line[1:]
        for line in output.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )


def _actor_contract(repo: Path) -> tuple[bool, str]:
    payload = json.loads(_regular_text(repo, ".speculoos/actors.json"))
    policies = payload.get("branch_policies")
    profiles = payload.get("profiles")
    if not isinstance(policies, list) or not isinstance(profiles, dict):
        return False, "actor policy shape is invalid"
    policy = next((item for item in policies if item.get("name") == "feature_to_non_stable"), None)
    profile = profiles.get("github_actions_non_stable_auto_merge")
    if not isinstance(policy, dict) or not isinstance(profile, dict):
        return False, "non-stable merge actor policy is missing"
    auto = policy.get("auto_merge")
    if not isinstance(auto, dict) or auto.get("enabled") is not True:
        return False, "non-stable auto-merge policy is not enabled"
    if set(auto.get("forbidden_base_refs") or []) != {"main", "master"}:
        return False, "stable bases are not exactly forbidden"
    if not REQUIRED_EVIDENCE.issubset(set(auto.get("required_evidence") or [])):
        return False, "required exact-head evidence is incomplete"
    if profile.get("same_repository_required") is not True or profile.get("force_push_allowed") is not False:
        return False, "merge actor repository or force-push guard is invalid"
    return True, "non-stable merge actor contract is complete"


# This registration is tied to the one dev revision that introduces it.
# It grants permission to check a packet, never to publish or merge one.
PILOT_TASK = "caption-short-times-20261229"
PILOT_BRANCH = "fix/" + PILOT_TASK
REGISTRATION = ".speculoos/registered-caption.json"
CLOUD_PREFIX = "fix/caption-entity-"
CLOUD_SETUPS = {"cloud-caption-registration", "cloud-review-event-scope"}
CLOUD_REGISTRATION = ".speculoos/registered-cloud-caption.json"


def _registered_packet(repo: Path, args: argparse.Namespace, base: str) -> str:
    cloud = args.expected_head_ref.startswith(CLOUD_PREFIX)
    setups = CLOUD_SETUPS if cloud else {"registered-caption-pilot"}
    registry = CLOUD_REGISTRATION if cloud else REGISTRATION
    if (args.repo_slug != "fr-meyer/agent-toolkit"
            or getattr(args, "expected_head_repo", None) != args.repo_slug
            or args.expected_base_ref != "dev" or base != args.expected_base_sha
            or args.task not in setups):
        raise ContractError("unapproved caption pilot identity")
    if cloud and (getattr(args, "expected_author_id", None) != "26621962"
                  or not re.fullmatch(r"[0-9]{8}", args.expected_head_ref.removeprefix(CLOUD_PREFIX))):
        raise ContractError("unapproved cloud caption author or branch")
    if _git(repo, "merge-base", "--is-ancestor", base, "HEAD", check=False).returncode:
        raise ContractError("caption pilot must descend from its registered base")
    manifest = ".speculoos/manifest.yaml"
    if _regular_text(repo, manifest) != _git(repo, "show", f"{base}:{manifest}").stdout:
        raise ContractError("pilot must retain the trusted task selection")
    parent = _git(repo, "rev-parse", base + "^1").stdout.strip()
    previous = _git(repo, "ls-tree", parent, "--", registry).stdout
    current = _git(repo, "ls-tree", base, "--", registry).stdout
    if not current.startswith("100644 blob "):
        raise ContractError("missing regular caption registration on the base")
    if cloud:
        # A later reviewed setup may replace this one file. The merge must
        # introduce the reviewed tree on top of the registered dev parent.
        parents = _git(repo, "rev-list", "--parents", "-1", base).stdout.split()[1:]
        if (len(parents) != 2 or current == previous
                or _git(repo, "merge-base", "--is-ancestor", parent, parents[1], check=False).returncode
                or _git(repo, "rev-parse", base + "^{tree}").stdout
                != _git(repo, "rev-parse", parents[1] + "^{tree}").stdout):
            raise ContractError("cloud caption registration requires its introducing setup merge")
    elif previous:
        raise ContractError("caption registration expired after its introducing base")
    task = args.expected_head_ref.removeprefix("fix/") if cloud else PILOT_TASK
    raw = _git(repo, "show", f"{base}:{registry}").stdout
    expected = {"task": task, "branch": "fix/" + task, "parent": parent}
    pairs = json.loads(raw, object_pairs_hook=tuple)
    if type(pairs) is not tuple or len(pairs) != len(expected) or dict(pairs) != expected:
        raise ContractError("caption registration does not match the approved branch and parent")

    skill = "skills/youtube-transcript-archive"
    packet = f"specs/{task}"
    changes = {
        f"{skill}/scripts/archive_youtube_transcript.py": "M",
        f"{skill}/tests/test_archive_youtube_transcript.py": "M",
        f"{packet}/task.yaml": "A",
        f"{packet}/pr-body.md": "A",
        f"{packet}/commit-message.txt": "A",
    }
    # Inspect the complete raw delta. Reject links, renames, deletions, mode
    # changes and additional files even if absent from the proposed packet.
    raw_diff = _git(repo, "diff", "--no-ext-diff", "--no-renames", "--raw", "-z",
                    base, "HEAD", "--").stdout
    fields = raw_diff.split(chr(0))
    if len(fields) != 2 * len(changes) + 1 or fields[-1]:
        raise ContractError("unexpected caption pilot inventory")
    for meta, path in zip(fields[::2], fields[1::2]):
        old, new, _, _, operation = meta.split()
        if (changes.pop(path, None) != operation or new not in ("100644", "100755")
                or (operation == "M" and old != ":" + new)
                or (operation == "A" and new != "100644")):
            raise ContractError("unapproved caption pilot change")
        if _regular_text(repo, path) != _git(repo, "show", f"HEAD:{path}").stdout:
            raise ContractError("caption pilot file differs from its committed blob")
    return f"{packet}/task.yaml"


def validate(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo).resolve()
    checks: list[dict[str, str]] = []
    blockers: list[str] = []
    delivery_mode = None
    task_id = args.task

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "status": "passed" if ok else "failed", "detail": detail})
        if not ok:
            blockers.append(f"{name}: {detail}")

    try:
        if not TASK_ID_RE.fullmatch(args.task):
            raise ContractError("invalid task id argument")
        if not SHA_RE.fullmatch(args.expected_head_sha) or not SHA_RE.fullmatch(args.expected_base_sha):
            raise ContractError("head and base must be full lowercase commit SHAs")

        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        base = _git(repo, "rev-parse", f"refs/remotes/origin/{args.expected_base_ref}").stdout.strip()
        record("exact_git_identity", head == args.expected_head_sha and base == args.expected_base_sha, f"head={head} base={base}")

        manifest = _regular_text(repo, ".speculoos/manifest.yaml")
        manifest_task = _top_level_scalar(manifest, "current_task")
        task_relative = f".speculoos/tasks/{args.task}.yaml"
        registered = args.expected_head_ref == PILOT_BRANCH or args.expected_head_ref.startswith(CLOUD_PREFIX)
        if registered:
            task_relative = _registered_packet(repo, args, base)
            task_id = args.expected_head_ref.removeprefix("fix/")
        task = _regular_text(repo, task_relative)
        delivery_mode = _task_delivery_mode(task)
        record("delivery_policy", delivery_mode is not None, delivery_mode or "missing or invalid policy")
        if registered:
            record("registered_review_hold", delivery_mode == "stop_after_review",
                   "registered pilot must stop after review")
        identity_ok = all(
            (
                manifest_task == args.task,
                _top_level_scalar(task, "id") == task_id,
                _top_level_scalar(task, "branch") == args.expected_head_ref,
                _top_level_scalar(task, "base_branch") == args.expected_base_ref,
            )
        )
        record("task_identity", identity_ok, task_relative)

        # Older packets omit these fields. When supplied, both must refer to
        # the same task and base that the workflow independently checked out.
        metadata_path = _top_level_scalar(manifest, "current_task_metadata", optional=True)
        declared_base = _top_level_scalar(task, "base_sha", optional=True)
        selected_path = f".speculoos/tasks/{args.task}.yaml"
        record("task_metadata_path", metadata_path == selected_path or (not registered and metadata_path is None),
               selected_path)
        record("task_base_sha", declared_base == base or (not registered and declared_base is None),
               "reviewed base revision")

        changed = _changed_files(repo, args.expected_base_ref)
        packet = _regular_text(repo, f"specs/{task_id}/pr-body.md")
        commit_message = _regular_text(repo, f"specs/{task_id}/commit-message.txt")
        packet_files = _packet_changed_files(packet)
        record("changed_files_match", packet_files == changed, f"packet={len(packet_files)} actual={len(changed)}")

        corpus = f"{packet}\n{commit_message}".casefold()
        release_ok = "feature prs target `dev`" in corpus and "release/promotion prs target `main`" in corpus
        record("release_policy_wording", release_ok, "canonical feature and promotion phrases")
        task_ok = task_id.casefold() in corpus
        record("task_reference", task_ok, task_id)

        docs_changed = [path for path in changed if path == "README.md" or path.startswith("docs/")]
        docs_section = _markdown_section(packet, "Documentation Impact")
        docs_ok = not docs_changed or (
            docs_section is not None and any(path in "\n".join(docs_section) for path in docs_changed)
        )
        record("documentation_impact", docs_ok, f"changed_docs={len(docs_changed)}")

        manifest_json = json.loads(_regular_text(repo, "templates/repo-workflow-materialization-manifest.json"))
        mapping = {
            "source": "templates/starter-workflows/speculoos.yml",
            "target": ".github/workflows/speculoos.yml",
        }
        template = _regular_text(repo, mapping["source"])
        live = _regular_text(repo, mapping["target"])
        materialized_ok = mapping in (manifest_json.get("workflows") or []) and template == live
        record("workflow_materialization", materialized_ok, "canonical and live workflow identity")

        actor_ok, actor_detail = _actor_contract(repo)
        record("actor_policy", actor_ok, actor_detail)

        diff_check = _git(repo, "diff", "--check", f"origin/{args.expected_base_ref}...HEAD", check=False)
        record("diff_check", diff_check.returncode == 0, diff_check.stderr.strip() or "clean")

        added = _added_diff(repo, args.expected_base_ref)
        secret_hits = [name for name, pattern in SECRET_PATTERNS.items() if pattern.search(added)]
        record("private_data_scan", not secret_hits, ",".join(secret_hits) if secret_hits else "no red-list token patterns")
    except (ContractError, json.JSONDecodeError, UnicodeError, OSError, subprocess.CalledProcessError) as exc:
        blockers.append(f"contract_error: {exc}")
        checks.append({"name": "contract_error", "status": "failed", "detail": str(exc)})

    return {
        "schema": "agent-toolkit-speculoos-pr-contract/v1",
        "status": "ok" if not blockers else "blocked",
        # A valid publication packet is evidence only. No result of this
        # validator, including inherited branch policy, is a merge permit.
        "delivery_policy": {
            "mode": delivery_mode,
            "stop_after_review": delivery_mode != "inherit_branch_policy" or bool(blockers),
        },
        "merge_allowed": False,
        "auto_merge_allowed": False,
        "repository": args.repo_slug,
        "task": task_id,
        "head_ref": args.expected_head_ref,
        "head_sha": args.expected_head_sha,
        "base_ref": args.expected_base_ref,
        "base_sha": args.expected_base_sha,
        "checks": checks,
        "blockers": blockers,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=".")
    parser.add_argument("--repo-slug", required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--expected-head-repo")
    parser.add_argument("--expected-author-id")
    parser.add_argument("--expected-head-ref", required=True)
    parser.add_argument("--expected-head-sha", required=True)
    parser.add_argument("--expected-base-ref", required=True)
    parser.add_argument("--expected-base-sha", required=True)
    parser.add_argument("--output")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = validate(args)
    encoded = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        Path(args.output).write_text(encoded, encoding="utf-8")
    sys.stdout.write(encoded)
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
