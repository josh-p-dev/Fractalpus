"""Active Sleep-Time Consolidation & Autonomous Entropy-Reaper PR Bot (#2097).

Scans repository health post-release and synthesizes structured, verified
cleanup plans (``ReaperPlan`` / ``ReaperFinding``) so the codebase gets leaner
every release.

Composes directly with:
- ``fractalpus.consolidation.autophagy`` (cement tests, SSOT literal drift, PR rails)
- ``fractalpus.rsi.immutable_rails`` (fail-closed immutable path protection)
- ``fractalpus.jev_adapter`` (optional hosted System-1 triage with deterministic fallback)
- ``fractalpus.budget.ledger`` (SSOT hosted Jev model & pricing constants)
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from fractalpus.autophagy.runtime import (
    record_consumer_decision,
    score_organ_roi_from_ledger,
)
from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.consolidation.autophagy import (
    _BUGFIX_SUBJECT_RE,
    _COMMIT_SENTINEL,
    _PRUNED_DIRS,
    _is_test_path,
    _normalize_relpath,
    _parse_git_numstat,
    build_entropy_reaper_pr_plan,
    scan_ssot_literal_drift,
)
from fractalpus.effective_work import STATUS_UNREALIZED_POTENTIAL
from fractalpus.jev_adapter import DEFAULT_MODEL as JEV_DEFAULT_MODEL
from fractalpus.jev_adapter import ask_pack
from fractalpus.merkle_provenance.native_digest_bridge import digest_text
from fractalpus.rsi.immutable_rails import ImmutableRailViolation, check_path_immutable
from fractalpus.rsi.scar_dedup_bridge import dedup_scars
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "SCHEMA_VERSION",
    "ArchiveBeforeDeleteReceipt",
    "AutonomousPruningReport",
    "ReaperFinding",
    "ReaperPlan",
    "archive_before_delete",
    "compute_test_churn_to_catch_ratios",
    "detect_dead_compatibility_shims",
    "detect_obsolete_scars",
    "detect_ssot_constant_drifts",
    "get_last_s0_receipts",
    "run_autonomous_pruning_pipeline",
    "run_entropy_reaper_bot",
    "triage_findings_with_jev",
]

_LAST_S0_RECEIPTS: dict[str, dict[str, Any]] = {}


def get_last_s0_receipts() -> dict[str, dict[str, Any]]:
    """Return a copy of the latest S0 bridge receipts recorded in this module."""
    return {k: dict(v) for k, v in _LAST_S0_RECEIPTS.items()}

SCHEMA_VERSION = "1.0"
_GIT_TIMEOUT_SECONDS = 30
_SHIM_MARKER_RE = re.compile(
    r"\b(?:compat(?:ibility)?\s+shim|deprecated\s+shim|legacy\s+alias|re-?export\s+shim)\b",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_canonical(payload: Any) -> str:
    canonical_text = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    t0_ns = time.perf_counter_ns()
    try:
        res = digest_text(canonical_text)
        digest = str(res["sha256"])
        _LAST_S0_RECEIPTS["native_digest"] = {
            "backend": str(res.get("backend") or "unknown"),
            "used_native": bool(res.get("used_native", False)),
            "fallback_reason": res.get("fallback_reason"),
            "elapsed_ms": round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4),
        }
        return digest
    except Exception as exc:  # noqa: BLE001
        digest = hashlib.sha256(canonical_text.encode("utf-8")).hexdigest()
        _LAST_S0_RECEIPTS["native_digest"] = {
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": f"bridge_error:{type(exc).__name__}",
            "elapsed_ms": round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4),
        }
        return digest


def _finding_id(category: str, path: str, detail: str) -> str:
    digest = _sha256_canonical({"category": category, "path": path, "detail": detail})[:12]
    return f"reap-{category}-{digest}"


def _is_path_safe_for_reap(rel_path: str, repo_root: Path) -> bool:
    norm = _normalize_relpath(rel_path)
    if norm == ".ops" or norm.startswith(".ops/"):
        return False
    try:
        check_path_immutable(norm, repo_root=repo_root, ops_dir=None)
        return True
    except (ImmutableRailViolation, PermissionError):
        return False


@dataclass
class ReaperFinding:
    """Single actionable entropy finding proposed by the reaper bot."""

    finding_id: str
    category: str
    path: str
    summary: str
    estimated_lines_removed: int
    risk_score: float
    safe_auto_pr: bool
    recommendation: str
    diff_preview: str = ""
    priority_rank: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReaperPlan:
    """Structured output of an Entropy-Reaper Bot sweep."""

    schema_version: str
    repo_root: str
    since_ref: str | None
    generated_utc: str
    dry_run: bool
    findings: list[ReaperFinding]
    total_estimated_lines_removed: int
    safe_auto_pr_count: int
    triage_mode: str
    jev_receipt: dict[str, Any]
    pr_receipt: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    receipt_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "since_ref": self.since_ref,
            "generated_utc": self.generated_utc,
            "dry_run": self.dry_run,
            "findings": [f.to_dict() for f in self.findings],
            "total_estimated_lines_removed": self.total_estimated_lines_removed,
            "safe_auto_pr_count": self.safe_auto_pr_count,
            "triage_mode": self.triage_mode,
            "jev_receipt": dict(self.jev_receipt),
            "pr_receipt": dict(self.pr_receipt),
            "warnings": list(self.warnings),
            "receipt_sha256": self.receipt_sha256,
        }


def compute_test_churn_to_catch_ratios(
    repo_root: Path | str,
    *,
    since_ref: str | None = None,
    max_commits: int = 120,
    git_log_output: str | None = None,
) -> list[dict[str, Any]]:
    """Compute git churn-to-catch ratios for test files.

    A test file's ``churn_to_catch_ratio`` is ``non_bugfix_commits / max(1, bugfix_commits)``.
    Gracefully handles shallow/temp repos, missing git, and injected ``git_log_output``.
    """
    root = Path(repo_root)
    raw_output = git_log_output
    if raw_output is None:
        cmd = [
            "git",
            "log",
            "--no-renames",
            "--numstat",
            f"--format={_COMMIT_SENTINEL}%H%x1f%s",
            "-n",
            str(int(max_commits)),
        ]
        if since_ref:
            cmd.append(f"{since_ref}..HEAD")
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                timeout=_GIT_TIMEOUT_SECONDS,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return []
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        raw_output = proc.stdout

    commits = _parse_git_numstat(raw_output)
    stats: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total_commits": 0, "bugfix_commits": 0, "churn_commits": 0, "lines_touched": 0}
    )

    for _sha, subject, files in commits:
        is_bugfix = bool(_BUGFIX_SUBJECT_RE.search(subject or ""))
        seen_in_commit: set[str] = set()
        for rel_path, lines in files:
            if not _is_test_path(rel_path):
                continue
            entry = stats[rel_path]
            entry["lines_touched"] += lines
            if rel_path not in seen_in_commit:
                seen_in_commit.add(rel_path)
                entry["total_commits"] += 1
                if is_bugfix:
                    entry["bugfix_commits"] += 1
                else:
                    entry["churn_commits"] += 1

    results: list[dict[str, Any]] = []
    for rel_path, entry in sorted(stats.items()):
        bugfix = entry["bugfix_commits"]
        churn = entry["churn_commits"]
        ratio = round(churn / max(1, bugfix), 3)
        results.append(
            {
                "path": rel_path,
                "total_commits": entry["total_commits"],
                "bugfix_commits": bugfix,
                "churn_commits": churn,
                "lines_touched": entry["lines_touched"],
                "churn_to_catch_ratio": ratio,
            }
        )
    results.sort(key=lambda r: (-r["churn_to_catch_ratio"], -r["total_commits"], r["path"]))
    return results


def _iter_python_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _PRUNED_DIRS]
        for fname in sorted(filenames):
            if fname.endswith(".py"):
                files.append(Path(dirpath) / fname)
    return files


def _collect_imported_modules(
    py_files: Sequence[Path],
    repo_root: Path,
    source_cache: dict[str, str] | None = None,
) -> dict[str, set[str]]:
    """Map imported module/symbol names to the set of relpaths that import them."""
    importers: dict[str, set[str]] = defaultdict(set)
    for path in py_files:
        rel = _normalize_relpath(path.relative_to(repo_root))
        try:
            if source_cache is not None and rel in source_cache:
                source = source_cache[rel]
            else:
                source = path.read_text(encoding="utf-8", errors="replace")
                if source_cache is not None:
                    source_cache[rel] = source
            tree = ast.parse(source, filename=rel)
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    importers[alias.name].add(rel)
                    importers[alias.name.split(".")[-1]].add(rel)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    importers[node.module].add(rel)
                    importers[node.module.split(".")[-1]].add(rel)
                for alias in node.names:
                    if node.module:
                        importers[f"{node.module}.{alias.name}"].add(rel)
                    importers[alias.name].add(rel)
    return importers


def detect_dead_compatibility_shims(
    repo_root: Path | str, *, ops_dir: Path | str | None = None,
) -> list[ReaperFinding]:
    """Route unreferenced shims to exposure diagnosis or comparative review."""
    root = Path(repo_root).resolve()
    py_files = _iter_python_files(root)
    source_cache: dict[str, str] = {}
    for path in py_files:
        rel = _normalize_relpath(path.relative_to(root))
        try:
            source_cache[rel] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    importers = _collect_imported_modules(py_files, root, source_cache=source_cache)
    scores = None
    findings: list[ReaperFinding] = []

    for path in py_files:
        rel = _normalize_relpath(path.relative_to(root))
        posix = PurePosixPath(rel)
        if _is_test_path(rel):
            continue
        if posix.name in {"__init__.py", "__main__.py", "conftest.py"}:
            continue
        # Skip self-registering CLI command cells (discovered dynamically by filename).
        if len(posix.parts) >= 2 and posix.parts[-2] == "commands" and posix.name.endswith("_cmd.py"):
            continue

        text = source_cache.get(rel)
        if text is None:
            continue
        lines = text.splitlines()
        line_count = len(lines)
        if line_count == 0:
            continue

        mod_dotted = ".".join(posix.with_suffix("").parts)
        stem = posix.stem
        external_importers = (importers.get(mod_dotted, set()) | importers.get(stem, set())) - {rel}

        is_marked_shim = bool(_SHIM_MARKER_RE.search(text)) or (
            "shim" in stem.lower() or "compat" in stem.lower()
        )
        if external_importers or not is_marked_shim:
            continue

        # Static imports miss dynamic registration and downstream callers. Never
        # authorize deletion from a missing import or a missing ledger entry.
        if scores is None:
            scores = score_organ_roi_from_ledger(root, ops_dir=ops_dir, emit_ledger=False)["organ_scores"]
        score = scores.get(mod_dotted, {})
        action = score.get("recommended_action", "diagnose_and_integrate")
        if score.get("compost_candidate") and _is_path_safe_for_reap(rel, root):
            recommendation = f"Review comparative retirement evidence for '{rel}' manually."
        elif action == "diagnose_and_integrate":
            recommendation = f"Keep '{rel}' and check its trigger, discovery and consumers."
        else:
            recommendation = f"Keep '{rel}' and verify dynamic callers before any change."
        findings.append(
            ReaperFinding(
                finding_id=_finding_id("dead_shim", rel, str(line_count)),
                category="dead_shim",
                path=rel,
                summary=f"Unreferenced compatibility shim '{rel}' ({line_count} lines, 0 inbound imports)",
                estimated_lines_removed=line_count,
                risk_score=0.85,
                safe_auto_pr=False,
                recommendation=recommendation,
                metadata={
                    "module": mod_dotted,
                    "inbound_importers": 0,
                    "line_count": line_count,
                    "classification": score.get("utilization_state", STATUS_UNREALIZED_POTENTIAL),
                    "recommended_action": action,
                },
            )
        )

    return findings


def detect_ssot_constant_drifts(
    repo_root: Path | str,
    *,
    min_files: int = 2,
) -> list[ReaperFinding]:
    """Detect duplicated SSOT constants by composing with ``scan_ssot_literal_drift``."""
    root = Path(repo_root).resolve()
    drift_report = scan_ssot_literal_drift(root, min_files=min_files)
    findings: list[ReaperFinding] = []

    for item in drift_report.get("literal_drifts") or []:
        kind = str(item.get("kind") or "literal")
        value = str(item.get("value") or "")
        owner = _normalize_relpath(str(item.get("ssot_owner") or ""))
        symbol = str(item.get("suggested_symbol") or "SSOT_CONSTANT")
        candidates = list(item.get("refactor_candidates") or [])
        if not candidates:
            continue
        first_target = _normalize_relpath(str(candidates[0].get("path") or owner))
        safe = all(_is_path_safe_for_reap(str(c.get("path") or ""), root) for c in candidates)
        est_lines = len(candidates)
        findings.append(
            ReaperFinding(
                finding_id=_finding_id("ssot_drift", first_target, f"{kind}:{value}"),
                category="ssot_drift",
                path=first_target,
                summary=(
                    f"Duplicated {kind} literal '{value}' across {item.get('file_count', len(candidates) + 1)} "
                    f"files (SSOT owner: {owner})"
                ),
                estimated_lines_removed=est_lines,
                risk_score=0.25 if safe else 0.75,
                safe_auto_pr=safe,
                recommendation=f"Import {symbol} from {owner} in {len(candidates)} file(s).",
                diff_preview=f"# Replace duplicated {kind} literal with: from {owner} import {symbol}",
                metadata={
                    "kind": kind,
                    "value": value,
                    "ssot_owner": owner,
                    "suggested_symbol": symbol,
                    "file_count": int(item.get("file_count", len(candidates) + 1)),
                },
            )
        )

    return findings


def _parse_iso_date(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    try:
        norm = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        m = _ISO_DATE_RE.match(s)
        if not m:
            return None
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def detect_obsolete_scars(
    repo_root: Path | str,
    *,
    ops_dir: Path | str | None = None,
    now_utc: datetime | None = None,
) -> list[ReaperFinding]:
    """Detect expired scars or scars referencing removed files in graveyard.jsonl."""
    root = Path(repo_root).resolve()
    resolved_ops = Path(ops_dir) if ops_dir is not None else root / ".ops"
    gy_path = resolved_ops / "graveyard.jsonl"
    if not gy_path.is_file():
        return []

    now_dt = (now_utc or _utc_now()).astimezone(timezone.utc)
    findings: list[ReaperFinding] = []
    candidates: list[tuple[str, int, list[str], dict[str, str]]] = []
    inactive_states = {"retired", "archived", "deleted", "expired", "superseded"}
    rel_gy = _normalize_relpath(
        gy_path.relative_to(root) if gy_path.is_relative_to(root) else gy_path
    )

    try:
        raw_lines = gy_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    for idx, line in enumerate(raw_lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            rec = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        status = str(rec.get("status") or rec.get("state") or "").strip().lower()
        if status in inactive_states:
            continue

        scar_id = str(rec.get("scar_id") or rec.get("id") or f"scar-line-{idx}")
        reasons: list[str] = []

        # 1. Check expiry date.
        expiry_dt = _parse_iso_date(rec.get("expires_utc") or rec.get("valid_to") or rec.get("expiry"))
        if expiry_dt is not None and expiry_dt < now_dt:
            reasons.append(f"expired at {expiry_dt.date().isoformat()}")

        # 2. Check referenced files that no longer exist.
        ref_paths: list[str] = []
        for key in ("globs", "owned_globs"):
            val = rec.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str) and item.strip() and not any(ch in item for ch in "*?["):
                        ref_paths.append(_normalize_relpath(item.strip()))
        file_line = rec.get("file_line")
        if isinstance(file_line, str) and ":" in file_line:
            candidate = _normalize_relpath(file_line.split(":", 1)[0].strip())
            if candidate and candidate != "unknown":
                ref_paths.append(candidate)

        missing_refs = [p for p in sorted(set(ref_paths)) if not (root / p).exists()]
        if missing_refs:
            reasons.append(f"references removed file(s): {', '.join(missing_refs[:3])}")

        if not reasons:
            continue

        scar_key = {
            "file": rel_gy,
            "symbol": scar_id,
            "error_signature": ";".join(reasons),
            "mast_category": "obsolete_scar",
        }
        candidates.append((scar_id, idx, reasons, scar_key))

    dedup_flags: list[bool] = [False] * len(candidates)
    if candidates:
        t0_ns = time.perf_counter_ns()
        try:
            dedup_resp = dedup_scars([c[3] for c in candidates])
            raw_results = dedup_resp.get("results")
            if isinstance(raw_results, list) and len(raw_results) == len(candidates):
                dedup_flags = [
                    bool(item.get("is_duplicate", False)) if isinstance(item, dict) else False
                    for item in raw_results
                ]
            _LAST_S0_RECEIPTS["scar_dedup"] = {
                "backend": str(dedup_resp.get("backend") or "unknown"),
                "used_native": bool(dedup_resp.get("used_native", False)),
                "fallback_reason": dedup_resp.get("fallback_reason"),
                "elapsed_ms": float(
                    dedup_resp.get(
                        "elapsed_ms",
                        round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4),
                    )
                ),
            }
        except Exception as exc:  # noqa: BLE001
            _LAST_S0_RECEIPTS["scar_dedup"] = {
                "backend": "python_fallback",
                "used_native": False,
                "fallback_reason": f"bridge_error:{type(exc).__name__}",
                "elapsed_ms": round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4),
            }

    for (scar_id, idx, reasons, _scar_key), is_dup in zip(candidates, dedup_flags):
        if is_dup:
            continue
        findings.append(
            ReaperFinding(
                finding_id=_finding_id("obsolete_scar", scar_id, ";".join(reasons)),
                category="obsolete_scar",
                path=rel_gy,
                summary=f"Obsolete scar '{scar_id}': {'; '.join(reasons)}",
                estimated_lines_removed=1,
                risk_score=0.1,
                safe_auto_pr=False,  # .ops/graveyard.jsonl is local runtime state, not tracked PR code
                recommendation=f"Mark scar '{scar_id}' as retired/expired in graveyard.jsonl.",
                diff_preview=f"- {scar_id} (status=active)\n+ {scar_id} (status=retired)",
                metadata={"scar_id": scar_id, "line": idx, "reasons": reasons},
            )
        )

    return findings


def _deterministic_rank(findings: Sequence[ReaperFinding]) -> list[ReaperFinding]:
    ranked = sorted(
        findings,
        key=lambda f: (
            0 if f.safe_auto_pr else 1,
            round(f.risk_score, 4),
            -f.estimated_lines_removed,
            f.path,
            f.finding_id,
        ),
    )
    for idx, item in enumerate(ranked, start=1):
        item.priority_rank = idx
    return ranked


def triage_findings_with_jev(
    findings: Sequence[ReaperFinding],
    *,
    repo_root: Path | str | None = None,
    enable_jev: bool = True,
) -> tuple[list[ReaperFinding], str, dict[str, Any]]:
    """Rank findings with optional hosted Jev System-1 triage and deterministic fallback."""
    base_ranked = _deterministic_rank(list(findings))
    api_key = os.environ.get("JEV_API_KEY", "").strip()

    default_receipt: dict[str, Any] = {
        "model": HOSTED_JEV_MODEL_ID,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "input_usd_per_1m": TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        "output_usd_per_1m": TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
        "call_id": None,
        "input_tokens": None,
        "output_tokens": None,
        "estimated_cost_usd": 0.0,
        "status": "skipped_no_api_key" if not api_key else "skipped_disabled",
    }

    if not enable_jev or not api_key or not base_ranked:
        if not base_ranked and api_key and enable_jev:
            default_receipt["status"] = "skipped_no_findings"
        return base_ranked, "deterministic_fallback", default_receipt

    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    ledger = root / ".ops" / "jev_receipts.jsonl"
    state = {
        "task": "entropy_reaper_triage",
        "finding_count": len(base_ranked),
        "top_findings": [
            {
                "id": f.finding_id,
                "category": f.category,
                "path": f.path,
                "lines": f.estimated_lines_removed,
                "risk": f.risk_score,
                "safe_auto_pr": f.safe_auto_pr,
            }
            for f in base_ranked[:10]
        ],
    }
    questions = [
        {
            "id": "safe_to_reap_top_finding",
            "type": "noul",
            "instructions": (
                "Given the top entropy-reaper cleanup candidates, is the top-ranked "
                "safe_auto_pr finding low-risk to propose in an automated cleanup PR?"
            ),
        }
    ]

    try:
        decision = ask_pack(
            state,
            questions,
            model=JEV_DEFAULT_MODEL or HOSTED_JEV_MODEL_ID,
            caller_scope="fractalpus.autophagy.entropy_reaper_bot",
            receipt_ledger_path=ledger,
            emit_receipt=True,
        )
    except Exception as exc:  # noqa: BLE001
        default_receipt["status"] = f"fallback_error:{type(exc).__name__}"
        return base_ranked, "deterministic_fallback", default_receipt

    est_cost = estimate_hosted_jev_cost_usd(decision.input_tokens, decision.output_tokens)
    receipt = {
        "model": decision.answered_model or decision.requested_model or HOSTED_JEV_MODEL_ID,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "input_usd_per_1m": TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        "output_usd_per_1m": TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
        "call_id": decision.call_id,
        "input_tokens": decision.input_tokens,
        "output_tokens": decision.output_tokens,
        "estimated_cost_usd": est_cost,
        "status": decision.status,
    }
    if decision.status != "ok":
        return base_ranked, "deterministic_fallback", receipt

    return base_ranked, "hosted_jev", receipt


def _is_git_tree_dirty(repo_root: Path) -> bool:
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode == 0 and bool(proc.stdout.strip())
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def run_entropy_reaper_bot(
    repo_root: Path | str = ".",
    *,
    since_ref: str | None = None,
    dry_run: bool = True,
    open_pr: bool = False,
    ops_dir: Path | str | None = None,
    enable_jev: bool = True,
    churn_ratio_threshold: float = 2.0,
    min_test_commits: int = 3,
    git_log_output: str | None = None,
) -> ReaperPlan:
    """Run the full Active Sleep-Time Entropy-Reaper Bot sweep."""
    root = Path(repo_root).resolve()
    resolved_ops = Path(ops_dir) if ops_dir is not None else root / ".ops"
    warnings: list[str] = []
    findings: list[ReaperFinding] = []

    # 1. Test churn-to-catch ratio findings.
    churn_metrics = compute_test_churn_to_catch_ratios(
        root,
        since_ref=since_ref,
        git_log_output=git_log_output,
    )
    cement_raw: list[dict[str, Any]] = []
    for metric in churn_metrics:
        if (
            metric["total_commits"] >= min_test_commits
            and metric["churn_to_catch_ratio"] >= churn_ratio_threshold
        ):
            rel = metric["path"]
            safe = _is_path_safe_for_reap(rel, root)
            cement_raw.append({"path": rel, "reason": "high churn-to-catch ratio"})
            findings.append(
                ReaperFinding(
                    finding_id=_finding_id("cement_test", rel, str(metric["churn_to_catch_ratio"])),
                    category="cement_test",
                    path=rel,
                    summary=(
                        f"High churn-to-catch test '{rel}' "
                        f"(ratio={metric['churn_to_catch_ratio']}, "
                        f"churn={metric['churn_commits']}, catches={metric['bugfix_commits']})"
                    ),
                    estimated_lines_removed=max(10, metric["lines_touched"] // max(1, metric["total_commits"])),
                    risk_score=0.4 if safe else 0.9,
                    safe_auto_pr=safe,
                    recommendation=f"Refactor '{rel}' to test public behavioral contracts instead of internals.",
                    diff_preview=f"# Audit brittle assertions in {rel}",
                    metadata=metric,
                )
            )

    # 2. Dead compatibility shims.
    findings.extend(detect_dead_compatibility_shims(root, ops_dir=resolved_ops))

    # 3. Duplicated SSOT constants.
    findings.extend(detect_ssot_constant_drifts(root))

    # 4. Obsolete / expired scars.
    findings.extend(detect_obsolete_scars(root, ops_dir=resolved_ops))

    # 5. Optional Jev System-1 triage (deterministic fallback when unkeyed).
    ranked_findings, triage_mode, jev_receipt = triage_findings_with_jev(
        findings,
        repo_root=root,
        enable_jev=enable_jev,
    )

    # 6. Compose with build_entropy_reaper_pr_plan for immutable-rail verification & PR receipt.
    rail_plan = build_entropy_reaper_pr_plan(
        root,
        {"cement_tests": cement_raw, "ssot_drift": []},
        ops_dir=resolved_ops,
        propose_pr=bool(open_pr and not dry_run),
        dry_run=dry_run,
    )
    branch_name = str(rail_plan.get("branch_name") or "refactor/autophagy-reaper")

    dirty_blocked = False
    pr_reason = "dry_run_mode" if dry_run else "open_pr_not_requested"
    if open_pr and not dry_run:
        if _is_git_tree_dirty(root):
            dirty_blocked = True
            pr_reason = "blocked_dirty_working_tree"
            warnings.append("Working tree is dirty; refusing to open autonomous reaper PR.")
        elif not any(f.safe_auto_pr for f in ranked_findings):
            pr_reason = "no_safe_auto_pr_findings"
        else:
            pr_reason = "advisory_plan_ready_manual_apply_required"

    pr_receipt = {
        "requested": bool(open_pr),
        "opened": False,
        "branch_name": branch_name,
        "pr_url": None,
        "dirty_tree_blocked": dirty_blocked,
        "immutable_rails_ok": bool(rail_plan.get("immutable_rails_ok", True)),
        "reason": pr_reason,
    }

    total_lines = sum(f.estimated_lines_removed for f in ranked_findings)
    safe_count = sum(1 for f in ranked_findings if f.safe_auto_pr)

    plan = ReaperPlan(
        schema_version=SCHEMA_VERSION,
        repo_root=str(root),
        since_ref=since_ref,
        generated_utc=_format_utc(_utc_now()),
        dry_run=bool(dry_run),
        findings=ranked_findings,
        total_estimated_lines_removed=total_lines,
        safe_auto_pr_count=safe_count,
        triage_mode=triage_mode,
        jev_receipt=jev_receipt,
        pr_receipt=pr_receipt,
        warnings=warnings,
    )
    plan.receipt_sha256 = _sha256_canonical(plan.to_dict())
    # Record the actual plan only after the dirty-tree check. A preview is
    # never evidence of a live cleanup or an opened PR.
    record_consumer_decision(
        resolved_ops,
        producer=__name__,
        consumer="fractalpus.autophagy.entropy_reaper_bot.ReaperPlan",
        phase="post_release",
        event="entropy_reaper_plan_ranked",
        before={},
        after={f.finding_id: f.safe_auto_pr for f in plan.findings},
        provenance="dry_run" if dry_run else "synthetic_test" if git_log_output is not None else "live_execution",
    )
    return plan


@dataclass
class ArchiveBeforeDeleteReceipt:
    """Immutable receipt proving a target file was archived before deletion."""

    receipt_id: str
    candidate_id: str
    source: str
    original_path: str
    archive_path: str
    sha256: str
    size_bytes: int
    archived_utc: str
    deleted: bool
    deleted_utc: str | None
    rollback_metadata: dict[str, Any]
    reason: str
    dry_run: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AutonomousPruningReport:
    """Unified report produced by the autonomous pruning pipeline."""

    schema_version: str
    repo_root: str
    archive_dir: str
    manifest_path: str | None
    generated_utc: str
    dry_run: bool
    candidates_evaluated: int
    eligible_count: int
    archived_count: int
    pruned_count: int
    skipped_immutable_count: int
    skipped_ineligible_count: int
    receipts: list[ArchiveBeforeDeleteReceipt]
    expired_prompt_findings: list[dict[str, Any]]
    borax_shelfware_candidates: list[dict[str, Any]]
    reaper_plan: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    receipt_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "archive_dir": self.archive_dir,
            "manifest_path": self.manifest_path,
            "generated_utc": self.generated_utc,
            "dry_run": self.dry_run,
            "candidates_evaluated": self.candidates_evaluated,
            "eligible_count": self.eligible_count,
            "archived_count": self.archived_count,
            "pruned_count": self.pruned_count,
            "skipped_immutable_count": self.skipped_immutable_count,
            "skipped_ineligible_count": self.skipped_ineligible_count,
            "receipts": [r.to_dict() for r in self.receipts],
            "expired_prompt_findings": list(self.expired_prompt_findings),
            "borax_shelfware_candidates": list(self.borax_shelfware_candidates),
            "reaper_plan": dict(self.reaper_plan),
            "warnings": list(self.warnings),
            "receipt_sha256": self.receipt_sha256,
        }


def archive_before_delete(
    target_path: Path | str,
    *,
    repo_root: Path | str,
    archive_dir: Path | str,
    candidate_id: str = "",
    source: str = "entropy_reaper",
    reason: str = "",
    dry_run: bool = True,
) -> ArchiveBeforeDeleteReceipt:
    """Archive a file with SHA-256 verification before unlinking it.

    Enforces fail-closed immutable-rail protection so protected paths can
    never be deleted. In ``dry_run=True`` mode, performs no disk writes or
    deletions and returns a preview receipt.
    """
    root = Path(repo_root).resolve()
    raw_target = Path(target_path)
    target = raw_target.resolve() if raw_target.is_absolute() else (root / raw_target).resolve()
    rel_path = _normalize_relpath(target.relative_to(root))

    # Fail-closed immutable rail check: re-raise on any violation.
    check_path_immutable(rel_path, repo_root=root, ops_dir=None)

    data = target.read_bytes()
    sha256 = hashlib.sha256(data).hexdigest()
    size_bytes = len(data)

    archive_root = Path(archive_dir).resolve()
    archive_dest = archive_root / f"{sha256[:12]}_{target.name}"
    rollback_metadata: dict[str, Any] = {
        "original_relpath": rel_path,
        "archive_path": str(archive_dest),
        "sha256": sha256,
        "size_bytes": size_bytes,
        "candidate_id": candidate_id,
        "source": source,
    }
    archived_utc = _format_utc(_utc_now())
    receipt_id = (
        "abd-"
        + _sha256_canonical(
            {
                "rel_path": rel_path,
                "sha256": sha256,
                "candidate_id": candidate_id,
                "source": source,
            }
        )[:12]
    )

    if dry_run:
        return ArchiveBeforeDeleteReceipt(
            receipt_id=receipt_id,
            candidate_id=candidate_id,
            source=source,
            original_path=rel_path,
            archive_path=str(archive_dest),
            sha256=sha256,
            size_bytes=size_bytes,
            archived_utc=archived_utc,
            deleted=False,
            deleted_utc=None,
            rollback_metadata=rollback_metadata,
            reason=reason,
            dry_run=True,
        )

    archive_dest.parent.mkdir(parents=True, exist_ok=True)
    archive_dest.write_bytes(data)
    if not archive_dest.is_file() or hashlib.sha256(archive_dest.read_bytes()).hexdigest() != sha256:
        raise OSError(f"Archive verification failed for '{rel_path}' at '{archive_dest}'")

    target.unlink()
    return ArchiveBeforeDeleteReceipt(
        receipt_id=receipt_id,
        candidate_id=candidate_id,
        source=source,
        original_path=rel_path,
        archive_path=str(archive_dest),
        sha256=sha256,
        size_bytes=size_bytes,
        archived_utc=archived_utc,
        deleted=True,
        deleted_utc=_format_utc(_utc_now()),
        rollback_metadata=rollback_metadata,
        reason=reason,
        dry_run=False,
    )


def _coerce_candidate_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict):
        result = to_dict()
        if isinstance(result, dict):
            return dict(result)
    return {}


def run_autonomous_pruning_pipeline(
    repo_root: Path | str = ".",
    *,
    ops_dir: Path | str | None = None,
    archive_dir: Path | str | None = None,
    dry_run: bool = True,
    scan_dirs: Sequence[str] = ("pcp", "rules", "skills"),
    now_utc: datetime | None = None,
    min_zero_effective_waves: int = 2,
    min_fair_eval_invocations: int = 5,
    enable_jev: bool = False,
    git_log_output: str | None = None,
    extra_prune_paths: Sequence[str] | None = None,
) -> AutonomousPruningReport:
    """Run the unified autonomous pruning pipeline with archive-before-delete."""
    from fractalpus.autophagy.prompt_retirement_auditor import (
        scan_expired_reason_expiry_rules,
    )
    from fractalpus.consolidation.autophagy_cells.borax_shelfware import (
        collect_borax_pruning_candidates,
    )

    root = Path(repo_root).resolve()
    resolved_ops = Path(ops_dir).resolve() if ops_dir is not None else root / ".ops"
    resolved_archive_dir = (
        Path(archive_dir).resolve() if archive_dir is not None else resolved_ops / "autophagy_archive"
    )
    warnings: list[str] = []

    reaper_plan = run_entropy_reaper_bot(
        root,
        dry_run=dry_run,
        ops_dir=resolved_ops,
        enable_jev=enable_jev,
        git_log_output=git_log_output,
    )
    raw_expired = scan_expired_reason_expiry_rules(root, scan_dirs=scan_dirs, now_utc=now_utc)
    raw_borax = collect_borax_pruning_candidates(
        resolved_ops,
        min_zero_effective_waves=min_zero_effective_waves,
        min_fair_eval_invocations=min_fair_eval_invocations,
    )

    expired_prompt_findings = [_coerce_candidate_dict(item) for item in (raw_expired or ())]
    borax_shelfware_candidates = [_coerce_candidate_dict(item) for item in (raw_borax or ())]

    unified_candidates: list[dict[str, Any]] = []
    for item in expired_prompt_findings:
        raw_path = item.get("path") or item.get("file_path") or item.get("target_path")
        if not raw_path:
            continue
        eligible = bool(item.get("eligible_for_deletion", item.get("eligible_for_pruning", True)))
        unified_candidates.append(
            {
                "path": str(raw_path),
                "candidate_id": str(item.get("finding_id") or item.get("candidate_id") or item.get("id") or raw_path),
                "source": "prompt_retirement_auditor",
                "reason": str(item.get("reason") or item.get("summary") or "expired_reason_expiry_rule"),
                "eligible": eligible,
            }
        )

    for item in borax_shelfware_candidates:
        raw_path = (
            item.get("path")
            or item.get("file_path")
            or item.get("target_path")
            or item.get("artifact_path")
        )
        if not raw_path:
            continue
        eligible = bool(item.get("eligible_for_pruning", item.get("eligible_for_deletion", False)))
        unified_candidates.append(
            {
                "path": str(raw_path),
                "candidate_id": str(item.get("organ_id") or item.get("candidate_id") or item.get("id") or raw_path),
                "source": "borax_shelfware",
                "reason": str(item.get("reason") or item.get("summary") or "borax_shelfware_pruning"),
                "eligible": eligible,
            }
        )

    for extra_path in extra_prune_paths or ():
        if not extra_path:
            continue
        norm_extra = _normalize_relpath(str(extra_path))
        unified_candidates.append(
            {
                "path": norm_extra,
                "candidate_id": f"extra-{norm_extra}",
                "source": "extra_prune_paths",
                "reason": "explicit_prune_path",
                "eligible": True,
            }
        )

    candidates_evaluated = 0
    eligible_count = 0
    archived_count = 0
    pruned_count = 0
    skipped_immutable_count = 0
    skipped_ineligible_count = 0
    receipts: list[ArchiveBeforeDeleteReceipt] = []
    processed_paths: set[str] = set()

    for cand in unified_candidates:
        candidates_evaluated += 1
        raw_p = Path(cand["path"])
        if raw_p.is_absolute():
            try:
                rel_path = _normalize_relpath(raw_p.resolve().relative_to(root))
            except ValueError:
                skipped_ineligible_count += 1
                warnings.append(f"Skipped candidate outside repo root: {cand['path']}")
                continue
        else:
            rel_path = _normalize_relpath(cand["path"])

        if not _is_path_safe_for_reap(rel_path, root):
            skipped_immutable_count += 1
            continue

        if not cand["eligible"]:
            skipped_ineligible_count += 1
            continue

        eligible_count += 1
        target = (root / rel_path).resolve()
        if not target.is_file() or rel_path in processed_paths:
            continue

        processed_paths.add(rel_path)
        receipt = archive_before_delete(
            target,
            repo_root=root,
            archive_dir=resolved_archive_dir,
            candidate_id=cand["candidate_id"],
            source=cand["source"],
            reason=cand["reason"],
            dry_run=dry_run,
        )
        receipts.append(receipt)
        if not dry_run:
            archived_count += 1
            if receipt.deleted:
                pruned_count += 1

    manifest_path: str | None = None
    report = AutonomousPruningReport(
        schema_version=SCHEMA_VERSION,
        repo_root=str(root),
        archive_dir=str(resolved_archive_dir),
        manifest_path=manifest_path,
        generated_utc=_format_utc(_utc_now()),
        dry_run=bool(dry_run),
        candidates_evaluated=candidates_evaluated,
        eligible_count=eligible_count,
        archived_count=archived_count,
        pruned_count=pruned_count,
        skipped_immutable_count=skipped_immutable_count,
        skipped_ineligible_count=skipped_ineligible_count,
        receipts=receipts,
        expired_prompt_findings=expired_prompt_findings,
        borax_shelfware_candidates=borax_shelfware_candidates,
        reaper_plan=reaper_plan.to_dict(),
        warnings=warnings,
    )

    if not dry_run:
        resolved_archive_dir.mkdir(parents=True, exist_ok=True)
        manifest_file = resolved_archive_dir / "pruning_manifest.json"
        report.manifest_path = str(manifest_file)
        report.receipt_sha256 = _sha256_canonical(report.to_dict())
        manifest_file.write_text(
            json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    else:
        report.receipt_sha256 = _sha256_canonical(report.to_dict())

    return report
