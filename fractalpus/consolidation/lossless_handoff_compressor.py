"""Lossless handoff compressor and claim-preservation verifier (WN4-05).

Pure Python 3.10+ stdlib implementation with zero third-party dependencies.
Compresses verbose shift transcripts and ``SHIFT_HANDOFF.json`` payloads into
compact ``CompressedHandoffCapsuleV1`` capsules while guaranteeing 100%
retention of irreducible anchors:
  - founder_rulings
  - uuids
  - commit_shas
  - issue_pr_refs
  - file_paths
  - exit_codes
  - tensions_and_hedges
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import random
import re
import time
from typing import Any, Mapping, Sequence

from fractalpus.consolidation.memory_cone_fidelity import (
    verify_memory_cone_fidelity,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "CompressedHandoffCapsuleV1"
VERIFICATION_SCHEMA_VERSION = "LosslessVerificationResultV1"
ORGAN_ID = "fractalpus.consolidation.lossless_handoff_compressor"
DEFAULT_MAX_BYTES = 32768
DEFAULT_BUDGET_MS = 500.0
DAG_PATH = "smartscripts/handoff_and_scope_3gear.smartscript.json"
S2_CACHE_REL_PATH = Path(".ops/cache/handoff_3gear_s2.json")

ANCHOR_CATEGORIES: tuple[str, ...] = (
    "founder_rulings",
    "uuids",
    "commit_shas",
    "issue_pr_refs",
    "file_paths",
    "exit_codes",
    "tensions_and_hedges",
)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class LosslessCompressionError(ValueError):
    """Base error for lossless handoff compression failures."""


class LosslessAnchorDroppedError(LosslessCompressionError):
    """Raised when one or more irreducible anchors are missing after compression."""

    def __init__(
        self,
        message: str,
        *,
        missing_anchors: dict[str, list[str]] | None = None,
        result: LosslessVerificationResult | None = None,
    ) -> None:
        super().__init__(message)
        self.missing_anchors: dict[str, list[str]] = (
            {k: list(v) for k, v in missing_anchors.items()}
            if missing_anchors
            else {}
        )
        self.result: LosslessVerificationResult | None = result


class BudgetOverflowError(LosslessAnchorDroppedError):
    """Raised when irreducible anchors alone exceed the strict byte budget."""

    def __init__(
        self,
        message: str,
        *,
        required_bytes: int,
        budget_bytes: int,
        missing_anchors: dict[str, list[str]] | None = None,
        result: LosslessVerificationResult | None = None,
    ) -> None:
        super().__init__(
            message,
            missing_anchors=missing_anchors,
            result=result,
        )
        self.required_bytes: int = int(required_bytes)
        self.budget_bytes: int = int(budget_bytes)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass
class LosslessVerificationResult:
    """Verification report checking 100% retention of irreducible anchors."""

    schema_version: str = VERIFICATION_SCHEMA_VERSION
    passed: bool = False
    source_anchor_count: int = 0
    retained_anchor_count: int = 0
    missing_anchors: dict[str, list[str]] = field(default_factory=dict)
    checked_categories: list[str] = field(default_factory=lambda: list(ANCHOR_CATEGORIES))
    anchor_digest_source: str = ""
    anchor_digest_capsule: str | None = None
    digest_match: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": bool(self.passed),
            "source_anchor_count": int(self.source_anchor_count),
            "retained_anchor_count": int(self.retained_anchor_count),
            "missing_anchors": {k: list(v) for k, v in self.missing_anchors.items()},
            "checked_categories": list(self.checked_categories),
            "anchor_digest_source": str(self.anchor_digest_source),
            "anchor_digest_capsule": self.anchor_digest_capsule,
            "digest_match": bool(self.digest_match),
        }

    def to_json(self, *, indent: int | None = None) -> str:
        if indent is None:
            return json.dumps(self.to_dict(), separators=(",", ":"), ensure_ascii=False)
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)


@dataclass
class CompressedHandoffCapsuleV1:
    """Compact lossless handoff capsule with verified irreducible anchors."""

    schema_version: str = SCHEMA_VERSION
    anchors: dict[str, list[str]] = field(default_factory=dict)
    distilled_summary: str = ""
    anchor_digest: str = ""
    verification: dict[str, Any] = field(default_factory=dict)
    source_bytes: int = 0
    compressed_bytes: int = 0
    compression_ratio: float = 0.0
    budget_bytes: int = DEFAULT_MAX_BYTES
    within_budget: bool = True
    elapsed_ms: float = 0.0
    three_gear_receipt: dict[str, Any] | None = None
    _serialize_receipt: bool = field(default=False, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "anchors": {cat: list(self.anchors.get(cat, [])) for cat in ANCHOR_CATEGORIES},
            "distilled_summary": self.distilled_summary,
            "anchor_digest": self.anchor_digest,
            "verification": dict(self.verification),
            "source_bytes": int(self.source_bytes),
            "compressed_bytes": int(self.compressed_bytes),
            "compression_ratio": float(self.compression_ratio),
            "budget_bytes": int(self.budget_bytes),
            "within_budget": bool(self.within_budget),
            "elapsed_ms": float(self.elapsed_ms),
        }
        if self._serialize_receipt and self.three_gear_receipt is not None:
            payload["three_gear_receipt"] = dict(self.three_gear_receipt)
        return payload

    def to_json(self, *, indent: int | None = None) -> str:
        if indent is None:
            return json.dumps(self.to_dict(), separators=(",", ":"), ensure_ascii=False)
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    def byte_size(self) -> int:
        return len(self.to_json().encode("utf-8"))


# ---------------------------------------------------------------------------
# DecisionEffectV1 telemetry helper (fail-open, respects FRACTALPUS_OPS_DIR)
# ---------------------------------------------------------------------------


def _emit_consolidation_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    dry_run: bool = False,
    explicit_ops_dir: bool = False,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if dry_run or (detail and detail.get("dry_run")):
        return None
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if env_ops:
        eff_ops: Path | str = env_ops
    elif ops_dir is not None and (explicit_ops_dir or Path(ops_dir).is_dir()):
        eff_ops = ops_dir
    else:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            ORGAN_ID,
            phase=f"consolidation:{action}",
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


# ---------------------------------------------------------------------------
# Pre-compiled patterns & structured key sets
# ---------------------------------------------------------------------------

_FOUNDER_KEYS = frozenset(
    {
        "stop_condition",
        "stop_conditions",
        "founder_ruling",
        "founder_rulings",
        "founder_directive",
        "founder_directives",
        "non_negotiable",
        "non_negotiables",
        "rulings",
        "invariants",
    }
)

_COMMIT_KEYS = frozenset(
    {
        "commit",
        "commit_sha",
        "head_sha",
        "base_sha",
        "merge_sha",
        "parent_commit",
        "rev",
        "revision",
        "sha",
    }
)

_ISSUE_PR_KEYS = frozenset(
    {
        "issue",
        "issue_number",
        "pr",
        "pr_number",
        "epic",
        "epic_number",
    }
)

_EXIT_CODE_KEYS = frozenset(
    {
        "exit_code",
        "returncode",
        "return_code",
        "rc",
    }
)

_TENSION_KEYS = frozenset(
    {
        "tensions",
        "unresolved_tensions",
        "disagreements",
        "blockers",
        "open_questions",
        "risks",
        "hedges",
        "falsified",
        "falsified_paths",
        "falsified_hypotheses",
        "rejected_paths",
        "dead_ends",
        "caveats",
        "uncertainties",
        "competing_views",
        "dissent",
    }
)

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)

_HEX_7_40_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_HAS_DIGIT_RE = re.compile(r"[0-9]")
_HAS_HEX_ALPHA_RE = re.compile(r"[a-fA-F]")

_COMMIT_LABEL_RE = re.compile(
    r"(?i)\b(?:commit_sha|merge_commit|parent_commit|commit|sha1|sha|head|base|revision|rev|tip|hash)"
    r"(?:\s*[:=]\s*|\s+)`?([0-9a-fA-F]{7,40})(?![0-9a-fA-F])"
)

_ISSUE_PR_RE = re.compile(
    r"(?<![A-Za-z0-9_&#])(?:(?:PR|Issue|Closes|Fixes|Part of|Resolves)\s+)?#([1-9]\d{0,6})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

_WINDOWS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:\\(?:[A-Za-z0-9._-]+\\)+[A-Za-z0-9._-]+"
)

_POSIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\.[A-Za-z0-9]+"
)

_REL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/\\.-])(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\."
    r"(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|rs|blood|md|json|jsonl|toml|ya?ml|"
    r"sh|ps1|bat|cmd|sql|txt|cfg|ini|html|css|xml|csv|lock|go|java|c|cpp|h|hpp)\b"
)

_EXIT_CODE_RE = re.compile(
    r"(?i)(?:\b(?:exit[_\s]+code|exit\s+status|return[_\s]+code|returncode)(?:\s*[:=]\s*|\s+)|\brc\s*=\s*)(-?\d+)\b"
)

_FOUNDER_MARKERS: tuple[str, ...] = (
    "[founder_ruling]",
    "[stop_condition]",
    "stop_condition:",
    "stop_condition=",
    "founder ruling:",
    "founder ruling=",
    "founder directive:",
    "founder directive=",
    "founder invariant:",
    "founder invariant=",
    "founder decision:",
    "founder decision=",
    "founder mandate:",
    "founder mandate=",
    "ruling:",
    "ruling=",
    "non-negotiable:",
    "non-negotiable=",
    "non negotiable:",
    "non negotiable=",
)

_TENSION_MARKERS: tuple[str, ...] = (
    "[tension]",
    "[blocker]",
    "[falsified]",
    "[hedge]",
    "[disagreement]",
    "[unverified]",
    "[open_question]",
    "tension:",
    "tension=",
    "unresolved:",
    "unresolved=",
    "unresolved tension",
    "disagreement:",
    "disagreement=",
    "blocker:",
    "blocker=",
    "blocked by:",
    "blocked by=",
    "falsified path:",
    "falsified path=",
    "falsified:",
    "falsified=",
    "rejected:",
    "rejected=",
    "caveat:",
    "caveat=",
    "hedge:",
    "hedge=",
    "uncertainty:",
    "uncertainty=",
    "competing view:",
    "competing view=",
    "dissent:",
    "dissent=",
    "open question:",
    "open question=",
    "unverified:",
    "unverified=",
    "disputed:",
    "disputed=",
    "not yet verified",
    "remains contested",
    "cannot confirm",
    "hypothesized but",
    "contradicts",
    "needs live verification",
    "might be",
    "trade-off",
)


def _is_founder_ruling_line(line: str) -> bool:
    low = line.lower()
    return any(marker in low for marker in _FOUNDER_MARKERS)


def _is_tension_or_hedge_line(line: str) -> bool:
    low = line.lower()
    return any(marker in low for marker in _TENSION_MARKERS)


def _is_3gear_offline(offline: bool) -> bool:
    if offline:
        return True
    raw = os.environ.get("FRACTALPUS_3GEAR_OFFLINE", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _resolve_jev_model() -> str:
    try:
        from fractalpus import config_loader as cfg_mod

        slug = getattr(cfg_mod, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
        if hasattr(cfg_mod, "resolve_jev_config"):
            cfg = cfg_mod.resolve_jev_config()
            if isinstance(cfg, Mapping):
                model = cfg.get("model")
                if isinstance(model, str) and model.strip():
                    return model.strip()
    except Exception:
        pass
    try:
        from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID

        return str(HOSTED_JEV_MODEL_ID)
    except Exception:
        return ""


def _resolve_openrouter_model() -> str:
    try:
        from fractalpus.intel.provider_router import RECOMMENDED_MODEL

        if isinstance(RECOMMENDED_MODEL, str) and RECOMMENDED_MODEL.strip():
            return RECOMMENDED_MODEL.strip()
    except Exception:
        pass
    try:
        from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL

        return str(OPENROUTER_DEEPSEEK_V41_1214_MODEL)
    except Exception:
        return ""


def _load_s2_cache(cache_path: Path) -> dict[str, str]:
    try:
        if cache_path.is_file():
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def _save_s2_cache(cache_path: Path, cache: dict[str, str]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(cache, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
    except Exception:
        pass


def _run_s1_jev_verify(
    *,
    anchors: dict[str, list[str]],
    summary: str,
    jev_model: str,
    jev_ask_pack_fn: Any = None,
) -> tuple[str, str | None, str | None]:
    """Run hosted Jev S1 verification pack; fail-open on error."""
    has_key = bool(
        os.environ.get("JEV_API_KEY", "").strip()
        or os.environ.get("SYSTEMONE_API_KEY", "").strip()
    )
    if jev_ask_pack_fn is None and not has_key:
        return "skipped_no_key", None, "no_jev_api_key"
    ask_fn = jev_ask_pack_fn
    if ask_fn is None:
        try:
            from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

            ask_fn = ask_s1_pack
        except Exception as exc:
            return "fallback", None, f"jev_import_error:{type(exc).__name__}"
    questions = [
        {
            "id": "founder_rulings_preserved",
            "type": "noul",
            "instructions": "Are all founder rulings and stop conditions preserved verbatim?",
        },
        {
            "id": "tensions_and_hedges_preserved",
            "type": "noul",
            "instructions": "Are unresolved tensions, blockers, and hedges preserved verbatim?",
        },
        {
            "id": "anchors_complete",
            "type": "score",
            "instructions": "Rate completeness of the extracted irreducible handoff anchors.",
        },
    ]
    context = {
        "anchor_counts": {k: len(v) for k, v in anchors.items()},
        "summary_preview": summary[:1200],
        "model": jev_model,
    }
    try:
        res = ask_fn(context, questions, model=jev_model)
        call_id: str | None = None
        if isinstance(res, Mapping):
            raw_id = res.get("call_id") or res.get("id") or res.get("receipt_id")
            if raw_id is not None:
                call_id = str(raw_id)
        else:
            raw_id = getattr(res, "call_id", None) or getattr(res, "request_id", None)
            if raw_id is not None:
                call_id = str(raw_id)
            status = str(getattr(res, "status", "ok") or "ok")
            if status in {"error", "skipped"}:
                reason = str(getattr(res, "skipped_reason", None) or f"jev_status:{status}")
                return "fallback", call_id, reason
        return "live", call_id, None
    except Exception as exc:
        return "fallback", None, f"jev_error:{type(exc).__name__}"


_S2_SKIP_DIRS = frozenset({".git", ".ops", "__pycache__", "node_modules", ".venv", "venv"})
_S2_FORBIDDEN_NAME_TOKENS = (".env", "secret", "credential", "token", "private_key", "id_rsa")


def _s2_safe_repo_path(repo_root: Path, raw_path: str) -> Path | None:
    """Resolve a repo-relative path safely within repo_root, skipping forbidden dirs/files."""
    try:
        root = repo_root.resolve()
        candidate = (root / raw_path).resolve()
        candidate.relative_to(root)
    except Exception:
        return None
    parts_low = [p.lower() for p in candidate.relative_to(root).parts]
    if any(p in _S2_SKIP_DIRS for p in parts_low):
        return None
    name_low = candidate.name.lower()
    if any(tok in name_low for tok in _S2_FORBIDDEN_NAME_TOKENS):
        return None
    return candidate


def _s2_readonly_tools_schema() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a repo-relative file safely (read-only).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_code",
                "description": "Search for a literal substring across repo source files.",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_files",
                "description": "List files under a repo-relative directory.",
                "parameters": {
                    "type": "object",
                    "properties": {"directory": {"type": "string"}},
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "git_log",
                "description": "Return recent git log lines for a repo-relative path or repo.",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            },
        },
    ]


def _s2_execute_tool(repo_root: Path, name: str, args: Mapping[str, Any]) -> str:
    import subprocess

    if name == "read_file":
        target = _s2_safe_repo_path(repo_root, str(args.get("path", "")))
        if target is None or not target.is_file():
            return "ERROR: path forbidden or not found"
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(args.get("start_line") or 1))
        end = int(args.get("end_line") or len(lines))
        return "\n".join(lines[start - 1 : end])
    if name == "list_files":
        rel_dir = str(args.get("directory") or ".")
        target = _s2_safe_repo_path(repo_root, rel_dir)
        if target is None or not target.is_dir():
            return "ERROR: directory forbidden or not found"
        out: list[str] = []
        for entry in sorted(target.iterdir()):
            if entry.name.lower() in _S2_SKIP_DIRS:
                continue
            rel = entry.relative_to(repo_root.resolve()).as_posix()
            if _s2_safe_repo_path(repo_root, rel) is not None:
                out.append(rel + ("/" if entry.is_dir() else ""))
        return "\n".join(out)
    if name == "search_code":
        query = str(args.get("query") or "").strip()
        if not query:
            return ""
        hits: list[str] = []
        for path in repo_root.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(repo_root).as_posix()
            safe = _s2_safe_repo_path(repo_root, rel)
            if safe is None:
                continue
            try:
                content = safe.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            for idx, line in enumerate(content.splitlines(), start=1):
                if query in line:
                    hits.append(f"{rel}:{idx}:{line.strip()}")
                    if len(hits) >= 40:
                        return "\n".join(hits)
        return "\n".join(hits)
    if name == "git_log":
        raw = str(args.get("path") or "").strip()
        cmd = ["git", "log", "--oneline", "-n", "10"]
        if raw:
            safe = _s2_safe_repo_path(repo_root, raw)
            if safe is None:
                return "ERROR: path forbidden"
            cmd.extend(["--", safe.relative_to(repo_root.resolve()).as_posix()])
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            return (proc.stdout or "").strip()
        except Exception as exc:
            return f"ERROR: git_log failed ({type(exc).__name__})"
    return f"ERROR: unknown tool {name}"


def _gather_s2_neighborhood_context(
    repo_root: Path,
    anchors: dict[str, list[str]],
) -> tuple[str, int]:
    """Gather rich architectural neighborhood context for anchored file_paths."""
    snippets: list[str] = []
    seen_files: set[str] = set()
    for raw_path in anchors.get("file_paths", []):
        norm = raw_path.replace("\\", "/")
        safe = _s2_safe_repo_path(repo_root, norm)
        if safe is None or not safe.is_file():
            continue
        rel = safe.relative_to(repo_root.resolve()).as_posix()
        if rel in seen_files:
            continue
        seen_files.add(rel)
        try:
            content = safe.read_text(encoding="utf-8", errors="replace")
            snippets.append(f"### FILE: {rel}\n{content}")
        except Exception:
            continue
    git_summary = _s2_execute_tool(repo_root, "git_log", {})
    if git_summary and not git_summary.startswith("ERROR:"):
        snippets.append(f"### RECENT GIT LOG\n{git_summary}")
    return "\n\n".join(snippets), len(seen_files)


def _run_s2_openrouter_distill(
    *,
    text: str,
    anchors: dict[str, list[str]],
    anchor_digest: str,
    remaining_bytes: int,
    openrouter_model: str,
    openrouter_fn: Any = None,
) -> tuple[str | None, str, bool, str | None, int, int]:
    """Run OpenRouter S2 distillation with neighborhood context, read-only tool loop, and SHA-256 disk cache."""
    if remaining_bytes < 32:
        return None, "skipped_budget", False, "insufficient_budget", 0, 0
    has_key = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
    if openrouter_fn is None and not has_key:
        return None, "skipped_no_key", False, "no_openrouter_api_key", 0, 0
    repo_root = Path.cwd()
    neighborhood, context_files_count = _gather_s2_neighborhood_context(repo_root, anchors)
    prompt = (
        f"Distill this handoff context into <= {remaining_bytes} UTF-8 bytes "
        f"without altering or dropping any anchor ({anchor_digest[:12]}).\n"
        f"Anchors: {json.dumps(anchors, ensure_ascii=False)}\n"
        f"Neighborhood Context ({context_files_count} file(s)):\n{neighborhood}\n"
        f"Full Handoff Context:\n{text}"
    )
    digest_key = hashlib.sha256(
        f"{openrouter_model}\0{prompt}\0{anchor_digest}".encode("utf-8")
    ).hexdigest()
    cache = _load_s2_cache(S2_CACHE_REL_PATH)
    if digest_key in cache:
        return cache[digest_key], "cache_hit", True, None, 0, context_files_count

    # DRY Delegation Hook: prefer canonical SmartScriptAgenticEngine when available on main.
    if openrouter_fn is None:
        try:
            from fractalpus.smartscripts.agentic_engine import (  # type: ignore[import-not-found]
                SmartScriptAgenticEngine,
            )

            engine = SmartScriptAgenticEngine()
            if hasattr(engine, "explore"):
                res = engine.explore(
                    prompt=prompt,
                    model=openrouter_model,
                    repo_root=repo_root,
                    tools=list(_s2_readonly_tools_schema()),
                )
                text_out = str(getattr(res, "content", None) or (res.get("content") if isinstance(res, Mapping) else res) or "").strip()
                tcc = int(getattr(res, "tool_calls_count", 0) or (res.get("tool_calls_count", 0) if isinstance(res, Mapping) else 0))
                if text_out:
                    cache[digest_key] = text_out
                    _save_s2_cache(S2_CACHE_REL_PATH, cache)
                    return text_out, "live_ok", False, None, tcc, context_files_count
        except ImportError:
            pass
        except Exception:
            pass

    caller = openrouter_fn
    if caller is None:
        try:
            from urllib import request as _urllib_request

            from fractalpus.intel.openrouter_client import (
                OPENROUTER_ENDPOINT,
                OPENROUTER_REFERER,
                OPENROUTER_TITLE,
                redact_egress_text,
                resolve_openrouter_key,
            )

            api_key = resolve_openrouter_key()
            if not api_key:
                return None, "skipped_no_key", False, "no_openrouter_api_key", 0, context_files_count

            def _http_caller(
                *,
                prompt: str = "",
                messages: list[dict[str, Any]] | None = None,
                tools: list[dict[str, Any]] | None = None,
                model: str = "",
                provider: dict[str, Any] | None = None,
            ) -> dict[str, Any]:
                msgs = messages if messages is not None else [{"role": "user", "content": prompt}]
                redacted_msgs = []
                for m in msgs:
                    mc = dict(m)
                    if isinstance(mc.get("content"), str):
                        mc["content"] = redact_egress_text(mc["content"])
                    redacted_msgs.append(mc)
                body: dict[str, Any] = {
                    "model": model,
                    "messages": redacted_msgs,
                    "provider": provider or {"sort": "price", "allow_fallbacks": True},
                }
                if tools:
                    body["tools"] = tools
                req = _urllib_request.Request(
                    OPENROUTER_ENDPOINT,
                    data=json.dumps(body).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": OPENROUTER_REFERER,
                        "X-Title": OPENROUTER_TITLE,
                    },
                    method="POST",
                )
                with _urllib_request.urlopen(req, timeout=45.0) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                choices = raw.get("choices") or []
                msg = (choices[0].get("message") or {}) if choices else {}
                return {
                    "content": msg.get("content") or "",
                    "tool_calls": msg.get("tool_calls") or [],
                    "model": raw.get("model") or model,
                }

            caller = _http_caller
        except Exception as exc:
            return None, "fallback", False, f"openrouter_import_error:{type(exc).__name__}", 0, context_files_count
    try:
        model_id = openrouter_model
        if model_id and ":" not in model_id:
            model_id = f"{model_id}:floor"
        tools = _s2_readonly_tools_schema()
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    "You are a lossless handoff distiller. Output ONLY the distilled summary "
                    "preserving every irreducible anchor (founder rulings, UUIDs, commit SHAs, "
                    "issue/PR refs, file paths, exit codes, tensions/hedges). Never echo instructions."
                ),
            },
            {"role": "user", "content": prompt},
        ]
        tool_calls_count = 0
        distilled = ""
        for _turn in range(6):
            try:
                res = caller(
                    prompt=prompt,
                    messages=messages,
                    tools=tools,
                    model=model_id,
                    provider={"sort": "price"},
                )
            except TypeError:
                res = caller(
                    prompt=prompt,
                    model=model_id,
                    provider={"sort": "price"},
                )
            if isinstance(res, str):
                distilled = res.strip()
                break
            if isinstance(res, Mapping):
                tool_calls = res.get("tool_calls") or []
                if isinstance(tool_calls, list) and tool_calls:
                    messages.append({"role": "assistant", "content": res.get("content") or "", "tool_calls": tool_calls})
                    for tc in tool_calls:
                        fn = tc.get("function") if isinstance(tc, Mapping) else {}
                        fn_name = str(fn.get("name") or "") if isinstance(fn, Mapping) else ""
                        raw_args = fn.get("arguments") if isinstance(fn, Mapping) else {}
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                        out = _s2_execute_tool(repo_root, fn_name, parsed_args if isinstance(parsed_args, Mapping) else {})
                        tool_calls_count += 1
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": str(tc.get("id") or f"tc_{tool_calls_count}"),
                                "content": out,
                            }
                        )
                    continue
                distilled = str(res.get("text") or res.get("content") or "").strip()
                break
            break
        if not distilled:
            return None, "fallback", False, "openrouter_empty_response", tool_calls_count, context_files_count
        cache[digest_key] = distilled
        _save_s2_cache(S2_CACHE_REL_PATH, cache)
        return distilled, "live_ok", False, None, tool_calls_count, context_files_count
    except Exception as exc:
        return None, "fallback", False, f"openrouter_error:{type(exc).__name__}", 0, context_files_count

_TRAILING_PATH_PUNCT = ".,;:!?)'\""

_WS_COLLAPSE_RE = re.compile(r"\s+")
_NOISE_LINE_RE = re.compile(r"^[\s\-_=*~`#|:;,.+]+$")
_BOILERPLATE_SUBSTRINGS = (
    "heartbeat",
    "polling status",
    "waiting for notification",
    "still running",
    "noop tick",
    "debug keepalive",
    "progress update: 0%",
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _empty_anchors() -> dict[str, list[str]]:
    return {cat: [] for cat in ANCHOR_CATEGORIES}


def _collapse_ws(text: str) -> str:
    return _WS_COLLAPSE_RE.sub(" ", text).strip()


def _normalize_path_token(raw: str) -> str:
    cleaned = raw.rstrip(_TRAILING_PATH_PUNCT)
    return cleaned


def _is_valid_free_text_sha(token: str) -> bool:
    if not _HEX_7_40_RE.fullmatch(token):
        return False
    if not _HAS_DIGIT_RE.search(token):
        return False
    if len(token) < 12 and not _HAS_HEX_ALPHA_RE.search(token):
        return False
    return True


def _is_valid_structured_sha(token: str) -> bool:
    return bool(_HEX_7_40_RE.fullmatch(token) and _HAS_DIGIT_RE.search(token))


def _mask_uuid_spans(text: str) -> str:
    if "-" not in text:
        return text
    return _UUID_RE.sub(lambda m: " " * (m.end() - m.start()), text)


def _source_to_text_and_bytes(
    source: str | bytes | Path | Mapping[str, Any],
) -> tuple[str, int, Any]:
    """Return ``(text_repr, source_bytes, parsed_obj_or_None)``."""
    if isinstance(source, Path):
        raw_bytes = source.read_bytes()
        text = raw_bytes.decode("utf-8", errors="replace")
        return text, len(raw_bytes), None
    if isinstance(source, (bytes, bytearray)):
        raw_bytes = bytes(source)
        text = raw_bytes.decode("utf-8", errors="replace")
        return text, len(raw_bytes), None
    if isinstance(source, Mapping):
        text = json.dumps(dict(source), ensure_ascii=False, separators=(",", ":"))
        return text, len(text.encode("utf-8")), dict(source)
    if isinstance(source, str):
        return source, len(source.encode("utf-8")), None
    raise TypeError(f"Unsupported source type: {type(source).__name__}")


def _extract_from_free_text(
    text: str,
    *,
    founder_seen: set[str],
    founder_out: list[str],
    uuid_seen: set[str],
    uuid_out: list[str],
    sha_seen: set[str],
    sha_out: list[str],
    issue_set: set[int],
    path_set: set[str],
    exit_set: set[int],
    tension_seen: set[str],
    tension_out: list[str],
) -> None:
    if not text:
        return

    # 1. UUIDs (extract before masking for SHA scan)
    if "-" in text:
        for match in _UUID_RE.finditer(text):
            val = match.group(0)
            low = val.lower()
            if low not in uuid_seen:
                uuid_seen.add(low)
                uuid_out.append(val)

    # 2. Commit SHAs (mask UUID spans first)
    masked = _mask_uuid_spans(text)
    for match in _COMMIT_LABEL_RE.finditer(masked):
        candidate = match.group(1)
        if _is_valid_free_text_sha(candidate):
            low = candidate.lower()
            if low not in sha_seen:
                sha_seen.add(low)
                sha_out.append(candidate)

    # 3. Issue / PR refs
    if "#" in text:
        for match in _ISSUE_PR_RE.finditer(text):
            num = int(match.group(1))
            if num > 0:
                issue_set.add(num)

    # 4. File paths (Windows, POSIX absolute, relative repo paths)
    if "\\" in text:
        for match in _WINDOWS_PATH_RE.finditer(text):
            tok = _normalize_path_token(match.group(0))
            if tok:
                path_set.add(tok)
    if "/" in text:
        for match in _POSIX_PATH_RE.finditer(text):
            tok = _normalize_path_token(match.group(0))
            if tok:
                path_set.add(tok)
        for match in _REL_PATH_RE.finditer(text):
            tok = _normalize_path_token(match.group(0))
            if tok:
                path_set.add(tok)

    # 5. Exit codes
    for match in _EXIT_CODE_RE.finditer(text):
        exit_set.add(int(match.group(1)))

    # 6. Line-level founder rulings and tensions/hedges
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _is_founder_ruling_line(line):
            normalized = _collapse_ws(line)
            if normalized not in founder_seen:
                founder_seen.add(normalized)
                founder_out.append(normalized)
        if _is_tension_or_hedge_line(line):
            normalized = _collapse_ws(line)
            if normalized not in tension_seen:
                tension_seen.add(normalized)
                tension_out.append(normalized)


def _walk_structured(
    obj: Any,
    *,
    founder_seen: set[str],
    founder_out: list[str],
    uuid_seen: set[str],
    uuid_out: list[str],
    sha_seen: set[str],
    sha_out: list[str],
    issue_set: set[int],
    path_set: set[str],
    exit_set: set[int],
    tension_seen: set[str],
    tension_out: list[str],
) -> None:
    if isinstance(obj, Mapping):
        for raw_key, value in obj.items():
            key = str(raw_key).strip().lower()

            if key in _FOUNDER_KEYS:
                _collect_verbatim_entries(value, founder_seen, founder_out)
            if key in _TENSION_KEYS:
                _collect_verbatim_entries(value, tension_seen, tension_out)
            if key in _COMMIT_KEYS:
                _collect_structured_shas(value, sha_seen, sha_out)
            if key in _ISSUE_PR_KEYS:
                _collect_structured_issues(value, issue_set)
            if key in _EXIT_CODE_KEYS:
                _collect_structured_exit_codes(value, exit_set)

            _walk_structured(
                value,
                founder_seen=founder_seen,
                founder_out=founder_out,
                uuid_seen=uuid_seen,
                uuid_out=uuid_out,
                sha_seen=sha_seen,
                sha_out=sha_out,
                issue_set=issue_set,
                path_set=path_set,
                exit_set=exit_set,
                tension_seen=tension_seen,
                tension_out=tension_out,
            )
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _walk_structured(
                item,
                founder_seen=founder_seen,
                founder_out=founder_out,
                uuid_seen=uuid_seen,
                uuid_out=uuid_out,
                sha_seen=sha_seen,
                sha_out=sha_out,
                issue_set=issue_set,
                path_set=path_set,
                exit_set=exit_set,
                tension_seen=tension_seen,
                tension_out=tension_out,
            )
    elif isinstance(obj, str):
        _extract_from_free_text(
            obj,
            founder_seen=founder_seen,
            founder_out=founder_out,
            uuid_seen=uuid_seen,
            uuid_out=uuid_out,
            sha_seen=sha_seen,
            sha_out=sha_out,
            issue_set=issue_set,
            path_set=path_set,
            exit_set=exit_set,
            tension_seen=tension_seen,
            tension_out=tension_out,
        )


def _collect_verbatim_entries(value: Any, seen: set[str], out: list[str]) -> None:
    if isinstance(value, str):
        cleaned = _collapse_ws(value)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_verbatim_entries(item, seen, out)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(v, str):
                cleaned = _collapse_ws(v)
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    out.append(cleaned)
            else:
                _collect_verbatim_entries(v, seen, out)
    elif value is not None and not isinstance(value, bool):
        cleaned = _collapse_ws(str(value))
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)


def _collect_structured_shas(value: Any, seen: set[str], out: list[str]) -> None:
    if isinstance(value, str):
        cand = value.strip()
        if _is_valid_structured_sha(cand):
            low = cand.lower()
            if low not in seen:
                seen.add(low)
                out.append(cand)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_structured_shas(item, seen, out)


def _collect_structured_issues(value: Any, issue_set: set[int]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        if value > 0:
            issue_set.add(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("#"):
            stripped = stripped[1:]
        if stripped.isdigit():
            num = int(stripped)
            if num > 0:
                issue_set.add(num)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_structured_issues(item, issue_set)


def _collect_structured_exit_codes(value: Any, exit_set: set[int]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        exit_set.add(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+", stripped):
            exit_set.add(int(stripped))
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_structured_exit_codes(item, exit_set)


# ---------------------------------------------------------------------------
# Public API: Extraction & Digest
# ---------------------------------------------------------------------------


def extract_irreducible_anchors(
    source: str | bytes | Path | Mapping[str, Any],
) -> dict[str, list[str]]:
    """Extract all 7 categories of irreducible anchors from ``source``.

    Supports plain text / markdown / JSON / JSONL strings & bytes, ``Path``,
    and ``Mapping`` (e.g. ``SHIFT_HANDOFF.json``).
    """
    text, _size, parsed_obj = _source_to_text_and_bytes(source)

    founder_seen: set[str] = set()
    founder_out: list[str] = []
    uuid_seen: set[str] = set()
    uuid_out: list[str] = []
    sha_seen: set[str] = set()
    sha_out: list[str] = []
    issue_set: set[int] = set()
    path_set: set[str] = set()
    exit_set: set[int] = set()
    tension_seen: set[str] = set()
    tension_out: list[str] = []

    kwargs = dict(
        founder_seen=founder_seen,
        founder_out=founder_out,
        uuid_seen=uuid_seen,
        uuid_out=uuid_out,
        sha_seen=sha_seen,
        sha_out=sha_out,
        issue_set=issue_set,
        path_set=path_set,
        exit_set=exit_set,
        tension_seen=tension_seen,
        tension_out=tension_out,
    )

    if parsed_obj is not None:
        _walk_structured(parsed_obj, **kwargs)
    else:
        stripped = text.strip()
        handled_json = False
        if stripped and stripped[0] in "{[":
            try:
                loaded = json.loads(stripped)
            except json.JSONDecodeError:
                loaded = None
            if isinstance(loaded, (Mapping, list)):
                _walk_structured(loaded, **kwargs)
                handled_json = True

        if not handled_json:
            lines = text.splitlines()
            if len(lines) > 1 and any(
                ln.lstrip().startswith("{") for ln in lines[:20]
            ):
                parsed_any = False
                for ln in lines:
                    s = ln.strip()
                    if not s:
                        continue
                    if s[0] in "{[":
                        try:
                            item = json.loads(s)
                            _walk_structured(item, **kwargs)
                            parsed_any = True
                            continue
                        except json.JSONDecodeError:
                            pass
                    _extract_from_free_text(ln, **kwargs)
                if not parsed_any:
                    pass
            else:
                _extract_from_free_text(text, **kwargs)

    return {
        "founder_rulings": founder_out,
        "uuids": sorted(uuid_out, key=lambda s: s.lower()),
        "commit_shas": sorted(sha_out, key=lambda s: s.lower()),
        "issue_pr_refs": [f"#{n}" for n in sorted(issue_set)],
        "file_paths": sorted(path_set),
        "exit_codes": [f"exit_code={n}" for n in sorted(exit_set)],
        "tensions_and_hedges": tension_out,
    }


def _normalize_anchors(anchors: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for cat in ANCHOR_CATEGORIES:
        raw = anchors.get(cat, [])
        out[cat] = [str(item) for item in raw]
    return out


def compute_anchor_digest(anchors: Mapping[str, Sequence[str]]) -> str:
    """Compute SHA-256 hex digest of canonicalized anchors JSON."""
    normalized = _normalize_anchors(anchors)
    canonical = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


# ---------------------------------------------------------------------------
# Public API: Claim-preservation verification
# ---------------------------------------------------------------------------


def _collect_all_strings(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            out.append(str(k))
            _collect_all_strings(v, out)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _collect_all_strings(item, out)
    elif obj is not None:
        out.append(str(obj))


def _anchor_present_in_text(category: str, anchor: str, haystack: str, haystack_low: str) -> bool:
    if category == "uuids":
        return anchor.lower() in haystack_low
    if category == "commit_shas":
        pat = re.compile(rf"(?<![0-9a-fA-F]){re.escape(anchor)}(?![0-9a-fA-F])", re.IGNORECASE)
        return bool(pat.search(haystack))
    if category == "issue_pr_refs":
        pat = re.compile(rf"(?<![A-Za-z0-9_&#]){re.escape(anchor)}(?![A-Za-z0-9_])")
        return bool(pat.search(haystack))
    if category == "exit_codes":
        code = anchor.split("=", 1)[1] if "=" in anchor else anchor
        pat = re.compile(
            rf"(?i)(?:\b(?:exit[_\s]+code|exit\s+status|return[_\s]+code|returncode)(?:\s*[:=]\s*|\s+)|\brc\s*=\s*)(?<![\d-]){re.escape(code)}(?!\d)\b"
        )
        return bool(pat.search(haystack))
    return anchor in haystack


def verify_claim_preservation(
    source: str | bytes | Path | Mapping[str, Any],
    capsule: CompressedHandoffCapsuleV1 | Mapping[str, Any] | str | bytes | Path,
    *,
    strict: bool = False,
) -> LosslessVerificationResult:
    """Verify 100% of irreducible anchors extracted from ``source`` exist in ``capsule``."""
    source_anchors = extract_irreducible_anchors(source)
    source_digest = compute_anchor_digest(source_anchors)
    source_count = sum(len(source_anchors[c]) for c in ANCHOR_CATEGORIES)

    structured_anchors: Mapping[str, Any] | None = None
    embedded_digest: str | None = None

    if isinstance(capsule, CompressedHandoffCapsuleV1):
        structured_anchors = capsule.anchors
        embedded_digest = capsule.anchor_digest or None
    elif isinstance(capsule, Mapping) and isinstance(capsule.get("anchors"), Mapping):
        structured_anchors = capsule["anchors"]
        raw_d = capsule.get("anchor_digest")
        embedded_digest = str(raw_d) if raw_d is not None and str(raw_d) else None
    elif isinstance(capsule, (str, bytes, bytearray, Path)):
        text_c, _sz, _parsed = _source_to_text_and_bytes(capsule)
        stripped = text_c.strip()
        if stripped.startswith("{"):
            try:
                maybe_obj = json.loads(stripped)
            except json.JSONDecodeError:
                maybe_obj = None
            if isinstance(maybe_obj, Mapping) and isinstance(maybe_obj.get("anchors"), Mapping):
                structured_anchors = maybe_obj["anchors"]
                raw_d = maybe_obj.get("anchor_digest")
                embedded_digest = str(raw_d) if raw_d is not None and str(raw_d) else None

    missing: dict[str, list[str]] = {}
    retained = 0
    capsule_digest: str | None = None
    digest_match = False

    if structured_anchors is not None:
        normalized_cap = _normalize_anchors(structured_anchors)
        capsule_digest = compute_anchor_digest(normalized_cap)
        if embedded_digest is not None:
            digest_match = (embedded_digest == capsule_digest) and (capsule_digest == source_digest)
        else:
            digest_match = capsule_digest == source_digest

        for cat in ANCHOR_CATEGORIES:
            cap_items = normalized_cap.get(cat, [])
            if cat in ("uuids", "commit_shas"):
                cap_set = {x.lower() for x in cap_items}
                for anchor in source_anchors[cat]:
                    if anchor.lower() in cap_set:
                        retained += 1
                    else:
                        missing.setdefault(cat, []).append(anchor)
            else:
                cap_set = set(cap_items)
                for anchor in source_anchors[cat]:
                    if anchor in cap_set:
                        retained += 1
                    else:
                        missing.setdefault(cat, []).append(anchor)

        passed = (not missing) and (digest_match if source_count > 0 else True)
    else:
        if isinstance(capsule, (str, bytes, bytearray, Path)):
            haystack, _sz, _p = _source_to_text_and_bytes(capsule)
        else:
            parts: list[str] = []
            _collect_all_strings(capsule, parts)
            haystack = "\n".join(parts)
        haystack_low = haystack.lower()

        for cat in ANCHOR_CATEGORIES:
            for anchor in source_anchors[cat]:
                if _anchor_present_in_text(cat, anchor, haystack, haystack_low):
                    retained += 1
                else:
                    missing.setdefault(cat, []).append(anchor)
        capsule_digest = None
        digest_match = False
        passed = not missing

    result = LosslessVerificationResult(
        schema_version=VERIFICATION_SCHEMA_VERSION,
        passed=passed,
        source_anchor_count=source_count,
        retained_anchor_count=retained,
        missing_anchors=missing,
        checked_categories=list(ANCHOR_CATEGORIES),
        anchor_digest_source=source_digest,
        anchor_digest_capsule=capsule_digest,
        digest_match=digest_match,
    )
    if strict and not result.passed:
        missing_total = sum(len(v) for v in missing.values())
        msg = (
            f"Lossless anchor preservation failed: {missing_total} missing anchor(s), "
            f"digest_match={digest_match}"
        )
        raise LosslessAnchorDroppedError(msg, missing_anchors=missing, result=result)
    return result


# ---------------------------------------------------------------------------
# Public API: Compression
# ---------------------------------------------------------------------------


def _score_summary_line(line: str) -> int:
    low = line.lower()
    if any(b in low for b in _BOILERPLATE_SUBSTRINGS):
        return -10
    score = 0
    if line.startswith("#") or line.startswith("##"):
        score += 4
    for kw in (
        "summary",
        "decision",
        "result",
        "passed",
        "failed",
        "merged",
        "verified",
        "metric",
        "latency",
        "sla",
        "budget",
        "warning",
        "error",
        "next",
        "action",
        "status",
    ):
        if kw in low:
            score += 2
    if any(ch.isdigit() for ch in line):
        score += 1
    if 24 <= len(line) <= 180:
        score += 2
    return score


def _collect_candidate_summary_lines(text: str, limit: int = 120) -> list[str]:
    seen: set[str] = set()
    scored: list[tuple[int, int, str]] = []
    for idx, raw in enumerate(text.splitlines()):
        line = _collapse_ws(raw)
        if len(line) < 12 or len(line) > 260:
            continue
        if _NOISE_LINE_RE.fullmatch(line):
            continue
        if line in seen:
            continue
        seen.add(line)
        s = _score_summary_line(line)
        if s >= 0:
            scored.append((s, idx, line))
    scored.sort(key=lambda t: (-t[0], t[1]))
    top = sorted(scored[:limit], key=lambda t: t[1])
    return [line for _s, _idx, line in top]


def _converge_capsule_metrics(capsule: CompressedHandoffCapsuleV1) -> int:
    for precision in (6, 5, 4, 3, 2, 1, 0):
        seen: set[tuple[int, float]] = set()
        for _ in range(8):
            actual = capsule.byte_size()
            ratio = (
                round(actual / capsule.source_bytes, precision)
                if capsule.source_bytes > 0
                else 1.0
            )
            state = (actual, ratio)
            if capsule.compressed_bytes == actual and capsule.compression_ratio == ratio:
                return actual
            if state in seen:
                break
            seen.add(state)
            capsule.compressed_bytes = actual
            capsule.compression_ratio = ratio
    actual = capsule.byte_size()
    capsule.compressed_bytes = actual
    return actual


def _make_placeholder_verification(
    anchors: dict[str, list[str]],
    digest: str,
) -> dict[str, Any]:
    total = sum(len(anchors[c]) for c in ANCHOR_CATEGORIES)
    return LosslessVerificationResult(
        schema_version=VERIFICATION_SCHEMA_VERSION,
        passed=True,
        source_anchor_count=total,
        retained_anchor_count=total,
        missing_anchors={},
        checked_categories=list(ANCHOR_CATEGORIES),
        anchor_digest_source=digest,
        anchor_digest_capsule=digest,
        digest_match=True,
    ).to_dict()


def _verify_anchors_against_capsule(
    source_anchors: dict[str, list[str]],
    source_digest: str,
    capsule: CompressedHandoffCapsuleV1,
    *,
    strict: bool = False,
) -> LosslessVerificationResult:
    """Verify ``source_anchors`` against a structured ``CompressedHandoffCapsuleV1``."""
    source_count = sum(len(source_anchors[c]) for c in ANCHOR_CATEGORIES)
    normalized_cap = _normalize_anchors(capsule.anchors)
    capsule_digest = compute_anchor_digest(normalized_cap)
    embedded_digest = capsule.anchor_digest or None
    if embedded_digest is not None:
        digest_match = (embedded_digest == capsule_digest) and (capsule_digest == source_digest)
    else:
        digest_match = capsule_digest == source_digest

    missing: dict[str, list[str]] = {}
    retained = 0
    for cat in ANCHOR_CATEGORIES:
        cap_items = normalized_cap.get(cat, [])
        if cat in ("uuids", "commit_shas"):
            cap_set = {x.lower() for x in cap_items}
            for anchor in source_anchors[cat]:
                if anchor.lower() in cap_set:
                    retained += 1
                else:
                    missing.setdefault(cat, []).append(anchor)
        else:
            cap_set = set(cap_items)
            for anchor in source_anchors[cat]:
                if anchor in cap_set:
                    retained += 1
                else:
                    missing.setdefault(cat, []).append(anchor)

    passed = (not missing) and (digest_match if source_count > 0 else True)
    result = LosslessVerificationResult(
        schema_version=VERIFICATION_SCHEMA_VERSION,
        passed=passed,
        source_anchor_count=source_count,
        retained_anchor_count=retained,
        missing_anchors=missing,
        checked_categories=list(ANCHOR_CATEGORIES),
        anchor_digest_source=source_digest,
        anchor_digest_capsule=capsule_digest,
        digest_match=digest_match,
    )
    if strict and not result.passed:
        missing_total = sum(len(v) for v in missing.values())
        msg = (
            f"Lossless anchor preservation failed: {missing_total} missing anchor(s), "
            f"digest_match={digest_match}"
        )
        raise LosslessAnchorDroppedError(msg, missing_anchors=missing, result=result)
    return result


def enrich_with_session_harvest(
    source_cid: str,
    *,
    transcript_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Optionally enrich handoff context via Gear S0 full-session harvest.

    Uses a function-scoped static import to avoid circular top-level imports
    with ``full_session_handoff_organ``, which imports anchor helpers here.
    """
    from fractalpus.consolidation.full_session_handoff_organ import (
        discover_transcript_dir,
        harvest_session_s0,
    )

    resolved_dir = discover_transcript_dir(source_cid, transcript_dir=transcript_dir)
    if resolved_dir is None:
        return None
    return harvest_session_s0(source_cid, transcript_dir=resolved_dir)


