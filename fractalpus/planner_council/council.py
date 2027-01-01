"""AmbitionMaxxing Planner Council engine producing sealed PlanContractV1 artifacts.

Composes:
  - ``fractalpus.specialization.personas`` (``PersonaPromptCompiler``, ``BigFiveVector``)
  - ``fractalpus.intel.openrouter_client`` (uncapped ``:floor`` OpenRouter client)
  - ``scripts/invoke_astra_portable.py`` (cross-family red-team when core/hooks/bus/security
    rails are in scope)

# wiring-exempt: reason=wave1_a_and_1_b_hook_bus_wiring_follows_pr3137 expiry=2027-01-15
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus._paths import get_scripts_dir
from fractalpus.comms.envelope import redact_secret_text
from fractalpus.intel.openrouter_client import (
    OpenRouterClient,
    openrouter_pricing_info,
    redact_egress_text,
)
from fractalpus.planner_council.contract import (
    DisjointOwnershipProof,
    DualCheckArbitrationVerdict,
    PlanContractV1,
    arbitrate_dual_check,
    compile_frozen_plan_markdown,
    matches_any_glob,
    normalize_repo_path,
    prove_disjoint_ownership,
    render_frozen_plan_md,
    requires_cross_family_redteam,
    seal_plan_contract,
    validate_recall_citations,
)
from fractalpus.planner_council.disjointness_gate import (
    DisjointnessGateReceipt,
    verify_wave_disjointness,
)
from fractalpus.specialization.personas import BigFiveVector, PersonaPromptCompiler
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

# Canonical AmbitionMaxxing council dyad vectors (zero duplicated BigFive math)
A1_BOLD_PROPOSER = BigFiveVector(E=1.0, A=1.0, C=1.0, N=-1.0, O=1.0)
A2_ANTAGONISTIC_SKEPTIC = BigFiveVector(E=1.0, A=-1.0, C=1.0, N=-1.0, O=1.0)

_FLOOR_PROVIDER_POLICY: dict[str, Any] = {
    "sort": "price",
    "allow_fallbacks": True,
}

_A1_CRAFT_LENS = (
    "Role: AmbitionMaxxing Bold Proposer (a_1). Output STRICT JSON with keys: "
    "intent (concrete non-empty string stating the root objective), "
    "alternatives_rejected (non-empty list of concrete strings naming rejected alternatives and why), "
    "invariants (non-empty list of hard behavioral invariant strings), "
    "verification (non-empty list of runnable live or behavioral verification command strings), "
    "consumer_wiring_proof (object with non-empty producer_paths list of repo paths, "
    "non-empty runtime_callers list of caller paths, and concrete autonomic_trigger string). "
    "NEVER output placeholder values such as literal ellipsis, angle-bracket stubs, TBD, TODO, "
    "or empty strings; every field must contain real, concrete, repo-grounded details. "
    "When owned_file_grounding is present, cite real symbols and line numbers from it rather than "
    "inventing non-existent functions or paths. "
    "When a2_feedback is present, reconcile every objection from a_2 into a complete revised proposal. "
    "Refuse toy proxies and shelfware."
)

_A2_CRAFT_LENS = (
    "Role: AmbitionMaxxing Antagonistic Skeptic (a_2). Stress-test a_1's proposal for "
    "premise breaks, unwired shelfware, proxy substitution, missing edge cases, and weak verification. "
    "Taste & Root-Collapse Ambition Mandate: before sealing any PlanContractV1, do NOT act as a timid "
    "safety reviewer — explicitly challenge whether 80-90% of the proposed scope is cargo-culting or "
    "symptom-chasing, and test whether a single deeper root architectural unlock eliminates multiple "
    "items at once. Capture rejected symptom-level patches in alternatives_rejected and sharpen the "
    "collapsed root objective in intent without adding bloat. "
    "Output STRICT JSON with keys: "
    "verdict (either 'SEALED' or 'CONTESTED'), "
    "critique (concrete non-empty explanation of findings or why objections are resolved), "
    "intent (concrete non-empty string), "
    "alternatives_rejected (non-empty list of concrete strings), "
    "invariants (non-empty list of hard behavioral invariant strings), "
    "verification (non-empty list of runnable verification command strings), "
    "consumer_wiring_proof (object with producer_paths list, runtime_callers list, and autonomic_trigger string). "
    "NEVER output placeholder values such as literal ellipsis, angle-bracket stubs, TBD, TODO, "
    "or empty strings. When owned_file_grounding is present, verify claims against its real symbols "
    "and line numbers rather than inventing non-existent functions or paths. "
    "Emit 'CONTESTED' if any P0 flaw remains unresolved."
)

_PLACEHOLDER_EXACT_TOKENS: frozenset[str] = frozenset(
    {
        "tbd",
        "todo",
        "fixme",
        "tba",
        "placeholder",
        "n/a",
        "none",
        "null",
        "xxx",
        "lorem ipsum",
    }
)
_ELLIPSIS_ONLY_RE = re.compile(r"^(?:\.{2,}|…+)$")
_ANGLE_PLACEHOLDER_RE = re.compile(r"^<[^<>]+>$")
_EMBEDDED_ANGLE_PLACEHOLDER_RE = re.compile(r"<(?:[A-Za-z_][A-Za-z0-9_.\-/]*|\.{2,}|…)>")

_BUILTIN_FORBIDDEN_SEGMENTS: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        "founder_horcrux",
        "__pycache__",
        "node_modules",
    }
)
_BUILTIN_FORBIDDEN_PATH_RE = re.compile(
    r"(?:^|/)\.env(?:\.|$)|"
    r"(?:keystore|credentials|secret|token|founder_horcrux|id_rsa|id_ed25519|id_ecdsa)|"
    r"\.(?:pem|key|p12|pfx|jks|kdbx)$",
    re.IGNORECASE,
)
_GLOB_MAGIC_CHARS = frozenset("*?[")

LLMRunner = Callable[[str, str, str], Mapping[str, Any]]
AstraRunner = Callable[[dict[str, Any]], Mapping[str, Any]]


_CREDENTIAL_KEY_RE = re.compile(
    r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|signing[_-]?key|credential)",
    re.IGNORECASE,
)
_STRUCTURED_SECRET_RE = re.compile(
    r"""(?P<prefix>["'][A-Za-z0-9_.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|signing[_-]?key|credential)[A-Za-z0-9_.-]*["']\s*[:=]\s*(?:\(\s*)?(?P<vq>\"\"\"|\'\'\'|"|'))(?:\\.|(?!(?P=vq)).)*(?P=vq)""",
    re.IGNORECASE | re.DOTALL,
)
_PYTHON_CRED_ASSIGN_RE = re.compile(
    r"""(?P<prefix>\b[A-Za-z0-9_]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|signing[_-]?key|credential)[A-Za-z0-9_]*(?:\s*:\s*[^=\n]+?)?\s*=\s*(?:\(\s*)?(?P<vq>\"\"\"|\'\'\'|"|'))(?:\\.|(?!(?P=vq)).)*(?P=vq)""",
    re.IGNORECASE | re.DOTALL,
)
_PYTHON_CRED_RHS_START_RE = re.compile(
    r"""\b[A-Za-z0-9_]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|signing[_-]?key|credential)[A-Za-z0-9_]*(?:\s*:\s*[^=\n]+?)?\s*=\s*""",
    re.IGNORECASE,
)
_QUOTED_LITERAL_RE = re.compile(
    r"""(?P<bp>[bBrRuUfF]{0,2})(?P<vq>\"\"\"|\'\'\'|"|')(?:\\.|(?!(?P=vq)).)*(?P=vq)""",
    re.DOTALL,
)


def _redact_credential_rhs_expressions(text: str) -> str:
    """Redact string/bytes literals inside RHS expressions of credential assignments/defaults."""
    out: list[str] = []
    pos = 0
    n = len(text)
    for m in _PYTHON_CRED_RHS_START_RE.finditer(text):
        if m.start() < pos:
            continue
        out.append(text[pos : m.end()])
        idx = m.end()
        depth = 0
        while idx < n:
            ch = text[idx]
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif ch in ",;\n" and depth == 0:
                break
            elif ch in ("'", '"'):
                q_match = _QUOTED_LITERAL_RE.match(text, idx)
                if q_match:
                    idx = q_match.end()
                    continue
            idx += 1
        rhs = text[m.end() : idx]
        redacted_rhs = _QUOTED_LITERAL_RE.sub(r"\g<bp>\g<vq><REDACTED>\g<vq>", rhs)
        out.append(redacted_rhs)
        pos = idx
    out.append(text[pos:])
    return "".join(out)


def _redact_grounding_text(text: str) -> str:
    """Apply multiline/structured, nested-RHS, egress, and envelope secret redactors."""
    if not text:
        return text
    cleaned = _STRUCTURED_SECRET_RE.sub(r"\g<prefix><REDACTED>\g<vq>", text)
    cleaned = _PYTHON_CRED_ASSIGN_RE.sub(r"\g<prefix><REDACTED>\g<vq>", cleaned)
    cleaned = _redact_credential_rhs_expressions(cleaned)
    cleaned = redact_egress_text(cleaned)
    return redact_secret_text(cleaned, max_len=max(len(cleaned) + 64, 240))


def _has_symlink_in_hierarchy(candidate: Path, root: Path) -> bool:
    """Return True if candidate or any parent strictly below root is a symlink."""
    cur = candidate
    while True:
        if cur.is_symlink():
            return True
        if cur == root:
            return False
        parent = cur.parent
        if parent == cur:
            return True
        cur = parent


def _load_forbidden_path_regexes(repo_root: Path) -> list[re.Pattern[str]] | None:
    """Load configured safety_rails.forbidden_path_patterns; return None on error (fail-closed)."""
    try:
        from fractalpus import config_loader

        patterns = config_loader.resolve_forbidden_patterns(cwd=repo_root)
        if isinstance(patterns, list):
            return patterns
    except Exception:  # noqa: BLE001
        return None
    return None


def _is_forbidden_grounding_path(
    rel_posix: str,
    extra_patterns: Sequence[re.Pattern[str]],
) -> bool:
    parts = [p.lower() for p in rel_posix.split("/") if p]
    if any(part in _BUILTIN_FORBIDDEN_SEGMENTS for part in parts):
        return True
    if _BUILTIN_FORBIDDEN_PATH_RE.search(rel_posix):
        return True
    return any(pat.search(rel_posix) for pat in extra_patterns)


def _format_func_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    try:
        args_str = ast.unparse(node.args)
    except Exception:  # noqa: BLE001
        args_str = ", ".join(arg.arg for arg in node.args.args)
    return f"{prefix} {node.name}({args_str}) (L{node.lineno})"


def _extract_python_symbols(source: str) -> list[str]:
    """Extract top-level classes, functions, and class methods with line numbers."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, RecursionError, ValueError, MemoryError):
        return []
    symbols: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            symbols.append(_redact_grounding_text(f"class {node.name} (L{node.lineno})"))
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.append(_redact_grounding_text(f"  {_format_func_signature(child)}"))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(_redact_grounding_text(_format_func_signature(node)))
    return symbols


def _resolve_timeout_seconds(
    explicit: float | None,
    env_var: str,
    default: float,
) -> float:
    """Resolve a positive timeout in seconds from caller arg, env var, or default."""
    if explicit is not None:
        val = float(explicit)
        if val <= 0:
            raise ValueError(f"timeout_seconds must be positive, got {explicit!r}")
        return val
    raw_env = os.environ.get(env_var, "").strip()
    if raw_env:
        try:
            val = float(raw_env)
        except ValueError as exc:
            raise ValueError(f"{env_var} must be a positive float, got {raw_env!r}") from exc
        if val <= 0:
            raise ValueError(f"{env_var} must be a positive float, got {raw_env!r}")
        return val
    return float(default)


def _is_git_repo(repo_root: Path, *, timeout_seconds: float | None = None) -> bool:
    """Return True if repo_root is inside a git worktree."""
    eff_timeout = _resolve_timeout_seconds(
        timeout_seconds,
        "FRACTALPUS_PLAN_COUNCIL_GIT_TIMEOUT_SECONDS",
        5.0,
    )
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            check=False,
            timeout=eff_timeout,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode == 0 and proc.stdout.strip().lower() == "true"
    except (OSError, subprocess.TimeoutExpired):
        return False


def _has_git_commit(
    repo_root: Path,
    base_sha: str | None,
    *,
    timeout_seconds: float | None = None,
) -> bool:
    """Return True if base_sha resolves to a real commit object in repo_root."""
    if not base_sha or not re.fullmatch(r"[0-9a-fA-F]{7,64}", base_sha.strip()):
        return False
    eff_timeout = _resolve_timeout_seconds(
        timeout_seconds,
        "FRACTALPUS_PLAN_COUNCIL_GIT_TIMEOUT_SECONDS",
        5.0,
    )
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "-e", f"{base_sha.strip()}^{{commit}}"],
            capture_output=True,
            check=False,
            timeout=eff_timeout,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _read_grounding_bytes(
    repo_root: Path,
    rel_posix: str,
    resolved: Path,
    base_sha: str | None,
    *,
    timeout_seconds: float | None = None,
) -> bytes | None:
    """Read file bytes at base_sha when available in git, falling back to working tree."""
    if base_sha:
        eff_timeout = _resolve_timeout_seconds(
            timeout_seconds,
            "FRACTALPUS_PLAN_COUNCIL_GIT_TIMEOUT_SECONDS",
            10.0,
        )
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "show", f"{base_sha}:./{rel_posix}"],
                capture_output=True,
                check=False,
                timeout=eff_timeout,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                return proc.stdout
            return None
        except (OSError, subprocess.TimeoutExpired):
            return None
    try:
        return resolved.read_bytes()
    except OSError:
        return None


def _collect_owned_glob_grounding(
    repo_root: Path,
    owned_globs: Sequence[str],
    *,
    base_sha: str | None = None,
    total_char_budget: int = 24000,
    per_file_char_budget: int = 4000,
) -> list[dict[str, Any]]:
    """Collect fail-closed, secret-redacted source excerpts and AST symbols for owned_globs."""
    if total_char_budget <= 0 or per_file_char_budget <= 0 or not owned_globs:
        return []

    root = Path(repo_root).resolve()
    if not root.is_dir():
        return []

    extra_forbidden = _load_forbidden_path_regexes(root)
    if extra_forbidden is None:
        return []

    pinned_sha: str | None = None
    if base_sha is not None:
        if not base_sha.strip() or not _has_git_commit(root, base_sha):
            return []
        pinned_sha = base_sha.strip()

    matched_by_rel: dict[str, Path] = {}

    for raw_glob in owned_globs:
        pattern = str(raw_glob or "").strip().replace("\\", "/")
        if not pattern:
            continue
        pat_path = Path(pattern)
        if pat_path.is_absolute() or ".." in pat_path.parts:
            continue

        candidates: list[Path]
        if "**" in pattern:
            candidates = []
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                dirnames[:] = [d for d in dirnames if d.lower() not in _BUILTIN_FORBIDDEN_SEGMENTS]
                dp = Path(dirpath)
                for fname in filenames:
                    candidates.append(dp / fname)
        elif any(ch in _GLOB_MAGIC_CHARS for ch in pattern):
            try:
                candidates = list(root.glob(pattern))
            except (OSError, ValueError):
                continue
        else:
            candidates = [root / pattern]

        for cand in candidates:
            try:
                cand.relative_to(root)
            except ValueError:
                continue
            if _has_symlink_in_hierarchy(cand, root):
                continue
            try:
                resolved = cand.resolve()
                rel_posix = resolved.relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            if not resolved.is_file():
                continue
            if not matches_any_glob(rel_posix, owned_globs):
                continue
            if _is_forbidden_grounding_path(rel_posix, extra_forbidden):
                continue
            matched_by_rel.setdefault(rel_posix, resolved)

    entries: list[dict[str, Any]] = []
    chars_used = 0

    for rel_posix in sorted(matched_by_rel):
        remaining_budget = min(per_file_char_budget, total_char_budget - chars_used)
        if remaining_budget <= 0:
            break
        resolved = matched_by_rel[rel_posix]
        raw_bytes = _read_grounding_bytes(root, rel_posix, resolved, pinned_sha)
        if raw_bytes is None:
            continue
        if b"\x00" in raw_bytes[:8192]:
            continue

        decoded = raw_bytes.decode("utf-8", errors="replace")
        raw_symbols = _extract_python_symbols(decoded) if resolved.suffix.lower() == ".py" else []

        symbols: list[str] = []
        symbols_chars = 0
        symbols_truncated = False
        for sym in raw_symbols:
            if symbols_chars + len(sym) > remaining_budget:
                symbols_truncated = True
                break
            symbols.append(sym)
            symbols_chars += len(sym)

        excerpt_budget = max(0, remaining_budget - symbols_chars)
        redacted = _redact_grounding_text(decoded)
        numbered_lines = [f"L{idx}: {line}" for idx, line in enumerate(redacted.splitlines(), start=1)]
        full_numbered = "\n".join(numbered_lines)
        excerpt_truncated = len(full_numbered) > excerpt_budget
        excerpt = full_numbered[:excerpt_budget] if excerpt_truncated else full_numbered

        entry: dict[str, Any] = {
            "path": rel_posix,
            "excerpt": excerpt,
            "truncated": symbols_truncated or excerpt_truncated,
        }
        if symbols:
            entry["symbols"] = symbols
        entries.append(entry)
        chars_used += symbols_chars + len(excerpt)

    return entries


def _resolve_default_model() -> str:
    """Resolve OpenRouter default model from SSOT pricing/config metadata (no hardcoded slugs)."""
    return str(openrouter_pricing_info()["default_model"])


def _resolve_invoke_astra_script(repo_root: Path) -> Path | None:
    """Resolve invoke_astra_portable.py from installed plugin/package root first, then repo fallback."""
    candidates: list[Path] = []
    try:
        candidates.append(get_scripts_dir() / "invoke_astra_portable.py")
    except Exception:  # noqa: BLE001, S110
        pass
    candidates.append(repo_root / "scripts" / "invoke_astra_portable.py")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _resolve_peer_sniper_label(repo_root: Path) -> str:
    """Resolve configured peer sniper model label dynamically."""
    try:
        from fractalpus import config_loader

        resolved = config_loader.resolve_model("peer_sniper", cwd=repo_root)
        if isinstance(resolved, str) and resolved.strip():
            return resolved.strip()
    except Exception:  # noqa: BLE001, S110
        pass
    return "peer_sniper"


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _extract_str_list(raw: Any, fallback: Sequence[str] = ()) -> list[str]:
    if isinstance(raw, (list, tuple)):
        cleaned = [str(x).strip() for x in raw if isinstance(x, str) and x.strip()]
        if cleaned:
            return cleaned
    return [str(x).strip() for x in fallback if str(x).strip()]


def _is_placeholder_text(value: Any) -> bool:
    """Return True if value is not a concrete non-placeholder string."""
    if not isinstance(value, str):
        return True
    stripped = value.strip()
    if not stripped:
        return True
    if _ELLIPSIS_ONLY_RE.match(stripped):
        return True
    if _ANGLE_PLACEHOLDER_RE.match(stripped):
        return True
    if _EMBEDDED_ANGLE_PLACEHOLDER_RE.search(stripped):
        return True
    normalized = stripped.lower().rstrip(".:;,!?")
    return normalized in _PLACEHOLDER_EXACT_TOKENS


def _check_placeholder_str_list(
    raw: Any,
    field_name: str,
    *,
    offending: list[str],
) -> None:
    if not isinstance(raw, (list, tuple)):
        offending.append(field_name)
        return
    if not raw:
        offending.append(field_name)
        return
    for idx, item in enumerate(raw):
        if _is_placeholder_text(item):
            offending.append(f"{field_name}[{idx}]")


def _find_placeholder_fields(
    payload: Mapping[str, Any],
    *,
    require_all: bool = True,
    require_critique: bool = False,
) -> list[str]:
    """Return field paths containing placeholder or empty values."""
    offending: list[str] = []

    if (require_critique or "critique" in payload) and _is_placeholder_text(payload.get("critique")):
        offending.append("critique")

    if (require_all or "intent" in payload) and _is_placeholder_text(payload.get("intent")):
        offending.append("intent")

    for list_field in ("alternatives_rejected", "invariants", "verification"):
        if require_all or list_field in payload:
            _check_placeholder_str_list(
                payload.get(list_field),
                list_field,
                offending=offending,
            )

    if require_all or "consumer_wiring_proof" in payload:
        cwp = payload.get("consumer_wiring_proof")
        if not isinstance(cwp, Mapping):
            offending.append("consumer_wiring_proof")
        else:
            for sub_list in ("producer_paths", "runtime_callers"):
                if require_all or sub_list in cwp:
                    _check_placeholder_str_list(
                        cwp.get(sub_list),
                        f"consumer_wiring_proof.{sub_list}",
                        offending=offending,
                    )
            if (require_all or "autonomic_trigger" in cwp) and _is_placeholder_text(
                cwp.get("autonomic_trigger")
            ):
                offending.append("consumer_wiring_proof.autonomic_trigger")

    return offending


def _has_placeholder_values(payload: Mapping[str, Any], *, require_all: bool = True) -> bool:
    """Return True if any required/provided council payload field contains placeholder values."""
    return bool(_find_placeholder_fields(payload, require_all=require_all))


def _extract_cwp(raw: Any, fallback: Mapping[str, Any] | None = None) -> dict[str, Any]:
    src = raw if isinstance(raw, Mapping) else {}
    fb = fallback if isinstance(fallback, Mapping) else {}
    return {
        "producer_paths": _extract_str_list(src.get("producer_paths"), fb.get("producer_paths", ())),
        "runtime_callers": _extract_str_list(src.get("runtime_callers"), fb.get("runtime_callers", ())),
        "autonomic_trigger": str(src.get("autonomic_trigger") or fb.get("autonomic_trigger") or "").strip(),
    }


def _resolve_citations(
    explicit: Sequence[str] | None,
    a2_out: Mapping[str, Any],
    a1_out: Mapping[str, Any],
    key: str,
) -> tuple[str, ...]:
    if explicit is not None:
        return tuple(str(x) for x in explicit)
    for source in (a2_out, a1_out):
        raw = source.get(key)
        if isinstance(raw, (list, tuple)) and raw:
            return tuple(str(x) for x in raw)
    return ()


def _atomic_write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


@dataclass(frozen=True)
class CouncilRunResult:
    """Result from executing the AmbitionMaxxing Planner Council."""

    ok: bool
    contract: PlanContractV1 | None
    a1_proposal: dict[str, Any] = field(default_factory=dict)
    a2_critique: dict[str, Any] = field(default_factory=dict)
    cross_family_report: dict[str, Any] | None = None
    cross_family_sha256: str | None = None
    requires_cross_family: bool = False
    saved_path: str | None = None
    rounds: int = 1
    errors: tuple[str, ...] = ()
    ownership_proof: DisjointOwnershipProof | None = None
    arbitration: DualCheckArbitrationVerdict | None = None
    frozen_plan_md: str | None = None
    disjointness_receipt: DisjointnessGateReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "contract": self.contract.to_dict() if self.contract is not None else None,
            "a1_proposal": self.a1_proposal,
            "a2_critique": self.a2_critique,
            "cross_family_report": self.cross_family_report,
            "cross_family_sha256": self.cross_family_sha256,
            "requires_cross_family": self.requires_cross_family,
            "saved_path": self.saved_path,
            "rounds": self.rounds,
            "errors": list(self.errors),
            "ownership_proof": self.ownership_proof.to_dict() if self.ownership_proof is not None else None,
            "arbitration": self.arbitration.to_dict() if self.arbitration is not None else None,
            "frozen_plan_md": self.frozen_plan_md,
            "disjointness_receipt": (
                self.disjointness_receipt.to_dict() if self.disjointness_receipt is not None else None
            ),
        }


class PlannerCouncilEngine:
    """Runs a_1 Bold Proposer vs a_2 Antagonistic Skeptic (+ optional Astra red-team)."""

    def __init__(
        self,
        *,
        repo_root: str | Path = ".",
        llm_runner: LLMRunner | None = None,
        astra_runner: AstraRunner | None = None,
        openrouter_client: OpenRouterClient | None = None,
        model: str | None = None,
        allow_live_clients: str | bool = "auto",
        llm_timeout_seconds: float | None = None,
        astra_timeout_seconds: float | None = None,
        git_timeout_seconds: float | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.model = model or _resolve_default_model()
        self.allow_live_clients = allow_live_clients
        self.llm_timeout_seconds = llm_timeout_seconds
        self.astra_timeout_seconds = astra_timeout_seconds
        self.git_timeout_seconds = git_timeout_seconds
        self._llm_runner = llm_runner
        self._astra_runner = astra_runner
        self._openrouter_client = openrouter_client

    def _default_llm_runner(self, seat: str, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        if self.allow_live_clients is False:
            raise RuntimeError(f"live_llm_disabled_for_seat:{seat}")
        llm_timeout = _resolve_timeout_seconds(
            self.llm_timeout_seconds,
            "FRACTALPUS_PLAN_COUNCIL_LLM_TIMEOUT_SECONDS",
            120.0,
        )
        client = self._openrouter_client or OpenRouterClient(
            daily_budget_usd=None,
            auto_provider_routing=True,
            fail_open=True,
            timeout_seconds=llm_timeout,
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        # Uncapped :floor routing: NO max_tokens, NO reasoning.effort="none", NO USD cap.
        result, _raw = client._execute_completion(
            messages,
            model=self.model,
            temperature=0.35 if seat == "a_1" else 0.1,
            max_tokens=None,
            response_format={"type": "json_object"},
            provider=dict(_FLOOR_PROVIDER_POLICY),
            reasoning=None,
        )
        if not result.ok:
            raise RuntimeError(f"openrouter_seat_{seat}_failed:{result.error or 'unknown'}")
        parsed = json.loads(result.text)
        if not isinstance(parsed, dict):
            raise ValueError(f"openrouter_seat_{seat}_non_object_json")  # noqa: TRY004
        return parsed

    def _default_astra_runner(self, context: dict[str, Any]) -> dict[str, Any]:
        if self.allow_live_clients is False:
            raise RuntimeError("live_astra_disabled")
        script_path = _resolve_invoke_astra_script(self.repo_root)
        if script_path is None:
            return {
                "verdict": "UNAVAILABLE",
                "status": "UNAVAILABLE",
                "findings": [
                    f"invoke_astra_portable.py not found in package root or {self.repo_root / 'scripts'}"
                ],
            }
        astra_timeout = _resolve_timeout_seconds(
            self.astra_timeout_seconds,
            "FRACTALPUS_PLAN_COUNCIL_ASTRA_TIMEOUT_SECONDS",
            120.0,
        )
        prompt = (
            "Red-team this proposed PlanContractV1 covering core/hooks/bus/security rails. "
            "Identify P0 flaws, scope-laundering vectors, or bypass paths. "
            "Reply with concise JSON containing keys: verdict ('SEALED'|'CONTESTED'), findings (list[str]).\n\n"
            + json.dumps(context, indent=2, sort_keys=True)
        )
        with tempfile.TemporaryDirectory(prefix="plan_council_astra_") as tmp_dir:
            out_path = Path(tmp_dir) / "astra_redteam.json"
            astra_cmd = [
                    sys.executable,
                    "-B",
                    str(script_path),
                    "--mode",
                    "audit",
                    "--cwd",
                    str(self.repo_root),
                    "--prompt",
                    prompt,
                    "--output",
                    str(out_path),
            ]
            try:
                proc = subprocess.run(
                    astra_cmd,
                    cwd=str(self.repo_root),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=astra_timeout,
                    **windows_silent_subprocess_kwargs(),
                )
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError(
                    f"astra_redteam_timeout:timeout_seconds={astra_timeout}"
                ) from exc
            if proc.returncode != 0 or not out_path.is_file():
                err_detail = proc.stderr.strip()[:240]
                if not err_detail and proc.stdout.strip():
                    try:
                        stdout_obj = json.loads(proc.stdout.strip().splitlines()[-1])
                        if isinstance(stdout_obj, dict) and stdout_obj.get("error"):
                            err_detail = str(stdout_obj["error"])[:240]
                    except (json.JSONDecodeError, ValueError, TypeError):
                        err_detail = proc.stdout.strip()[:240]
                raise RuntimeError(
                    f"astra_redteam_failed:rc={proc.returncode}:{err_detail}"
                )
            text = out_path.read_text(encoding="utf-8").strip()
            try:
                decoded = json.loads(text)
            except json.JSONDecodeError:
                decoded = {"verdict": "CONTESTED", "raw_report": text}
            if not isinstance(decoded, dict):
                return {"verdict": "CONTESTED", "raw_report": text}
            return decoded

    def _call_seat_with_placeholder_retry(
        self,
        llm_fn: LLMRunner,
        *,
        seat: str,
        system_prompt: str,
        payload: dict[str, Any],
        require_all: bool,
        require_critique: bool = False,
    ) -> tuple[dict[str, Any], list[str]]:
        """Invoke a council seat and retry once if placeholder/empty values are returned."""
        prompt = json.dumps(payload, indent=2, sort_keys=True)
        raw_out = llm_fn(seat, system_prompt, prompt)
        if not isinstance(raw_out, Mapping) or not raw_out:
            raise ValueError(f"{seat}_empty_or_invalid_ballot")
        out = dict(raw_out)
        bad_fields = _find_placeholder_fields(
            out,
            require_all=require_all,
            require_critique=require_critique,
        )
        if not bad_fields:
            return out, []

        retry_payload = dict(payload)
        retry_payload["placeholder_retry_error"] = (
            f"Previous response contained placeholder or empty values in: {', '.join(bad_fields)}. "
            "Replace every placeholder (ellipsis, angle-bracket stub, TBD, TODO, or empty string) "
            "with concrete, repo-grounded content and return STRICT JSON."
        )
        retry_prompt = json.dumps(retry_payload, indent=2, sort_keys=True)
        raw_retry = llm_fn(seat, system_prompt, retry_prompt)
        if not isinstance(raw_retry, Mapping) or not raw_retry:
            raise ValueError(f"{seat}_empty_or_invalid_ballot")
        out = dict(raw_retry)
        bad_fields = _find_placeholder_fields(
            out,
            require_all=require_all,
            require_critique=require_critique,
        )
        return out, bad_fields

    def run_council(
        self,
        *,
        work_id: str,
        repo: str,
        base_sha: str,
        owned_globs: Sequence[str],
        intent: str,
        context_summary: str = "",
        expiry_hours: float = 72.0,
        output_path: str | Path | None = None,
        now_utc: datetime | None = None,
        max_rounds: int = 3,
        lane_globs: Mapping[str, Sequence[str]] | None = None,
        lane_runtime_callers: Mapping[str, Sequence[str]] | None = None,
        prior_art_citations: Sequence[str] | None = None,
        graveyard_citations: Sequence[str] | None = None,
        require_citations: bool = False,
        plan_md_output_path: str | Path | None = None,
    ) -> CouncilRunResult:
        """Execute bounded a_1 -> a_2 reconciliation (+ Astra when triggered) and seal PlanContractV1."""
        norm_globs = sorted({normalize_repo_path(g) for g in owned_globs})
        needs_cf = requires_cross_family_redteam(norm_globs)
        ownership_proof: DisjointOwnershipProof | None = None
        disjointness_receipt: DisjointnessGateReceipt | None = None
        if lane_globs is not None or lane_runtime_callers is not None:
            disjointness_receipt = verify_wave_disjointness(
                lane_globs,
                lane_runtime_callers=lane_runtime_callers,
            )
            ownership_proof = disjointness_receipt.ownership_proof
            if not disjointness_receipt.ok:
                conflict_errors = tuple(
                    f"disjoint_ownership_conflict:{c.lane_a}<->{c.lane_b}:{c.resource_a}|{c.resource_b}:{c.reason}"
                    for c in disjointness_receipt.collisions
                ) or ("disjoint_ownership_conflict:unknown",)
                early_arbitration = arbitrate_dual_check(
                    a1_proposal=None,
                    a2_critique=None,
                    cross_family_report=None,
                    requires_cross_family=needs_cf,
                    lane_globs=lane_globs if isinstance(lane_globs, Mapping) else None,
                    prior_art_citations=prior_art_citations,
                    graveyard_citations=graveyard_citations,
                    require_citations=require_citations,
                )
                return CouncilRunResult(
                    ok=False,
                    contract=None,
                    requires_cross_family=needs_cf,
                    rounds=0,
                    errors=conflict_errors,
                    ownership_proof=ownership_proof,
                    arbitration=early_arbitration,
                    disjointness_receipt=disjointness_receipt,
                )
        if max_rounds < 2:
            return CouncilRunResult(
                ok=False,
                contract=None,
                requires_cross_family=needs_cf,
                rounds=0,
                errors=(f"invalid_max_rounds:{max_rounds}",),
                ownership_proof=ownership_proof,
            )

        llm_fn = self._llm_runner or self._default_llm_runner
        astra_fn = self._astra_runner or self._default_astra_runner

        a1_system = PersonaPromptCompiler.compile(
            A1_BOLD_PROPOSER,
            seat="a_1",
            regime="divergent",
            craft_lens=_A1_CRAFT_LENS,
        )
        a2_system = PersonaPromptCompiler.compile(
            A2_ANTAGONISTIC_SKEPTIC,
            seat="a_2",
            regime="divergent",
            craft_lens=_A2_CRAFT_LENS,
        )

        a1_out: dict[str, Any] = {}
        a2_out: dict[str, Any] = {}
        a2_verdict = "CONTESTED"
        rounds_completed = 0
        grounding = _collect_owned_glob_grounding(self.repo_root, norm_globs, base_sha=base_sha)

        for round_idx in range(1, max_rounds + 1):
            rounds_completed = round_idx
            a1_payload: dict[str, Any] = {
                "work_id": work_id,
                "repo": repo,
                "base_sha": base_sha,
                "owned_globs": norm_globs,
                "intent": intent,
                "context_summary": context_summary,
                "round": round_idx,
            }
            if grounding:
                a1_payload["owned_file_grounding"] = grounding
            if round_idx > 1:
                a1_payload["reconciled_proposal"] = True
                a1_payload["previous_a1_proposal"] = a1_out
                a1_payload["a2_feedback"] = {
                    "verdict": a2_verdict,
                    "critique": a2_out.get("critique"),
                    "invariants": a2_out.get("invariants"),
                    "alternatives_rejected": a2_out.get("alternatives_rejected"),
                    "verification": a2_out.get("verification"),
                    "consumer_wiring_proof": a2_out.get("consumer_wiring_proof"),
                }

            try:
                a1_out, a1_bad = self._call_seat_with_placeholder_retry(
                    llm_fn,
                    seat="a_1",
                    system_prompt=a1_system,
                    payload=a1_payload,
                    require_all=True,
                )
            except Exception as exc:  # noqa: BLE001
                return CouncilRunResult(
                    ok=False,
                    contract=None,
                    a1_proposal=a1_out,
                    a2_critique=a2_out,
                    requires_cross_family=needs_cf,
                    rounds=rounds_completed,
                    errors=(f"a1_failed:{exc}",),
                )
            if a1_bad:
                return CouncilRunResult(
                    ok=False,
                    contract=None,
                    a1_proposal=a1_out,
                    a2_critique=a2_out,
                    requires_cross_family=needs_cf,
                    rounds=rounds_completed,
                    errors=(f"a1_placeholder_output:{','.join(a1_bad)}",),
                )

            a2_payload: dict[str, Any] = {
                "work_id": work_id,
                "repo": repo,
                "base_sha": base_sha,
                "owned_globs": norm_globs,
                "intent": intent,
                "context_summary": context_summary,
                "round": round_idx,
                "a1_proposal": a1_out,
            }
            if grounding:
                a2_payload["owned_file_grounding"] = grounding
            if round_idx > 1:
                a2_payload["previous_a2_critique"] = a2_out

            try:
                a2_out, a2_bad = self._call_seat_with_placeholder_retry(
                    llm_fn,
                    seat="a_2",
                    system_prompt=a2_system,
                    payload=a2_payload,
                    require_all=False,
                    require_critique=True,
                )
            except Exception as exc:  # noqa: BLE001
                return CouncilRunResult(
                    ok=False,
                    contract=None,
                    a1_proposal=a1_out,
                    requires_cross_family=needs_cf,
                    rounds=rounds_completed,
                    errors=(f"a2_failed:{exc}",),
                )
            if a2_bad:
                return CouncilRunResult(
                    ok=False,
                    contract=None,
                    a1_proposal=a1_out,
                    a2_critique=a2_out,
                    requires_cross_family=needs_cf,
                    rounds=rounds_completed,
                    errors=(f"a2_placeholder_output:{','.join(a2_bad)}",),
                )

            raw_a2_verdict = a2_out.get("verdict")
            a2_verdict = (
                raw_a2_verdict.strip().upper()
                if isinstance(raw_a2_verdict, str) and raw_a2_verdict.strip()
                else "CONTESTED"
            )
            if a2_verdict == "SEALED":
                break

        council_seats = [
            f"a_1:{A1_BOLD_PROPOSER.pole_code}",
            f"a_2:{A2_ANTAGONISTIC_SKEPTIC.pole_code}",
        ]

        if a2_verdict != "SEALED":
            return CouncilRunResult(
                ok=False,
                contract=None,
                a1_proposal=a1_out,
                a2_critique=a2_out,
                requires_cross_family=needs_cf,
                rounds=rounds_completed,
                errors=(f"a2_skeptic_not_sealed:{a2_verdict}",),
            )

        final_intent = str(a2_out.get("intent") or a1_out.get("intent") or intent).strip()
        alternatives = _extract_str_list(
            a2_out.get("alternatives_rejected"),
            a1_out.get("alternatives_rejected", ()),
        )
        invariants = _extract_str_list(
            a2_out.get("invariants"),
            a1_out.get("invariants", ()),
        )
        verification = _extract_str_list(
            a2_out.get("verification"),
            a1_out.get("verification", ()),
        )
        cwp = _extract_cwp(
            a2_out.get("consumer_wiring_proof"),
            a1_out.get("consumer_wiring_proof"),
        )
        merged_bad = _find_placeholder_fields(
            {
                "intent": final_intent,
                "alternatives_rejected": alternatives,
                "invariants": invariants,
                "verification": verification,
                "consumer_wiring_proof": cwp,
            },
            require_all=True,
        )
        if merged_bad:
            return CouncilRunResult(
                ok=False,
                contract=None,
                a1_proposal=a1_out,
                a2_critique=a2_out,
                requires_cross_family=needs_cf,
                rounds=rounds_completed,
                errors=(f"merged_placeholder_output:{','.join(merged_bad)}",),
            )

        cf_report: dict[str, Any] | None = None
        cf_sha: str | None = None
        if needs_cf:
            try:
                raw_cf_report = astra_fn(
                    {
                        "work_id": work_id,
                        "repo": repo,
                        "base_sha": base_sha,
                        "owned_globs": norm_globs,
                        "a1_proposal": a1_out,
                        "a2_critique": a2_out,
                    }
                )
                if not isinstance(raw_cf_report, Mapping) or not raw_cf_report:
                    return CouncilRunResult(
                        ok=False,
                        contract=None,
                        a1_proposal=a1_out,
                        a2_critique=a2_out,
                        requires_cross_family=True,
                        rounds=rounds_completed,
                        errors=("cross_family_empty_or_invalid_ballot",),
                    )
                cf_report = dict(raw_cf_report)
            except Exception as exc:  # noqa: BLE001
                return CouncilRunResult(
                    ok=False,
                    contract=None,
                    a1_proposal=a1_out,
                    a2_critique=a2_out,
                    requires_cross_family=True,
                    rounds=rounds_completed,
                    errors=(f"cross_family_failed:{exc}",),
                )
            raw_cf_verdict = cf_report.get("verdict")
            cf_verdict = (
                raw_cf_verdict.strip().upper()
                if isinstance(raw_cf_verdict, str) and raw_cf_verdict.strip()
                else "CONTESTED"
            )
            cf_sha = _sha256_canonical(cf_report)
            peer_label = _resolve_peer_sniper_label(self.repo_root)
            council_seats.append(f"cross_family:{peer_label}")
            if cf_verdict != "SEALED":
                return CouncilRunResult(
                    ok=False,
                    contract=None,
                    a1_proposal=a1_out,
                    a2_critique=a2_out,
                    cross_family_report=cf_report,
                    cross_family_sha256=cf_sha,
                    requires_cross_family=True,
                    rounds=rounds_completed,
                    errors=(f"cross_family_not_sealed:{cf_verdict}",),
                )

        eff_prior_art = _resolve_citations(prior_art_citations, a2_out, a1_out, "prior_art_citations")
        eff_graveyard = _resolve_citations(graveyard_citations, a2_out, a1_out, "graveyard_citations")

        arbitration = arbitrate_dual_check(
            a1_proposal=a1_out,
            a2_critique=a2_out,
            cross_family_report=cf_report,
            requires_cross_family=needs_cf,
            lane_globs=lane_globs,
            prior_art_citations=eff_prior_art,
            graveyard_citations=eff_graveyard,
            require_citations=require_citations,
        )
        if not arbitration.ok:
            return CouncilRunResult(
                ok=False,
                contract=None,
                a1_proposal=a1_out,
                a2_critique=a2_out,
                cross_family_report=cf_report,
                cross_family_sha256=cf_sha,
                requires_cross_family=needs_cf,
                rounds=rounds_completed,
                errors=arbitration.reasons or ("dual_check_arbitration_failed",),
                ownership_proof=ownership_proof,
                arbitration=arbitration,
            )

        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        expiry_ts = (now + timedelta(hours=float(expiry_hours))).isoformat().replace("+00:00", "Z")

        try:
            contract = seal_plan_contract(
                work_id=work_id,
                repo=repo,
                base_sha=base_sha,
                owned_globs=norm_globs,
                intent=final_intent,
                alternatives_rejected=alternatives,
                invariants=invariants,
                verification=verification,
                consumer_wiring_proof=cwp,
                council_seats=council_seats,
                independent_verifier=f"a_2:{A2_ANTAGONISTIC_SKEPTIC.pole_code}",
                a2_skeptic_verdict=a2_verdict,
                cross_family_sha256=cf_sha,
                sealed_utc=now.isoformat().replace("+00:00", "Z"),
                expiry=expiry_ts,
                prior_art_citations=eff_prior_art,
                graveyard_citations=eff_graveyard,
            )
        except ValueError as exc:
            return CouncilRunResult(
                ok=False,
                contract=None,
                a1_proposal=a1_out,
                a2_critique=a2_out,
                cross_family_report=cf_report,
                cross_family_sha256=cf_sha,
                requires_cross_family=needs_cf,
                rounds=rounds_completed,
                errors=(f"seal_failed:{exc}",),
                ownership_proof=ownership_proof,
                arbitration=arbitration,
            )

        frozen_plan_md = render_frozen_plan_md(
            contract,
            ownership_proof=ownership_proof,
            arbitration=arbitration,
        )

        saved_path: str | None = None
        if output_path is not None:
            saved_path = str(contract.save_atomic(output_path))
        if plan_md_output_path is not None:
            _atomic_write_text(Path(plan_md_output_path), frozen_plan_md)

        return CouncilRunResult(
            ok=True,
            contract=contract,
            a1_proposal=a1_out,
            a2_critique=a2_out,
            cross_family_report=cf_report,
            cross_family_sha256=cf_sha,
            requires_cross_family=needs_cf,
            saved_path=saved_path,
            rounds=rounds_completed,
            ownership_proof=ownership_proof,
            arbitration=arbitration,
            frozen_plan_md=frozen_plan_md,
            disjointness_receipt=disjointness_receipt,
        )


def run_planner_council(**kwargs: Any) -> CouncilRunResult:
    """Convenience wrapper instantiating PlannerCouncilEngine and running the council."""
    engine_keys = {
        "repo_root",
        "llm_runner",
        "astra_runner",
        "openrouter_client",
        "model",
        "allow_live_clients",
        "llm_timeout_seconds",
        "astra_timeout_seconds",
        "git_timeout_seconds",
    }
    engine_kwargs = {k: v for k, v in kwargs.items() if k in engine_keys}
    run_kwargs = {k: v for k, v in kwargs.items() if k not in engine_keys}
    return PlannerCouncilEngine(**engine_kwargs).run_council(**run_kwargs)


__all__ = [
    "A1_BOLD_PROPOSER",
    "A2_ANTAGONISTIC_SKEPTIC",
    "AstraRunner",
    "CouncilRunResult",
    "DisjointOwnershipProof",
    "DualCheckArbitrationVerdict",
    "LLMRunner",
    "PlannerCouncilEngine",
    "arbitrate_dual_check",
    "compile_frozen_plan_markdown",
    "prove_disjoint_ownership",
    "render_frozen_plan_md",
    "run_planner_council",
    "validate_recall_citations",
]
