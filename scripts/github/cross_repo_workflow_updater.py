#!/usr/bin/env python3
"""
cross_repo_workflow_updater.py

Safe V1 updater for cross-repo starter-workflow distribution.

Current behavior:
- loads and validates the cross-repo distribution manifest
- determines changed starter templates from git diff or manual filters
- resolves impacted consumer bindings
- resolves target branches from manifest or local consumer clones when available
- performs a safe divergence check by comparing consumer workflow files against
  current and historical revisions of the registered shared starter template
- can preview or apply exact-managed workflow updates in local consumer clones
- can push an updater branch and create a pull request through an automatic provider chain
- writes a machine-readable summary artifact

Current local runtime requirements:
- git
- python3
- at least one PR provider/auth path: `gh`, or a GitHub token discoverable via env / `gh auth token` / `.netrc`, or embedded HTTPS remote credentials
"""

from __future__ import annotations

import argparse
import difflib
import json
import netrc
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


ALLOWED_BINDING_PREFIX = "templates/starter-workflows/"
ALLOWED_TARGET_PREFIX = ".github/workflows/"
GITHUB_ISSUE_COMMENT_BODY_CHAR_LIMIT = 65536
GITHUB_TOKEN_ENV_NAMES = (
    "ELEVATED_GITHUB_TOKEN",
    "GITHUB_TOKEN",
    "GITHUB_PAT",
    "GITHUB_API_TOKEN",
    "GITHUB_OAUTH_TOKEN",
    "GITHUB_APP_TOKEN",
)
SHA_RE = re.compile(r"^[a-f0-9]{40}$")
USES_SHA_RE = re.compile(r"^[ \t]*(?:-[ \t]+)?uses:[ \t]*[^\s#]+@([a-f0-9]{40})[ \t]*(?:#.*)?$", re.MULTILINE)
SHARED_REF_RE = re.compile(r"^\s*shared_repository_ref:\s*([a-f0-9]{40})\s*$", re.MULTILINE)


@dataclass
class BindingPreview:
    starter_template: str
    target_path: str
    status: str
    message: str
    matched_template_commit: str | None = None
    current_pinned_refs: list[str] | None = None
    candidate_pinned_refs: list[str] | None = None
    # Internal render input only. Never include workflow text in the JSON receipt.
    source_text: str = ""


@dataclass
class ConsumerPreview:
    repo: str
    resolved_base_branch: str | None
    status: str
    message: str
    bindings: list[BindingPreview]
    local_repo_path: str | None = None
    updater_branch: str | None = None
    pull_request_url: str | None = None
    pull_request_provider: str | None = None
    commit_sha: str | None = None
    review_report_path: str | None = None
    normalization_patch_path: str | None = None
    manual_review_delivery: str | None = None
    manual_review_comment_url: str | None = None
    manual_review_comment_provider: str | None = None


@dataclass
class GitHubRemote:
    host: str
    owner: str
    repo: str
    api_base: str
    graphql_url: str
    embedded_token: str | None = None


