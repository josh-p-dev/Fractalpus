"""Dataclass models and stack-signal constants for squad speciation."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from fractalpus.specialization import SquadBlueprintV1

SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        ".worktrees",
        "node_modules",
        "__pycache__",
        "target",
        "dist",
        "build",
        ".venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)

EXT_TO_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".rs": "rust",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".java": "java",
    ".kt": "kotlin",
    ".swift": "swift",
    ".rb": "ruby",
    ".php": "php",
    ".sh": "shell",
    ".ps1": "powershell",
    ".sql": "sql",
    ".gd": "gdscript",
    ".tscn": "gdscript",
    ".blood": "blood",
}

KNOWN_MANIFESTS: frozenset[str] = frozenset(
    {
        "Cargo.toml",
        "wrangler.toml",
        "wrangler.jsonc",
        "pyproject.toml",
        "package.json",
        "tsconfig.json",
        "go.mod",
        "Dockerfile",
        "project.godot",
        "package.blood",
    }
)

SLUG_RE = re.compile(r"[^a-z0-9]+")
TOKEN_RE = re.compile(r"[a-z0-9_]+")

WIN32_GH_TOKENS: tuple[str, ...] = (
    "win32",
    "ghost_hands",
    "uia",
    "hwnd",
    "user32",
    "windows_sys",
    "desktop",
    "sendinput",
    "ghost_hands",
)
CLOUDFLARE_TOKENS: tuple[str, ...] = (
    "wrangler",
    "workers",
    "worker",
    "cloudflare",
    "durable_object",
    "durable-object",
    "durableobject",
    "d1",
    "r2",
    "kv_namespace",
    "kv",
)
SECURITY_TOKENS: tuple[str, ...] = (
    "auth",
    "crypto",
    "firewall",
    "shield",
    "policy",
    "security",
    "redteam",
    "sandbox",
    "rbac",
    "jwt",
    "secret",
)
GODOT_TOKENS: tuple[str, ...] = (
    "godot",
    "gdscript",
    "tscn",
    "tres",
    "project.godot",
    "scenes",
    "autoload",
)
BLOOD_TOKENS: tuple[str, ...] = (
    "blood",
    "package.blood",
    "blood_native",
    "blood-native",
)
GENERIC_DIRS: frozenset[str] = frozenset(
    {
        "src",
        "lib",
        "app",
        "apps",
        "packages",
        "pkg",
        "internal",
        "cmd",
        "scripts",
        "tests",
        "test",
        "docs",
        "doc",
        "config",
        "configs",
        "tools",
        "bin",
        "assets",
        "static",
        "public",
        "examples",
    }
)

GENERIC_SLOT_SUFFIXES: frozenset[str] = frozenset(
    {
        "architect",
        "builder",
        "builder-core",
        "coordinator",
        "integrator",
        "mutation_verifier",
        "researcher",
        "skeptic",
        "verifier",
    }
)


@dataclass(frozen=True)
class StackTelemetry:
    """Observed repository stack, domain, and subsystem telemetry."""

    repo_root: str
    file_count: int
    extension_counts: dict[str, int]
    manifests: tuple[str, ...]
    top_dirs: tuple[str, ...]
    detected_languages: tuple[str, ...]
    detected_domains: tuple[str, ...]
    domain_files: dict[str, tuple[str, ...]]
    signals: tuple[str, ...]
    scanned_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "file_count": int(self.file_count),
            "extension_counts": dict(self.extension_counts),
            "manifests": list(self.manifests),
            "top_dirs": list(self.top_dirs),
            "detected_languages": list(self.detected_languages),
            "detected_domains": list(self.detected_domains),
            "domain_files": {k: list(v) for k, v in self.domain_files.items()},
            "signals": list(self.signals),
            "scanned_utc": self.scanned_utc,
        }


@dataclass(frozen=True)
class SquadFitnessMetrics:
    """Empirical fitness and Wilson CI metrics for a squad blueprint."""

    squad_id: str
    n_attempts: int
    n_verified: int
    pass_rate: float
    wilson_ci_low: float
    wilson_ci_high: float
    solo_baseline_pass_rate: float
    solo_baseline_wilson_low: float
    synergy_lift: float
    mean_cost_usd: float
    mean_latency_sec: float
    promote_eligible: bool
    prune_eligible: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "squad_id": self.squad_id,
            "n_attempts": int(self.n_attempts),
            "n_verified": int(self.n_verified),
            "pass_rate": float(self.pass_rate),
            "wilson_ci_low": float(self.wilson_ci_low),
            "wilson_ci_high": float(self.wilson_ci_high),
            "solo_baseline_pass_rate": float(self.solo_baseline_pass_rate),
            "solo_baseline_wilson_low": float(self.solo_baseline_wilson_low),
            "synergy_lift": float(self.synergy_lift),
            "mean_cost_usd": float(self.mean_cost_usd),
            "mean_latency_sec": float(self.mean_latency_sec),
            "promote_eligible": bool(self.promote_eligible),
            "prune_eligible": bool(self.prune_eligible),
        }


@dataclass(frozen=True)
class JevClusteringReceipt:
    """Honest receipt for optional hosted Jev domain clustering."""

    live_called: bool
    status: str
    model: str
    call_id: str | None
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: float | None
    estimated_cost_usd: float | None
    pricing_basis: str
    receipts_path: str | None
    receipt_verified: bool
    cluster_scores: dict[str, float] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "live_called": bool(self.live_called),
            "status": self.status,
            "model": self.model,
            "call_id": self.call_id,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "latency_ms": self.latency_ms,
            "estimated_cost_usd": self.estimated_cost_usd,
            "pricing_basis": self.pricing_basis,
            "receipts_path": self.receipts_path,
            "receipt_verified": bool(self.receipt_verified),
            "cluster_scores": {k: float(v) for k, v in self.cluster_scores.items()},
            "error": self.error,
        }


@dataclass(frozen=True)
class SpeciationAction:
    """Audit record for a single speciation lifecycle decision."""

    action_type: str
    squad_id: str
    reason: str
    parent_squad_sha256: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_type": self.action_type,
            "squad_id": self.squad_id,
            "reason": self.reason,
            "parent_squad_sha256": self.parent_squad_sha256,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class SpeciationReport:
    """Full report returned by a speciation cycle."""

    schema_version: str
    repo_root: str
    telemetry: StackTelemetry
    outcomes_count: int
    jev_receipt: JevClusteringReceipt
    birthed_ids: tuple[str, ...]
    promoted_ids: tuple[str, ...]
    split_ids: tuple[str, ...]
    pruned_ids: tuple[str, ...]
    active_squad_ids: tuple[str, ...]
    actions: tuple[SpeciationAction, ...]
    squads: tuple[SquadBlueprintV1, ...]
    persisted: bool
    store_dir: str
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "telemetry": self.telemetry.to_dict(),
            "outcomes_count": int(self.outcomes_count),
            "jev_receipt": self.jev_receipt.to_dict(),
            "birthed_ids": list(self.birthed_ids),
            "promoted_ids": list(self.promoted_ids),
            "split_ids": list(self.split_ids),
            "pruned_ids": list(self.pruned_ids),
            "active_squad_ids": list(self.active_squad_ids),
            "actions": [a.to_dict() for a in self.actions],
            "squads": [s.to_dict() for s in self.squads],
            "persisted": bool(self.persisted),
            "store_dir": self.store_dir,
            "created_utc": self.created_utc,
        }
