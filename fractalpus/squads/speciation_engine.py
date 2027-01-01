"""Horizontal + Vertical Autonomous Squad Speciation Engine.

Pure Python 3.10+ stdlib built directly on Fractalpus SSOTs:
- ``fractalpus.budget.ledger`` for hosted Jev model ID, pricing basis, and cost estimation
- ``fractalpus.specialization`` for squad/outcome models, Wilson CI, boundary firewall,
  banned-model policy, disjoint-glob checks, and atomic JSONL storage
- ``fractalpus.topology_ledger`` for canonical SHA-256 hashing
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.specialization import (
    SpecializationStore,
    SquadBlueprintV1,
    SquadMemberV1,
)
from fractalpus.specialization._helpers import (
    _globs_overlap,
    _normalize_owned_glob,
    _verify_disjoint_globs,
    normalize_task_family,
    partition_files_into_disjoint_globs,
    validate_squad_blueprint_disjointness,
)
from fractalpus.specialization.calibration import wilson_ci_95
from fractalpus.specialization.firewall import _check_overlay_boundary_firewall
from fractalpus.specialization.policy import (
    is_model_or_tier_banned,
    load_banned_models_from_config,
)
from fractalpus.squads.catalog import (
    SPECIATED_SQUAD_CATALOG,
    _invoke_squad_spec_s0,
    list_speciated_squads,
    match_lane_to_speciated_squad,
    resolve_squad_spec_s0_binary,
)
from fractalpus.topology_ledger import canonical_json_sha256

__all__ = [
    "JevClusteringReceipt",
    "SPECIATED_SQUAD_CATALOG",
    "SpeciationAction",
    "SpeciationEngine",
    "SpeciationReport",
    "SquadFitnessMetrics",
    "StackTelemetry",
    "cluster_domains_with_jev",
    "evaluate_and_promote_squad_candidate",
    "list_speciated_squads",
    "load_repo_outcomes",
    "match_lane_to_speciated_squad",
    "resolve_squad_for_task",
    "resolve_squad_spec_s0_binary",
    "run_speciation_cycle",
    "scan_repo_stack_telemetry",
    "select_complementary_roster",
]

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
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

_EXT_TO_LANGUAGE: dict[str, str] = {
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

_KNOWN_MANIFESTS: frozenset[str] = frozenset(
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

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_TOKEN_RE = re.compile(r"[a-z0-9_]+")

_WIN32_GH_TOKENS: tuple[str, ...] = (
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
_CLOUDFLARE_TOKENS: tuple[str, ...] = (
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
_SECURITY_TOKENS: tuple[str, ...] = (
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
_GODOT_TOKENS: tuple[str, ...] = (
    "godot",
    "gdscript",
    "tscn",
    "tres",
    "project.godot",
    "scenes",
    "autoload",
)
_BLOOD_TOKENS: tuple[str, ...] = (
    "blood",
    "package.blood",
    "blood_native",
    "blood-native",
)
_GENERIC_DIRS: frozenset[str] = frozenset(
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


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slugify(value: str) -> str:
    cleaned = _SLUG_RE.sub("-", str(value or "").strip().lower()).strip("-")
    return cleaned or "domain"


def _squad_id_for_domain(domain: str) -> str:
    slug = _slugify(domain)
    if slug.endswith("-squad"):
        return slug
    return f"{slug}-squad"


def _tokenize(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(str(text or "").lower()) if len(tok) >= 2}


def _as_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        val = float(value)
    except (TypeError, ValueError):
        return default
    return val if val == val and abs(val) != float("inf") else default


def _as_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(x) for x in value if str(x))
    return (str(value),)


def _normalize_rel_path(path_str: str) -> str:
    return str(path_str or "").replace("\\", "/").lstrip("./")


def _directory_glob_for_files(files: Sequence[str], fallback: str) -> str:
    """Return a clean non-overlapping glob covering a group of relative paths."""
    if not files:
        return fallback
    norm_files = sorted({_normalize_rel_path(f) for f in files if _normalize_rel_path(f)})
    if not norm_files:
        return fallback
    if len(norm_files) == 1:
        return norm_files[0]
    prefixes: list[str] = []
    for rel in norm_files:
        parts = rel.split("/")
        prefixes.append(parts[0] if len(parts) > 1 else rel)
    common = Counter(prefixes).most_common(1)[0][0]
    if "/" not in common and "." in common:
        return norm_files[0]
    return f"{common}/**"


def _emit_squad_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"squads:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _emit_speciation_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    return _emit_squad_decision_effect(
        organ_id="fractalpus.squads.speciation_engine",
        action=action,
        consumer_id=consumer_id,
        activation_mechanism=activation_mechanism,
        before=before,
        after=after,
        receipt_id=receipt_id,
        effective=effective,
        crashed=crashed,
        ops_dir=ops_dir,
        detail=detail,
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


def _file_has_signal_token(rel_lower: str, tokens: Sequence[str]) -> bool:
    for tok in tokens:
        if tok in rel_lower:
            return True
    return False


def scan_repo_stack_telemetry(repo_root: str | Path) -> StackTelemetry:
    """Walk ``repo_root`` and collect stack, manifest, language, and domain signals."""
    root = Path(repo_root).resolve()
    ext_counts: Counter[str] = Counter()
    manifests: list[str] = []
    top_dirs_set: set[str] = set()
    languages_set: set[str] = set()
    signals_set: set[str] = set()
    domain_files_mut: dict[str, list[str]] = {}
    all_rel_files: list[str] = []
    subsystem_buckets: dict[str, list[str]] = {}

    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root):
            # Allow .github/workflows discovery while skipping .git/.ops/etc.
            dirnames[:] = sorted(
                d for d in dirnames if d not in _SKIP_DIRS
            )
            cur = Path(dirpath)
            rel_dir = cur.relative_to(root)
            rel_dir_posix = "" if str(rel_dir) == "." else rel_dir.as_posix()

            if rel_dir_posix == ".github/workflows":
                manifests.append(".github/workflows")
                signals_set.add("github_workflows")

            if rel_dir_posix:
                top_part = rel_dir_posix.split("/", 1)[0]
                if not top_part.startswith("."):
                    top_dirs_set.add(top_part)

            for fname in sorted(filenames):
                rel_path = f"{rel_dir_posix}/{fname}" if rel_dir_posix else fname
                rel_lower = rel_path.lower()
                all_rel_files.append(rel_path)

                if fname in _KNOWN_MANIFESTS:
                    manifests.append(rel_path)
                    signals_set.add(f"manifest:{fname.lower()}")

                ext = Path(fname).suffix.lower()
                if ext:
                    ext_counts[ext] += 1
                    lang = _EXT_TO_LANGUAGE.get(ext)
                    if lang:
                        languages_set.add(lang)

                parts = rel_path.split("/")
                if len(parts) >= 2:
                    head = parts[0]
                    if head in _GENERIC_DIRS and len(parts) >= 3:
                        bucket = f"{head}/{parts[1]}"
                    else:
                        bucket = head
                    if not bucket.startswith("."):
                        subsystem_buckets.setdefault(bucket, []).append(rel_path)

                # Rust / Win32 / Ghost Hands desktop signals
                if ext == ".rs" or fname == "Cargo.toml":
                    signals_set.add("rust")
                    domain_files_mut.setdefault("_rust", []).append(rel_path)
                if _file_has_signal_token(rel_lower, _WIN32_GH_TOKENS):
                    signals_set.add("win32_gh")
                    domain_files_mut.setdefault("_win32_gh", []).append(rel_path)

                # Cloudflare Workers signals
                if fname in ("wrangler.toml", "wrangler.jsonc") or _file_has_signal_token(
                    rel_lower, _CLOUDFLARE_TOKENS
                ):
                    signals_set.add("cloudflare_workers")
                    domain_files_mut.setdefault("_cloudflare", []).append(rel_path)

                # Security / red-team signals
                if _file_has_signal_token(rel_lower, _SECURITY_TOKENS):
                    signals_set.add("security")
                    domain_files_mut.setdefault("_security", []).append(rel_path)

                # Godot / GDScript signals
                if (
                    ext in (".gd", ".tscn", ".tres")
                    or fname == "project.godot"
                    or _file_has_signal_token(rel_lower, _GODOT_TOKENS)
                ):
                    signals_set.add("godot_gdscript")
                    domain_files_mut.setdefault("_godot", []).append(rel_path)

                # Blood native signals
                if (
                    ext == ".blood"
                    or fname == "package.blood"
                    or _file_has_signal_token(rel_lower, _BLOOD_TOKENS)
                ):
                    signals_set.add("blood_native")
                    domain_files_mut.setdefault("_blood", []).append(rel_path)

    detected_domains_list: list[str] = []
    domain_files_final: dict[str, tuple[str, ...]] = {}

    rust_files = domain_files_mut.get("_rust", [])
    win32_files = domain_files_mut.get("_win32_gh", [])
    if rust_files and win32_files:
        detected_domains_list.append("rust-win32-gh-squad")
        merged = sorted(dict.fromkeys(rust_files + win32_files))
        domain_files_final["rust-win32-gh-squad"] = tuple(merged)

    cf_files = domain_files_mut.get("_cloudflare", [])
    if cf_files:
        detected_domains_list.append("cloudflare-workers-squad")
        domain_files_final["cloudflare-workers-squad"] = tuple(sorted(dict.fromkeys(cf_files)))

    # Polyglot SWE archetype when >= 2 programming languages are present.
    if len(languages_set) >= 2:
        signals_set.add("polyglot")
        detected_domains_list.append("polyglot-swe-squad")
        domain_files_final["polyglot-swe-squad"] = tuple(sorted(all_rel_files))

    sec_files = domain_files_mut.get("_security", [])
    if sec_files:
        detected_domains_list.append("security-redteam-squad")
        domain_files_final["security-redteam-squad"] = tuple(sorted(dict.fromkeys(sec_files)))

    godot_files = domain_files_mut.get("_godot", [])
    if godot_files:
        detected_domains_list.append("godot-gdscript-squad")
        domain_files_final["godot-gdscript-squad"] = tuple(sorted(dict.fromkeys(godot_files)))

    blood_files = domain_files_mut.get("_blood", [])
    if blood_files:
        detected_domains_list.append("blood-native-squad")
        domain_files_final["blood-native-squad"] = tuple(sorted(dict.fromkeys(blood_files)))

    # Organic subsystem squads for every distinct subsystem cluster discovered.
    # No artificial cap on discovered domains.
    for bucket in sorted(subsystem_buckets):
        files_in_bucket = sorted(dict.fromkeys(subsystem_buckets[bucket]))
        if not files_in_bucket:
            continue
        leaf_name = bucket.split("/")[-1]
        if leaf_name.lower() in _GENERIC_DIRS:
            continue
        squad_name = _squad_id_for_domain(leaf_name)
        if squad_name not in domain_files_final:
            detected_domains_list.append(squad_name)
            domain_files_final[squad_name] = tuple(files_in_bucket)

    return StackTelemetry(
        repo_root=str(root),
        file_count=len(all_rel_files),
        extension_counts=dict(sorted(ext_counts.items())),
        manifests=tuple(sorted(dict.fromkeys(manifests))),
        top_dirs=tuple(sorted(top_dirs_set)),
        detected_languages=tuple(sorted(languages_set)),
        detected_domains=tuple(detected_domains_list),
        domain_files=domain_files_final,
        signals=tuple(sorted(signals_set)),
        scanned_utc=_utc_now_iso(),
    )


def _normalize_outcome_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize either a RoleOutcomeEventV1 dict or a lightweight outcome dict."""
    if "verified_pass" in row:
        verified = bool(row.get("verified_pass"))
    elif "passed" in row:
        verified = bool(row.get("passed"))
    elif "success" in row:
        verified = bool(row.get("success"))
    else:
        verified = False

    role_id = str(row.get("role_id") or row.get("squad_id") or "").strip()
    squad_id = str(row.get("squad_id") or "").strip()
    task_family = normalize_task_family(row.get("task_family"), default="general")
    raw_sem = row.get("semantic_task_family")
    sem_family = (
        normalize_task_family(raw_sem, default="general")
        if raw_sem is not None and str(raw_sem).strip()
        else ""
    )
    overlay_list = list(_as_str_tuple(row.get("overlay_ids")))
    single_overlay = str(row.get("overlay_id") or "").strip()
    if single_overlay and single_overlay not in overlay_list:
        overlay_list.append(single_overlay)
    overlay_ids = tuple(overlay_list)
    event_id = str(row.get("event_id") or "").strip()
    cost_usd = _as_float(
        row.get("token_cost_usd", row.get("cost_usd", 0.0)),
        0.0,
    )
    latency_sec = _as_float(row.get("latency_sec", 0.0), 0.0)

    normalized = dict(row)
    normalized["event_id"] = event_id
    normalized["role_id"] = role_id
    if squad_id:
        normalized["squad_id"] = squad_id
    normalized["task_family"] = task_family
    if sem_family:
        normalized["semantic_task_family"] = sem_family
    normalized["overlay_ids"] = list(overlay_ids)
    normalized["verified_pass"] = verified
    normalized["token_cost_usd"] = cost_usd
    normalized["latency_sec"] = latency_sec
    return normalized


