"""Multi-repo fleet manifest loader, DAG validator, and airgap checker."""

from __future__ import annotations

import json
import math
import os
import re
import shlex
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.resource_lease import InvalidResourceNameError, validate_resource_name

VALID_VISIBILITIES: frozenset[str] = frozenset({"public", "private"})
VALID_STATUSES: frozenset[str] = frozenset({
    "pending",
    "open",
    "ci_green",
    "merged",
    "blocked",
    "running",
    "failed",
    "halted",
    "rolled_back",
    "skipped",
})
_PUBLIC_LEAK_FIELDS: tuple[str, ...] = ("pr_url", "branch", "remote", "path")


class FleetManifestError(ValueError):
    """Raised when a fleet manifest is malformed or fails validation."""


class FleetCycleError(FleetManifestError):
    """Raised when a dependency cycle is detected in the fleet DAG."""

    def __init__(self, message: str, cycle: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.cycle = cycle


class FleetAirgapViolationError(FleetManifestError):
    """Raised when a public repository references a private repository."""

    def __init__(
        self,
        message: str,
        violations: tuple[AirgapViolation, ...] | list[AirgapViolation] = (),
    ) -> None:
        super().__init__(message)
        self.violations = tuple(violations)


@dataclass(frozen=True)
class FleetRepo:
    """Single repository entry in a multi-repo fleet manifest."""

    name: str
    visibility: str
    depends_on: tuple[str, ...] = ()
    branch: str = ""
    pr_url: str = ""
    pr_number: int | None = None
    status: str = "pending"
    path: str = ""
    remote: str = ""
    required_leases: tuple[str, ...] = ()
    lease_ttl_seconds: float | None = None
    ci_command: tuple[str, ...] = ()
    rollback_command: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FleetManifest:
    """Collection of repositories and their dependency graph."""

    repos: tuple[FleetRepo, ...]
    name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def by_name(self) -> dict[str, FleetRepo]:
        """Return a mapping from repository name to :class:`FleetRepo`."""
        return {repo.name: repo for repo in self.repos}


@dataclass(frozen=True)
class AirgapViolation:
    """A single public-to-private airgap violation."""

    public_repo: str
    private_repo: str
    kind: str
    detail: str
    path: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize the violation to a JSON-compatible dictionary."""
        return {
            "public_repo": self.public_repo,
            "private_repo": self.private_repo,
            "kind": self.kind,
            "detail": self.detail,
            "path": list(self.path),
        }


@dataclass(frozen=True)
class ManifestHygieneWarning:
    """A single warning produced by enrolled-repo manifest hygiene validation."""

    repo: str
    kind: str
    reason: str
    path: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize the warning to a JSON-compatible dictionary."""
        return {
            "repo": self.repo,
            "kind": self.kind,
            "reason": self.reason,
            "path": self.path,
            "detail": self.detail,
        }


def _require_str(value: Any, field_name: str, context: str, *, allow_empty: bool = True) -> str:
    if value is None:
        if allow_empty:
            return ""
        raise FleetManifestError(f"{context}: '{field_name}' must be a non-empty string")
    if not isinstance(value, str):
        raise FleetManifestError(
            f"{context}: '{field_name}' must be a string, got {type(value).__name__}"
        )
    cleaned = value.strip()
    if not allow_empty and not cleaned:
        raise FleetManifestError(f"{context}: '{field_name}' must be a non-empty string")
    return cleaned


def _parse_required_leases(entry: dict[str, Any], ctx: str) -> tuple[str, ...]:
    deduped: list[str] = []
    seen: set[str] = set()
    for field_name in ("required_leases", "shared_resources"):
        raw = entry.get(field_name)
        if raw is None:
            continue
        if not isinstance(raw, (list, tuple)):
            raise FleetManifestError(
                f"{ctx}: '{field_name}' must be a list of strings, got {type(raw).__name__}"
            )
        for item in raw:
            res_name = _require_str(item, f"{field_name}[]", ctx, allow_empty=False)
            try:
                validated = validate_resource_name(res_name)
            except InvalidResourceNameError as exc:
                raise FleetManifestError(
                    f"{ctx}: invalid lease resource '{res_name}': {exc}"
                ) from exc
            if validated not in seen:
                seen.add(validated)
                deduped.append(validated)
    return tuple(deduped)


def _parse_lease_ttl(raw: Any, ctx: str) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise FleetManifestError(
            f"{ctx}: 'lease_ttl_seconds' must be a positive number or null, got {type(raw).__name__}"
        )
    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        raise FleetManifestError(f"{ctx}: 'lease_ttl_seconds' must be a positive finite number, got {raw!r}")
    return val


def _parse_command(raw: Any, field_name: str, ctx: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return ()
        try:
            parts = shlex.split(cleaned, posix=(os.name != "nt"))
        except ValueError as exc:
            raise FleetManifestError(f"{ctx}: invalid '{field_name}' string: {exc}") from exc
        return tuple(p for p in parts if p)
    if isinstance(raw, (list, tuple)):
        return tuple(_require_str(item, f"{field_name}[]", ctx, allow_empty=False) for item in raw)
    raise FleetManifestError(
        f"{ctx}: '{field_name}' must be a command string or list of strings, got {type(raw).__name__}"
    )


def parse_manifest(data: dict[str, Any]) -> FleetManifest:
    """Parse and structurally validate a fleet manifest dictionary."""
    if not isinstance(data, dict):
        raise FleetManifestError(f"Manifest root must be a mapping, got {type(data).__name__}")

    raw_repos = data.get("repos")
    if not isinstance(raw_repos, (list, tuple)):
        raise FleetManifestError("Manifest 'repos' must be a list of repository objects")

    manifest_name = _require_str(data.get("name", ""), "name", "Manifest")
    manifest_meta_raw = data.get("metadata", {})
    if manifest_meta_raw is None:
        manifest_meta: dict[str, Any] = {}
    elif isinstance(manifest_meta_raw, dict):
        manifest_meta = dict(manifest_meta_raw)
    else:
        raise FleetManifestError(
            f"Manifest 'metadata' must be a mapping, got {type(manifest_meta_raw).__name__}"
        )

    repos: list[FleetRepo] = []
    seen_names: set[str] = set()

    for idx, entry in enumerate(raw_repos):
        ctx = f"repos[{idx}]"
        if not isinstance(entry, dict):
            raise FleetManifestError(f"{ctx}: must be a mapping, got {type(entry).__name__}")

        name = _require_str(entry.get("name"), "name", ctx, allow_empty=False)
        if name in seen_names:
            raise FleetManifestError(f"{ctx}: duplicate repository name '{name}'")
        seen_names.add(name)
        ctx = f"repo '{name}'"

        visibility = _require_str(entry.get("visibility"), "visibility", ctx, allow_empty=False).lower()
        if visibility not in VALID_VISIBILITIES:
            allowed = ", ".join(sorted(VALID_VISIBILITIES))
            raise FleetManifestError(
                f"{ctx}: invalid visibility '{visibility}' (expected one of: {allowed})"
            )

        raw_status = entry.get("status", "pending")
        status = _require_str(raw_status if raw_status is not None else "pending", "status", ctx, allow_empty=False).lower()
        if status not in VALID_STATUSES:
            allowed = ", ".join(sorted(VALID_STATUSES))
            raise FleetManifestError(
                f"{ctx}: invalid status '{status}' (expected one of: {allowed})"
            )

        raw_deps = entry.get("depends_on", ())
        if raw_deps is None:
            deps: tuple[str, ...] = ()
        elif isinstance(raw_deps, (list, tuple)):
            deduped: list[str] = []
            seen_deps: set[str] = set()
            for dep in raw_deps:
                dep_name = _require_str(dep, "depends_on[]", ctx, allow_empty=False)
                if dep_name not in seen_deps:
                    seen_deps.add(dep_name)
                    deduped.append(dep_name)
            deps = tuple(deduped)
        else:
            raise FleetManifestError(
                f"{ctx}: 'depends_on' must be a list of strings, got {type(raw_deps).__name__}"
            )

        pr_number_raw = entry.get("pr_number")
        if pr_number_raw is None:
            pr_number: int | None = None
        elif isinstance(pr_number_raw, int) and not isinstance(pr_number_raw, bool):
            pr_number = pr_number_raw
        else:
            raise FleetManifestError(
                f"{ctx}: 'pr_number' must be an integer or null, got {type(pr_number_raw).__name__}"
            )

        repo_meta_raw = entry.get("metadata", {})
        if repo_meta_raw is None:
            repo_meta: dict[str, Any] = {}
        elif isinstance(repo_meta_raw, dict):
            repo_meta = dict(repo_meta_raw)
        else:
            raise FleetManifestError(
                f"{ctx}: 'metadata' must be a mapping, got {type(repo_meta_raw).__name__}"
            )

        repos.append(
            FleetRepo(
                name=name,
                visibility=visibility,
                depends_on=deps,
                branch=_require_str(entry.get("branch", ""), "branch", ctx),
                pr_url=_require_str(entry.get("pr_url", ""), "pr_url", ctx),
                pr_number=pr_number,
                status=status,
                path=_require_str(entry.get("path", ""), "path", ctx),
                remote=_require_str(entry.get("remote", ""), "remote", ctx),
                required_leases=_parse_required_leases(entry, ctx),
                lease_ttl_seconds=_parse_lease_ttl(entry.get("lease_ttl_seconds"), ctx),
                ci_command=_parse_command(entry.get("ci_command"), "ci_command", ctx),
                rollback_command=_parse_command(entry.get("rollback_command"), "rollback_command", ctx),
                metadata=repo_meta,
            )
        )

    return FleetManifest(repos=tuple(repos), name=manifest_name, metadata=manifest_meta)


def load_manifest(path: str | Path) -> FleetManifest:
    """Load and parse a JSON (or optional YAML) fleet manifest file."""
    manifest_path = Path(path)
    if not manifest_path.is_file():
        raise FleetManifestError(f"Manifest file not found: {manifest_path}")

    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FleetManifestError(f"Failed to read manifest '{manifest_path}': {exc}") from exc

    suffix = manifest_path.suffix.lower()
    if suffix in {".yaml", ".yml"}:
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:
            raise FleetManifestError(
                f"YAML manifest '{manifest_path}' requires PyYAML to be installed"
            ) from exc
        try:
            parsed = yaml.safe_load(raw_text)
        except Exception as exc:
            raise FleetManifestError(f"Invalid YAML in manifest '{manifest_path}': {exc}") from exc
    else:
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise FleetManifestError(f"Invalid JSON in manifest '{manifest_path}': {exc}") from exc

    if not isinstance(parsed, dict):
        raise FleetManifestError(
            f"Manifest '{manifest_path}' root must be a JSON/YAML object, got {type(parsed).__name__}"
        )

    return parse_manifest(parsed)


def validate_dag(manifest: FleetManifest) -> None:
    """Validate that all dependencies exist and the fleet graph is acyclic."""
    by_name = manifest.by_name()

    for repo_name in sorted(by_name):
        repo = by_name[repo_name]
        for dep in sorted(repo.depends_on):
            if dep not in by_name:
                raise FleetManifestError(
                    f"Repository '{repo.name}' depends on unknown repository '{dep}'"
                )

    # 0 = unvisited, 1 = visiting, 2 = visited
    state: dict[str, int] = {name: 0 for name in by_name}
    stack: list[str] = []
    stack_index: dict[str, int] = {}

    def _dfs(node: str) -> None:
        state[node] = 1
        stack_index[node] = len(stack)
        stack.append(node)
        for dep in sorted(by_name[node].depends_on):
            dep_state = state[dep]
            if dep_state == 1:
                cycle = tuple(stack[stack_index[dep] :] + [dep])
                raise FleetCycleError(
                    f"Cycle detected in fleet DAG: {' -> '.join(cycle)}",
                    cycle=cycle,
                )
            if dep_state == 0:
                _dfs(dep)
        stack.pop()
        stack_index.pop(node, None)
        state[node] = 2

    for repo_name in sorted(by_name):
        if state[repo_name] == 0:
            _dfs(repo_name)


def _normalize_path_text(value: str) -> str:
    return value.strip().replace("\\", "/").rstrip("/").lower()


def _iter_metadata_strings(value: Any, prefix: str = "metadata") -> list[tuple[str, str]]:
    """Recursively yield ``(dotted_field_path, text)`` pairs from metadata."""
    items: list[tuple[str, str]] = []
    if isinstance(value, str):
        if value:
            items.append((prefix, value))
    elif isinstance(value, dict):
        for k in sorted(value, key=lambda x: str(x)):
            k_str = str(k)
            key_path = f"{prefix}.{k_str}"
            if k_str:
                items.append((f"{key_path}[key]", k_str))
            items.extend(_iter_metadata_strings(value[k], key_path))
    elif isinstance(value, (list, tuple, set)):
        for i, item in enumerate(value):
            items.extend(_iter_metadata_strings(item, f"{prefix}[{i}]"))
    return items


def check_airgap(manifest: FleetManifest) -> list[AirgapViolation]:
    """Run fail-closed public-to-private airgap checks across dependencies and metadata."""
    by_name = manifest.by_name()
    public_repos = sorted((r for r in manifest.repos if r.visibility == "public"), key=lambda r: r.name)
    private_repos = sorted((r for r in manifest.repos if r.visibility == "private"), key=lambda r: r.name)
    if not public_repos or not private_repos:
        return []

    violations: list[AirgapViolation] = []
    seen_keys: set[tuple[str, str, str, str]] = set()

    def _add(violation: AirgapViolation) -> None:
        key = (violation.public_repo, violation.private_repo, violation.kind, violation.detail)
        if key not in seen_keys:
            seen_keys.add(key)
            violations.append(violation)

    # 1. Direct and transitive public -> private dependency checks (BFS for shortest path).
    for pub in public_repos:
        visited: set[str] = {pub.name}
        queue: deque[tuple[str, tuple[str, ...]]] = deque()
        for dep in sorted(pub.depends_on):
            if dep in by_name and dep not in visited:
                visited.add(dep)
                queue.append((dep, (pub.name, dep)))

        while queue:
            current_name, dep_path = queue.popleft()
            current_repo = by_name[current_name]
            if current_repo.visibility == "private":
                kind = "direct_dependency" if len(dep_path) == 2 else "transitive_dependency"
                _add(
                    AirgapViolation(
                        public_repo=pub.name,
                        private_repo=current_repo.name,
                        kind=kind,
                        detail=(
                            f"Public repo '{pub.name}' has {kind.replace('_', ' ')} "
                            f"on private repo '{current_repo.name}' via {' -> '.join(dep_path)}"
                        ),
                        path=dep_path,
                    )
                )
            for next_dep in sorted(current_repo.depends_on):
                if next_dep in by_name and next_dep not in visited:
                    visited.add(next_dep)
                    queue.append((next_dep, dep_path + (next_dep,)))

    # 2. Metadata / PR field leak checks from public repos to private repo names/paths/remotes.
    private_name_patterns: list[tuple[FleetRepo, re.Pattern[str], str, str]] = []
    for priv in private_repos:
        pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(priv.name)}(?![A-Za-z0-9_-])", re.IGNORECASE)
        norm_path = _normalize_path_text(priv.path) if priv.path else ""
        norm_remote = priv.remote.strip().lower() if priv.remote else ""
        private_name_patterns.append((priv, pattern, norm_path, norm_remote))

    for pub in public_repos:
        fields: list[tuple[str, str]] = []
        for field_name in _PUBLIC_LEAK_FIELDS:
            val = getattr(pub, field_name, "")
            if val:
                fields.append((field_name, val))
        fields.extend(_iter_metadata_strings(pub.metadata))

        for field_path, text in fields:
            norm_text = _normalize_path_text(text)
            low_text = text.strip().lower()
            for priv, name_pat, priv_norm_path, priv_norm_remote in private_name_patterns:
                if priv_norm_path and priv_norm_path in norm_text:
                    _add(
                        AirgapViolation(
                            public_repo=pub.name,
                            private_repo=priv.name,
                            kind="private_path_leak",
                            detail=(
                                f"Public repo '{pub.name}' field '{field_path}' references "
                                f"private repo '{priv.name}' local path"
                            ),
                            path=(pub.name, field_path),
                        )
                    )
                elif priv_norm_remote and priv_norm_remote in low_text:
                    _add(
                        AirgapViolation(
                            public_repo=pub.name,
                            private_repo=priv.name,
                            kind="metadata_leak",
                            detail=(
                                f"Public repo '{pub.name}' field '{field_path}' references "
                                f"private repo '{priv.name}' remote"
                            ),
                            path=(pub.name, field_path),
                        )
                    )
                elif name_pat.search(text):
                    _add(
                        AirgapViolation(
                            public_repo=pub.name,
                            private_repo=priv.name,
                            kind="metadata_leak",
                            detail=(
                                f"Public repo '{pub.name}' field '{field_path}' references "
                                f"private repo '{priv.name}'"
                            ),
                            path=(pub.name, field_path),
                        )
                    )

    violations.sort(key=lambda v: (v.public_repo, v.private_repo, v.kind, v.detail))
    return violations


def plan_waves(manifest: FleetManifest) -> list[list[str]]:
    """Compute deterministic sorted topological rollout waves (Wave 0 = roots)."""
    validate_dag(manifest)
    by_name = manifest.by_name()
    if not by_name:
        return []

    in_degree: dict[str, int] = {name: len(repo.depends_on) for name, repo in by_name.items()}
    dependents: dict[str, list[str]] = {name: [] for name in by_name}
    for name, repo in by_name.items():
        for dep in repo.depends_on:
            dependents[dep].append(name)

    waves: list[list[str]] = []
    ready = sorted(name for name, deg in in_degree.items() if deg == 0)

    while ready:
        waves.append(ready)
        next_ready: list[str] = []
        for node in ready:
            for child in dependents[node]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_ready.append(child)
        ready = sorted(next_ready)

    return waves


def transitive_dependents(manifest: FleetManifest, roots: Iterable[str]) -> list[str]:
    """Return a deterministic sorted list of all downstream repos transitively depending on ``roots``."""
    by_name = manifest.by_name()
    root_set = set(roots)
    dependents: dict[str, list[str]] = {name: [] for name in by_name}
    for name, repo in by_name.items():
        for dep in repo.depends_on:
            if dep in dependents:
                dependents[dep].append(name)

    visited: set[str] = set()
    queue: deque[str] = deque(name for name in sorted(root_set) if name in by_name)
    while queue:
        current = queue.popleft()
        for child in sorted(dependents.get(current, ())):
            if child not in visited:
                visited.add(child)
                queue.append(child)

    return sorted(visited - root_set)


def validate_manifest_hygiene(
    manifest: FleetManifest,
    *,
    check_paths: bool = True,
) -> dict[str, Any]:
    """Validate enrolled-repo manifest hygiene without mutating the manifest.

    Returns a deterministic report dictionary containing active/skipped repo lists
    and structured warnings.
    """
    warnings: list[ManifestHygieneWarning] = []
    active_repos: list[str] = []
    skipped_repos: list[str] = []
    path_owners: dict[str, list[str]] = {}

    for repo in sorted(manifest.repos, key=lambda r: r.name):
        raw_path = repo.path.strip()
        if not raw_path:
            warnings.append(
                ManifestHygieneWarning(
                    repo=repo.name,
                    kind="missing_path",
                    reason="path_not_configured",
                    path="",
                    detail=f"Repository '{repo.name}' has no path configured",
                )
            )
            active_repos.append(repo.name)
            continue

        norm_path = _normalize_path_text(raw_path)
        path_owners.setdefault(norm_path, []).append(repo.name)

        if check_paths:
            repo_path = Path(raw_path)
            if not repo_path.exists():
                warnings.append(
                    ManifestHygieneWarning(
                        repo=repo.name,
                        kind="stale_path",
                        reason="path_does_not_exist",
                        path=raw_path,
                        detail=f"Repository '{repo.name}' path does not exist: {raw_path}",
                    )
                )
                skipped_repos.append(repo.name)
                continue
            if not repo_path.is_dir():
                warnings.append(
                    ManifestHygieneWarning(
                        repo=repo.name,
                        kind="invalid_path",
                        reason="path_is_not_directory",
                        path=raw_path,
                        detail=f"Repository '{repo.name}' path is not a directory: {raw_path}",
                    )
                )
                skipped_repos.append(repo.name)
                continue

        active_repos.append(repo.name)

    for norm_path, owners in sorted(path_owners.items()):
        if len(owners) > 1:
            sorted_owners = sorted(owners)
            for owner in sorted_owners:
                others = ", ".join(name for name in sorted_owners if name != owner)
                warnings.append(
                    ManifestHygieneWarning(
                        repo=owner,
                        kind="duplicate_path",
                        reason="duplicate_normalized_path",
                        path=norm_path,
                        detail=(
                            f"Repository '{owner}' shares normalized path '{norm_path}' "
                            f"with: {others}"
                        ),
                    )
                )

    warnings.sort(key=lambda w: (w.repo, w.kind, w.reason, w.path, w.detail))
    active_sorted = sorted(active_repos)
    skipped_sorted = sorted(skipped_repos)
    has_blocking = any(w.kind in {"stale_path", "invalid_path"} for w in warnings)

    return {
        "ok": not has_blocking,
        "repo_count": len(manifest.repos),
        "active_count": len(active_sorted),
        "skipped_count": len(skipped_sorted),
        "active_repos": active_sorted,
        "skipped_repos": skipped_sorted,
        "warnings": [w.to_dict() for w in warnings],
    }


def prune_stale_manifest_repos(
    manifest: FleetManifest,
    *,
    check_paths: bool = True,
) -> tuple[FleetManifest, dict[str, Any]]:
    """Return a pruned :class:`FleetManifest` excluding skipped stale/invalid repos.

    Any ``depends_on`` references to skipped repos are stripped from remaining
    repos and recorded as ``dangling_dependency`` warnings in the returned report.
    """
    report = validate_manifest_hygiene(manifest, check_paths=check_paths)
    skipped_set = set(report["skipped_repos"])
    if not skipped_set:
        return manifest, report

    extra_warnings: list[ManifestHygieneWarning] = []
    pruned_repos: list[FleetRepo] = []
    for repo in manifest.repos:
        if repo.name in skipped_set:
            continue
        kept_deps: list[str] = []
        for dep in repo.depends_on:
            if dep in skipped_set:
                extra_warnings.append(
                    ManifestHygieneWarning(
                        repo=repo.name,
                        kind="dangling_dependency",
                        reason="dependency_pruned",
                        path=repo.path,
                        detail=(
                            f"Stripped dependency '{dep}' from repository '{repo.name}' "
                            f"because '{dep}' was pruned"
                        ),
                    )
                )
            else:
                kept_deps.append(dep)
        if len(kept_deps) != len(repo.depends_on):
            pruned_repos.append(
                FleetRepo(
                    name=repo.name,
                    visibility=repo.visibility,
                    depends_on=tuple(kept_deps),
                    branch=repo.branch,
                    pr_url=repo.pr_url,
                    pr_number=repo.pr_number,
                    status=repo.status,
                    path=repo.path,
                    remote=repo.remote,
                    required_leases=repo.required_leases,
                    lease_ttl_seconds=repo.lease_ttl_seconds,
                    ci_command=repo.ci_command,
                    rollback_command=repo.rollback_command,
                    metadata=dict(repo.metadata),
                )
            )
        else:
            pruned_repos.append(repo)

    if extra_warnings:
        combined = list(report["warnings"]) + [w.to_dict() for w in extra_warnings]
        combined.sort(key=lambda w: (w["repo"], w["kind"], w["reason"], w["path"], w["detail"]))
        report = dict(report)
        report["warnings"] = combined

    pruned_manifest = FleetManifest(
        repos=tuple(pruned_repos),
        name=manifest.name,
        metadata=dict(manifest.metadata),
    )
    return pruned_manifest, report


__all__ = [
    "VALID_STATUSES",
    "VALID_VISIBILITIES",
    "AirgapViolation",
    "FleetAirgapViolationError",
    "FleetCycleError",
    "FleetManifest",
    "FleetManifestError",
    "FleetRepo",
    "ManifestHygieneWarning",
    "check_airgap",
    "load_manifest",
    "parse_manifest",
    "plan_waves",
    "prune_stale_manifest_repos",
    "transitive_dependents",
    "validate_dag",
    "validate_manifest_hygiene",
]