def compress_handoff(
    source: str | bytes | Path | Mapping[str, Any],
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    strict: bool = True,
    ops_dir: Path | str | None = None,
    dry_run: bool = False,
    explicit_ops_dir: bool = False,
    offline: bool = False,
    jev_ask_pack_fn: Any = None,
    openrouter_fn: Any = None,
    source_cid: str | None = None,
    transcript_dir: Path | str | None = None,
) -> CompressedHandoffCapsuleV1:
    """Compress ``source`` into a ``CompressedHandoffCapsuleV1`` with 100% anchor retention."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError(f"max_bytes must be a positive integer, got {max_bytes!r}")

    t0 = time.perf_counter()
    text, source_bytes, parsed_obj = _source_to_text_and_bytes(source)
    anchors = extract_irreducible_anchors(parsed_obj if parsed_obj is not None else text)
    anchor_digest = compute_anchor_digest(anchors)
    placeholder_verif = _make_placeholder_verification(anchors, anchor_digest)

    # Reserve generous metric width so anchor-only check is exact and safe
    capsule = CompressedHandoffCapsuleV1(
        schema_version=SCHEMA_VERSION,
        anchors=anchors,
        distilled_summary="",
        anchor_digest=anchor_digest,
        verification=placeholder_verif,
        source_bytes=source_bytes,
        compressed_bytes=0,
        compression_ratio=0.0,
        budget_bytes=max_bytes,
        within_budget=True,
        elapsed_ms=0.0,
    )
    anchor_only_bytes = _converge_capsule_metrics(capsule)

    if anchor_only_bytes > max_bytes:
        elapsed = round((time.perf_counter() - t0) * 1000.0, 3)
        capsule.elapsed_ms = elapsed
        capsule.within_budget = False
        required = _converge_capsule_metrics(capsule)
        if strict:
            raise BudgetOverflowError(
                f"Irreducible anchors require {required} bytes, exceeding budget of {max_bytes} bytes.",
                required_bytes=required,
                budget_bytes=max_bytes,
            )
        verif = _verify_anchors_against_capsule(anchors, anchor_digest, capsule, strict=False)
        capsule.verification = verif.to_dict()
        capsule.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        final_bytes = _converge_capsule_metrics(capsule)
        capsule.within_budget = final_bytes <= max_bytes
        _emit_consolidation_decision_effect(
            action="compress_handoff",
            consumer_id="fractalpus.consolidation.handoff_loader",
            activation_mechanism="lossless_handoff_compress",
            before=f"source_bytes={source_bytes}",
            after=f"compressed_bytes={final_bytes},within_budget={capsule.within_budget}",
            receipt_id=anchor_digest[:16],
            effective=verif.passed,
            ops_dir=ops_dir,
            dry_run=dry_run,
            explicit_ops_dir=explicit_ops_dir,
            detail={
                "source_bytes": source_bytes,
                "compressed_bytes": final_bytes,
                "budget_bytes": max_bytes,
                "within_budget": capsule.within_budget,
                "anchor_count": verif.source_anchor_count,
                "elapsed_ms": capsule.elapsed_ms,
                "strict": strict,
            },
        )
        return capsule

    # Pack highest-signal unique non-boilerplate lines up to exact byte budget.
    # Leave small headroom for final elapsed_ms digits.
    candidates = _collect_candidate_summary_lines(text)
    selected: list[str] = []
    # Reserve 12 bytes headroom for final elapsed_ms / compressed_bytes digit growth
    soft_target = max_bytes - 12

    for line in candidates:
        trial_summary = "\n".join((*selected, line))
        # Fast estimate via JSON-encoded string delta
        extra_est = len(json.dumps(line, ensure_ascii=False).encode("utf-8"))
        if selected:
            extra_est += 2  # escaped \n
        if capsule.byte_size() + extra_est <= soft_target:
            selected.append(line)
            capsule.distilled_summary = trial_summary
        else:
            # Try exact check in case estimate was slightly pessimistic
            prev_summary = capsule.distilled_summary
            capsule.distilled_summary = trial_summary
            if _converge_capsule_metrics(capsule) <= max_bytes - 4:
                selected.append(line)
            else:
                capsule.distilled_summary = prev_summary
                break

    # Optional 3-Gear S1/S2 facade execution when not offline
    jev_model = ""
    openrouter_model = ""
    s1_status = "offline"
    s2_status = "offline"
    jev_call_id: str | None = None
    cache_hit = False
    fallback_reason: str | None = None
    tool_calls_count = 0
    context_files_count = 0

    if not _is_3gear_offline(offline):
        jev_model = _resolve_jev_model()
        openrouter_model = _resolve_openrouter_model()
        s1_status, jev_call_id, s1_fallback = _run_s1_jev_verify(
            anchors=anchors,
            summary=capsule.distilled_summary,
            jev_model=jev_model,
            jev_ask_pack_fn=jev_ask_pack_fn,
        )
        if s1_fallback and fallback_reason is None:
            fallback_reason = s1_fallback

        remaining_bytes = max(0, max_bytes - capsule.byte_size() - 16)
        (
            s2_summary,
            s2_status,
            cache_hit,
            s2_fallback,
            tool_calls_count,
            context_files_count,
        ) = _run_s2_openrouter_distill(
            text=text,
            anchors=anchors,
            anchor_digest=anchor_digest,
            remaining_bytes=remaining_bytes,
            openrouter_model=openrouter_model,
            openrouter_fn=openrouter_fn,
        )
        if s2_fallback and fallback_reason is None:
            fallback_reason = s2_fallback
        if s2_summary:
            prev_summary = capsule.distilled_summary
            capsule.distilled_summary = s2_summary
            if _converge_capsule_metrics(capsule) > max_bytes:
                capsule.distilled_summary = prev_summary
                _converge_capsule_metrics(capsule)

    # Final verification & metric convergence
    verif = _verify_anchors_against_capsule(anchors, anchor_digest, capsule, strict=strict)
    fidelity_report = verify_memory_cone_fidelity(
        anchors,
        capsule,
        capsule_text=capsule.distilled_summary,
        strict=False,
        label="compress_handoff",
    )
    if strict and not fidelity_report.passed:
        raise LosslessAnchorDroppedError(
            "Memory-cone compression fidelity failed: "
            + "; ".join(fidelity_report.failure_reasons),
            missing_anchors=fidelity_report.missing_by_category,
            result=verif,
        )
    capsule.verification = verif.to_dict()
    capsule.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    final_bytes = _converge_capsule_metrics(capsule)

    # Strictly enforce budget by trimming summary lines from the end if needed
    while final_bytes > max_bytes and selected:
        selected.pop()
        capsule.distilled_summary = "\n".join(selected)
        capsule.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        final_bytes = _converge_capsule_metrics(capsule)

    # Re-verify after any trim (anchors untouched, but ensures receipt is fresh)
    if final_bytes > max_bytes and capsule.distilled_summary:
        capsule.distilled_summary = ""
        final_bytes = _converge_capsule_metrics(capsule)

    session_harvest_summary: dict[str, Any] | None = None
    effective_cid = str(source_cid or "").strip()
    if effective_cid or transcript_dir is not None:
        harvest = enrich_with_session_harvest(
            effective_cid,
            transcript_dir=transcript_dir,
        )
        if harvest is not None:
            session_harvest_summary = {
                "outgoing_cid": harvest.get("outgoing_cid"),
                "transcript_dir": harvest.get("transcript_dir"),
                "total_records_harvested": harvest.get("total_records_harvested", 0),
                "truncated_fields_resolved_count": harvest.get(
                    "truncated_fields_resolved_count", 0
                ),
                "media_count": len(harvest.get("media_ledger") or []),
                "tool_error_count": len(harvest.get("tool_errors") or []),
                "anchor_digest": harvest.get("anchor_digest"),
                "s0_ms": harvest.get("s0_ms"),
            }

    capsule.three_gear_receipt = {
        "engine": "smartscript.v2",
        "dag_path": DAG_PATH,
        "s0_status": "ok",
        "s1_status": s1_status,
        "s2_status": s2_status,
        "jev_call_id": jev_call_id,
        "jev_model": jev_model,
        "openrouter_model": openrouter_model,
        "latency_ms": capsule.elapsed_ms,
        "cache_hit": cache_hit,
        "fallback_reason": fallback_reason,
        "tool_calls_count": tool_calls_count,
        "context_files_count": context_files_count,
        "memory_cone_fidelity_passed": fidelity_report.passed,
    }
    if session_harvest_summary is not None:
        capsule.three_gear_receipt["session_harvest_s0"] = session_harvest_summary
    if s1_status in {"live_ok"} or s2_status in {"live_ok", "cache_hit"}:
        capsule._serialize_receipt = True
        if _converge_capsule_metrics(capsule) > max_bytes:
            capsule._serialize_receipt = False
            final_bytes = _converge_capsule_metrics(capsule)
        else:
            final_bytes = capsule.compressed_bytes

    capsule.within_budget = final_bytes <= max_bytes
    if strict and not capsule.within_budget:
        raise BudgetOverflowError(
            f"Compressed capsule requires {final_bytes} bytes, exceeding budget of {max_bytes} bytes.",
            required_bytes=final_bytes,
            budget_bytes=max_bytes,
        )

    _emit_consolidation_decision_effect(
        action="compress_handoff",
        consumer_id="fractalpus.consolidation.handoff_loader",
        activation_mechanism="lossless_handoff_compress",
        before=f"source_bytes={source_bytes}",
        after=f"compressed_bytes={final_bytes},within_budget={capsule.within_budget}",
        receipt_id=anchor_digest[:16],
        effective=verif.passed and capsule.within_budget,
        ops_dir=ops_dir,
        dry_run=dry_run,
        explicit_ops_dir=explicit_ops_dir,
        detail={
            "source_bytes": source_bytes,
            "compressed_bytes": final_bytes,
            "budget_bytes": max_bytes,
            "within_budget": capsule.within_budget,
            "anchor_count": verif.source_anchor_count,
            "elapsed_ms": capsule.elapsed_ms,
            "strict": strict,
        },
    )
    return capsule


# ---------------------------------------------------------------------------
# Public API: Synthetic payload & benchmark
# ---------------------------------------------------------------------------


def generate_synthetic_handoff_payload(
    *,
    size_kb: int = 256,
    seed: int = 42,
) -> tuple[str, dict[str, Any]]:
    """Generate a deterministic realistic verbose shift transcript and SHIFT_HANDOFF.json dict."""
    rng = random.Random(seed)
    target_bytes = max(4096, int(size_kb) * 1024)

    ruling_1 = "STOP_CONDITION: Never silently drop any irreducible anchor during handoff compaction."
    ruling_2 = "Founder ruling: Disjoint file ownership is mandatory across parallel L3 lanes."
    uuid_1 = "550e8400-e29b-41d4-a716-446655440000"
    uuid_2 = "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"
    sha_1 = "a1b2c3d4e5f6"
    sha_2 = "deadbeef1234567890"
    issue_1 = "#2100"
    issue_2 = "#2093"
    pr_1 = "#3009"
    posix_path = "/workspace/fractalpus/consolidation/lossless_handoff_compressor.py"
    win_path = r"D:\Fractalpus\fractalpus\commands\handoff_compress_cmd.py"
    rel_path = "fractalpus/architect/louvain_amdahl_decomposer.py"
    tension_1 = "TENSION: Cache eviction latency under concurrent writes remains contested and needs live verification."
    tension_2 = "FALSIFIED: Regex-free substring scanning dropped Windows paths due to JSON escaping."
    hedge_1 = "HEDGE: Compression ratio on dense UUID logs might be higher than 4096 bytes."

    header_lines = [
        "# Shift Handoff Transcript (Synthetic)",
        f"Tracking {issue_1} (Part of {issue_2}) and PR {pr_1}.",
        f"Session UUID: {uuid_1}",
        f"Verification UUID: {uuid_2}",
        f"HEAD commit: {sha_1} base_sha={sha_2}",
        f"Primary module: {posix_path}",
        f"CLI adapter: {win_path}",
        f"Telemetry reference: {rel_path}",
        ruling_1,
        ruling_2,
        tension_1,
        tension_2,
        hedge_1,
        "Test run completed with exit_code=0 and smoke check returned rc=1 before fix.",
        "Summary: All unit invariants held under deterministic seed replay.",
        "",
    ]
    chatter_pool = [
        "heartbeat tick: worker lane idle waiting for notification from coordinator",
        "polling status: background task still running with progress update: 0%",
        "debug keepalive: noop tick recorded in ephemeral ring buffer",
        "tool log: reading cached directory listing for verification sweep",
        "transport: keepalive frame ack received from local event bus",
        "scheduler: checked queue depth = 0, no pending retry envelopes",
        "telemetry: flushed 0 pending spans (noop tick)",
    ]

    transcript_parts: list[str] = list(header_lines)
    current_len = sum(len(x.encode("utf-8")) + 1 for x in transcript_parts)
    seq = 0
    while current_len < target_bytes:
        line = f"[{seq:05d}] {rng.choice(chatter_pool)}"
        transcript_parts.append(line)
        current_len += len(line.encode("utf-8")) + 1
        seq += 1
    transcript = "\n".join(transcript_parts)

    handoff_dict: dict[str, Any] = {
        "schema_version": "ShiftHandoffV1",
        "session_id": uuid_1,
        "verification_id": uuid_2,
        "head_sha": sha_1,
        "base_sha": sha_2,
        "issue": 2100,
        "epic": 2093,
        "pr_number": 3009,
        "exit_code": 0,
        "return_code": 1,
        "founder_rulings": [ruling_1, ruling_2],
        "tensions": [tension_1],
        "falsified_paths": [tension_2],
        "hedges": [hedge_1],
        "files_touched": [posix_path, win_path, rel_path],
        "summary": "Synthetic SHIFT_HANDOFF payload for WN4-05 benchmark verification.",
        "chatter_log": [],
    }
    approx_json_len = len(json.dumps(handoff_dict, ensure_ascii=False).encode("utf-8"))
    idx = 0
    while approx_json_len < target_bytes:
        entry = f"[{idx:05d}] {rng.choice(chatter_pool)}"
        handoff_dict["chatter_log"].append(entry)
        approx_json_len += len(entry.encode("utf-8")) + 3
        idx += 1

    return transcript, handoff_dict


def run_compression_benchmark(
    *,
    size_kb: int = 256,
    iterations: int = 5,
    max_bytes: int = DEFAULT_MAX_BYTES,
    budget_ms: float = DEFAULT_BUDGET_MS,
    ops_dir: Path | str | None = None,
    dry_run: bool = False,
    explicit_ops_dir: bool = False,
) -> dict[str, Any]:
    """Benchmark lossless handoff compression on synthetic transcript and SHIFT_HANDOFF.json."""
    if iterations <= 0:
        raise ValueError(f"iterations must be positive, got {iterations!r}")
    if size_kb <= 0:
        raise ValueError(f"size_kb must be positive, got {size_kb!r}")
    if max_bytes <= 0:
        raise ValueError(f"max_bytes must be positive, got {max_bytes!r}")
    if budget_ms <= 0:
        raise ValueError(f"budget_ms must be positive, got {budget_ms!r}")

    transcript, handoff_dict = generate_synthetic_handoff_payload(size_kb=size_kb, seed=42)

    def _bench_one(kind: str, payload: Any) -> dict[str, Any]:
        times_ms: list[float] = []
        sizes: list[int] = []
        all_within = True
        all_lossless = True
        for _ in range(iterations):
            capsule = compress_handoff(
                payload,
                max_bytes=max_bytes,
                strict=True,
                dry_run=True,
                offline=True,
            )
            verif = verify_claim_preservation(payload, capsule, strict=True)
            times_ms.append(capsule.elapsed_ms)
            sizes.append(capsule.byte_size())
            all_within = all_within and capsule.within_budget
            all_lossless = all_lossless and verif.passed
        max_ms = max(times_ms)
        avg_ms = sum(times_ms) / len(times_ms)
        min_ms = min(times_ms)
        return {
            "kind": kind,
            "iterations": iterations,
            "avg_ms": round(avg_ms, 3),
            "min_ms": round(min_ms, 3),
            "max_ms": round(max_ms, 3),
            "avg_bytes": round(sum(sizes) / len(sizes), 1),
            "max_bytes": max(sizes),
            "all_within_budget": all_within,
            "all_lossless": all_lossless,
            "all_under_sla": max_ms <= budget_ms,
        }

    transcript_stats = _bench_one("transcript", transcript)
    handoff_stats = _bench_one("shift_handoff_json", handoff_dict)

    all_within_budget = (
        transcript_stats["all_within_budget"] and handoff_stats["all_within_budget"]
    )
    all_lossless = transcript_stats["all_lossless"] and handoff_stats["all_lossless"]
    all_under_sla = transcript_stats["all_under_sla"] and handoff_stats["all_under_sla"]
    passed = all_within_budget and all_lossless and all_under_sla
    report = {
        "schema_version": "LosslessCompressionBenchmarkV1",
        "size_kb": int(size_kb),
        "iterations": int(iterations),
        "max_bytes": int(max_bytes),
        "budget_ms": float(budget_ms),
        "transcript": transcript_stats,
        "shift_handoff_json": handoff_stats,
        "all_within_budget": all_within_budget,
        "all_lossless": all_lossless,
        "all_under_sla": all_under_sla,
        "passed": passed,
    }

    _emit_consolidation_decision_effect(
        action="benchmark",
        consumer_id="fractalpus.consolidation.sla_gate",
        activation_mechanism="lossless_handoff_benchmark",
        before=f"size_kb={size_kb},budget_ms={budget_ms}",
        after=f"passed={passed},max_ms={max(transcript_stats['max_ms'], handoff_stats['max_ms'])}",
        receipt_id=f"bench-{size_kb}kb-{iterations}x",
        effective=passed,
        ops_dir=ops_dir,
        dry_run=dry_run,
        explicit_ops_dir=explicit_ops_dir,
        detail={
            "size_kb": size_kb,
            "iterations": iterations,
            "budget_ms": budget_ms,
            "passed": passed,
        },
    )
    return report