def _read_jsonl_rows_safe(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return []
    for line in text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, Mapping):
            continue
        rows.append(_normalize_outcome_row(obj))
    return rows


def load_repo_outcomes(
    repo_root: str | Path,
    *,
    outcomes_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Load and deduplicate outcome events from repo JSONL stores."""
    root = Path(repo_root).resolve()
    if outcomes_path is not None:
        paths = [Path(outcomes_path)]
    else:
        paths = [
            root / ".ops" / "role_outcomes.jsonl",
            root / ".ops" / "specialization" / "role_outcomes.jsonl",
        ]

    merged: list[dict[str, Any]] = []
    seen_event_ids: set[str] = set()
    for p in paths:
        for row in _read_jsonl_rows_safe(p):
            eid = str(row.get("event_id") or "").strip()
            if eid:
                if eid in seen_event_ids:
                    continue
                seen_event_ids.add(eid)
            merged.append(row)
    return merged


def _verify_receipt_chain_safe(ledger: Path) -> bool:
    if not ledger.is_file():
        return False
    try:
        from fractalpus.jev_receipts import verify_receipt_chain

        result = verify_receipt_chain(ledger)
        return bool(result.get("ok")) if isinstance(result, Mapping) else bool(result)
    except Exception:
        return False


def cluster_domains_with_jev(
    telemetry: StackTelemetry,
    outcomes: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | Path,
    model: str | None = None,
    use_jev: bool | str = "auto",
    receipts_path: str | Path | None = None,
) -> JevClusteringReceipt:
    """Optionally score/cluster discovered domains via hosted Jev with receipt verification."""
    effective_model = model or HOSTED_JEV_MODEL_ID
    root = Path(repo_root).resolve()
    ledger = (
        Path(receipts_path)
        if receipts_path is not None
        else (root / ".ops" / "jev_receipts.jsonl")
    )

    if isinstance(use_jev, str):
        mode = use_jev.strip().lower()
        want_jev = mode in {"auto", "true", "1", "yes", "on", "hosted"}
        is_auto = mode == "auto"
    else:
        want_jev = bool(use_jev)
        is_auto = False

    if not want_jev:
        return JevClusteringReceipt(
            live_called=False,
            status="skipped_offline",
            model=effective_model,
            call_id=None,
            input_tokens=None,
            output_tokens=None,
            latency_ms=None,
            estimated_cost_usd=None,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            receipts_path=None,
            receipt_verified=False,
            cluster_scores={},
            error=None,
        )

    if is_auto:
        try:
            from fractalpus.specialization.jev_scorer import resolve_jev_api_key

            api_key, _key_source = resolve_jev_api_key(
                root / ".ops" / "fractalpus.local.json"
            )
        except (ImportError, OSError, ValueError):
            api_key = None
        if not api_key:
            return JevClusteringReceipt(
                live_called=False,
                status="unavailable",
                model=effective_model,
                call_id=None,
                input_tokens=None,
                output_tokens=None,
                latency_ms=None,
                estimated_cost_usd=None,
                pricing_basis=HOSTED_JEV_PRICING_BASIS,
                receipts_path=str(ledger),
                receipt_verified=False,
                cluster_scores={},
                error="jev_unkeyed",
            )

    try:
        from fractalpus.jev_adapter import ask_pack
    except Exception as exc:
        return JevClusteringReceipt(
            live_called=False,
            status="unavailable",
            model=effective_model,
            call_id=None,
            input_tokens=None,
            output_tokens=None,
            latency_ms=None,
            estimated_cost_usd=None,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            receipts_path=str(ledger),
            receipt_verified=False,
            cluster_scores={},
            error=f"{type(exc).__name__}: {exc}",
        )

    domains = list(telemetry.detected_domains)
    state = {
        "task": "squad_domain_clustering",
        "repo_root": telemetry.repo_root,
        "languages": list(telemetry.detected_languages),
        "manifests": list(telemetry.manifests),
        "signals": list(telemetry.signals),
        "domains": domains,
        "outcomes_count": len(outcomes),
    }
    questions = [
        {
            "id": f"cluster_{idx}",
            "type": "noul",
            "instructions": (
                f"Should the repository maintain an autonomous specialist squad "
                f"for domain '{dom}' given languages {list(telemetry.detected_languages)}?"
            ),
        }
        for idx, dom in enumerate(domains)
    ]
    if not questions:
        questions = [
            {
                "id": "cluster_general",
                "type": "noul",
                "instructions": "Should the repository maintain a generalist software engineering squad?",
            }
        ]

    try:
        decision = ask_pack(
            state,
            questions,
            model=effective_model,
            caller_scope="fractalpus.squads.speciation",
            receipt_ledger_path=ledger,
            emit_receipt=True,
        )
    except Exception as exc:
        return JevClusteringReceipt(
            live_called=False,
            status="fallback",
            model=effective_model,
            call_id=None,
            input_tokens=None,
            output_tokens=None,
            latency_ms=None,
            estimated_cost_usd=None,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            receipts_path=str(ledger),
            receipt_verified=_verify_receipt_chain_safe(ledger),
            cluster_scores={},
            error=f"{type(exc).__name__}: {exc}",
        )

    status = str(getattr(decision, "status", "unknown"))
    ok = status == "ok"
    call_id = getattr(decision, "call_id", None) if ok else None
    input_tokens = getattr(decision, "input_tokens", None)
    output_tokens = getattr(decision, "output_tokens", None)
    latency_ms = getattr(decision, "latency_ms", None)
    est_cost = (
        estimate_hosted_jev_cost_usd(input_tokens, output_tokens)
        if ok and (input_tokens is not None or output_tokens is not None)
        else None
    )
    receipt_verified = _verify_receipt_chain_safe(ledger)

    cluster_scores: dict[str, float] = {}
    if ok:
        answers = getattr(decision, "answers", None) or {}
        if isinstance(answers, Mapping):
            for idx, dom in enumerate(domains):
                ans = answers.get(f"cluster_{idx}")
                if isinstance(ans, Mapping):
                    score = ans.get("p_yes", ans.get("score", ans.get("confidence")))
                    if isinstance(score, (int, float)) and not isinstance(score, bool):
                        cluster_scores[dom] = max(0.0, min(1.0, float(score)))
                elif isinstance(ans, (int, float)) and not isinstance(ans, bool):
                    cluster_scores[dom] = max(0.0, min(1.0, float(ans)))

    err_msg = None
    if not ok:
        err_msg = str(
            getattr(decision, "http_error_summary", None)
            or getattr(decision, "fallback_reason", None)
            or getattr(decision, "error_code", None)
            or f"jev_status_{status}"
        )

    return JevClusteringReceipt(
        live_called=bool(ok and call_id),
        status=status,
        model=str(getattr(decision, "model", None) or effective_model),
        call_id=str(call_id) if call_id else None,
        input_tokens=int(input_tokens) if isinstance(input_tokens, int) and not isinstance(input_tokens, bool) else None,
        output_tokens=int(output_tokens) if isinstance(output_tokens, int) and not isinstance(output_tokens, bool) else None,
        latency_ms=float(latency_ms) if isinstance(latency_ms, (int, float)) and not isinstance(latency_ms, bool) else None,
        estimated_cost_usd=est_cost,
        pricing_basis=HOSTED_JEV_PRICING_BASIS,
        receipts_path=str(ledger),
        receipt_verified=receipt_verified,
        cluster_scores=cluster_scores,
        error=err_msg,
    )


def _is_glob_broader(glob_a: str, glob_b: str) -> bool:
    """Prove containment only for normalized recursive directory prefixes."""
    return glob_a != glob_b and (
        glob_a == "**" or (glob_a.endswith("/**") and glob_b.startswith(glob_a[:-2]))
    )


def _canonicalize_disjoint_globs(globs: Sequence[str]) -> tuple[str, ...]:
    """Remove proven redundancies and leave all other conflicts for the verifier."""
    cleaned: dict[str, None] = {}
    for raw_g in globs:
        norm = _normalize_owned_glob(raw_g)
        if not norm:
            continue
        if norm.endswith("/"):
            norm += "**"
        cleaned[norm] = None

    # A covering ancestor may come after two partially overlapping patterns.
    # Keep case aliases distinct so the case-insensitive verifier rejects them.
    return tuple(
        candidate for candidate in cleaned
        if not any(_is_glob_broader(other, candidate) for other in cleaned)
    )


def _derive_disjoint_builder_globs(
    squad_id: str,
    domain_files: Sequence[str],
    explicit_globs: Sequence[str] = (),
) -> list[tuple[str, tuple[str, ...]]]:
    """Partition domain files into strictly disjoint horizontal builder slices."""
    if explicit_globs:
        clean = list(_canonicalize_disjoint_globs(explicit_globs))
        if clean:
            if len(clean) == 1:
                return [("builder-core", (clean[0],))]
            slices: list[tuple[str, tuple[str, ...]]] = []
            for idx, glob_pat in enumerate(clean):
                slug = _slugify(Path(glob_pat.rstrip("/*")).name or f"slice-{idx + 1}")
                slices.append((f"builder-{slug}-{idx + 1}", (glob_pat,)))
            return slices

    base_slug = _slugify(squad_id.removesuffix("-squad"))
    return partition_files_into_disjoint_globs(
        domain_files,
        generic_dirs=_GENERIC_DIRS,
        prefix_label="builder",
        default_fallback=("builder-core", (f"src/{base_slug}/**",)),
    )


_GENERIC_SLOT_SUFFIXES: frozenset[str] = frozenset({
    "architect",
    "builder",
    "builder-core",
    "coordinator",
    "integrator",
    "mutation_verifier",
    "researcher",
    "skeptic",
    "verifier",
})


def _canon_token(value: str) -> str:
    return str(value or "").strip().lower().replace("_", "-")


def _outcome_matches_squad(outcome: Mapping[str, Any], squad: SquadBlueprintV1) -> bool:
    """Return True if an outcome event belongs to ``squad``.

    Matches by ``squad_id``, ``role_id``, ``overlay_ids`` / ``overlay_id``,
    ``semantic_task_family``, ``task_family``, and non-generic ``slot_suffix``.
    """
    sid = squad.squad_id.strip().lower()
    sid_canon = _canon_token(sid)
    role_id = str(outcome.get("role_id") or "").strip().lower()
    role_canon = _canon_token(role_id)
    out_squad_id = str(outcome.get("squad_id") or "").strip().lower()
    out_squad_canon = _canon_token(out_squad_id)
    if sid and (
        out_squad_id == sid
        or out_squad_canon == sid_canon
        or role_id == sid
        or role_canon == sid_canon
    ):
        return True
    if sid and (role_id.startswith(f"{sid}:") or role_canon.startswith(f"{sid_canon}:")):
        return True

    squad_overlays = {m.overlay_id.strip().lower() for m in squad.members if m.overlay_id}
    out_overlays = {o.strip().lower() for o in _as_str_tuple(outcome.get("overlay_ids"))}
    single_ov = str(outcome.get("overlay_id") or "").strip().lower()
    if single_ov:
        out_overlays.add(single_ov)
    if squad_overlays and out_overlays and (squad_overlays & out_overlays):
        return True

    out_slot = str(outcome.get("slot_suffix") or outcome.get("slot") or "").strip().lower()
    if out_slot:
        out_slot_canon = _canon_token(out_slot)
        for member in squad.members:
            mslot = member.slot_suffix.strip().lower()
            if not mslot:
                continue
            mslot_canon = _canon_token(mslot)
            if out_slot_canon == f"{sid_canon}:{mslot_canon}" or (
                mslot_canon not in _GENERIC_SLOT_SUFFIXES and out_slot_canon == mslot_canon
            ):
                return True

    squad_families = {f.strip().lower() for f in squad.task_families if f}
    squad_families_canon = {_canon_token(f) for f in squad_families}
    for fam_key in ("semantic_task_family", "task_family"):
        out_family = str(outcome.get(fam_key) or "").strip().lower()
        if not out_family or out_family == "general":
            continue
        if out_family in squad_families or _canon_token(out_family) in squad_families_canon:
            return True
    return False


def _squad_to_overlay_records(squad: SquadBlueprintV1) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for member in squad.members:
        records.append(
            {
                "overlay_id": member.overlay_id,
                "squad_id": squad.squad_id,
                "base_role": member.base_role,
                "domain_focus": member.domain_focus,
                "state": squad.state,
                "instructions": member.instructions_delta,
                "instructions_sha256": member.instructions_sha256,
                "firewall_receipt_sha256": squad.firewall_receipt_sha256,
                "updated_utc": squad.updated_utc or squad.created_utc,
            }
        )
    return records


class SpeciationEngine:
    """Autonomous horizontal + vertical squad speciation lifecycle engine."""

    def birth_squad(
        self,
        squad_id: str,
        *,
        domain_signature: str,
        task_families: Sequence[str] = (),
        domain_files: Sequence[str] = (),
        builder_globs: Sequence[str] = (),
        parent_squad_sha256: str = "",
        reason: str = "speciated_from_telemetry",
        state: str = "ACTIVE",
        version: str = "1.0",
        config: Mapping[str, Any] | None = None,
    ) -> SquadBlueprintV1:
        """Construct a firewall-verified horizontal + vertical ``SquadBlueprintV1``."""
        norm_id = _squad_id_for_domain(squad_id)
        policy = load_banned_models_from_config(config=config, is_child=True)
        banned_substrings: tuple[str, ...] = tuple(policy["banned_substrings"])
        tier_models: dict[str, str] = dict(policy["tier_models"])

        # Fail-closed banned-model check for all tiers used by this squad.
        for tier_key in ("l3", "worker"):
            model_name = tier_models.get(tier_key, "")
            is_banned, ban_reason = is_model_or_tier_banned(
                model_name or tier_key,
                banned_substrings,
                is_child=True,
                config=config,
            )
            if is_banned:
                raise ValueError(
                    f"Banned model policy rejected tier {tier_key!r} for squad {norm_id!r}: {ban_reason}"
                )

        families = tuple(
            dict.fromkeys(
                normalize_task_family(f, default="general")
                for f in (task_families or (norm_id.removesuffix("-squad"),))
            )
        )
        domain_label = str(domain_signature or norm_id).strip()

        builder_slices = _derive_disjoint_builder_globs(
            norm_id, domain_files, explicit_globs=builder_globs
        )
        disjoint_ok, disjoint_err = _verify_disjoint_globs(builder_slices)
        if not disjoint_ok:
            raise ValueError(f"Horizontal builder globs overlap in {norm_id!r}: {disjoint_err}")

        members_list: list[SquadMemberV1] = [
            SquadMemberV1(
                slot_suffix="architect",
                base_role="architect",
                overlay_id=f"{norm_id}:architect",
                domain_focus=f"{domain_label} architecture and interface contracts",
                owned_globs=(),
                level="L3",
                instructions_delta=(
                    f"Act as read-only L3 architect for {domain_label}. "
                    f"Partition tasks into strictly disjoint file slices and verify interface contracts."
                ),
            )
        ]

        banned_lower = tuple(
            str(b).strip().lower() for b in banned_substrings if str(b).strip()
        )

        def _describe_glob_for_prompt(glob_pat: str) -> str:
            if "*" not in glob_pat.replace("/**", "") and "?" not in glob_pat:
                desc = glob_pat.replace("/**", " directory")
            elif "/" in glob_pat and Path(glob_pat.rstrip("/")).parent.as_posix() != ".":
                desc = f"{Path(glob_pat.rstrip('/')).parent.as_posix()} files"
            else:
                desc = "assigned files"
            desc_lower = desc.lower()
            if any(b in desc_lower for b in banned_lower):
                parent = Path(glob_pat.rstrip("/")).parent.as_posix()
                if parent and parent != "." and not any(b in parent.lower() for b in banned_lower):
                    return f"{parent} directory"
                return "assigned files"
            return desc

        for suffix, globs in builder_slices:
            globs_desc = ", ".join(dict.fromkeys(_describe_glob_for_prompt(g) for g in globs))
            members_list.append(
                SquadMemberV1(
                    slot_suffix=suffix,
                    base_role="builder",
                    overlay_id=f"{norm_id}:{suffix}",
                    domain_focus=f"{domain_label} implementation ({globs_desc})",
                    owned_globs=globs,
                    level="worker",
                    instructions_delta=(
                        f"Implement scoped changes for {domain_label} strictly within assigned files "
                        f"({globs_desc}). Keep diffs minimal, typed, and verified with tests."
                    ),
                )
            )

        members_list.append(
            SquadMemberV1(
                slot_suffix="verifier",
                base_role="verifier",
                overlay_id=f"{norm_id}:verifier",
                domain_focus=f"{domain_label} independent verification",
                owned_globs=(),
                level="worker",
                instructions_delta=(
                    f"Act as independent read-only verifier for {domain_label}. "
                    f"Run targeted checks, inspect edge cases, and report objective pass or fail receipts."
                ),
            )
        )

        # Fail-closed boundary firewall check on EVERY member's instructions_delta.
        fw_receipts: list[str] = []
        for member in members_list:
            allowed, violations, receipt_sha = _check_overlay_boundary_firewall(
                f"{norm_id}:{member.slot_suffix}",
                member.instructions_delta,
                banned_models=banned_substrings,
            )
            if not allowed:
                raise ValueError(
                    f"Boundary firewall rejected {norm_id}:{member.slot_suffix}: {list(violations)}"
                )
            fw_receipts.append(receipt_sha)

        combined_fw_sha = canonical_json_sha256(
            {"squad_id": norm_id, "member_receipts": fw_receipts}
        )
        now_iso = _utc_now_iso()

        blueprint = SquadBlueprintV1(
            squad_id=norm_id,
            version=version,
            domain_signature=domain_label,
            task_families=families,
            state=state,
            topology_mode="horizontal_vertical",
            members=tuple(members_list),
            parent_squad_sha256=parent_squad_sha256,
            causal_synergy_score=0.0,
            solo_baseline_pass_rate=0.0,
            squad_pass_rate=0.0,
            evidence_count=0,
            firewall_receipt_sha256=combined_fw_sha,
            reason=reason,
            created_utc=now_iso,
            updated_utc=now_iso,
        )
        bp_valid, bp_warnings = validate_squad_blueprint_disjointness(blueprint)
        if not bp_valid:
            raise ValueError(
                f"Squad blueprint {norm_id!r} failed disjointness validation: "
                + "; ".join(bp_warnings)
            )
        _emit_speciation_decision_effect(
            action="birth_squad",
            consumer_id="squads.speciation_blueprint_consumer",
            activation_mechanism="fractalpus.squads.speciation_engine:SpeciationEngine.birth_squad",
            before=f"unborn:{norm_id}",
            after=f"birthed:{norm_id}:{state}",
            receipt_id=f"birth:{norm_id}:{blueprint.blueprint_sha256[:12]}",
            effective=True,
            detail={
                "squad_id": norm_id,
                "state": state,
                "member_count": len(blueprint.members),
            },
        )
        return blueprint

    def evaluate_squad_fitness(
        self,
        squad: SquadBlueprintV1,
        outcomes: Sequence[Mapping[str, Any]],
        *,
        solo_baseline_pass_rate: float = 0.5,
        min_evidence: int = 3,
        min_wilson_promote: float = 0.55,
    ) -> SquadFitnessMetrics:
        """Evaluate squad pass rate, Wilson CI, synergy lift, and promotion/prune eligibility."""
        if isinstance(solo_baseline_pass_rate, bool):
            raise TypeError(
                "solo_baseline_pass_rate must be a real number, not bool: "
                f"{solo_baseline_pass_rate!r}"
            )
        baseline_val = float(solo_baseline_pass_rate)
        if not math.isfinite(baseline_val) or not (0.0 <= baseline_val <= 1.0):
            raise ValueError(
                f"solo_baseline_pass_rate must be finite in [0.0, 1.0], got {solo_baseline_pass_rate!r}"
            )
        if isinstance(min_evidence, bool) or int(min_evidence) < 0:
            raise ValueError(f"min_evidence must be a non-negative int, got {min_evidence!r}")
        if isinstance(min_wilson_promote, bool):
            raise TypeError(
                f"min_wilson_promote must be a real number, not bool: {min_wilson_promote!r}"
            )
        wilson_min = float(min_wilson_promote)
        if not math.isfinite(wilson_min) or not (0.0 <= wilson_min <= 1.0):
            raise ValueError(
                f"min_wilson_promote must be finite in [0.0, 1.0], got {min_wilson_promote!r}"
            )
        matched: list[Mapping[str, Any]] = []
        solo: list[Mapping[str, Any]] = []
        for row in outcomes:
            if _outcome_matches_squad(row, squad):
                matched.append(row)
            else:
                solo.append(row)

        n_attempts = len(matched)
        n_verified = sum(1 for r in matched if bool(r.get("verified_pass")))
        pass_rate = (n_verified / n_attempts) if n_attempts > 0 else 0.0
        ci_low, ci_high = wilson_ci_95(n_verified, n_attempts)

        if solo:
            solo_n = len(solo)
            solo_ok = sum(1 for r in solo if bool(r.get("verified_pass")))
            eff_baseline = solo_ok / solo_n
            solo_ci_low, _ = wilson_ci_95(solo_ok, solo_n)
        else:
            eff_baseline = max(0.0, min(1.0, float(solo_baseline_pass_rate)))
            if n_attempts > 0:
                solo_ci_low, _ = wilson_ci_95(round(eff_baseline * n_attempts), n_attempts)
            else:
                solo_ci_low = eff_baseline

        synergy_lift = (pass_rate - eff_baseline) if n_attempts > 0 else 0.0
        mean_cost = (
            sum(_as_float(r.get("token_cost_usd", 0.0), 0.0) for r in matched) / n_attempts
            if n_attempts > 0
            else 0.0
        )
        mean_latency = (
            sum(_as_float(r.get("latency_sec", 0.0), 0.0) for r in matched) / n_attempts
            if n_attempts > 0
            else 0.0
        )

        promote_eligible = (
            n_attempts >= min_evidence
            and ci_low >= min_wilson_promote
            and pass_rate >= eff_baseline
        )
        prune_eligible = n_attempts >= min_evidence and (
            ci_high < eff_baseline or pass_rate < eff_baseline
        )

        metrics = SquadFitnessMetrics(
            squad_id=squad.squad_id,
            n_attempts=n_attempts,
            n_verified=n_verified,
            pass_rate=round(pass_rate, 6),
            wilson_ci_low=round(ci_low, 6),
            wilson_ci_high=round(ci_high, 6),
            solo_baseline_pass_rate=round(eff_baseline, 6),
            solo_baseline_wilson_low=round(solo_ci_low, 6),
            synergy_lift=round(synergy_lift, 6),
            mean_cost_usd=round(mean_cost, 6),
            mean_latency_sec=round(mean_latency, 6),
            promote_eligible=promote_eligible,
            prune_eligible=prune_eligible,
        )
        _emit_speciation_decision_effect(
            action="evaluate_squad_fitness",
            consumer_id="squads.fitness_consumer",
            activation_mechanism="fractalpus.squads.speciation_engine:SpeciationEngine.evaluate_squad_fitness",
            before=f"unevaluated:{squad.squad_id}",
            after=f"evaluated:{squad.squad_id}:promote={promote_eligible}:prune={prune_eligible}",
            receipt_id=f"fitness:{squad.squad_id}:{n_attempts}",
            effective=True,
            detail={
                "squad_id": squad.squad_id,
                "n_attempts": n_attempts,
                "promote_eligible": promote_eligible,
                "prune_eligible": prune_eligible,
            },
        )
        return metrics

    def specialize_and_split(
        self,
        squad: SquadBlueprintV1,
        outcomes: Sequence[Mapping[str, Any]],
        *,
        min_branch_evidence: int = 2,
        divergence_threshold: float = 0.25,
        config: Mapping[str, Any] | None = None,
    ) -> list[SquadBlueprintV1]:
        """Split a multi-domain squad into specialized sub-teams when outcomes diverge."""
        if isinstance(min_branch_evidence, bool) or int(min_branch_evidence) < 1:
            raise ValueError(
                f"min_branch_evidence must be an int >= 1, got {min_branch_evidence!r}"
            )
        if isinstance(divergence_threshold, bool):
            raise TypeError(
                f"divergence_threshold must be a real number, not bool: {divergence_threshold!r}"
            )
        div_val = float(divergence_threshold)
        if not math.isfinite(div_val) or not (0.0 <= div_val <= 1.0):
            raise ValueError(
                f"divergence_threshold must be finite in [0.0, 1.0], got {divergence_threshold!r}"
            )
        matched = [r for r in outcomes if _outcome_matches_squad(r, squad)]
        by_family: dict[str, list[Mapping[str, Any]]] = {}
        for row in matched:
            fam = normalize_task_family(row.get("task_family"), default="general")
            by_family.setdefault(fam, []).append(row)

        qualified = {
            fam: rows for fam, rows in by_family.items() if len(rows) >= min_branch_evidence
        }
        if len(qualified) < 2:
            return []

        rates = {
            fam: sum(1 for r in rows if bool(r.get("verified_pass"))) / len(rows)
            for fam, rows in qualified.items()
        }
        spread = max(rates.values()) - min(rates.values())
        if spread < divergence_threshold:
            return []

        children: list[SquadBlueprintV1] = []
        base_slug = squad.squad_id.removesuffix("-squad")
        for fam in sorted(qualified):
            fam_slug = _slugify(fam)
            child_id = f"{base_slug}-{fam_slug}-squad"
            child_globs = _canonicalize_disjoint_globs(
                [
                    g
                    for m in squad.members
                    if m.base_role == "builder"
                    for g in m.owned_globs
                ]
            )
            child = self.birth_squad(
                child_id,
                domain_signature=f"{squad.domain_signature}:{fam}",
                task_families=(fam,),
                builder_globs=child_globs,
                parent_squad_sha256=squad.blueprint_sha256,
                reason=f"split_from_{squad.squad_id}_spread_{round(spread, 3)}",
                state="ACTIVE",
                version="1.0",
                config=config,
            )
            children.append(child)
        if children:
            _emit_speciation_decision_effect(
                action="specialize_and_split",
                consumer_id="squads.speciation_split_consumer",
                activation_mechanism="fractalpus.squads.speciation_engine:SpeciationEngine.specialize_and_split",
                before=f"unsplit:{squad.squad_id}",
                after=f"split:{squad.squad_id}:children={len(children)}",
                receipt_id=f"split:{squad.squad_id}:{len(children)}",
                effective=True,
                detail={
                    "squad_id": squad.squad_id,
                    "children_count": len(children),
                },
            )
        return children

    def prune_underperformers(
        self,
        squads: Sequence[SquadBlueprintV1],
        fitness_by_id: Mapping[str, SquadFitnessMetrics],
        *,
        store: SpecializationStore | None = None,
        min_evidence: int = 3,
    ) -> tuple[list[SquadBlueprintV1], list[str], list[SpeciationAction]]:
        """Retire squads performing below solo baseline with sufficient evidence."""
        if isinstance(min_evidence, bool) or int(min_evidence) < 0:
            raise ValueError(f"min_evidence must be a non-negative int, got {min_evidence!r}")
        updated_squads: list[SquadBlueprintV1] = []
        pruned_ids: list[str] = []
        actions: list[SpeciationAction] = []
        now_iso = _utc_now_iso()

        for squad in squads:
            fit = fitness_by_id.get(squad.squad_id)
            should_prune = (
                squad.state != "RETIRED"
                and fit is not None
                and fit.n_attempts >= min_evidence
                and (
                    fit.wilson_ci_high < fit.solo_baseline_pass_rate
                    or fit.pass_rate < fit.solo_baseline_pass_rate
                )
            )
            if should_prune and fit is not None:
                reason = (
                    f"pruned_below_baseline(pass={fit.pass_rate:.3f},"
                    f"ci_high={fit.wilson_ci_high:.3f},"
                    f"baseline={fit.solo_baseline_pass_rate:.3f},"
                    f"n={fit.n_attempts})"
                )
                retired = SquadBlueprintV1(
                    squad_id=squad.squad_id,
                    version=squad.version,
                    domain_signature=squad.domain_signature,
                    task_families=squad.task_families,
                    state="RETIRED",
                    topology_mode=squad.topology_mode,
                    members=squad.members,
                    parent_squad_sha256=squad.parent_squad_sha256,
                    causal_synergy_score=fit.synergy_lift,
                    solo_baseline_pass_rate=fit.solo_baseline_pass_rate,
                    squad_pass_rate=fit.pass_rate,
                    evidence_count=fit.n_attempts,
                    firewall_receipt_sha256=squad.firewall_receipt_sha256,
                    reason=reason,
                    expiry_utc=squad.expiry_utc,
                    created_utc=squad.created_utc,
                    updated_utc=now_iso,
                )
                updated_squads.append(retired)
                pruned_ids.append(squad.squad_id)
                actions.append(
                    SpeciationAction(
                        action_type="prune",
                        squad_id=squad.squad_id,
                        reason=reason,
                        parent_squad_sha256=squad.blueprint_sha256,
                        details=fit.to_dict(),
                    )
                )
                if store is not None:
                    store.append_negative_ledger(
                        {
                            "event_type": "squad_pruned",
                            "squad_id": squad.squad_id,
                            "blueprint_sha256": squad.blueprint_sha256,
                            "reason": reason,
                            "fitness": fit.to_dict(),
                            "recorded_utc": now_iso,
                        }
                    )
            else:
                updated_squads.append(squad)

        if pruned_ids:
            _emit_speciation_decision_effect(
                action="prune_underperformers",
                consumer_id="squads.speciation_prune_consumer",
                activation_mechanism="fractalpus.squads.speciation_engine:SpeciationEngine.prune_underperformers",
                before=f"pool:{len(squads)}",
                after=f"pruned:{len(pruned_ids)}",
                receipt_id=f"prune:{','.join(pruned_ids)[:48]}",
                effective=True,
                detail={
                    "pruned_ids": list(pruned_ids),
                    "pruned_count": len(pruned_ids),
                },
            )

        return (updated_squads, pruned_ids, actions)

    def run_speciation_cycle(
        self,
        repo_root: str | Path,
        *,
        use_jev: bool | str = "auto",
        persist: bool = True,
        min_evidence: int = 3,
        min_wilson_promote: float = 0.55,
        outcomes_path: str | Path | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> SpeciationReport:
        """Run the full horizontal + vertical speciation lifecycle for ``repo_root``."""
        root = Path(repo_root).resolve()
        store_dir = root / ".ops" / "specialization"
        store = SpecializationStore(
            store_dir,
            resolve_worktree=False,
            auto_evolve=False,
            repo_root=root,
        )

        telemetry = scan_repo_stack_telemetry(root)
        outcomes = load_repo_outcomes(root, outcomes_path=outcomes_path)
        jev_receipt = cluster_domains_with_jev(
            telemetry,
            outcomes,
            repo_root=root,
            use_jev=use_jev,
        )

        existing_squads = store.load_squads_jsonl()
        squads_by_id: dict[str, SquadBlueprintV1] = {
            s.squad_id: s for s in existing_squads
        }

        birthed_ids: list[str] = []
        promoted_ids: list[str] = []
        split_ids: list[str] = []
        actions: list[SpeciationAction] = []

        # Pre-load banned_models substrings to silently filter built-in/discovered
        # domain templates BEFORE boundary-firewall validation (zero degraded-organ spam).
        _policy = load_banned_models_from_config(config=config, is_child=True)
        _banned_subs = tuple(
            str(b).strip().lower()
            for b in (_policy.get("banned_substrings") or ())
            if str(b).strip()
        )

        # 1. Birth missing domain squads from repository telemetry.
        for dom_squad_id in telemetry.detected_domains:
            norm_id = _squad_id_for_domain(dom_squad_id)
            if norm_id in squads_by_id:
                continue
            if _banned_subs and any(b in norm_id.lower() for b in _banned_subs):
                continue
            dom_files = telemetry.domain_files.get(dom_squad_id, ())
            fam = norm_id.removesuffix("-squad")
            new_squad = self.birth_squad(
                norm_id,
                domain_signature=norm_id,
                task_families=(fam,),
                domain_files=dom_files,
                reason="birthed_from_repo_telemetry",
                state="ACTIVE",
                config=config,
            )
            squads_by_id[norm_id] = new_squad
            birthed_ids.append(norm_id)
            actions.append(
                SpeciationAction(
                    action_type="birth",
                    squad_id=norm_id,
                    reason="birthed_from_repo_telemetry",
                    details={"file_count": len(dom_files)},
                )
            )

        # 2. Birth missing squads from distinct task_family clusters in outcomes.
        outcome_families = sorted(
            {
                normalize_task_family(r.get("task_family"), default="general")
                for r in outcomes
            }
            - {"general"}
        )
        for fam in outcome_families:
            represented = any(
                fam.lower() in {f.lower() for f in s.task_families}
                for s in squads_by_id.values()
                if s.state != "RETIRED"
            )
            if represented:
                continue
            fam_squad_id = _squad_id_for_domain(fam)
            if fam_squad_id in squads_by_id:
                continue
            if _banned_subs and any(
                b in fam_squad_id.lower() or b in fam.lower() for b in _banned_subs
            ):
                continue
            new_squad = self.birth_squad(
                fam_squad_id,
                domain_signature=fam,
                task_families=(fam,),
                domain_files=(),
                reason="birthed_from_outcome_task_family",
                state="ACTIVE",
                config=config,
            )
            squads_by_id[fam_squad_id] = new_squad
            birthed_ids.append(fam_squad_id)
            actions.append(
                SpeciationAction(
                    action_type="birth",
                    squad_id=fam_squad_id,
                    reason="birthed_from_outcome_task_family",
                    details={"task_family": fam},
                )
            )

        # 3. Evaluate fitness and promote high-performing squads.
        fitness_by_id: dict[str, SquadFitnessMetrics] = {}
        now_iso = _utc_now_iso()
        for sid, squad in list(squads_by_id.items()):
            fit = self.evaluate_squad_fitness(
                squad,
                outcomes,
                min_evidence=min_evidence,
                min_wilson_promote=min_wilson_promote,
            )
            fitness_by_id[sid] = fit
            if squad.state != "RETIRED" and fit.promote_eligible:
                if squad.state != "ACTIVE" or squad.evidence_count < min_evidence:
                    promoted_ids.append(sid)
                    actions.append(
                        SpeciationAction(
                            action_type="promote",
                            squad_id=sid,
                            reason=(
                                f"promoted(pass={fit.pass_rate:.3f},"
                                f"wilson_low={fit.wilson_ci_low:.3f},n={fit.n_attempts})"
                            ),
                            parent_squad_sha256=squad.blueprint_sha256,
                            details=fit.to_dict(),
                        )
                    )
                squads_by_id[sid] = SquadBlueprintV1(
                    squad_id=squad.squad_id,
                    version=squad.version,
                    domain_signature=squad.domain_signature,
                    task_families=squad.task_families,
                    state="ACTIVE",
                    topology_mode=squad.topology_mode,
                    members=squad.members,
                    parent_squad_sha256=squad.parent_squad_sha256,
                    causal_synergy_score=fit.synergy_lift,
                    solo_baseline_pass_rate=fit.solo_baseline_pass_rate,
                    squad_pass_rate=fit.pass_rate,
                    evidence_count=fit.n_attempts,
                    firewall_receipt_sha256=squad.firewall_receipt_sha256,
                    reason=squad.reason,
                    expiry_utc=squad.expiry_utc,
                    created_utc=squad.created_utc,
                    updated_utc=now_iso,
                )
            elif squad.state != "RETIRED":
                # Keep telemetry metrics fresh on retained squads.
                squads_by_id[sid] = SquadBlueprintV1(
                    squad_id=squad.squad_id,
                    version=squad.version,
                    domain_signature=squad.domain_signature,
                    task_families=squad.task_families,
                    state=squad.state,
                    topology_mode=squad.topology_mode,
                    members=squad.members,
                    parent_squad_sha256=squad.parent_squad_sha256,
                    causal_synergy_score=fit.synergy_lift,
                    solo_baseline_pass_rate=fit.solo_baseline_pass_rate,
                    squad_pass_rate=fit.pass_rate,
                    evidence_count=fit.n_attempts,
                    firewall_receipt_sha256=squad.firewall_receipt_sha256,
                    reason=squad.reason,
                    expiry_utc=squad.expiry_utc,
                    created_utc=squad.created_utc,
                    updated_utc=now_iso,
                )

        # 4. Specialize & split divergent multi-domain squads.
        for sid, squad in list(squads_by_id.items()):
            if squad.state == "RETIRED":
                continue
            children = self.specialize_and_split(squad, outcomes, config=config)
            for child in children:
                if child.squad_id in squads_by_id:
                    continue
                squads_by_id[child.squad_id] = child
                split_ids.append(child.squad_id)
                actions.append(
                    SpeciationAction(
                        action_type="split",
                        squad_id=child.squad_id,
                        reason=child.reason,
                        parent_squad_sha256=squad.blueprint_sha256,
                        details={"parent_squad_id": sid},
                    )
                )

        # 5. Prune underperforming squads.
        ordered_before_prune = [squads_by_id[k] for k in sorted(squads_by_id)]
        final_squads, pruned_ids, prune_actions = self.prune_underperformers(
            ordered_before_prune,
            fitness_by_id,
            store=store if persist else None,
            min_evidence=min_evidence,
        )
        actions.extend(prune_actions)

        # Record retain actions for untouched non-retired squads.
        changed_ids = set(birthed_ids) | set(promoted_ids) | set(split_ids) | set(pruned_ids)
        for squad in final_squads:
            if squad.state != "RETIRED" and squad.squad_id not in changed_ids:
                actions.append(
                    SpeciationAction(
                        action_type="retain",
                        squad_id=squad.squad_id,
                        reason=f"retained_state_{squad.state}",
                    )
                )

        # 6. Persist squads.jsonl and merge overlays.jsonl cleanly.
        persisted_state_changed = False
        if persist:
            existing_squads_semantic = sorted(
                (
                    {
                        k: v
                        for k, v in s.to_dict().items()
                        if k not in ("updated_utc", "blueprint_sha256")
                    }
                    for s in existing_squads
                ),
                key=lambda d: str(d.get("squad_id", "")),
            )
            final_squads_semantic = sorted(
                (
                    {
                        k: v
                        for k, v in s.to_dict().items()
                        if k not in ("updated_utc", "blueprint_sha256")
                    }
                    for s in final_squads
                ),
                key=lambda d: str(d.get("squad_id", "")),
            )
            store.save_squads_jsonl(final_squads)
            existing_overlays = store.load_overlays_jsonl()
            merged_by_overlay_id: dict[str, dict[str, Any]] = {}
            passthrough_overlays: list[dict[str, Any]] = []
            for rec in existing_overlays:
                oid = str(rec.get("overlay_id") or "").strip()
                if oid:
                    merged_by_overlay_id[oid] = dict(rec)
                else:
                    passthrough_overlays.append(dict(rec))
            for squad in final_squads:
                for rec in _squad_to_overlay_records(squad):
                    merged_by_overlay_id[rec["overlay_id"]] = rec
            final_overlays = passthrough_overlays + [
                merged_by_overlay_id[k] for k in sorted(merged_by_overlay_id)
            ]
            store.save_overlays_jsonl(final_overlays)
            existing_overlays_semantic = [
                {k: v for k, v in rec.items() if k != "updated_utc"}
                for rec in existing_overlays
            ]
            final_overlays_semantic = [
                {k: v for k, v in rec.items() if k != "updated_utc"}
                for rec in final_overlays
            ]
            persisted_state_changed = (
                existing_squads_semantic != final_squads_semantic
                or existing_overlays_semantic != final_overlays_semantic
            )

        active_ids = tuple(s.squad_id for s in final_squads if s.state == "ACTIVE")
        has_real_actions = bool(birthed_ids or promoted_ids or split_ids or pruned_ids)
        cycle_effective = has_real_actions or persisted_state_changed

        _emit_speciation_decision_effect(
            action="run_speciation_cycle",
            consumer_id="squads.speciation_cycle_consumer",
            activation_mechanism="fractalpus.squads.speciation_engine:SpeciationEngine.run_speciation_cycle",
            before=f"existing_squads:{len(existing_squads)}",
            after=(
                f"cycle:birthed={len(birthed_ids)}:promoted={len(promoted_ids)}"
                f":split={len(split_ids)}:pruned={len(pruned_ids)}:active={len(active_ids)}"
            ),
            receipt_id=f"cycle:{root.name}:{len(final_squads)}",
            effective=cycle_effective,
            crashed=False,
            detail={
                "birthed_count": len(birthed_ids),
                "promoted_count": len(promoted_ids),
                "split_count": len(split_ids),
                "pruned_count": len(pruned_ids),
                "active_count": len(active_ids),
                "persisted": bool(persist),
                "persisted_state_changed": persisted_state_changed,
            },
        )

        return SpeciationReport(
            schema_version="1.0",
            repo_root=str(root),
            telemetry=telemetry,
            outcomes_count=len(outcomes),
            jev_receipt=jev_receipt,
            birthed_ids=tuple(birthed_ids),
            promoted_ids=tuple(promoted_ids),
            split_ids=tuple(split_ids),
            pruned_ids=tuple(pruned_ids),
            active_squad_ids=active_ids,
            actions=tuple(actions),
            squads=tuple(final_squads),
            persisted=bool(persist),
            store_dir=str(store.store_dir),
            created_utc=_utc_now_iso(),
        )


def run_speciation_cycle(
    repo_root: str | Path,
    *,
    use_jev: bool | str = "auto",
    persist: bool = True,
    min_evidence: int = 3,
    min_wilson_promote: float = 0.55,
    outcomes_path: str | Path | None = None,
    config: Mapping[str, Any] | None = None,
) -> SpeciationReport:
    """Convenience wrapper for ``SpeciationEngine().run_speciation_cycle(...)``."""
    return SpeciationEngine().run_speciation_cycle(
        repo_root,
        use_jev=use_jev,
        persist=persist,
        min_evidence=min_evidence,
        min_wilson_promote=min_wilson_promote,
        outcomes_path=outcomes_path,
        config=config,
    )


def resolve_squad_for_task(
    repo_root: str | Path,
    task_title: str,
    *,
    owned_globs: Sequence[str] = (),
    repo_stack: Sequence[str] = (),
    include_shadow: bool = True,
) -> SquadBlueprintV1 | None:
    """Select the highest-scoring non-retired squad matching a task."""
    root = Path(repo_root).resolve()
    store_dir = root / ".ops" / "specialization"
    if not (store_dir / "squads.jsonl").is_file():
        return None
    store = SpecializationStore(
        store_dir,
        resolve_worktree=False,
        auto_evolve=False,
        repo_root=root,
    )
    squads = store.load_squads_jsonl()
    if not squads:
        return None

    task_tokens = _tokenize(task_title)
    stack_tokens = _tokenize(" ".join(str(x) for x in repo_stack))
    query_tokens = task_tokens | stack_tokens
    norm_owned = [_normalize_rel_path(g) for g in owned_globs if _normalize_rel_path(g)]

    best_squad: SquadBlueprintV1 | None = None
    best_score: float = 0.0
    backend = "python_fallback"

    squads_by_id: dict[str, SquadBlueprintV1] = {s.squad_id: s for s in squads}
    squads_payload = [
        {
            "squad_id": squad.squad_id,
            "state": str(squad.state or ""),
            "squad_tokens": sorted(
                _tokenize(
                    " ".join(
                        [
                            squad.squad_id,
                            squad.domain_signature,
                            " ".join(squad.task_families),
                            " ".join(m.domain_focus for m in squad.members),
                        ]
                    )
                )
            ),
            "member_globs": [
                _normalize_rel_path(g)
                for m in squad.members
                for g in m.owned_globs
                if _normalize_rel_path(g)
            ],
            "causal_synergy_score": float(squad.causal_synergy_score),
            "squad_pass_rate": float(squad.squad_pass_rate),
        }
        for squad in squads
    ]
    s0_resp = _invoke_squad_spec_s0(
        "resolve_task",
        {
            "query_tokens": sorted(query_tokens),
            "owned_globs": norm_owned,
            "include_shadow": bool(include_shadow),
            "squads": squads_payload,
        },
        repo_root=root,
    )
    if s0_resp is not None:
        s0_best_id = str(s0_resp.get("best_squad_id") or "").strip()
        s0_best_score = _as_float(s0_resp.get("best_score", 0.0), 0.0)
        if s0_best_score > 0.0 and s0_best_id in squads_by_id:
            best_squad = squads_by_id[s0_best_id]
            best_score = s0_best_score
            backend = "blood_s0"
        elif s0_best_score <= 0.0 and not s0_best_id:
            best_squad = None
            best_score = 0.0
            backend = "blood_s0"

    if backend != "blood_s0":
        for squad in squads:
            if squad.state == "RETIRED":
                continue
            if squad.state == "SHADOW_EVAL" and not include_shadow:
                continue

            squad_tokens = _tokenize(
                " ".join(
                    [
                        squad.squad_id,
                        squad.domain_signature,
                        " ".join(squad.task_families),
                        " ".join(m.domain_focus for m in squad.members),
                    ]
                )
            )
            overlap = len(query_tokens & squad_tokens)

            glob_hits = 0
            if norm_owned:
                squad_globs = [
                    g
                    for m in squad.members
                    for g in m.owned_globs
                    if _normalize_rel_path(g)
                ]
                for qg in norm_owned:
                    if any(_globs_overlap(qg, sg) for sg in squad_globs):
                        glob_hits += 1

            if overlap == 0 and glob_hits == 0:
                continue

            score = float(overlap) * 1.0 + float(glob_hits) * 2.5
            if squad.state == "ACTIVE":
                score += 0.5
            score += max(-0.5, min(0.5, float(squad.causal_synergy_score)))
            score += max(0.0, min(0.25, float(squad.squad_pass_rate) * 0.25))

            if score > best_score or (
                score == best_score
                and best_squad is not None
                and squad.squad_id < best_squad.squad_id
            ):
                best_score = score
                best_squad = squad

    _emit_speciation_decision_effect(
        action="resolve_squad_for_task",
        consumer_id="squads.task_resolver_consumer",
        activation_mechanism="fractalpus.squads.speciation_engine:resolve_squad_for_task",
        before=f"unresolved:{task_title[:48]}",
        after=f"resolved:{best_squad.squad_id}" if best_squad is not None else "unresolved:none",
        receipt_id=f"resolve:{best_squad.squad_id}" if best_squad is not None else "resolve:none",
        effective=best_squad is not None,
        crashed=False,
        detail={
            "squad_id": best_squad.squad_id if best_squad is not None else None,
            "best_score": round(float(best_score), 4),
            "backend": backend,
        },
    )
    return best_squad


def select_complementary_roster(
    candidates: Sequence[Mapping[str, Any]],
    *,
    required_skills: Sequence[str] = (),
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Select a complementary, disjoint-glob squad roster with zero hardcoded size caps.

    Delegates to Pure-Blood S0 ``squad_spec_s0 select_roster`` when available and
    falls back to exact-parity pure-Python greedy marginal chemistry selection.
    """
    req_skill_list = sorted(
        {str(s).strip().lower() for s in required_skills if str(s).strip()}
    )
    req_skill_set = set(req_skill_list)

    normalized_candidates: list[dict[str, Any]] = []
    for idx, raw in enumerate(candidates):
        if not isinstance(raw, Mapping):
            raise TypeError(
                f"candidates[{idx}] must be a mapping, got {type(raw).__name__}"
            )
        raw_member_id = raw.get("member_id")
        if raw_member_id is None or not isinstance(raw_member_id, str):
            raise ValueError(f"candidates[{idx}].member_id must be a non-empty string")
        member_id = raw_member_id.strip()
        if not member_id:
            raise ValueError(f"candidates[{idx}].member_id must be a non-empty string")
        role = str(raw.get("role") or "builder").strip().lower() or "builder"
        skills = sorted(
            {str(s).strip().lower() for s in _as_str_tuple(raw.get("skills")) if str(s).strip()}
        )
        synergy_tags = sorted(
            {
                str(t).strip().lower()
                for t in _as_str_tuple(raw.get("synergy_tags"))
                if str(t).strip()
            }
        )
        owned_globs = [
            _normalize_rel_path(g)
            for g in _as_str_tuple(raw.get("owned_globs"))
            if _normalize_rel_path(g)
        ]
        raw_fitness = raw.get("base_fitness", 0.0)
        if isinstance(raw_fitness, bool) or not isinstance(raw_fitness, (int, float)):
            raise TypeError(
                f"candidates[{idx}].base_fitness must be a real number (not bool), "
                f"got {type(raw_fitness).__name__}"
            )
        base_fitness = float(raw_fitness)
        if base_fitness != base_fitness or abs(base_fitness) == float("inf"):
            raise ValueError(
                f"candidates[{idx}].base_fitness must be finite, got {raw_fitness!r}"
            )
        normalized_candidates.append(
            {
                "member_id": member_id,
                "role": role,
                "skills": skills,
                "synergy_tags": synergy_tags,
                "owned_globs": owned_globs,
                "base_fitness": base_fitness,
            }
        )
    # Deterministic order independent of input insertion order.
    normalized_candidates.sort(key=lambda c: c["member_id"])

    s0_resp = _invoke_squad_spec_s0(
        "select_roster",
        {
            "required_skills": req_skill_list,
            "candidates": normalized_candidates,
        },
        repo_root=repo_root,
    )
    if s0_resp is not None and isinstance(s0_resp.get("selected"), list):
        return {
            "ok": True,
            "backend": "blood_s0",
            "selected": list(s0_resp["selected"]),
            "total_chemistry_score": _as_float(s0_resp.get("total_chemistry_score", 0.0), 0.0),
            "role_diversity_count": int(s0_resp.get("role_diversity_count", 0)),
            "required_skill_coverage": _as_float(
                s0_resp.get("required_skill_coverage", 0.0), 0.0
            ),
        }

    covered_skills: set[str] = set()
    selected_roles: set[str] = set()
    selected_synergy_tags: set[str] = set()
    selected_globs: list[str] = []
    selected: list[dict[str, Any]] = []
    remaining = list(normalized_candidates)

    while remaining:
        best_idx = -1
        best_marginal = 0.0
        best_new_skills: list[str] = []

        for idx, cand in enumerate(remaining):
            cand_globs = cand["owned_globs"]
            if (
                cand_globs
                and selected_globs
                and any(
                    _globs_overlap(cg, sg)
                    for cg in cand_globs
                    for sg in selected_globs
                )
            ):
                continue

            cand_skills = set(cand["skills"])
            cand_synergy = set(cand["synergy_tags"])
            new_skills = cand_skills - covered_skills
            new_req_skills = len(new_skills & req_skill_set)
            new_extra_skills = len(new_skills - req_skill_set)
            redundant_skills = len(cand_skills & covered_skills)
            role_bonus = 6.0 if cand["role"] not in selected_roles else 0.0
            synergy_bonus = (
                3.0 * len(cand_synergy & selected_synergy_tags)
                if selected
                else 1.0 * len(cand_synergy)
            )
            marginal_score = (
                new_req_skills * 10.0
                + new_extra_skills * 2.0
                - redundant_skills * 1.5
                + role_bonus
                + synergy_bonus
                + cand["base_fitness"] * 4.0
            )
            if marginal_score > best_marginal:
                best_marginal = marginal_score
                best_idx = idx
                best_new_skills = sorted(new_skills)

        if best_idx < 0:
            break

        chosen = remaining.pop(best_idx)
        selected.append(
            {
                "member_id": chosen["member_id"],
                "role": chosen["role"],
                "marginal_score": round(float(best_marginal), 6),
                "covered_new_skills": best_new_skills,
            }
        )
        covered_skills.update(chosen["skills"])
        selected_roles.add(chosen["role"])
        selected_synergy_tags.update(chosen["synergy_tags"])
        selected_globs.extend(chosen["owned_globs"])

    total_chemistry = round(sum(float(item["marginal_score"]) for item in selected), 6)
    req_coverage = (
        round(len(covered_skills & req_skill_set) / len(req_skill_set), 6)
        if req_skill_set
        else 1.0
    )
    return {
        "ok": True,
        "backend": "python_fallback",
        "selected": selected,
        "total_chemistry_score": total_chemistry,
        "role_diversity_count": len(selected_roles),
        "required_skill_coverage": req_coverage,
    }


def evaluate_and_promote_squad_candidate(
    squad_id: str,
    instructions: str,
    replay_tasks: Sequence[Any] = (),
    *,
    evaluator: Any = None,
    baseline_scores: Sequence[float] | None = None,
    min_lift: float = 0.0,
    current_state: str = "DRAFT",
    metadata: Mapping[str, Any] | None = None,
    self_reported_confidence: float | None = None,
    expired: bool = False,
    expiry_reason: str = "",
) -> dict[str, Any]:
    """Gate squad promotion through ``DRAFT -> SHADOW -> ACTIVE -> RETIRED``.

    Combines ``_check_overlay_boundary_firewall`` and ``shadow_worktree`` fail-closed
    boundary checks with verified positive replay lift and canonical SHA-256 receipts.
    """
    from fractalpus.evolution.shadow_worktree import (
        LIFECYCLE_ACTIVE,
        LIFECYCLE_DRAFT,
        LIFECYCLE_RETIRED,
        LIFECYCLE_SHADOW,
        evaluate_shadow_candidate,
        run_shadow_lifecycle_transition,
    )

    if expired:
        retire_receipt = run_shadow_lifecycle_transition(
            str(current_state or LIFECYCLE_ACTIVE).upper(),
            LIFECYCLE_RETIRED,
            entity_id=squad_id,
            expiry_reason=expiry_reason or "expired_ttl",
        )
        return {
            "squad_id": squad_id,
            "promoted": False,
            "blocked": False,
            "lifecycle_state": LIFECYCLE_RETIRED,
            "firewall_status": "UNCHECKED",
            "verified_lift": None,
            "reason": retire_receipt.reason,
            "receipt_sha256": retire_receipt.receipt_sha256,
            "transition_receipt": retire_receipt.to_dict(),
        }

    fw_allowed, fw_violations, fw_sha = _check_overlay_boundary_firewall(
        squad_id,
        instructions,
        metadata=metadata,
    )
    if not fw_allowed:
        receipt_sha = canonical_json_sha256(
            {
                "squad_id": squad_id,
                "lifecycle_state": "BLOCKED",
                "firewall_status": "BLOCK",
                "violations": list(fw_violations),
                "firewall_sha256": fw_sha,
            }
        )
        return {
            "squad_id": squad_id,
            "promoted": False,
            "blocked": True,
            "lifecycle_state": "BLOCKED",
            "firewall_status": "BLOCK",
            "violations": list(fw_violations),
            "verified_lift": 0.0,
            "reason": "blocked_by_overlay_boundary_firewall",
            "receipt_sha256": receipt_sha,
        }

    shadow_res = evaluate_shadow_candidate(
        instructions,
        replay_tasks,
        candidate_id=squad_id,
        baseline_scores=baseline_scores,
        evaluator=evaluator,
        min_lift=min_lift,
        current_state=current_state or LIFECYCLE_DRAFT,
        target_path=f"squads/{squad_id}",
        overlay_metadata=metadata,
        self_reported_confidence=self_reported_confidence,
    )
    if shadow_res.blocked:
        return {
            "squad_id": squad_id,
            "promoted": False,
            "blocked": True,
            "lifecycle_state": "BLOCKED",
            "firewall_status": "BLOCK",
            "violations": list(shadow_res.firewall_decision.violations),
            "verified_lift": 0.0,
            "reason": shadow_res.reason,
            "receipt_sha256": shadow_res.receipt_sha256,
            "shadow_result": shadow_res.to_dict(),
        }

    if not shadow_res.promoted:
        return {
            "squad_id": squad_id,
            "promoted": False,
            "blocked": False,
            "lifecycle_state": LIFECYCLE_SHADOW,
            "firewall_status": shadow_res.firewall_decision.status,
            "verified_lift": shadow_res.verified_lift,
            "reason": shadow_res.reason,
            "receipt_sha256": shadow_res.receipt_sha256,
            "shadow_result": shadow_res.to_dict(),
        }

    # Legal promotion path: DRAFT -> SHADOW -> ACTIVE
    norm_cur = str(current_state or LIFECYCLE_DRAFT).strip().upper()
    if norm_cur == LIFECYCLE_DRAFT:
        run_shadow_lifecycle_transition(
            LIFECYCLE_DRAFT,
            LIFECYCLE_SHADOW,
            entity_id=squad_id,
            firewall_decision=shadow_res.firewall_decision,
        )
    active_receipt = run_shadow_lifecycle_transition(
        LIFECYCLE_SHADOW,
        LIFECYCLE_ACTIVE,
        entity_id=squad_id,
        firewall_decision=shadow_res.firewall_decision,
        shadow_result=shadow_res,
    )
    return {
        "squad_id": squad_id,
        "promoted": True,
        "blocked": False,
        "lifecycle_state": LIFECYCLE_ACTIVE,
        "firewall_status": shadow_res.firewall_decision.status,
        "verified_lift": shadow_res.verified_lift,
        "reason": active_receipt.reason,
        "receipt_sha256": active_receipt.receipt_sha256,
        "transition_receipt": active_receipt.to_dict(),
        "shadow_result": shadow_res.to_dict(),
    }