class StarterTemplateHistory:
    def __init__(self, repo_root: Path, source_commit: str):
        self.source_commit = source_commit
        self.repo_root = repo_root
        self._commits_cache: dict[str, list[str]] = {}
        self._text_cache: dict[tuple[str, str], str | None] = {}

    def commits_for_path(self, rel_path: str) -> list[str]:
        rel_path = rel_path.strip()
        if rel_path not in self._commits_cache:
            out = run_git(self.repo_root, ["log", "--format=%H", self.source_commit, "--", rel_path])
            commits = [line.strip() for line in out.splitlines() if line.strip()]
            self._commits_cache[rel_path] = commits
        return self._commits_cache[rel_path]

    def read_text_at_commit(self, commit: str, rel_path: str) -> str | None:
        key = (commit, rel_path)
        if key not in self._text_cache:
            # run_git strips whitespace and performs universal-newline conversion.
            # Both would turn a customized file into a false match for exact mode.
            entry = run_command(["git", "ls-tree", commit, "--", rel_path], cwd=self.repo_root)
            if entry.startswith(("100644 blob ", "100755 blob ")):
                blob = subprocess.check_output(["git", "cat-file", "blob", f"{commit}:{rel_path}"], cwd=self.repo_root)
                self._text_cache[key] = blob.decode("utf-8")
            else:
                # A deletion in the template history has no blob to compare.
                self._text_cache[key] = None
        return self._text_cache[key]

    def find_matching_commit(self, rel_path: str, candidate_text: str) -> str | None:
        for commit in self.commits_for_path(rel_path):
            if self.read_text_at_commit(commit, rel_path) == candidate_text:
                return commit
        return None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", required=True, type=Path)
    parser.add_argument("--manifest-path", required=True, type=Path)
    parser.add_argument("--source-commit", required=True, type=str)
    parser.add_argument("--previous-source-commit", default="", type=str)
    parser.add_argument("--consumer-local-root", type=Path, help="Optional directory containing local consumer clones by repo name")
    parser.add_argument("--clone-consumers", action="store_true",
                        help="Clone impacted consumers into fresh directories under --consumer-local-root")
    parser.add_argument("--consumer-filter", action="append", default=[])
    parser.add_argument("--starter-template-filter", action="append", default=[])
    parser.add_argument("--out-summary", default="artifacts/cross-repo-workflow-updater-summary.json", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--execute", action="store_true", help="Apply updates into local consumer clones and create local commits")
    parser.add_argument(
        "--create-pr",
        action="store_true",
        help="Push updater branches and open pull requests using the automatic provider chain (gh, REST API, GraphQL API)",
    )
    parser.add_argument(
        "--manual-review-on-divergence",
        action="store_true",
        help="When divergence blocks a normal sync PR, create manual-review output instead of stopping at manual_review_required.",
    )
    parser.add_argument(
        "--manual-review-delivery",
        choices=("pr-comment", "commit-artifacts"),
        default="pr-comment",
        help="How divergence review should be delivered.",
    )
    parser.add_argument(
        "--manual-review-comment-marker",
        default="<!-- cross-repo-workflow-updater:manual-review -->",
        help="Stable marker used to update an existing managed PR comment.",
    )
    parser.add_argument(
        "--manual-review-max-patch-lines",
        type=int,
        default=300,
        help="Maximum diff lines to inline in the PR comment before truncation.",
    )
    parser.add_argument(
        "--manual-review-artifact-dir",
        default="docs/shared-workflow-reviews",
        help="Legacy directory used only when manual-review-delivery=commit-artifacts.",
    )
    parser.add_argument(
        "--include-normalization-patch",
        action="store_true",
        help="When creating manual-review artifacts, also write an optional proposed normalization patch.",
    )
    parser.add_argument("--branch-prefix", default="chore/sync-shared-workflows-")
    return parser.parse_args()


def normalize_path(path: str) -> str:
    return path.replace("\\", "/")


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise SystemExit(f"JSON file not found: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"Failed to parse JSON file {path}: {exc}")


def load_manifest(manifest_path: Path) -> dict[str, Any]:
    data = load_json(manifest_path)
    if str(data.get("schemaVersion") or "").strip() != "1.0.0":
        raise SystemExit("Unsupported or missing manifest schemaVersion. Expected 1.0.0")

    consumers = data.get("consumers")
    if not isinstance(consumers, list):
        raise SystemExit("Manifest key 'consumers' must be a list.")

    clone_names: set[str] = set()
    for consumer in consumers:
        if not isinstance(consumer, dict):
            raise SystemExit("Each consumer entry must be an object.")
        repo = str(consumer.get("repo") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repo) or repo.split("/")[1] in {".", ".."}:
            raise SystemExit(f"Consumer entry has invalid repo slug: {repo!r}")
        name = repo_name_from_slug(repo).casefold()
        if name in clone_names:
            raise SystemExit(f"Duplicate consumer clone directory for {repo}")
        clone_names.add(name)
        consumer["repo"] = repo
        base_branch = str(consumer.get("baseBranch") or "").strip()
        if not base_branch:
            raise SystemExit(
                f"Consumer {repo} must declare baseBranch='dev' under current automation policy."
            )
        if base_branch != "dev":
            raise SystemExit(
                f"Consumer {repo} must set baseBranch='dev' under current automation policy "
                f"(got {base_branch!r})."
            )
        consumer["baseBranch"] = base_branch

        bindings = consumer.get("managedBindings")
        if not isinstance(bindings, list):
            raise SystemExit(f"Consumer {repo} must define managedBindings as a list.")

        targets: set[str] = set()
        for binding in bindings:
            if not isinstance(binding, dict):
                raise SystemExit(f"Consumer {repo} has a non-object binding entry.")
            starter_template = normalize_path(str(binding.get("starterTemplate") or "").strip())
            target_path = normalize_path(str(binding.get("targetPath") or "").strip())
            divergence_policy = str(binding.get("divergencePolicy") or "").strip()
            if not re.fullmatch(re.escape(ALLOWED_BINDING_PREFIX) + r"[A-Za-z0-9_.-]+\.ya?ml", starter_template):
                raise SystemExit(
                    f"Consumer {repo} binding starterTemplate must live under {ALLOWED_BINDING_PREFIX}: {starter_template}"
                )
            if not re.fullmatch(re.escape(ALLOWED_TARGET_PREFIX) + r"[A-Za-z0-9_.-]+\.ya?ml", target_path):
                raise SystemExit(
                    f"Consumer {repo} binding targetPath must live under {ALLOWED_TARGET_PREFIX}: {target_path}"
                )
            if target_path.casefold() in targets:
                raise SystemExit(f"Consumer {repo} has duplicate workflow target: {target_path}")
            targets.add(target_path.casefold())
            if divergence_policy not in {"exact", "review-only"}:
                raise SystemExit(
                    f"Consumer {repo} binding {target_path} must use divergencePolicy='exact' or 'review-only'."
                )
            binding["divergencePolicy"] = divergence_policy
            binding["starterTemplate"] = starter_template
            binding["targetPath"] = target_path
        if len({binding["divergencePolicy"] for binding in bindings}) > 1:
            raise SystemExit(f"Consumer {repo} cannot mix review-only and exact bindings.")
    return data


def run_command(cmd: list[str], cwd: Path, check: bool = True) -> str:
    completed = subprocess.run(
        cmd,
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(f"Command failed ({' '.join(cmd)}): {stderr}")
    return (completed.stdout or "").strip()


def run_git(repo_root: Path, args: list[str], check: bool = True) -> str:
    try:
        return run_command(["git", *args], cwd=repo_root, check=check)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc


def extract_pinned_refs(text: str) -> list[str]:
    refs = USES_SHA_RE.findall(text) + SHARED_REF_RE.findall(text)
    deduped: list[str] = []
    for ref in refs:
        if ref not in deduped:
            deduped.append(ref)
    return deduped


def resolve_changed_starter_templates(
    repo_root: Path,
    previous_source_commit: str,
    source_commit: str,
    manual_filters: list[str],
) -> list[str]:
    if manual_filters:
        return sorted({normalize_path(item.strip()) for item in manual_filters if item.strip()})

    zero = "0" * 40
    if not previous_source_commit or previous_source_commit == zero:
        paths = run_git(repo_root, ["ls-tree", "-r", "--name-only", source_commit, "--", ALLOWED_BINDING_PREFIX])
        return sorted(path for path in paths.splitlines() if path.endswith((".yml", ".yaml")))

    out = run_git(
        repo_root,
        [
            "diff",
            "--name-only",
            "--no-renames",
            previous_source_commit, source_commit,
            "--",
            "templates/starter-workflows/*.yml",
            "templates/starter-workflows/*.yaml",
        ],
    )
    return sorted(normalize_path(line.strip()) for line in out.splitlines() if line.strip())


def repo_name_from_slug(repo_slug: str) -> str:
    return repo_slug.split("/", 1)[1]


def resolve_consumer_local_repo(consumer_local_root: Path | None, repo_slug: str) -> Path | None:
    if consumer_local_root is None:
        return None
    candidate = consumer_local_root / repo_name_from_slug(repo_slug)
    if (candidate / ".git").exists():
        return candidate.resolve()
    return None


def resolve_default_branch(local_repo: Path) -> str | None:
    completed = subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD"],
        cwd=local_repo,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode == 0:
        ref = (completed.stdout or "").strip()
        prefix = "refs/remotes/origin/"
        if ref.startswith(prefix):
            return ref[len(prefix):]

    completed = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=local_repo,
        text=True,
        capture_output=True,
        check=False,
    )
    branch = (completed.stdout or "").strip()
    return branch or None


def consumer_path(repo: Path, relative: str) -> Path:
    """Refuse to read or write managed files through a checkout symlink."""
    path = repo
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        raise RuntimeError("Invalid consumer-relative path.")
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise RuntimeError("Consumer path contains a symlink.")
    return path


def classify_binding_preview(
    repo_root: Path,
    consumer_repo: Path,
    binding: dict[str, Any],
    history: StarterTemplateHistory,
) -> BindingPreview:
    starter_template = str(binding["starterTemplate"])
    target_path = str(binding["targetPath"])

    source_text = history.read_text_at_commit(history.source_commit, starter_template)
    if source_text is None:
        return BindingPreview(
            starter_template=starter_template,
            target_path=target_path,
            status="render_failed",
            message=f"Starter template not found: {starter_template}",
        )

    candidate_pinned_refs = extract_pinned_refs(source_text)
    consumer_target = consumer_path(consumer_repo, target_path)
    target_text = consumer_target.read_bytes().decode("utf-8") if consumer_target.exists() else None

    if target_text is None:
        return BindingPreview(
            starter_template=starter_template,
            target_path=target_path,
            status="candidate_create",
            message="Target workflow file is missing and would be created.",
            candidate_pinned_refs=candidate_pinned_refs,
            source_text=source_text,
        )

    current_pinned_refs = extract_pinned_refs(target_text)
    if target_text == source_text:
        return BindingPreview(
            starter_template=starter_template,
            target_path=target_path,
            status="no_change",
            message="Consumer target already matches the canonical starter template.",
            current_pinned_refs=current_pinned_refs,
            candidate_pinned_refs=candidate_pinned_refs,
            source_text=source_text,
        )

    matched_commit = history.find_matching_commit(starter_template, target_text)
    if matched_commit:
        return BindingPreview(
            starter_template=starter_template,
            target_path=target_path,
            status="candidate_update",
            message=(
                "Consumer target matches a prior canonical starter-template revision and can be updated safely. "
                f"matched_template_commit={matched_commit}"
            ),
            matched_template_commit=matched_commit,
            current_pinned_refs=current_pinned_refs,
            candidate_pinned_refs=candidate_pinned_refs,
            source_text=source_text,
        )

    return BindingPreview(
        starter_template=starter_template,
        target_path=target_path,
        status="diverged",
        message=(
            "Consumer target does not match the current or any historical revision of the registered starter template. "
            "Manual review is required before overwriting this exact-managed binding."
        ),
        current_pinned_refs=current_pinned_refs,
        candidate_pinned_refs=candidate_pinned_refs,
        source_text=source_text,
    )


def git_worktree_is_clean(repo_root: Path) -> bool:
    out = run_command(["git", "status", "--porcelain"], cwd=repo_root)
    return not out.strip()


def validate_yaml_if_possible(path: Path) -> tuple[bool, str]:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore
    except Exception:
        return True, "PyYAML unavailable, skipped YAML parse validation."

    try:
        yaml.safe_load(text)
        return True, "YAML parsed successfully."
    except Exception as exc:
        return False, f"YAML parse failed: {exc}"


def refresh_consumer_base(local_repo: Path, base_branch: str) -> None:
    if not git_worktree_is_clean(local_repo):
        raise RuntimeError("Consumer repo working tree is not clean.")
    run_command(["git", "fetch", "origin", f"refs/heads/{base_branch}"], cwd=local_repo)
    # Compare on the very same tree that will become the proposed update.
    run_command(["git", "checkout", "--detach", "FETCH_HEAD"], cwd=local_repo)


def prepare_updater_branch(local_repo: Path, base_branch: str, updater_branch: str) -> None:
    if updater_branch in {base_branch, "main", "master"}:
        raise RuntimeError("Cannot use a protected branch as an updater branch.")
    run_command(["git", "checkout", "-b", updater_branch, "HEAD"], cwd=local_repo)
    if not git_worktree_is_clean(local_repo):
        raise RuntimeError("Consumer repo working tree became dirty immediately after branch preparation.")


def fetch_remote_updater_branch_for_lease(local_repo: Path, updater_branch: str) -> None:
    subprocess.run(
        [
            "git",
            "fetch",
            "origin",
            f"{updater_branch}:refs/remotes/origin/{updater_branch}",
        ],
        cwd=local_repo,
        text=True,
        capture_output=True,
        check=False,
    )


def apply_managed_updates(repo_root: Path, local_repo: Path, bindings: list[BindingPreview]) -> list[str]:
    changed_paths: list[str] = []
    for binding in bindings:
        if binding.status not in {"candidate_create", "candidate_update"}:
            continue
        target_path = consumer_path(local_repo, binding.target_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(binding.source_text.encode("utf-8"))
        run_command(["git", "add", binding.target_path], cwd=local_repo)
        changed_paths.append(binding.target_path)
    return changed_paths


def validate_staged_targets(local_repo: Path, changed_paths: list[str]) -> tuple[bool, list[str]]:
    messages: list[str] = []
    ok = True
    for rel_path in changed_paths:
        full_path = local_repo / rel_path
        valid, message = validate_yaml_if_possible(full_path)
        messages.append(f"{rel_path}: {message}")
        if not valid:
            ok = False
    return ok, messages


def collect_binding_diff_facts(repo_root: Path, local_repo: Path, binding: BindingPreview) -> list[str]:
    source_text = binding.source_text
    target_text = (local_repo / binding.target_path).read_text(encoding="utf-8")
    facts: list[str] = []

    if binding.current_pinned_refs != binding.candidate_pinned_refs:
        facts.append(
            f"Pinned action or workflow refs differ: current={binding.current_pinned_refs or []}, candidate={binding.candidate_pinned_refs or []}."
        )

    if "uses: pullfrog/pullfrog@" in source_text:
        for setting in ("persist-credentials: false", "push: disabled", "shell: restricted", "progress_comments: disabled"):
            if setting in source_text and setting not in target_text:
                facts.append(f"The starter explicitly sets `{setting}`. The current file omits this literal setting.")

    if "ELEVATED_GITHUB_TOKEN" in source_text and "ELEVATED_GITHUB_TOKEN" not in target_text:
        facts.append("Consumer file does not pass through `ELEVATED_GITHUB_TOKEN`, while the shared starter template does.")
    if "auto_commit: true" in target_text and "auto_commit: true" not in source_text:
        facts.append("Consumer file currently forces `auto_commit: true`, while the shared starter template defers to vars/default false.")
    if "auto_push: true" in target_text and "auto_push: true" not in source_text:
        facts.append("Consumer file currently forces `auto_push: true`, while the shared starter template defers to vars/default false.")

    source_shared_lines = [line.strip() for line in source_text.splitlines() if "shared_repository_ref:" in line]
    target_shared_lines = [line.strip() for line in target_text.splitlines() if "shared_repository_ref:" in line]
    if source_shared_lines != target_shared_lines:
        facts.append(
            f"`shared_repository_ref` handling differs: current={target_shared_lines or ['<absent>']}, candidate={source_shared_lines or ['<absent>']}."
        )

    source_input_lines = [line.strip() for line in source_text.splitlines() if line.strip().startswith("shared_repository_ref:")]
    target_input_lines = [line.strip() for line in target_text.splitlines() if line.strip().startswith("shared_repository_ref:")]
    if source_input_lines != target_input_lines and any("workflow_dispatch" in text for text in [source_text, target_text]):
        facts.append("The input contract around `shared_repository_ref` differs between the consumer workflow and the shared starter template.")

    if not facts:
        facts.append("The consumer file differs from the shared starter template, but no specific high-level contract fact was extracted automatically.")
    return facts


def build_normalization_patch_text(repo_root: Path, local_repo: Path, bindings: list[BindingPreview]) -> str:
    parts: list[str] = []
    for binding in bindings:
        current_text = (local_repo / binding.target_path).read_text(encoding="utf-8").splitlines(keepends=True)
        desired_text = binding.source_text.splitlines(keepends=True)
        diff_lines = list(
            difflib.unified_diff(
                current_text,
                desired_text,
                fromfile=f"a/{binding.target_path}",
                tofile=f"b/{binding.target_path}",
                lineterm="",
            )
        )
        if diff_lines:
            parts.append("\n".join(diff_lines) + "\n")
    return "\n".join(parts)


def build_manual_review_report(
    repo_root: Path,
    local_repo: Path,
    shared_repository: str,
    source_commit: str,
    consumer: ConsumerPreview,
    diverged_bindings: list[BindingPreview],
    review_only: bool = False,
) -> str:
    lines = [
        f"# Shared workflow divergence review for `{consumer.repo}`",
        "",
        f"Shared source: `{shared_repository}` at `{source_commit}`",
        f"Target branch: `{consumer.resolved_base_branch}`",
        "",
        "## 1. Scope",
        "",
        "The comparison covers these workflow files.",
        "",
    ]
    for binding in diverged_bindings:
        lines.append(f"- `{binding.starter_template}` -> `{binding.target_path}`")

    lines.extend(["", "## 2. Verified diff facts", ""])
    for binding in diverged_bindings:
        lines.append(f"### `{binding.target_path}`")
        for fact in collect_binding_diff_facts(repo_root, local_repo, binding):
            lines.append(f"- {fact}")
        lines.append("")

    if review_only:
        lines.extend([
            "## 3. Decision for maintainers",
            "",
            "The current files differ from every revision of the listed starter paths in the selected source history.",
            "The comparison checks literal settings. Runtime defaults and repository policy may differ.",
            "",
            "Which settings should this repository keep? Would any of the starter settings warrant a separate proposal?",
            "This manual comparison leaves workflows unchanged. It does not enable automatic updates.",
        ])
        return "\n".join(lines) + "\n"

    lines.extend(
        [
            "## 3. Interpretation",
            "",
            "The updater blocked a normal sync PR because these files do not exactly match the current or registered historical starter-template path lineage.",
            "That does not prove the consumer is wrong. It means this case needs adjudication before an exact-managed overwrite is allowed.",
            "",
            "## 4. Confidence and doubts",
            "",
            "- Confidence: moderate, based on deterministic file comparison and contract-level fact extraction.",
            "- Doubt: the remaining differences may reflect either older managed lineage outside the current exact path history, or an intentional consumer-specific operational choice.",
            "",
            "## 5. Recommendation",
            "",
            "Recommendation: adjudicate manually before any normalization PR is merged.",
            "",
            "Questions to answer in review:",
            "- Which differences are intentional requirements of this repository?",
            "- Which starter settings, if any, should be proposed in a separate change?",
            "",
            "Any proposed normalization patch in this PR is optional and should be treated as review material, not as an automatically approved overwrite.",
        ]
    )
    return "\n".join(lines) + "\n"


def write_manual_review_artifacts(
    repo_root: Path,
    local_repo: Path,
    consumer: ConsumerPreview,
    diverged_bindings: list[BindingPreview],
    shared_repository: str,
    source_commit: str,
    artifact_dir: str,
    include_normalization_patch: bool,
    review_only: bool = False,
) -> tuple[list[str], str, str | None]:
    repo_name = repo_name_from_slug(consumer.repo)
    base_dir = consumer_path(local_repo, artifact_dir)
    base_dir.mkdir(parents=True, exist_ok=True)

    report_rel = normalize_path(f"{artifact_dir.rstrip('/')}/{repo_name}-shared-workflow-divergence-{source_commit[:7]}.md")
    report_path = consumer_path(local_repo, report_rel)
    if review_only and report_path.exists():
        raise RuntimeError("Refusing to replace an existing review report.")
    report_text = build_manual_review_report(
        repo_root, local_repo, shared_repository, source_commit, consumer, diverged_bindings, review_only,
    )
    report_path.write_text(report_text, encoding="utf-8")

    changed_paths = [report_rel]
    patch_rel: str | None = None
    if include_normalization_patch:
        patch_rel = normalize_path(f"{artifact_dir.rstrip('/')}/{repo_name}-shared-workflow-normalization-{source_commit[:7]}.patch")
        patch_path = consumer_path(local_repo, patch_rel)
        patch_text = build_normalization_patch_text(repo_root, local_repo, diverged_bindings)
        patch_path.write_text(patch_text, encoding="utf-8")
        changed_paths.append(patch_rel)

    for rel_path in changed_paths:
        run_command(["git", "add", rel_path], cwd=local_repo)
    return changed_paths, report_rel, patch_rel


def build_pr_title(shared_repository: str, source_commit: str) -> str:
    return f"chore(ci): sync shared workflows from {shared_repository}@{source_commit[:7]}"


def build_commit_message(shared_repository: str, source_commit: str) -> str:
    return build_pr_title(shared_repository, source_commit)


def build_pr_body(
    shared_repository: str,
    source_commit: str,
    consumer: ConsumerPreview,
    validation_messages: list[str],
) -> str:
    lines = [
        f"Sync shared workflows from `{shared_repository}` at `{source_commit}`.",
        "",
        f"Target branch: `{consumer.resolved_base_branch}`",
        "",
        "Updated bindings:",
    ]
    for binding in consumer.bindings:
        if binding.status not in {"candidate_create", "candidate_update"}:
            continue
        lines.append(f"- `{binding.starter_template}` -> `{binding.target_path}`")
        if binding.matched_template_commit:
            lines.append(f"  - previous managed template revision: `{binding.matched_template_commit}`")
        if binding.current_pinned_refs or binding.candidate_pinned_refs:
            lines.append(
                f"  - pinned refs: before={binding.current_pinned_refs or []} after={binding.candidate_pinned_refs or []}"
            )
    lines.extend(["", "Validation:"])
    lines.extend(f"- {message}" for message in validation_messages)
    lines.extend(["", "If this causes trouble, this PR is safe to revert."])
    return "\n".join(lines) + "\n"


def build_manual_review_title(shared_repository: str, source_commit: str) -> str:
    return f"docs(ci): review shared workflow divergence from {shared_repository}@{source_commit[:7]}"


def build_manual_review_body(
    shared_repository: str,
    source_commit: str,
    consumer: ConsumerPreview,
) -> str:
    lines = [
        f"This PR does **not** normalize the managed workflow files yet.",
        "",
        f"It captures a manual-review report for divergence detected while checking `{consumer.repo}` against shared starter templates from `{shared_repository}` at `{source_commit}`.",
        "",
        f"Target branch: `{consumer.resolved_base_branch}`",
        f"Review report: `{consumer.review_report_path}`" if consumer.review_report_path else "Review report: `<not generated>`",
    ]
    if consumer.normalization_patch_path:
        lines.append(f"Optional proposed normalization patch: `{consumer.normalization_patch_path}`")

    lines.extend(
        [
            "",
            "Artifact lifecycle for this PR:",
            "- These files are review scaffolding only. They are meant to support adjudication, not to become permanent runtime assets by default.",
            "- This PR should normally stay discussion-only until the reviewer decides whether to normalize the workflows or treat this repo as intentionally customized.",
            "- If normalization is approved, the preferred next step is a clean follow-up PR that changes the live `.github/workflows/` files directly, without keeping these review artifacts as long-term repo content unless there is a specific reason to archive them.",
            "- If customization is intentional, the preferred next step is to close this PR and relax or remove exact-managed treatment for these bindings rather than merging artifact-only files into the long-term branch by accident.",
            "",
            "Review focus:",
            "- Which settings must this repository keep?",
            "- Which starter settings, if any, should be proposed in a separate change?",
            "",
            "This PR is for adjudication first. Any normalization patch included here is optional review material.",
        ]
    )
    return "\n".join(lines) + "\n"


def build_manual_review_comment_body(
    repo_root: Path,
    local_repo: Path,
    shared_repository: str,
    source_commit: str,
    consumer: ConsumerPreview,
    diverged_bindings: list[BindingPreview],
    marker: str,
    include_normalization_patch: bool,
    max_patch_lines: int,
) -> str:
    lines = [
        marker,
        "## Shared workflow divergence review",
        "",
        f"Shared source: `{shared_repository}@{source_commit[:7]}`",
        f"Target branch: `{consumer.resolved_base_branch}`",
        "",
        "### Diverged bindings",
    ]

    for binding in diverged_bindings:
        lines.append(f"- `{binding.starter_template}` -> `{binding.target_path}`")

    lines.extend(["", "### Verified diff facts"])
    for binding in diverged_bindings:
        lines.append(f"- `{binding.target_path}`")
        for fact in collect_binding_diff_facts(repo_root, local_repo, binding):
            lines.append(f"  - {fact}")

    lines.extend(
        [
            "",
            "### Review questions",
            "- Which settings must this repository keep?",
            "- Which starter settings, if any, should be proposed in a separate change?",
        ]
    )

    if include_normalization_patch:
        patch_text = build_normalization_patch_text(repo_root, local_repo, diverged_bindings)
        patch_lines = patch_text.splitlines()
        line_truncated = len(patch_lines) > max_patch_lines
        if line_truncated:
            patch_text = "\n".join(patch_lines[:max_patch_lines])

        header_lines = list(lines)

        def _body_len_for_patch(pt: str, line_note: bool, size_note: bool) -> int:
            out = list(header_lines)
            out.extend(
                [
                    "",
                    "<details>",
                    "<summary>Optional normalization patch</summary>",
                    "",
                    "```diff",
                    pt,
                    "```",
                ]
            )
            if line_note:
                out.extend(
                    [
                        "",
                        "_Patch truncated by line count. Full review detail should remain available in workflow artifacts when emitted._",
                    ]
                )
            if size_note:
                out.extend(
                    [
                        "",
                        "_Patch truncated to fit GitHub issue comment size limits. Full review detail should remain available in workflow artifacts when emitted._",
                    ]
                )
            out.extend(["", "</details>"])
            out.append("")
            return len("\n".join(out) + "\n")

        size_truncated = False
        if patch_text:
            lo, hi = 0, len(patch_text)
            best = ""
            while lo <= hi:
                mid = (lo + hi) // 2
                candidate = patch_text[:mid]
                if _body_len_for_patch(candidate, line_truncated, True) <= GITHUB_ISSUE_COMMENT_BODY_CHAR_LIMIT:
                    best = candidate
                    lo = mid + 1
                else:
                    hi = mid - 1
            if best != patch_text:
                patch_text = best
                size_truncated = True

        lines.extend(
            [
                "",
                "<details>",
                "<summary>Optional normalization patch</summary>",
                "",
                "```diff",
                patch_text,
                "```",
            ]
        )
        if line_truncated:
            lines.extend(
                [
                    "",
                    "_Patch truncated by line count. Full review detail should remain available in workflow artifacts when emitted._",
                ]
            )
        if size_truncated:
            lines.extend(
                [
                    "",
                    "_Patch truncated to fit GitHub issue comment size limits. Full review detail should remain available in workflow artifacts when emitted._",
                ]
            )
        lines.extend(["", "</details>"])

    lines.append("")
    return "\n".join(lines)


def command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def resolve_github_remote(local_repo: Path) -> GitHubRemote | None:
    remote_url = run_command(["git", "remote", "get-url", "origin"], cwd=local_repo, check=False).strip()
    if not remote_url:
        return None

    host: str | None = None
    owner: str | None = None
    repo: str | None = None
    embedded_token: str | None = None

    parsed = urllib.parse.urlparse(remote_url)
    if parsed.scheme in {"http", "https", "ssh"} and parsed.hostname:
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2:
            host = parsed.hostname
            owner = parts[0]
            repo = parts[1]
            if parsed.password:
                embedded_token = parsed.password
    else:
        match = re.match(r"^git@([^:]+):([^/]+)/([^/]+?)(?:\.git)?$", remote_url)
        if match:
            host, owner, repo = match.groups()

    if not host or not owner or not repo:
        return None

    if repo.endswith(".git"):
        repo = repo[:-4]
    if host == "github.com":
        api_base = "https://api.github.com"
        graphql_url = "https://api.github.com/graphql"
    else:
        api_base = f"https://{host}/api/v3"
        graphql_url = f"https://{host}/api/graphql"
    return GitHubRemote(
        host=host,
        owner=owner,
        repo=repo,
        api_base=api_base,
        graphql_url=graphql_url,
        embedded_token=embedded_token,
    )


def discover_github_token(remote: GitHubRemote | None, local_repo: Path) -> tuple[str | None, str | None]:
    for env_name in GITHUB_TOKEN_ENV_NAMES:
        value = (os.environ.get(env_name) or "").strip()
        if value:
            return value, f"env:{env_name}"

    if remote and remote.embedded_token:
        return remote.embedded_token, "git-remote-embedded"

    if command_exists("gh"):
        cmd = ["gh", "auth", "token"]
        if remote and remote.host:
            cmd.extend(["--hostname", remote.host])
        completed = subprocess.run(cmd, cwd=local_repo, text=True, capture_output=True, check=False)
        token = (completed.stdout or "").strip()
        if completed.returncode == 0 and token:
            return token, "gh-auth-token"

    if remote:
        hosts_to_try = [remote.host]
        if remote.host == "github.com":
            hosts_to_try.append("api.github.com")
        try:
            auths = netrc.netrc()
            for host in hosts_to_try:
                creds = auths.authenticators(host)
                if creds and creds[2]:
                    return creds[2], f"netrc:{host}"
        except (FileNotFoundError, netrc.NetrcParseError):
            pass

    return None, None


def github_json_request(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "cross-repo-workflow-updater",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            error_payload = json.loads(body) if body else None
        except Exception:
            error_payload = body
        detail = error_payload.get("message") if isinstance(error_payload, dict) else str(error_payload)
        if isinstance(error_payload, dict) and error_payload.get("errors"):
            detail = f"{detail}; errors={error_payload['errors']}"
        raise RuntimeError(f"GitHub API request failed ({method} {url}): {detail}") from exc
    if not body:
        return None
    try:
        return json.loads(body)
    except Exception as exc:
        raise RuntimeError(f"GitHub API returned non-JSON response for {method} {url}") from exc


def extract_pr_number_from_url(pr_url: str) -> int | None:
    match = re.search(r"/pulls?/(\d+)", pr_url)
    if not match:
        return None
    return int(match.group(1))


def _parse_github_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for segment in link_header.split(","):
        segment = segment.strip()
        if 'rel="next"' not in segment and "rel='next'" not in segment:
            continue
        start = segment.find("<")
        end = segment.find(">", start + 1)
        if start != -1 and end != -1:
            return segment[start + 1 : end]
    return None


def _github_json_get_with_link(url: str, token: str) -> tuple[Any, str | None]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "cross-repo-workflow-updater",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request) as response:
            body = response.read().decode("utf-8")
            link = response.headers.get("Link")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            error_payload = json.loads(body) if body else None
        except Exception:
            error_payload = body
        detail = error_payload.get("message") if isinstance(error_payload, dict) else str(error_payload)
        if isinstance(error_payload, dict) and error_payload.get("errors"):
            detail = f"{detail}; errors={error_payload['errors']}"
        raise RuntimeError(f"GitHub API request failed (GET {url}): {detail}") from exc
    if not body:
        return None, link
    try:
        return json.loads(body), link
    except Exception as exc:
        raise RuntimeError(f"GitHub API returned non-JSON response for GET {url}") from exc


def list_issue_comments(remote: GitHubRemote, issue_number: int, token: str) -> list[dict[str, Any]]:
    base = f"{remote.api_base}/repos/{remote.owner}/{remote.repo}/issues/{issue_number}/comments"
    url: str | None = f"{base}?per_page=100"
    merged: list[dict[str, Any]] = []
    while url:
        payload, link = _github_json_get_with_link(url, token)
        if not isinstance(payload, list):
            raise RuntimeError("Issue comment list response was not a list.")
        merged.extend(payload)
        url = _parse_github_next_link(link)
    return merged


def find_existing_managed_comment(comments: list[dict[str, Any]], marker: str) -> dict[str, Any] | None:
    for comment in comments:
        body = str(comment.get("body") or "")
        if marker in body:
            return comment
    return None


def create_issue_comment(remote: GitHubRemote, issue_number: int, body: str, token: str) -> str:
    payload = github_json_request(
        "POST",
        f"{remote.api_base}/repos/{remote.owner}/{remote.repo}/issues/{issue_number}/comments",
        token,
        {"body": body},
    )
    if not isinstance(payload, dict):
        raise RuntimeError("Issue comment create response was not an object.")
    return str(payload.get("html_url") or "")


def update_issue_comment(remote: GitHubRemote, comment_id: int, body: str, token: str) -> str:
    payload = github_json_request(
        "PATCH",
        f"{remote.api_base}/repos/{remote.owner}/{remote.repo}/issues/comments/{comment_id}",
        token,
        {"body": body},
    )
    if not isinstance(payload, dict):
        raise RuntimeError("Issue comment update response was not an object.")
    return str(payload.get("html_url") or "")


def upsert_pr_comment(local_repo: Path, pr_url: str, body: str, marker: str) -> tuple[str, str]:
    remote = resolve_github_remote(local_repo)
    if not remote:
        raise RuntimeError("Could not resolve GitHub remote for PR comment delivery.")
    token, _token_source = discover_github_token(remote, local_repo)
    if not token:
        raise RuntimeError("Could not discover GitHub token for PR comment delivery.")

    pr_number = extract_pr_number_from_url(pr_url)
    if not pr_number:
        raise RuntimeError(f"Could not parse PR number from URL: {pr_url}")

    comments = list_issue_comments(remote, pr_number, token)
    existing = find_existing_managed_comment(comments, marker)
    if existing:
        comment_id = int(existing["id"])
        url = update_issue_comment(remote, comment_id, body, token)
        return url, "rest-update"

    url = create_issue_comment(remote, pr_number, body, token)
    return url, "rest-create"


def github_graphql_request(endpoint: str, token: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    payload = github_json_request("POST", endpoint, token, {"query": query, "variables": variables})
    if not isinstance(payload, dict):
        raise RuntimeError("GitHub GraphQL response was not a JSON object.")
    if payload.get("errors"):
        raise RuntimeError(f"GitHub GraphQL request failed: {payload['errors']}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("GitHub GraphQL response did not include a data object.")
    return data


def detect_existing_pr_with_gh(local_repo: Path, updater_branch: str) -> str | None:
    completed = subprocess.run(
        ["gh", "pr", "list", "--head", updater_branch, "--state", "open", "--json", "url"],
        cwd=local_repo,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(stderr or "gh pr list failed")
    try:
        data = json.loads(completed.stdout or "[]")
    except Exception as exc:
        raise RuntimeError("gh pr list returned invalid JSON") from exc
    if isinstance(data, list) and data:
        url = data[0].get("url")
        return str(url) if url else None
    return None


def detect_existing_pr_with_rest(local_repo: Path, remote: GitHubRemote, updater_branch: str, token: str) -> str | None:
    query = urllib.parse.urlencode({"head": f"{remote.owner}:{updater_branch}", "state": "open", "per_page": 1})
    payload = github_json_request("GET", f"{remote.api_base}/repos/{remote.owner}/{remote.repo}/pulls?{query}", token)
    if isinstance(payload, list) and payload:
        url = payload[0].get("html_url") or payload[0].get("url")
        return str(url) if url else None
    return None


def detect_existing_pr_with_graphql(remote: GitHubRemote, updater_branch: str, token: str) -> str | None:
    data = github_graphql_request(
        remote.graphql_url,
        token,
        """
        query($owner: String!, $name: String!, $branch: String!) {
          repository(owner: $owner, name: $name) {
            pullRequests(states: OPEN, headRefName: $branch, first: 1) {
              nodes {
                url
              }
            }
          }
        }
        """,
        {"owner": remote.owner, "name": remote.repo, "branch": updater_branch},
    )
    repository = data.get("repository") or {}
    pull_requests = repository.get("pullRequests") or {}
    nodes = pull_requests.get("nodes") or []
    if nodes:
        url = nodes[0].get("url")
        return str(url) if url else None
    return None


def detect_existing_pr(local_repo: Path, updater_branch: str, remote: GitHubRemote | None, token: str | None) -> tuple[str | None, str | None, list[str]]:
    errors: list[str] = []

    if command_exists("gh"):
        try:
            url = detect_existing_pr_with_gh(local_repo, updater_branch)
            if url:
                return url, "gh", errors
        except RuntimeError as exc:
            errors.append(f"gh detect existing PR failed: {exc}")

    if remote and token:
        try:
            url = detect_existing_pr_with_rest(local_repo, remote, updater_branch, token)
            if url:
                return url, "rest", errors
        except RuntimeError as exc:
            errors.append(f"rest detect existing PR failed: {exc}")

        try:
            url = detect_existing_pr_with_graphql(remote, updater_branch, token)
            if url:
                return url, "graphql", errors
        except RuntimeError as exc:
            errors.append(f"graphql detect existing PR failed: {exc}")

    return None, None, errors


def create_pull_request_with_gh(
    local_repo: Path, base_branch: str, updater_branch: str, title: str, body: str, *, repo: str = "",
) -> str:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
        handle.write(body)
        body_path = handle.name
    try:
        url = run_command(
            ["gh", "pr", "create", "--base", base_branch, "--head", updater_branch, "--title", title,
             "--body-file", body_path, *(["--repo", repo] if repo else [])],
            cwd=local_repo,
        )
        return url.strip()
    finally:
        Path(body_path).unlink(missing_ok=True)


def create_pull_request_with_rest(
    local_repo: Path,
    remote: GitHubRemote,
    base_branch: str,
    updater_branch: str,
    title: str,
    body: str,
    token: str,
) -> str:
    existing = detect_existing_pr_with_rest(local_repo, remote, updater_branch, token)
    if existing:
        return existing
    payload = github_json_request(
        "POST",
        f"{remote.api_base}/repos/{remote.owner}/{remote.repo}/pulls",
        token,
        {
            "title": title,
            "head": updater_branch,
            "base": base_branch,
            "body": body,
        },
    )
    if not isinstance(payload, dict):
        raise RuntimeError("GitHub REST PR creation returned a non-object response.")
    url = payload.get("html_url") or payload.get("url")
    if not url:
        raise RuntimeError("GitHub REST PR creation did not return a PR URL.")
    return str(url)


def create_pull_request_with_graphql(
    remote: GitHubRemote,
    base_branch: str,
    updater_branch: str,
    title: str,
    body: str,
    token: str,
) -> str:
    existing = detect_existing_pr_with_graphql(remote, updater_branch, token)
    if existing:
        return existing
    repository_data = github_graphql_request(
        remote.graphql_url,
        token,
        """
        query($owner: String!, $name: String!) {
          repository(owner: $owner, name: $name) {
            id
          }
        }
        """,
        {"owner": remote.owner, "name": remote.repo},
    )
    repository = repository_data.get("repository") or {}
    repository_id = repository.get("id")
    if not repository_id:
        raise RuntimeError("GitHub GraphQL repository lookup did not return an id.")
    mutation_data = github_graphql_request(
        remote.graphql_url,
        token,
        """
        mutation(
          $repositoryId: ID!,
          $baseRefName: String!,
          $headRefName: String!,
          $title: String!,
          $body: String!
        ) {
          createPullRequest(
            input: {
              repositoryId: $repositoryId,
              baseRefName: $baseRefName,
              headRefName: $headRefName,
              title: $title,
              body: $body
            }
          ) {
            pullRequest {
              url
            }
          }
        }
        """,
        {
            "repositoryId": repository_id,
            "baseRefName": base_branch,
            "headRefName": updater_branch,
            "title": title,
            "body": body,
        },
    )
    create_pr = (mutation_data.get("createPullRequest") or {}).get("pullRequest") or {}
    url = create_pr.get("url")
    if not url:
        raise RuntimeError("GitHub GraphQL PR creation did not return a PR URL.")
    return str(url)


def create_pull_request(
    local_repo: Path, base_branch: str, updater_branch: str, title: str, body: str, *, review_repo: str = "",
) -> tuple[str, str]:
    if review_repo:
        if not command_exists("gh"):
            raise RuntimeError("Review-only publication requires the GitHub CLI.")
        if run_command(["git", "config", "--get", "remote.origin.url"], cwd=local_repo) != f"https://github.com/{review_repo}.git":
            raise RuntimeError("Review-only publication requires the registered HTTPS origin.")
        # An empty lease requires branch absence, even if another run just created it.
        lease = f"--force-with-lease=refs/heads/{updater_branch}:"
        run_command(["git", "push", lease, "--set-upstream", "origin", updater_branch], cwd=local_repo)
        return create_pull_request_with_gh(local_repo, base_branch, updater_branch, title, body, repo=review_repo), "gh"
    fetch_remote_updater_branch_for_lease(local_repo, updater_branch)
    run_command(["git", "push", "--force-with-lease", "--set-upstream", "origin", updater_branch], cwd=local_repo)
    remote = resolve_github_remote(local_repo)
    token, token_source = discover_github_token(remote, local_repo)
    existing, existing_provider, detect_errors = detect_existing_pr(local_repo, updater_branch, remote, token)
    if existing:
        suffix = f"+{token_source}" if existing_provider in {"rest", "graphql"} and token_source else ""
        return existing, f"{existing_provider}{suffix}"

    errors = list(detect_errors)

    if command_exists("gh"):
        try:
            return create_pull_request_with_gh(local_repo, base_branch, updater_branch, title, body), "gh"
        except RuntimeError as exc:
            errors.append(f"gh create PR failed: {exc}")
    else:
        errors.append("gh create PR skipped: gh not installed")

    if remote and token:
        try:
            return create_pull_request_with_rest(local_repo, remote, base_branch, updater_branch, title, body, token), f"rest+{token_source}"
        except RuntimeError as exc:
            errors.append(f"rest create PR failed: {exc}")

        try:
            return create_pull_request_with_graphql(remote, base_branch, updater_branch, title, body, token), f"graphql+{token_source}"
        except RuntimeError as exc:
            errors.append(f"graphql create PR failed: {exc}")
    else:
        if not remote:
            errors.append("API create PR skipped: could not resolve GitHub origin remote")
        if not token:
            errors.append(
                "API create PR skipped: no GitHub token found via env, embedded remote credentials, gh auth token, or netrc"
            )

    raise RuntimeError("Failed to open pull request automatically. Tried providers: " + " | ".join(errors))


def open_manual_review_pr(
    repo_root: Path,
    local_repo: Path,
    repo_slug: str,
    base_branch: str,
    updater_branch: str,
    shared_repository: str,
    source_commit: str,
    previews: list[BindingPreview],
    diverged_bindings: list[BindingPreview],
    manual_review_delivery: str,
    manual_review_artifact_dir: str,
    include_normalization_patch: bool,
    dry_run: bool,
    execute: bool,
    create_pr: bool,
    review_only: bool = False,
) -> ConsumerPreview:
    base_preview = ConsumerPreview(
        repo=repo_slug,
        resolved_base_branch=base_branch,
        status="manual_review_required",
        message=(
            f"Found {len(diverged_bindings)} diverged binding(s). "
            "No normal update PR will be created until the divergence is reviewed."
        ),
        bindings=previews,
        local_repo_path=str(local_repo),
        updater_branch=updater_branch,
        manual_review_delivery=manual_review_delivery,
    )
    if dry_run or not execute:
        base_preview.status = "would_open_manual_review_pr"
        base_preview.message = (
            f"Found {len(diverged_bindings)} diverged binding(s). "
            "A manual-review PR would be opened instead of a normal sync PR."
        )
        return base_preview

    failure_phase = "prepare"
    try:
        prepare_updater_branch(local_repo, base_branch, updater_branch)
        failure_phase = "artifacts"
        changed_paths, report_rel, patch_rel = write_manual_review_artifacts(
            repo_root=repo_root,
            local_repo=local_repo,
            consumer=base_preview,
            diverged_bindings=diverged_bindings,
            shared_repository=shared_repository,
            source_commit=source_commit,
            artifact_dir=manual_review_artifact_dir,
            include_normalization_patch=include_normalization_patch,
            review_only=review_only,
        )
        if review_only and run_command(["git", "diff", "--cached", "--name-status"], cwd=local_repo) != f"A\t{report_rel}":
            raise RuntimeError("Review-only mode may add exactly one new report.")
        if not changed_paths or not run_command(["git", "diff", "--cached", "--name-only"], cwd=local_repo, check=False).strip():
            base_preview.status = "manual_review_required"
            base_preview.message = "Manual-review artifacts produced no staged diff."
            base_preview.review_report_path = report_rel
            base_preview.normalization_patch_path = patch_rel
            return base_preview

        failure_phase = "commit"
        commit_message = build_manual_review_title(shared_repository, source_commit)
        run_command(["git", "commit", "-m", commit_message], cwd=local_repo)
        commit_sha = run_command(["git", "rev-parse", "HEAD"], cwd=local_repo)
        preview_for_pr = ConsumerPreview(
            repo=repo_slug,
            resolved_base_branch=base_branch,
            status="would_open_manual_review_pr",
            message="",
            bindings=previews,
            local_repo_path=str(local_repo),
            updater_branch=updater_branch,
            commit_sha=commit_sha,
            review_report_path=report_rel,
            normalization_patch_path=patch_rel,
            manual_review_delivery=manual_review_delivery,
        )
        if not create_pr:
            preview_for_pr.status = "committed_manual_review_no_pr"
            preview_for_pr.message = "Created a local manual-review commit but PR creation was not requested."
            return preview_for_pr

        pr_title = build_manual_review_title(shared_repository, source_commit)
        if review_only:
            pr_title = f"docs(ci): review {', '.join(Path(b.target_path).name for b in diverged_bindings)} against {shared_repository}"
            pr_body = (
                "This discussion PR adds one comparison report. The existing workflows and their triggers remain unchanged. "
                "Please close it after review unless the report belongs in this repository.\n\n"
                + consumer_path(local_repo, report_rel).read_text(encoding="utf-8")
            )
        else:
            pr_body = build_manual_review_body(shared_repository, source_commit, preview_for_pr)
        failure_phase = "pr"
        pr_url, pr_provider = create_pull_request(
            local_repo, base_branch, updater_branch, pr_title, pr_body, review_repo=repo_slug if review_only else "",
        )
        preview_for_pr.status = "manual_review_pr_opened"
        preview_for_pr.message = "Opened a manual-review PR for shared-workflow divergence."
        preview_for_pr.pull_request_url = pr_url
        preview_for_pr.pull_request_provider = pr_provider
        return preview_for_pr
    except RuntimeError as exc:
        if failure_phase == "prepare":
            err_status = "checkout_failed"
        elif failure_phase == "pr":
            err_status = "pr_creation_failed"
        else:
            err_status = "artifact_commit_failed"
        return ConsumerPreview(
            repo=repo_slug,
            resolved_base_branch=base_branch,
            status=err_status,
            message=str(exc),
            bindings=previews,
            local_repo_path=str(local_repo),
            updater_branch=updater_branch,
            manual_review_delivery=manual_review_delivery,
        )


def evaluate_consumer(
    repo_root: Path,
    consumer: dict[str, Any],
    changed_templates: set[str],
    consumer_local_root: Path | None,
    history: StarterTemplateHistory,
    source_commit: str,
    shared_repository: str,
    dry_run: bool,
    execute: bool,
    create_pr: bool,
    manual_review_on_divergence: bool,
    manual_review_delivery: str,
    manual_review_comment_marker: str,
    manual_review_max_patch_lines: int,
    manual_review_artifact_dir: str,
    include_normalization_patch: bool,
    branch_prefix: str,
    clone_consumers: bool = False,
) -> ConsumerPreview:
    repo_slug = str(consumer["repo"])
    impacted_bindings_raw = [
        binding
        for binding in consumer.get("managedBindings", [])
        if binding.get("enabled", True) and str(binding.get("starterTemplate")) in changed_templates
    ]

    if not impacted_bindings_raw:
        return ConsumerPreview(
            repo=repo_slug,
            resolved_base_branch=None,
            status="not_impacted",
            message="No enabled managed bindings were impacted by the changed starter templates.",
            bindings=[],
        )

    if clone_consumers:
        # Use a new directory. Never remove or replace an existing local checkout.
        if consumer_local_root is None:
            raise ValueError("--clone-consumers requires --consumer-local-root")
        dest = consumer_local_root / repo_name_from_slug(repo_slug)
        try:
            dest.mkdir(parents=True, exist_ok=False)
            run_command(
                ["git", "clone", "--depth", "1", "--branch", consumer["baseBranch"],
                 f"https://github.com/{repo_slug}.git", str(dest)],
                cwd=repo_root,
            )
        except (OSError, RuntimeError):
            return ConsumerPreview(repo_slug, consumer["baseBranch"], "checkout_failed",
                                   "Could not prepare a fresh consumer clone.", [])

    local_repo = resolve_consumer_local_repo(consumer_local_root, repo_slug)
    base_branch = str(consumer.get("baseBranch") or "").strip() or None
    if base_branch is None:
        if local_repo is None:
            return ConsumerPreview(
                repo=repo_slug,
                resolved_base_branch=None,
                status="branch_resolution_failed",
                message="baseBranch is omitted and no local consumer clone was available to resolve the default branch.",
                bindings=[],
            )
        base_branch = resolve_default_branch(local_repo)
        if not base_branch:
            return ConsumerPreview(
                repo=repo_slug,
                resolved_base_branch=None,
                status="branch_resolution_failed",
                message="Failed to resolve the consumer repository default branch from the local clone.",
                bindings=[],
            )

    if local_repo is None:
        bindings = [
            BindingPreview(
                starter_template=str(binding["starterTemplate"]),
                target_path=str(binding["targetPath"]),
                status="consumer_repo_unavailable",
                message="No local consumer clone was available, so content preview could not run.",
            )
            for binding in impacted_bindings_raw
        ]
        return ConsumerPreview(
            repo=repo_slug,
            resolved_base_branch=base_branch,
            status="preview_incomplete",
            message="Impacted bindings were found, but no local consumer clone was available for content preview.",
            bindings=bindings,
        )

    if execute and not dry_run and not clone_consumers:
        try:
            refresh_consumer_base(local_repo, base_branch)
        except (RuntimeError, OSError):
            return ConsumerPreview(repo_slug, base_branch, "checkout_failed", "Could not refresh a clean consumer base.", [])

    try:
        previews = [classify_binding_preview(repo_root, local_repo, binding, history) for binding in impacted_bindings_raw]
    except (RuntimeError, OSError, UnicodeError, subprocess.CalledProcessError):
        return ConsumerPreview(repo_slug, base_branch, "render_failed", "Could not read exact workflow inputs.", [])
    if any(item.status == "render_failed" for item in previews):
        return ConsumerPreview(repo_slug, base_branch, "render_failed", "A managed template is unavailable.", previews)
    candidate_bindings = [item for item in previews if item.status in {"candidate_create", "candidate_update"}]
    diverged_bindings = [item for item in previews if item.status == "diverged"]
    updater_branch = f"{branch_prefix}{source_commit[:7]}"

    review_only = impacted_bindings_raw[0]["divergencePolicy"] == "review-only"
    if review_only:
        # Even a matching historical version or deletion since preview must never produce a workflow diff.
        if not diverged_bindings:
            return ConsumerPreview(repo_slug, base_branch, "review_only_skipped",
                                   "No divergent file to review. Workflow changes are disabled.", previews)
        manual_review_delivery = "commit-artifacts"
        manual_review_artifact_dir = "docs/shared-workflow-reviews"
        include_normalization_patch = False

    if diverged_bindings and not manual_review_on_divergence:
        return ConsumerPreview(
            repo=repo_slug,
            resolved_base_branch=base_branch,
            status="manual_review_required",
            message=(
                f"Found {len(diverged_bindings)} diverged exact-managed binding(s). "
                "No normal update PR will be created until the divergence is reviewed."
            ),
            bindings=previews,
            local_repo_path=str(local_repo),
            updater_branch=updater_branch,
            manual_review_delivery=manual_review_delivery,
        )

    if diverged_bindings and manual_review_delivery == "commit-artifacts":
        return open_manual_review_pr(
            repo_root=repo_root,
            local_repo=local_repo,
            repo_slug=repo_slug,
            base_branch=base_branch,
            updater_branch=updater_branch,
            shared_repository=shared_repository,
            source_commit=source_commit,
            previews=previews,
            diverged_bindings=diverged_bindings,
            manual_review_delivery=manual_review_delivery,
            manual_review_artifact_dir=manual_review_artifact_dir,
            include_normalization_patch=include_normalization_patch,
            dry_run=dry_run,
            execute=execute,
            create_pr=create_pr,
            review_only=review_only,
        )

    if diverged_bindings and not candidate_bindings:
        if manual_review_delivery == "pr-comment":
            if dry_run or not execute:
                return ConsumerPreview(
                    repo=repo_slug,
                    resolved_base_branch=base_branch,
                    status="would_open_manual_review_pr",
                    message=(
                        f"Found {len(diverged_bindings)} diverged exact-managed binding(s). "
                        "A divergence review comment would be posted on the existing updater PR if present, "
                        "otherwise a standalone manual-review PR would be opened."
                    ),
                    bindings=previews,
                    local_repo_path=str(local_repo),
                    updater_branch=updater_branch,
                    manual_review_delivery=manual_review_delivery,
                )

            if not create_pr:
                return ConsumerPreview(repo_slug, base_branch, "manual_review_required_no_pr",
                                       "A managed comment requires explicit PR creation authority.", previews)

            remote = resolve_github_remote(local_repo)
            token, token_source = discover_github_token(remote, local_repo)
            existing_pr_url, existing_pr_provider, _detect_errors = detect_existing_pr(local_repo, updater_branch, remote, token)
            if existing_pr_url:
                provider_label = existing_pr_provider
                if provider_label in {"rest", "graphql"} and token_source:
                    provider_label = f"{provider_label}+{token_source}"
                preview = ConsumerPreview(
                    repo=repo_slug,
                    resolved_base_branch=base_branch,
                    status="manual_review_comment_posted",
                    message="Posted a divergence review comment on the existing updater PR.",
                    bindings=previews,
                    local_repo_path=str(local_repo),
                    updater_branch=updater_branch,
                    pull_request_url=existing_pr_url,
                    pull_request_provider=provider_label,
                    manual_review_delivery=manual_review_delivery,
                )
                comment_body = build_manual_review_comment_body(
                    repo_root=repo_root,
                    local_repo=local_repo,
                    shared_repository=shared_repository,
                    source_commit=source_commit,
                    consumer=preview,
                    diverged_bindings=diverged_bindings,
                    marker=manual_review_comment_marker,
                    include_normalization_patch=include_normalization_patch,
                    max_patch_lines=manual_review_max_patch_lines,
                )
                try:
                    comment_url, comment_provider = upsert_pr_comment(
                        local_repo=local_repo,
                        pr_url=existing_pr_url,
                        body=comment_body,
                        marker=manual_review_comment_marker,
                    )
                    preview.manual_review_comment_url = comment_url
                    preview.manual_review_comment_provider = comment_provider
                    return preview
                except RuntimeError as exc:
                    return ConsumerPreview(
                        repo=repo_slug,
                        resolved_base_branch=base_branch,
                        status="manual_review_comment_failed",
                        message=(
                            "Detected an existing updater PR for divergence review, but failed to post the managed "
                            f"comment: {exc}"
                        ),
                        bindings=previews,
                        local_repo_path=str(local_repo),
                        updater_branch=updater_branch,
                        pull_request_url=existing_pr_url,
                        pull_request_provider=provider_label,
                        manual_review_delivery=manual_review_delivery,
                    )

            return open_manual_review_pr(
                repo_root=repo_root,
                local_repo=local_repo,
                repo_slug=repo_slug,
                base_branch=base_branch,
                updater_branch=updater_branch,
                shared_repository=shared_repository,
                source_commit=source_commit,
                previews=previews,
                diverged_bindings=diverged_bindings,
                manual_review_delivery=manual_review_delivery,
                manual_review_artifact_dir=manual_review_artifact_dir,
                include_normalization_patch=include_normalization_patch,
                dry_run=dry_run,
                execute=execute,
                create_pr=create_pr,
            )

        return ConsumerPreview(
            repo=repo_slug,
            resolved_base_branch=base_branch,
            status="manual_review_required_no_pr",
            message=(
                f"Found {len(diverged_bindings)} diverged exact-managed binding(s), but no safe managed update PR exists. "
                "Review requires human action."
            ),
            bindings=previews,
            local_repo_path=str(local_repo),
            updater_branch=updater_branch,
            manual_review_delivery=manual_review_delivery,
        )

    if not candidate_bindings:
        return ConsumerPreview(
            repo=repo_slug,
            resolved_base_branch=base_branch,
            status="no_change",
            message="All impacted managed bindings already match the canonical starter templates.",
            bindings=previews,
            local_repo_path=str(local_repo),
            updater_branch=updater_branch,
            manual_review_delivery=manual_review_delivery,
        )

    if dry_run or not execute:
        status = "would_open_pr"
        message = f"Prepared a preview for {len(candidate_bindings)} managed workflow change(s)."
        if diverged_bindings and manual_review_on_divergence and manual_review_delivery == "pr-comment":
            status = "would_open_pr_with_manual_review_comment"
            message = (
                f"Prepared a preview for {len(candidate_bindings)} managed workflow change(s), and a managed divergence "
                "comment would be posted on the PR."
            )
        return ConsumerPreview(
            repo=repo_slug,
            resolved_base_branch=base_branch,
            status=status,
            message=message,
            bindings=previews,
            local_repo_path=str(local_repo),
            updater_branch=updater_branch,
            manual_review_delivery=manual_review_delivery,
        )

    try:
        prepare_updater_branch(local_repo, base_branch, updater_branch)
        changed_paths = apply_managed_updates(repo_root, local_repo, candidate_bindings)
        if not changed_paths:
            return ConsumerPreview(
                repo=repo_slug,
                resolved_base_branch=base_branch,
                status="no_change",
                message="No effective file changes remained after branch preparation.",
                bindings=previews,
                local_repo_path=str(local_repo),
                updater_branch=updater_branch,
                manual_review_delivery=manual_review_delivery,
            )

        valid, validation_messages = validate_staged_targets(local_repo, changed_paths)
        if not valid:
            run_command(["git", "reset", "--hard", "HEAD"], cwd=local_repo)
            return ConsumerPreview(
                repo=repo_slug,
                resolved_base_branch=base_branch,
                status="validation_failed",
                message="Validation failed for staged workflow updates.",
                bindings=previews,
                local_repo_path=str(local_repo),
                updater_branch=updater_branch,
                manual_review_delivery=manual_review_delivery,
            )

        if not run_command(["git", "diff", "--cached", "--name-only"], cwd=local_repo, check=False).strip():
            return ConsumerPreview(
                repo=repo_slug,
                resolved_base_branch=base_branch,
                status="no_change",
                message="No staged diff remained after applying managed updates.",
                bindings=previews,
                local_repo_path=str(local_repo),
                updater_branch=updater_branch,
                manual_review_delivery=manual_review_delivery,
            )

        commit_message = build_commit_message(shared_repository, source_commit)
        run_command(["git", "commit", "-m", commit_message], cwd=local_repo)
        commit_sha = run_command(["git", "rev-parse", "HEAD"], cwd=local_repo)

        if not create_pr:
            return ConsumerPreview(
                repo=repo_slug,
                resolved_base_branch=base_branch,
                status="committed_no_pr",
                message="Created a local updater commit but PR creation was not requested.",
                bindings=previews,
                local_repo_path=str(local_repo),
                updater_branch=updater_branch,
                commit_sha=commit_sha,
                manual_review_delivery=manual_review_delivery,
            )

        pr_title = build_pr_title(shared_repository, source_commit)
        pr_body = build_pr_body(
            shared_repository=shared_repository,
            source_commit=source_commit,
            consumer=ConsumerPreview(
                repo=repo_slug,
                resolved_base_branch=base_branch,
                status="would_open_pr",
                message="",
                bindings=previews,
                local_repo_path=str(local_repo),
                updater_branch=updater_branch,
                commit_sha=commit_sha,
                manual_review_delivery=manual_review_delivery,
            ),
            validation_messages=validation_messages,
        )
        pr_url, pr_provider = create_pull_request(local_repo, base_branch, updater_branch, pr_title, pr_body)
        preview = ConsumerPreview(
            repo=repo_slug,
            resolved_base_branch=base_branch,
            status="pr_opened",
            message=f"Opened PR for {len(candidate_bindings)} managed workflow change(s).",
            bindings=previews,
            local_repo_path=str(local_repo),
            updater_branch=updater_branch,
            pull_request_url=pr_url,
            pull_request_provider=pr_provider,
            commit_sha=commit_sha,
            manual_review_delivery=manual_review_delivery,
        )
        if diverged_bindings and manual_review_on_divergence and manual_review_delivery == "pr-comment":
            comment_body = build_manual_review_comment_body(
                repo_root=repo_root,
                local_repo=local_repo,
                shared_repository=shared_repository,
                source_commit=source_commit,
                consumer=preview,
                diverged_bindings=diverged_bindings,
                marker=manual_review_comment_marker,
                include_normalization_patch=include_normalization_patch,
                max_patch_lines=manual_review_max_patch_lines,
            )
            try:
                comment_url, comment_provider = upsert_pr_comment(
                    local_repo=local_repo,
                    pr_url=pr_url,
                    body=comment_body,
                    marker=manual_review_comment_marker,
                )
                preview.status = "pr_opened_with_manual_review_comment"
                preview.message = (
                    f"Opened PR for {len(candidate_bindings)} managed workflow change(s) and posted a divergence review comment."
                )
                preview.manual_review_comment_url = comment_url
                preview.manual_review_comment_provider = comment_provider
            except RuntimeError as exc:
                preview.status = "manual_review_comment_failed"
                preview.message = (
                    f"Opened PR for {len(candidate_bindings)} managed workflow change(s), but failed to post the divergence review comment: {exc}"
                )
            return preview
        return preview
    except RuntimeError as exc:
        return ConsumerPreview(
            repo=repo_slug,
            resolved_base_branch=base_branch,
            status="pr_creation_failed" if create_pr else "checkout_failed",
            message=str(exc),
            bindings=previews,
            local_repo_path=str(local_repo),
            updater_branch=updater_branch,
            manual_review_delivery=manual_review_delivery,
        )


def preview_to_dict(preview: ConsumerPreview) -> dict[str, Any]:
    return {
        "repo": preview.repo,
        "resolvedBaseBranch": preview.resolved_base_branch,
        "status": preview.status,
        "message": preview.message,
        "localRepoPath": preview.local_repo_path,
        "updaterBranch": preview.updater_branch,
        "pullRequestUrl": preview.pull_request_url,
        "pullRequestProvider": preview.pull_request_provider,
        "commitSha": preview.commit_sha,
        "reviewReportPath": preview.review_report_path,
        "normalizationPatchPath": preview.normalization_patch_path,
        "manualReviewDelivery": preview.manual_review_delivery,
        "manualReviewCommentUrl": preview.manual_review_comment_url,
        "manualReviewCommentProvider": preview.manual_review_comment_provider,
        "bindings": [
            {
                "starterTemplate": binding.starter_template,
                "targetPath": binding.target_path,
                "status": binding.status,
                "message": binding.message,
                "matchedTemplateCommit": binding.matched_template_commit,
                "currentPinnedRefs": binding.current_pinned_refs,
                "candidatePinnedRefs": binding.candidate_pinned_refs,
            }
            for binding in preview.bindings
        ],
    }


def write_summary(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    args = parse_args()
    if args.dry_run and (args.execute or args.create_pr):
        raise SystemExit("--dry-run cannot be combined with --execute or --create-pr")
    if args.clone_consumers and not args.consumer_local_root:
        raise SystemExit("--clone-consumers requires --consumer-local-root")
    if args.create_pr:
        args.execute = True

    repo_root = args.repo_root.resolve()
    manifest_path = (repo_root / args.manifest_path).resolve()
    consumer_local_root = args.consumer_local_root.resolve() if args.consumer_local_root else None
    out_summary = (repo_root / args.out_summary).resolve()

    manifest = load_manifest(manifest_path)
    args.source_commit = run_git(repo_root, ["rev-parse", "--verify", "--end-of-options", args.source_commit + "^{commit}"])
    if args.previous_source_commit and args.previous_source_commit != "0" * 40:
        args.previous_source_commit = run_git(
            repo_root, ["rev-parse", "--verify", "--end-of-options", args.previous_source_commit + "^{commit}"]
        )
    history = StarterTemplateHistory(repo_root, args.source_commit)
    changed_templates = resolve_changed_starter_templates(
        repo_root=repo_root,
        previous_source_commit=args.previous_source_commit,
        source_commit=args.source_commit,
        manual_filters=args.starter_template_filter,
    )

    consumer_filter = {item.strip() for item in args.consumer_filter if item.strip()}
    previews: list[ConsumerPreview] = []
    for consumer in manifest.get("consumers", []):
        repo_slug = str(consumer.get("repo") or "").strip()
        if consumer_filter and repo_slug not in consumer_filter:
            continue
        # Review-only registrations are dormant on push and on unscoped manual runs.
        if any(binding["divergencePolicy"] == "review-only" for binding in consumer["managedBindings"]):
            if not consumer_filter or not args.starter_template_filter:
                continue
        previews.append(
            evaluate_consumer(
                repo_root=repo_root,
                consumer=consumer,
                changed_templates=set(changed_templates),
                consumer_local_root=consumer_local_root,
                history=history,
                source_commit=args.source_commit,
                shared_repository=str(manifest.get("sharedRepository") or ""),
                dry_run=bool(args.dry_run),
                execute=bool(args.execute),
                create_pr=bool(args.create_pr),
                manual_review_on_divergence=bool(args.manual_review_on_divergence),
                manual_review_delivery=str(args.manual_review_delivery),
                manual_review_comment_marker=str(args.manual_review_comment_marker),
                manual_review_max_patch_lines=int(args.manual_review_max_patch_lines),
                manual_review_artifact_dir=str(args.manual_review_artifact_dir),
                include_normalization_patch=bool(args.include_normalization_patch),
                branch_prefix=str(args.branch_prefix),
                clone_consumers=args.clone_consumers,
            )
        )

    summary = {
        "schemaVersion": "1.0.0",
        "sharedRepository": str(manifest.get("sharedRepository") or ""),
        "sourceCommitSha": args.source_commit,
        "previousSourceCommitSha": args.previous_source_commit or None,
        "dryRun": bool(args.dry_run),
        "execute": bool(args.execute),
        "createPr": bool(args.create_pr),
        "manualReviewOnDivergence": bool(args.manual_review_on_divergence),
        "manualReviewDelivery": str(args.manual_review_delivery),
        "includeNormalizationPatch": bool(args.include_normalization_patch),
        "changedStarterTemplates": changed_templates,
        "consumers": [preview_to_dict(item) for item in previews],
        "limitations": [
            "Dry runs with --clone-consumers still read selected consumer repositories.",
            "PR creation depends on local consumer clones plus at least one working PR provider/auth path (gh, GitHub REST API token, or GitHub GraphQL token).",
        ],
    }
    write_summary(out_summary, summary)

    impacted = sum(1 for item in previews if item.status not in {"not_impacted"})
    would_open = sum(1 for item in previews if item.status in {"would_open_pr", "would_open_pr_with_manual_review_comment"})
    would_open_manual = sum(1 for item in previews if item.status == "would_open_manual_review_pr")
    opened = sum(
        1
        for item in previews
        if item.status in {"pr_opened", "manual_review_pr_opened", "pr_opened_with_manual_review_comment", "manual_review_comment_posted"}
    )
    manual_review = sum(1 for item in previews if item.status in {"manual_review_required", "manual_review_required_no_pr"})
    print(
        "Prepared cross-repo workflow update run. "
        f"changed_templates={len(changed_templates)} impacted_consumers={impacted} would_open_pr={would_open} "
        f"would_open_manual_review_pr={would_open_manual} opened_pr={opened} manual_review={manual_review} summary={out_summary}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
