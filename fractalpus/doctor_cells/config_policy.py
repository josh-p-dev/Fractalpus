"""Doctor cell: config schema validation, topology parallelism, privacy & local gitignore checks."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from ._common import (
    _RUN_CACHE,
    _make_check,
    _read_json,
    _resolve_attr,
    _resolve_ops_dir,
    _resolve_primary_repo_root,
    windows_silent_subprocess_kwargs,
)

_LOCAL_CONFIG_GITIGNORE_PATTERNS: frozenset[str] = frozenset(
    {
        ".ops/",
        "/.ops/",
        ".ops",
        "/.ops",
        ".ops/*",
        "/.ops/*",
        ".ops/**",
        "/.ops/**",
        ".ops/fractalpus.local.json",
        "/.ops/fractalpus.local.json",
        "fractalpus.local.json",
        "*.local.json",
        "**/*.local.json",
    }
)
_OPS_GITIGNORE_PATTERNS: frozenset[str] = frozenset(
    {
        ".ops/",
        "/.ops/",
        ".ops",
        "/.ops",
        ".ops/*",
        "/.ops/*",
        ".ops/**",
        "/.ops/**",
    }
)
_CAPTURE_GITIGNORE_PATTERNS: frozenset[str] = frozenset(
    {
        ".ops/captures/",
        "/.ops/captures/",
        ".ops/captures",
        "/.ops/captures",
        ".ops/captures/*",
        "/.ops/captures/*",
        ".ops/captures/**",
        "/.ops/captures/**",
        "*.gh-capture.png",
        "*.gh-capture.mp4",
        "*.gh-capture.*",
        "gh-capture.*",
    }
)
_TOPOLOGY_PARALLELISM_KEYS: tuple[tuple[str, str, str], ...] = (
    ("topology", "max_parallel_l1", "topology.max_parallel_l1"),
    ("topology", "max_parallel_l2_per_l1", "topology.max_parallel_l2_per_l1"),
    ("topology", "max_parallel_l3_per_l2", "topology.max_parallel_l3_per_l2"),
    ("topology", "max_subagents_per_l3", "topology.max_subagents_per_l3"),
    ("topology", "max_workers_per_l2", "topology.max_workers_per_l2"),
    ("planning", "default_max_l2_per_l1", "planning.default_max_l2_per_l1"),
)


def _iter_config_layer_paths(repo_root: Path) -> list[tuple[str, Path]]:
    """Return layered config ``(label, path)`` pairs in precedence order, deduplicated."""
    candidates: list[tuple[str, Path]] = [
        ("fractalpus.config.json", repo_root / "fractalpus.config.json"),
    ]
    primary_root = _resolve_attr("_resolve_primary_repo_root", _resolve_primary_repo_root)(repo_root)
    ops_dir_fn = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)
    for fname in ("fractalpus.json", "fractalpus.local.json"):
        rel = f".ops/{fname}"
        resolved_path = ops_dir_fn(repo_root, filename=fname) / fname
        if primary_root is not None:
            candidates.append((rel, primary_root / ".ops" / fname))
        candidates.append((rel, resolved_path))

    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for rel, path in candidates:
        try:
            canon = os.path.normcase(str(path.resolve()))
        except OSError:
            canon = os.path.normcase(str(path))
        if canon in seen:
            continue
        seen.add(canon)
        out.append((rel, path))
    return out


def _load_config_layers(repo_root: Path) -> list[tuple[str, Path, dict[str, Any]]]:
    """Load valid JSON object config layers in precedence order."""
    cache = _RUN_CACHE.get()
    key = f"config_layers:{repo_root}"
    if cache is not None and key in cache:
        return cache[key]
    layers: list[tuple[str, Path, dict[str, Any]]] = []
    for rel, path in _iter_config_layer_paths(repo_root):
        if not path.is_file():
            continue
        data, err = _read_json(path)
        if err or not isinstance(data, dict):
            continue
        layers.append((rel, path, data))
    if cache is not None:
        cache[key] = layers
    return layers


def audit_topology_parallelism(repo_root: Path | str) -> dict[str, Any]:
    """Audit layered topology/planning concurrency caps (read-only)."""
    root = Path(repo_root)
    limits: dict[str, int | None] = {dotted: None for _, _, dotted in _TOPOLOGY_PARALLELISM_KEYS}
    load_layers = _resolve_attr("_load_config_layers", _load_config_layers)
    for _rel, _path, data in load_layers(root):
        for section, field, dotted in _TOPOLOGY_PARALLELISM_KEYS:
            sec_data = data.get(section)
            if not isinstance(sec_data, dict) or field not in sec_data:
                continue
            val = sec_data[field]
            if val is None or (isinstance(val, int) and not isinstance(val, bool) and val == 0):
                limits[dotted] = None
            elif isinstance(val, int) and not isinstance(val, bool) and val > 0:
                limits[dotted] = val

    custom_limits = {k: v for k, v in limits.items() if v is not None}
    all_unlimited = not custom_limits
    summary = (
        "unlimited (recommended)"
        if all_unlimited
        else "custom_limits (" + ", ".join(f"{k}={v}" for k, v in custom_limits.items()) + ")"
    )
    return {
        "mode": "unlimited (recommended)" if all_unlimited else "custom_limits",
        "all_unlimited": all_unlimited,
        "recommended": bool(all_unlimited),
        "limits": limits,
        "custom_limits": custom_limits,
        "summary": summary,
    }


def _audit_hard_privacy_gitignore(repo_root: Path) -> dict[str, Any]:
    """Check whether ``.ops/`` or capture artifacts are covered by ``.gitignore``."""
    root = Path(repo_root)
    primary_root = _resolve_attr("_resolve_primary_repo_root", _resolve_primary_repo_root)(root)
    gi_candidates: list[Path] = []
    if primary_root is not None:
        gi_candidates.append(primary_root / ".gitignore")
    gi_candidates.append(root / ".gitignore")

    seen: set[str] = set()
    ops_ignored = False
    captures_matched = False
    matched_ops: set[str] = set()
    matched_captures: set[str] = set()
    gitignore_paths: list[str] = []

    for gi in gi_candidates:
        try:
            canon = os.path.normcase(str(gi.resolve()))
        except OSError:
            canon = os.path.normcase(str(gi))
        if canon in seen:
            continue
        seen.add(canon)
        if not gi.is_file():
            continue
        gitignore_paths.append(str(gi))
        try:
            lines = gi.read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            continue
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("!"):
                neg = line[1:].strip()
                if neg in _OPS_GITIGNORE_PATTERNS:
                    ops_ignored = False
                    matched_ops.discard(neg)
                if neg in _CAPTURE_GITIGNORE_PATTERNS:
                    captures_matched = False
                    matched_captures.discard(neg)
                continue
            if line in _OPS_GITIGNORE_PATTERNS:
                ops_ignored = True
                matched_ops.add(line)
            if line in _CAPTURE_GITIGNORE_PATTERNS:
                captures_matched = True
                matched_captures.add(line)

    captures_ignored = bool(captures_matched or ops_ignored)
    matched_patterns = sorted(
        (matched_ops if ops_ignored else set()) | (matched_captures if captures_matched else set())
    )
    return {
        "covered": bool(ops_ignored or captures_ignored),
        "ops_ignored": bool(ops_ignored),
        "captures_ignored": bool(captures_ignored),
        "matched_patterns": matched_patterns,
        "gitignore_paths": gitignore_paths,
    }


def _resolve_ghost_hands_readiness() -> Any:
    fn = _resolve_attr("audit_ghost_hands_readiness", None)
    if callable(fn):
        return fn
    from .toolchains_ghost import audit_ghost_hands_readiness as _audit_gh

    return _audit_gh


def _check_config_schema_valid(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "config.schema_valid"
    errors: dict[str, str] = {}
    checked: list[str] = []
    ops_dir_fn = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)
    targets = (
        ("fractalpus.config.json", repo_root / "fractalpus.config.json"),
        (".ops/fractalpus.json", ops_dir_fn(repo_root, filename="fractalpus.json") / "fractalpus.json"),
    )
    for rel, path in targets:
        if not path.is_file():
            continue
        checked.append(rel)
        data, err = _read_json(path)
        if err:
            errors[rel] = err
        elif not isinstance(data, dict):
            errors[rel] = "top-level JSON value must be an object"

    topo_audit = _resolve_attr("audit_topology_parallelism", audit_topology_parallelism)(repo_root)
    gh_audit = _resolve_ghost_hands_readiness()(repo_root)

    if errors:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            fixable=False,
            symptom=f"Invalid config JSON: {errors}",
            root_cause="Syntax error or non-object top-level structure in config file.",
            evidence={
                "errors": errors,
                "checked": checked,
                "topology_parallelism": topo_audit,
                "ghost_hands": gh_audit,
            },
            remediation="Fix the JSON syntax/structure in the reported config file(s).",
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=f"Validated {len(checked)} config file(s); topology parallelism: {topo_audit['summary']}.",
        evidence={
            "checked": checked,
            "topology_parallelism": topo_audit,
            "ghost_hands": gh_audit,
        },
    )


def _check_config_local_gitignored(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "config.local_gitignored"
    audit_privacy = _resolve_attr("_audit_hard_privacy_gitignore", _audit_hard_privacy_gitignore)
    hard_privacy = audit_privacy(repo_root)
    ops_dir_fn = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)
    local_cfg = ops_dir_fn(repo_root, filename="fractalpus.local.json") / "fractalpus.local.json"
    if not local_cfg.is_file():
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom="No .ops/fractalpus.local.json present.",
            evidence={"hard_privacy_gitignore": hard_privacy},
        )

    owner_root = local_cfg.parent.parent
    gitignore = owner_root / ".gitignore"
    entry = ".ops/fractalpus.local.json"
    covered = False
    if gitignore.is_file():
        try:
            for raw_line in gitignore.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("!"):
                    neg = line[1:].strip()
                    if neg in _LOCAL_CONFIG_GITIGNORE_PATTERNS:
                        covered = False
                    continue
                if line in _LOCAL_CONFIG_GITIGNORE_PATTERNS:
                    covered = True
        except OSError:
            pass

    if not covered:
        try:
            proc = subprocess.run(
                ["git", "-C", str(owner_root), "check-ignore", "-q", entry],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                covered = True
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            pass

    if covered:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom=".ops/fractalpus.local.json is covered by .gitignore.",
            evidence={"hard_privacy_gitignore": hard_privacy},
        )

    if ctx["apply_fix"]:
        try:
            existing = gitignore.read_text(encoding="utf-8") if gitignore.is_file() else ""
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            gitignore.write_text(f"{existing}{sep}{entry}\n", encoding="utf-8", newline="\n")
            return _make_check(
                cid,
                severity="WARN",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom=f"Appended {entry} to .gitignore.",
                root_cause="Local override config existed without a .gitignore entry.",
                evidence={"gitignore": str(gitignore), "hard_privacy_gitignore": audit_privacy(repo_root)},
            )
        except OSError as exc:
            return _make_check(
                cid,
                severity="WARN",
                status="warn",
                fixable=True,
                symptom=f"Failed to update .gitignore: {exc}",
                evidence={"gitignore": str(gitignore), "hard_privacy_gitignore": hard_privacy},
                remediation=f"Add `{entry}` to .gitignore manually.",
            )

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=".ops/fractalpus.local.json is not listed in .gitignore.",
        root_cause="Missing .gitignore entry risks committing local overrides.",
        evidence={"gitignore": str(gitignore), "hard_privacy_gitignore": hard_privacy},
        remediation="fractalpus doctor --fix --check config.local_gitignored",
    )


def audit_overdrive_config_policy(repo_root: Path | str) -> dict[str, Any]:
    """Audit layered Overdrive config policy without mutating host state (read-only)."""
    root = Path(repo_root)
    load_layers = _resolve_attr("_load_config_layers", _load_config_layers)
    configured = False
    enabled = False
    consent_required = False
    consent_granted = False
    has_consent_granted = False
    mode_value: str | None = None
    sources: list[str] = []
    violations: list[str] = []

    for rel, _path, data in load_layers(root):
        if "overdrive" not in data:
            continue
        configured = True
        sources.append(rel)
        section = data.get("overdrive")
        if not isinstance(section, dict):
            violations.append(f"{rel}: overdrive must be a JSON object")
            continue
        if "enabled" in section:
            if not isinstance(section["enabled"], bool):
                violations.append(f"{rel}: overdrive.enabled must be a boolean")
            else:
                enabled = section["enabled"]
        if "consent_required" in section:
            if not isinstance(section["consent_required"], bool):
                violations.append(f"{rel}: overdrive.consent_required must be a boolean")
            else:
                consent_required = section["consent_required"]
        if "consent_granted" in section:
            if not isinstance(section["consent_granted"], bool):
                violations.append(f"{rel}: overdrive.consent_granted must be a boolean")
            else:
                consent_granted = section["consent_granted"]
                has_consent_granted = True
        if "mode" in section:
            mode = section["mode"]
            if not isinstance(mode, str) or not mode.strip():
                violations.append(f"{rel}: overdrive.mode must be a non-empty string")
            else:
                mode_value = mode.strip()

    if enabled and consent_required and not consent_granted:
        violations.append("overdrive.enabled=true requires consent_granted=true when consent_required=true")

    if not configured:
        consent_state = "unconfigured"
    elif consent_granted:
        consent_state = "granted"
    elif consent_required:
        consent_state = "required_pending"
    elif has_consent_granted:
        consent_state = "not_granted"
    else:
        consent_state = "not_required"

    return {
        "configured": configured,
        "enabled": enabled,
        "mode": mode_value,
        "consent_required": consent_required,
        "consent_granted": consent_granted,
        "consent_state": consent_state,
        "sources": sources,
        "violations": violations,
        "ok": not violations,
        "verification_tier": "static_config",
    }


def _check_overdrive_policy(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "config.overdrive_policy"
    audit = _resolve_attr("audit_overdrive_config_policy", audit_overdrive_config_policy)(repo_root)
    if not audit["ok"]:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            fixable=False,
            symptom=f"Overdrive policy violations: {'; '.join(audit['violations'])}",
            root_cause="Invalid or inconsistent overdrive configuration in layered config.",
            evidence=audit,
            remediation="Fix the reported overdrive config fields or grant onboarding consent before enabling.",
        )
    if audit["configured"]:
        symptom = (
            f"Overdrive config policy valid (enabled={audit['enabled']}, "
            f"consent_state={audit['consent_state']})."
        )
    else:
        symptom = "No overdrive policy configured; defaults apply."
    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=symptom,
        evidence=audit,
    )


CELL_CHECKS = {
    "config.schema_valid": _check_config_schema_valid,
    "config.local_gitignored": _check_config_local_gitignored,
    "config.overdrive_policy": _check_overdrive_policy,
}
