"""Pure-stdlib fail-closed 2-tier PlanContractV1 gate for PreToolUse.

ZERO ``fractalpus.*`` or third-party imports; safe under ``python -I -S -B``.
Implements byte-for-byte wire-schema parity with
``fractalpus/planner_council/contract.py`` (``PlanContractV1``).

Separate trust boundaries (excluded from ``.ops/**`` bootstrap exemption):
  - ``.ops/plan_contracts/**``                  -> seal-only (``plan_contract_protected_write``)
  - ``.ops/scope_ledgers/**``                   -> hook-only (``scope_ledger_protected_write``)
  - ``.ops/eval/gravity_well_interventions.jsonl`` -> hook-only (``gravity_well_log_protected_write``)
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

SCHEMA_VERSION = "PlanContractV1"
SCOPE_LEDGER_SCHEMA_VERSION = "ScopeLedgerV1"
DEFAULT_CONTRACTS_REL_DIR = ".ops/plan_contracts"
DEFAULT_SCOPE_LEDGERS_REL_DIR = ".ops/scope_ledgers"
GRAVITY_WELL_LOG_REL_PATH = ".ops/eval/gravity_well_interventions.jsonl"
OVERRIDE_REL_PATH = ".ops/plan_contract_override.json"
FAST_PATH_MAX_CUMULATIVE_FILES = 5

REASON_PLAN_CONTRACT_PROTECTED = "plan_contract_protected_write"
REASON_SCOPE_LEDGER_PROTECTED = "scope_ledger_protected_write"
REASON_GRAVITY_WELL_LOG_PROTECTED = "gravity_well_log_protected_write"
REASON_SCOPE_LEDGER_CORRUPT = "scope_ledger_corrupt"
REASON_SCOPE_LEDGER_SEQ_GAP = "scope_ledger_seq_gap"
REASON_CONTRACT_MISSING = "tier2_contract_missing"
REASON_CONTRACT_INVALID = "tier2_contract_invalid"
REASON_CONTRACT_EXPIRED = "tier2_contract_expired"
REASON_CONTRACT_WORK_ID_MISMATCH = "tier2_contract_work_id_mismatch"
REASON_CONTRACT_REPO_MISMATCH = "tier2_contract_repo_mismatch"
REASON_CONTRACT_BASE_SHA_DRIFT = "tier2_contract_base_sha_drift"
REASON_CONTRACT_SCOPE_VIOLATION = "tier2_contract_scope_violation"
REASON_GATE_ERROR = "plan_contract_gate_error"

ARCHITECTURAL_PREFIXES: tuple[str, ...] = (
    "hooks/",
    "bus/",
    "autopilot/",
    "fractalpus/bus/",
    "fractalpus/autopilot/",
    "fractalpus/hooks/",
)
ARCHITECTURAL_PATHS: frozenset[str] = frozenset(
    {
        "ci.yml",
        ".github/workflows/ci.yml",
    }
)

REQUIRED_CONTRACT_FIELDS: tuple[str, ...] = (
    "schema_version",
    "work_id",
    "repo",
    "base_sha",
    "owned_globs",
    "scope_digest",
    "intent",
    "alternatives_rejected",
    "invariants",
    "verification",
    "consumer_wiring_proof",
    "approval_receipt",
    "expiry",
)
CORE_REDTEAM_PREFIXES: tuple[str, ...] = (
    "hooks/",
    "bus/",
    "fractalpus-native/",
    "fractalpus/bus/",
    "fractalpus/hooks/",
    "fractalpus/safety/",
)
SECURITY_KEYWORDS: tuple[str, ...] = (
    "security",
    "safety",
    "guard",
    "sandbox",
    "secret",
    "auth",
    "permission",
    "redaction",
    "kill_switch",
)

_DIRECT_EDIT_TOOLS: frozenset[str] = frozenset(
    {
        "edit_file",
        "write_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "edit",
        "write",
        "multiedit",
        "apply_patch",
    }
)
_SHELL_TOOLS: frozenset[str] = frozenset(
    {
        "run_command",
        "bash",
        "powershell",
        "pwsh",
        "shell",
        "cmd",
        "execute_command",
        "exec_command",
        "terminal",
    }
)
_READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "view_file",
        "read",
        "list_dir",
        "grep_search",
        "find_by_name",
        "glob",
        "ls",
        "search",
        "search_web",
        "list_resources",
        "read_resource",
    }
)
_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_SHA_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")
_PROTECTED_PATH_RE = re.compile(
    r"(?:\.ops[/\\]+plan_contracts|\.ops[/\\]+scope_ledgers|\.ops[/\\]+eval[/\\]+gravity_well_interventions\.jsonl)",
    re.IGNORECASE,
)
_SHELL_MUTATION_RE = re.compile(
    r"(?:>>?|\b(?:rm|del|erase|rmdir|rd|mv|move|cp|copy|tee|truncate|touch|mkdir|md|"
    r"set-content|add-content|out-file|new-item|remove-item|move-item|copy-item|clear-content|"
    r"write_text|write_bytes|unlink|writefile|appendfile|shutil\.(?:copy|move|rmtree)|"
    r"os\.(?:remove|unlink|replace|rename))\b|sed\s+-i|open\s*\([^)]*['\"][wax+])",
    re.IGNORECASE,
)
_PATCH_HEADER_RE = re.compile(
    r"^(?:\*\*\* (?:Update|Add|Delete) File:\s*|\*\*\* Move to:\s*|rename (?:to|from)\s+|diff --git a/\S+ b/|(?:\+\+\+|---)(?:\s+[ab]/|\s+))(.+?)\s*$"
)
_BOOTSTRAP_BASENAMES: frozenset[str] = frozenset({"implementation_plan.md", "plan.md", "done.json"})
_HOOK_ENVELOPE_CACHE: dict[str, Any] = {}


def _load_hook_envelope() -> Any:
    cached = _HOOK_ENVELOPE_CACHE.get("mod")
    if cached is not None:
        return cached
    existing = sys.modules.get("hooks._hook_envelope")
    if existing is not None:
        _HOOK_ENVELOPE_CACHE["mod"] = existing
        return existing
    env_path = Path(__file__).resolve().parent.parent / "_hook_envelope.py"
    spec = importlib.util.spec_from_file_location("hooks._hook_envelope", str(env_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load _hook_envelope from {env_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hooks._hook_envelope"] = mod
    spec.loader.exec_module(mod)
    _HOOK_ENVELOPE_CACHE["mod"] = mod
    return mod


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_key(raw: str) -> str:
    cleaned = _SAFE_KEY_RE.sub("_", str(raw or "").strip()).strip("._-")
    return cleaned or "unknown_wave"


def normalize_repo_path(raw: str | Path) -> str:
    """Normalize a repo-relative path or glob, failing closed on traversal/absolute."""
    text = str(raw if raw is not None else "").strip()
    if not text:
        raise ValueError("Path cannot be empty")
    if "\x00" in text:
        raise ValueError(f"Path contains null byte: {raw!r}")
    text = text.replace("\\", "/")
    if text.startswith("/") or _WINDOWS_DRIVE_RE.match(text):
        raise ValueError(f"Absolute path not allowed in repo-relative contract: {raw!r}")
    while text.startswith("./"):
        text = text[2:]
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"Path traversal '..' not allowed: {raw!r}")
        parts.append(part)
    if not parts:
        raise ValueError(f"Path normalizes to empty string: {raw!r}")
    return "/".join(parts)


def _resolve_common_git_dir(ws_root: Path) -> Path | None:
    """Resolve the canonical common ``.git`` directory for ``ws_root``, or None."""
    dot_git = ws_root / ".git"
    try:
        if dot_git.is_dir():
            return dot_git.resolve()
        if dot_git.is_file():
            first_line = dot_git.read_text(encoding="utf-8", errors="ignore").splitlines()
            if first_line and first_line[0].strip().lower().startswith("gitdir:"):
                raw_gd = first_line[0].split(":", 1)[1].strip()
                gd = Path(raw_gd)
                gd = gd.resolve() if gd.is_absolute() else (ws_root / gd).resolve()
                commondir_file = gd / "commondir"
                if commondir_file.is_file():
                    cd_raw = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
                    if cd_raw:
                        cd = Path(cd_raw)
                        return cd.resolve() if cd.is_absolute() else (gd / cd).resolve()
                if gd.parent.name.lower() == "worktrees":
                    return gd.parent.parent.resolve()
                return gd
    except OSError:
        return None
    return None


def _resolve_git_toplevel(path: Path) -> Path | None:
    """Resolve the active git worktree root via ``git rev-parse --show-toplevel``."""
    target = path if path.is_dir() else path.parent
    if not target.exists():
        for anc in target.parents:
            if anc.exists():
                target = anc
                break
        else:
            return None
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(target),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=_WIN32_NO_WINDOW,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return None


def _resolve_active_worktree_root(ws_root: Path | None, raw_targets: Sequence[str] = ()) -> Path | None:
    """Resolve the active linked git worktree root for contracts, merge-base & target normalization.

    Checks target paths first (when ``cwd`` is the main repo root but edits target a linked
    worktree), then ``git rev-parse --show-toplevel`` on ``ws_root``, falling back cleanly
    to ``ws_root``.
    """
    if ws_root is not None:
        for raw_t in raw_targets:
            text = str(raw_t or "").strip().strip('"').strip("'")
            if not text:
                continue
            wt_root = _resolve_linked_worktree_root(text, ws_root)
            if wt_root is not None:
                return wt_root
        toplevel = _resolve_git_toplevel(ws_root)
        if toplevel is not None:
            return toplevel
    return ws_root


def _resolve_linked_worktree_root(target_path_str: str, ws_root: Path) -> Path | None:
    """If ``target_path_str`` lies inside a verified linked git worktree of ``ws_root``,
    return that worktree root; otherwise return ``None`` (fail-closed)."""
    common_git_dir = _resolve_common_git_dir(ws_root)
    if common_git_dir is None:
        return None
    worktrees_dir_nc = os.path.normcase(str((common_git_dir / "worktrees").resolve()))
    common_git_nc = os.path.normcase(str(common_git_dir))

    try:
        cur = Path(target_path_str)
    except (OSError, ValueError):
        return None

    # Walk up parent directories looking for a genuine `.git` file/dir bound to `common_git_dir`.
    candidates = [cur, *cur.parents]
    for cand in candidates:
        dot_git = cand / ".git"
        try:
            if dot_git.is_file():
                lines = dot_git.read_text(encoding="utf-8", errors="ignore").splitlines()
                if not lines or not lines[0].strip().lower().startswith("gitdir:"):
                    return None
                raw_gd = lines[0].split(":", 1)[1].strip()
                if not raw_gd:
                    return None
                gd = Path(raw_gd)
                gd = gd.resolve() if gd.is_absolute() else (cand / gd).resolve()
                if not gd.is_dir():
                    return None
                # Must live directly under `<common_git_dir>/worktrees/<name>`
                if os.path.normcase(str(gd.parent.resolve())) == worktrees_dir_nc:
                    return cand.resolve()
                return None
            if dot_git.is_dir():
                if os.path.normcase(str(dot_git.resolve())) == common_git_nc:
                    return cand.resolve()
                return None
        except OSError:
            return None
    return None


def normalize_guard_path(raw: str, ws_root: Path | None = None) -> str:
    """Normalize Windows/POSIX paths (prefixes, ADS, .., trailing dots/spaces, case) for guards."""
    text = str(raw or "").strip().strip('"').strip("'")
    if not text or "\x00" in text:
        return ""
    text = text.replace("\\", "/")
    low = text.lower()
    for prefix in ("//?/unc/", "//./unc/"):
        if low.startswith(prefix):
            text = "//" + text[len(prefix) :]
            low = text.lower()
            break
    for prefix in ("//?/", "//./"):
        if low.startswith(prefix):
            text = text[len(prefix) :]
            break

    # Strip Windows drive letter for NTFS ADS check, preserve for ws_root stripping
    drive = ""
    rest = text
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        drive = text[:2].lower()
        rest = text[2:]

    # Strip NTFS alternate data stream suffixes (e.g., foo.json::$DATA or foo.json:stream)
    if ":" in rest:
        rest = rest.split(":", 1)[0]

    # Resolve `.` and `..` and strip Windows trailing dots/spaces per segment
    is_abs = rest.startswith("/")
    norm_parts: list[str] = []
    for part in rest.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if norm_parts and norm_parts[-1] != "..":
                norm_parts.pop()
            elif not is_abs:
                norm_parts.append("..")
            continue
        cleaned = part.rstrip(" .")
        if cleaned:
            norm_parts.append(cleaned)

    rebuilt = (drive + "/" if drive and is_abs else (drive if drive else ("/" if is_abs else ""))) + "/".join(norm_parts)
    rebuilt_lower = rebuilt.lower()

    if ws_root is not None:
        ws_norm = normalize_guard_path(str(ws_root), ws_root=None)
        if ws_norm and rebuilt_lower.startswith(ws_norm.rstrip("/") + "/"):
            return rebuilt_lower[len(ws_norm.rstrip("/")) + 1 :]
        if ws_norm and rebuilt_lower == ws_norm.rstrip("/"):
            return ""
        # Verified linked git worktree of ws_root: strip the linked worktree root
        # so repo-relative PlanContractV1 globs match without allowing arbitrary external paths.
        if is_abs:
            wt_root = _resolve_linked_worktree_root(rebuilt, ws_root)
            if wt_root is not None:
                wt_norm = normalize_guard_path(str(wt_root), ws_root=None)
                if wt_norm and rebuilt_lower.startswith(wt_norm.rstrip("/") + "/"):
                    return rebuilt_lower[len(wt_norm.rstrip("/")) + 1 :]
                if wt_norm and rebuilt_lower == wt_norm.rstrip("/"):
                    return ""
    return rebuilt_lower


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    norm = normalize_repo_path(pattern)
    out: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if ch == "*":
            if i + 1 < n and norm[i + 1] == "*":
                i += 2
                if i < n and norm[i] == "/":
                    out.append("(?:.*/)?")
                    i += 1
                else:
                    out.append(".*")
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def matches_any_glob(rel_path: str, globs: Sequence[str]) -> bool:
    """Return True if normalized ``rel_path`` matches any pattern in ``globs``."""
    try:
        target = normalize_repo_path(rel_path)
    except ValueError:
        return False
    for pattern in globs:
        try:
            if _glob_to_regex(pattern).match(target):
                return True
        except ValueError:
            continue
    return False


def compute_scope_digest(owned_globs: Sequence[str], work_id: str, base_sha: str) -> str:
    """Deterministic SHA-256 matching ``fractalpus/planner_council/contract.py``."""
    canonical_globs = sorted({normalize_repo_path(g) for g in owned_globs})
    payload = {
        "base_sha": str(base_sha).strip().lower(),
        "owned_globs": canonical_globs,
        "work_id": str(work_id).strip(),
    }
    return _sha256_hex(_canonical_json(payload))


def compute_contract_sha256(contract_dict: Mapping[str, Any]) -> str:
    """Canonical SHA-256 matching ``fractalpus/planner_council/contract.py``."""
    copied: dict[str, Any] = {}
    for key, val in contract_dict.items():
        if key == "approval_receipt" and isinstance(val, Mapping):
            receipt_copy = dict(val)
            receipt_copy.pop("contract_sha256", None)
            copied[key] = receipt_copy
        elif key == "owned_globs" and isinstance(val, (list, tuple)):
            copied[key] = sorted(str(item) for item in val)
        else:
            copied[key] = val
    return _sha256_hex(_canonical_json(copied))


def parse_utc_iso8601(raw: str) -> datetime:
    """Parse timezone-aware ISO-8601 timestamp and normalize to UTC."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Timestamp must be a non-empty ISO-8601 string")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include explicit UTC/timezone offset: {raw!r}")
    return dt.astimezone(timezone.utc)


def _normalize_now_utc(now_utc: datetime | str | None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if isinstance(now_utc, str):
        return parse_utc_iso8601(now_utc)
    if isinstance(now_utc, datetime):
        if now_utc.tzinfo is None:
            raise ValueError("now_utc datetime must be timezone-aware")
        return now_utc.astimezone(timezone.utc)
    raise ValueError(f"Unsupported now_utc type: {type(now_utc).__name__}")


def _sha_matches(expected: str, actual: str) -> bool:
    exp = str(expected or "").strip().lower()
    act = str(actual or "").strip().lower()
    if not _SHA_HEX_RE.match(exp) or not _SHA_HEX_RE.match(act):
        return False
    if len(exp) == len(act):
        return exp == act
    return exp.startswith(act) or act.startswith(exp)


def _literal_prefix(norm_glob: str) -> str:
    out: list[str] = []
    for ch in norm_glob:
        if ch in "*?[":
            break
        out.append(ch)
    return "".join(out)


def _glob_can_overlap_prefix(norm_glob: str, protected_prefix: str) -> bool:
    low = norm_glob.lower()
    pref = protected_prefix.lower()
    if low.startswith(pref):
        return True
    lit = _literal_prefix(low)
    if not lit:
        return True
    return pref.startswith(lit)


def _is_security_rail_path(norm_path: str) -> bool:
    low = norm_path.lower()
    return any(keyword in low for keyword in SECURITY_KEYWORDS)


def requires_cross_family_redteam(owned_globs: Sequence[str]) -> bool:
    for raw in owned_globs:
        try:
            norm = normalize_repo_path(raw)
        except ValueError:
            return True
        low = norm.lower()
        if any(_glob_can_overlap_prefix(low, prefix) for prefix in CORE_REDTEAM_PREFIXES):
            return True
        if _is_security_rail_path(low):
            return True
    return False


def _non_empty_str_list(value: Any) -> list[str] | None:
    if not isinstance(value, (list, tuple)) or not value:
        return None
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return None
        cleaned.append(item.strip())
    return cleaned


def validate_plan_contract_dict(data: Mapping[str, Any]) -> tuple[str, ...]:
    """Fail-closed validation matching ``fractalpus/planner_council/contract.py``."""
    errors: list[str] = []
    if not isinstance(data, Mapping):
        return ("contract_not_mapping",)

    for field_name in REQUIRED_CONTRACT_FIELDS:
        if field_name not in data or data[field_name] is None:
            errors.append(f"missing_field:{field_name}")

    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append("invalid_schema_version")

    work_id = data.get("work_id")
    if not isinstance(work_id, str) or not work_id.strip():
        errors.append("invalid_work_id")

    repo = data.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        errors.append("invalid_repo")

    base_sha = data.get("base_sha")
    if not isinstance(base_sha, str) or not _SHA_HEX_RE.match(base_sha.strip()):
        errors.append("invalid_base_sha")

    raw_globs = data.get("owned_globs")
    norm_globs: list[str] = []
    if not isinstance(raw_globs, (list, tuple)) or not raw_globs:
        errors.append("invalid_owned_globs")
    else:
        for g in raw_globs:
            if not isinstance(g, str) or not g.strip():
                errors.append("invalid_owned_glob_entry")
                break
            try:
                norm_globs.append(normalize_repo_path(g))
            except ValueError:
                errors.append(f"unsafe_owned_glob:{g}")
                break

    if (
        isinstance(work_id, str)
        and work_id.strip()
        and isinstance(base_sha, str)
        and _SHA_HEX_RE.match(base_sha.strip())
        and norm_globs
    ):
        expected_scope = compute_scope_digest(norm_globs, work_id.strip(), base_sha.strip())
        actual_scope = str(data.get("scope_digest") or "").strip().lower()
        if actual_scope != expected_scope:
            errors.append("scope_digest_mismatch")
    elif "scope_digest" in data and not isinstance(data.get("scope_digest"), str):
        errors.append("invalid_scope_digest")

    intent = data.get("intent")
    if not isinstance(intent, str) or not intent.strip():
        errors.append("invalid_intent")

    for list_field in ("alternatives_rejected", "invariants", "verification"):
        if _non_empty_str_list(data.get(list_field)) is None:
            errors.append(f"invalid_{list_field}")

    cwp = data.get("consumer_wiring_proof")
    if not isinstance(cwp, Mapping):
        errors.append("invalid_consumer_wiring_proof")
    else:
        if _non_empty_str_list(cwp.get("producer_paths")) is None:
            errors.append("invalid_consumer_wiring_proof.producer_paths")
        if _non_empty_str_list(cwp.get("runtime_callers")) is None:
            errors.append("invalid_consumer_wiring_proof.runtime_callers")
        trigger = cwp.get("autonomic_trigger")
        if not isinstance(trigger, str) or not trigger.strip():
            errors.append("invalid_consumer_wiring_proof.autonomic_trigger")

    receipt = data.get("approval_receipt")
    if not isinstance(receipt, Mapping):
        errors.append("invalid_approval_receipt")
    else:
        seats = _non_empty_str_list(receipt.get("council_seats"))
        if seats is None or len({s.lower() for s in seats}) < 2:
            errors.append("approval_receipt.insufficient_council_seats")
        verifier = receipt.get("independent_verifier")
        if not isinstance(verifier, str) or not verifier.strip():
            errors.append("approval_receipt.missing_independent_verifier")
        if receipt.get("a2_skeptic_verdict") != "SEALED":
            errors.append("approval_receipt.a2_skeptic_not_sealed")
        try:
            parse_utc_iso8601(str(receipt.get("sealed_utc") or ""))
        except ValueError:
            errors.append("approval_receipt.invalid_sealed_utc")

        cf_sha = receipt.get("cross_family_sha256")
        needs_cf = bool(norm_globs) and requires_cross_family_redteam(norm_globs)
        if needs_cf:
            if not isinstance(cf_sha, str) or not _SHA256_HEX_RE.match(cf_sha.strip()):
                errors.append("approval_receipt.missing_cross_family_sha256")
        elif cf_sha is not None and (
            not isinstance(cf_sha, str) or not _SHA256_HEX_RE.match(cf_sha.strip())
        ):
            errors.append("approval_receipt.invalid_cross_family_sha256")

        recorded_hash = receipt.get("contract_sha256")
        if not isinstance(recorded_hash, str) or not _SHA256_HEX_RE.match(recorded_hash.strip()):
            errors.append("approval_receipt.invalid_contract_sha256")
        else:
            expected_hash = compute_contract_sha256(data)
            if recorded_hash.strip().lower() != expected_hash:
                errors.append("approval_receipt.contract_sha256_mismatch")

    try:
        parse_utc_iso8601(str(data.get("expiry") or ""))
    except ValueError:
        errors.append("invalid_expiry")

    return tuple(errors)


def verify_contract_file(
    contract_path: Path,
    *,
    expected_work_id: str | None = None,
    repo: str | None = None,
    current_base_sha: str | None = None,
    target_paths: Sequence[str] = (),
    now_utc: datetime | str | None = None,
) -> tuple[bool, str, str]:
    """Verify a single ``PlanContractV1`` file. Returns ``(ok, reason_code, detail)``."""
    try:
        raw = json.loads(contract_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return (False, REASON_CONTRACT_INVALID, f"unreadable contract {contract_path.name}: {exc}")

    if not isinstance(raw, Mapping):
        return (False, REASON_CONTRACT_INVALID, f"contract {contract_path.name} root must be an object")

    errors = validate_plan_contract_dict(raw)
    if errors:
        return (False, REASON_CONTRACT_INVALID, f"{contract_path.name}: {', '.join(errors)}")

    try:
        now_dt = _normalize_now_utc(now_utc)
        expiry_dt = parse_utc_iso8601(str(raw["expiry"]))
    except ValueError as exc:
        return (False, REASON_CONTRACT_EXPIRED, f"{contract_path.name}: {exc}")

    if now_dt >= expiry_dt:
        return (False, REASON_CONTRACT_EXPIRED, f"{contract_path.name}: expired at {raw['expiry']}")

    if expected_work_id is not None and str(raw["work_id"]).strip() != str(expected_work_id).strip():
        return (
            False,
            REASON_CONTRACT_WORK_ID_MISMATCH,
            f"{contract_path.name}: expected work_id '{expected_work_id}', got '{raw['work_id']}'",
        )

    if repo is not None:
        exp_repo = str(raw["repo"]).strip().replace("\\", "/").rstrip("/").lower()
        act_repo = str(repo).strip().replace("\\", "/").rstrip("/").lower()
        if exp_repo != act_repo:
            return (
                False,
                REASON_CONTRACT_REPO_MISMATCH,
                f"{contract_path.name}: expected repo '{raw['repo']}', got '{repo}'",
            )

    if current_base_sha is not None and not _sha_matches(str(raw["base_sha"]), current_base_sha):
        return (
            False,
            REASON_CONTRACT_BASE_SHA_DRIFT,
            f"{contract_path.name}: merge-base '{current_base_sha}' does not match contract base_sha '{raw['base_sha']}'",
        )

    owned_globs = [str(g) for g in raw["owned_globs"]]
    out_of_scope = [t for t in target_paths if not matches_any_glob(t, owned_globs)]
    if out_of_scope:
        return (
            False,
            REASON_CONTRACT_SCOPE_VIOLATION,
            f"{contract_path.name}: out of owned_globs: {', '.join(out_of_scope)}",
        )

    return (True, "ok", str(contract_path.name))


def classify_protected_path(norm_rel_path: str) -> str | None:
    """Return distinct reason code if ``norm_rel_path`` hits a protected trust boundary."""
    p = norm_rel_path.lower().strip("/")
    if not p:
        return None
    if p == ".ops/plan_contracts" or p.startswith(".ops/plan_contracts/") or "/.ops/plan_contracts/" in p or p.endswith("/.ops/plan_contracts"):
        return REASON_PLAN_CONTRACT_PROTECTED
    if p == ".ops/scope_ledgers" or p.startswith(".ops/scope_ledgers/") or "/.ops/scope_ledgers/" in p or p.endswith("/.ops/scope_ledgers"):
        return REASON_SCOPE_LEDGER_PROTECTED
    if p == GRAVITY_WELL_LOG_REL_PATH or p.endswith("/" + GRAVITY_WELL_LOG_REL_PATH):
        return REASON_GRAVITY_WELL_LOG_PROTECTED
    return None


def _is_bootstrap_exempt_path(norm_rel_path: str) -> bool:
    """Return True for bootstrap-exempt paths (NEVER true for protected trust boundaries)."""
    if classify_protected_path(norm_rel_path) is not None:
        return False
    p = norm_rel_path.lower().strip("/")
    if not p:
        return False
    if p == ".ops" or p.startswith(".ops/") or "/.ops/" in p:
        return True
    if p == "briefs" or p.startswith("briefs/") or "/briefs/" in p:
        return True
    base = p.rsplit("/", 1)[-1]
    if base in _BOOTSTRAP_BASENAMES:
        return True
    if base.startswith("shift_handoff.") or base.endswith("_brief.md") or base == "deliverable.md":
        return True
    return False


def _is_architectural_path(norm_rel_path: str) -> bool:
    low = norm_rel_path.lower().strip("/")
    if low in ARCHITECTURAL_PATHS or low.endswith("/ci.yml"):
        return True
    return any(low.startswith(prefix) for prefix in ARCHITECTURAL_PREFIXES)


def _is_new_package_path(norm_rel_path: str, ws_root: Path | None) -> bool:
    parts = [pt for pt in norm_rel_path.split("/") if pt]
    if len(parts) >= 3 and parts[0].lower() in {"fractalpus", "fractalpus-native"}:
        pkg_dir = parts[1]
        if any(ch in pkg_dir for ch in "*?"):
            return False
        if ws_root is not None:
            candidate = ws_root / parts[0] / pkg_dir
            if not candidate.exists():
                return True
        elif parts[-1].lower() in {"__init__.py", "cargo.toml", "package.blood"} and len(parts) == 3:
            return True
    return False


def _module_key(norm_rel_path: str) -> str:
    parts = [pt for pt in norm_rel_path.split("/") if pt]
    if len(parts) >= 3 and parts[0].lower() in {"fractalpus", "fractalpus-native"}:
        return f"{parts[0].lower()}/{parts[1].lower()}"
    if len(parts) >= 2:
        return parts[0].lower()
    return "<root>"


def _is_test_path(norm_rel_path: str) -> bool:
    """Return True if *norm_rel_path* is a test file or under a test directory."""
    mod = _module_key(norm_rel_path)
    if mod == "tests" or mod.startswith("test"):
        return True
    parts = [pt.lower() for pt in norm_rel_path.split("/") if pt]
    if not parts:
        return False
    basename = parts[-1]
    if basename == "conftest.py":
        return True
    if basename.endswith(".py") and (basename.startswith("test_") or basename.endswith("_test.py")):
        return True
    return False


def _is_plan_contract_gate_enforced(payload: Mapping[str, Any], ws_root: Path | None) -> bool:
    """Return True only when ``planning.enforce_plan_contract_gate`` is explicitly opted in.

    Downstream repos default to ``False`` so ``fractalpus init-org`` users are never
    hard-blocked on code edits by a missing Tier-2 ``PlanContractV1``.
    Protected trust-boundary writes are enforced unconditionally before this check.
    """
    explicit = payload.get("enforce_plan_contract_gate")
    if isinstance(explicit, bool):
        return explicit
    if ws_root is None:
        return False

    roots: list[Path] = [ws_root]
    dot_git = ws_root / ".git"
    if dot_git.is_file():
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--git-common-dir"],
                cwd=str(ws_root),
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
                creationflags=_WIN32_NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                common_raw = Path(proc.stdout.strip())
                common_dir = common_raw if common_raw.is_absolute() else (ws_root / common_raw).resolve()
                primary_root = common_dir.parent
                if primary_root != ws_root:
                    roots.append(primary_root)
        except Exception:
            pass

    for root in roots:
        for cfg_path in (
            root / ".ops" / "fractalpus.local.json",
            root / ".ops" / "fractalpus.json",
            root / "fractalpus.config.json",
        ):
            if not cfg_path.is_file():
                continue
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(cfg, Mapping):
                    planning = cfg.get("planning")
                    if isinstance(planning, Mapping):
                        flag = planning.get("enforce_plan_contract_gate")
                        if isinstance(flag, bool):
                            return flag
            except (OSError, json.JSONDecodeError, ValueError):
                continue
    return False


def _extract_command_text(tool_input: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
    for container in (tool_input, payload):
        if not isinstance(container, Mapping):
            continue
        for key in ("CommandLine", "commandLine", "command", "cmd", "script"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return ""


def _extract_target_paths(tool_name: str, tool_input: Mapping[str, Any], payload: Mapping[str, Any]) -> list[str]:
    targets: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str) and val.strip():
            s = val.strip()
            if s not in seen:
                seen.add(s)
                targets.append(s)

    if isinstance(tool_input, Mapping):
        for key in ("Path", "path", "TargetFile", "target_file", "file_path", "filePath", "filename"):
            _add(tool_input.get(key))
        files = tool_input.get("files") or tool_input.get("paths")
        if isinstance(files, list):
            for item in files:
                _add(item)
        if tool_name == "apply_patch":
            for container in (tool_input, payload):
                if not isinstance(container, Mapping):
                    continue
                for key in ("patch", "diff", "diff_text", "input", "raw_input", "rawInput"):
                    raw = container.get(key)
                    if isinstance(raw, str):
                        for line in raw.splitlines():
                            m = _PATCH_HEADER_RE.match(line.strip())
                            if m:
                                path_tok = m.group(1).strip().split("\t", 1)[0].strip()
                                if path_tok and path_tok != "/dev/null":
                                    _add(path_tok)
            raw_tc = payload.get("toolCall") if isinstance(payload, Mapping) else None
            if isinstance(raw_tc, Mapping) and isinstance(raw_tc.get("args"), str):
                for line in raw_tc["args"].splitlines():
                    m = _PATCH_HEADER_RE.match(line.strip())
                    if m:
                        path_tok = m.group(1).strip().split("\t", 1)[0].strip()
                        if path_tok and path_tok != "/dev/null":
                            _add(path_tok)

    if not targets and isinstance(payload, Mapping):
        for key in ("Path", "path", "TargetFile", "file_path"):
            _add(payload.get(key))

    return targets


def _check_shell_protected_write(cmd_text: str) -> tuple[str, str] | None:
    if not cmd_text:
        return None
    m = _PROTECTED_PATH_RE.search(cmd_text)
    if not m:
        return None
    if not _SHELL_MUTATION_RE.search(cmd_text):
        return None
    matched = m.group(0).replace("\\", "/").lower()
    if "plan_contracts" in matched:
        return (
            REASON_PLAN_CONTRACT_PROTECTED,
            "Mutating shell commands targeting .ops/plan_contracts/** are DENIED (seal-only via plan-council).",
        )
    if "scope_ledgers" in matched:
        return (
            REASON_SCOPE_LEDGER_PROTECTED,
            "Mutating shell commands targeting .ops/scope_ledgers/** are DENIED (hook-managed ledger).",
        )
    return (
        REASON_GRAVITY_WELL_LOG_PROTECTED,
        "Mutating shell commands targeting .ops/eval/gravity_well_interventions.jsonl are DENIED (hook-managed audit log).",
    )


def _resolve_workspace_root(payload: Mapping[str, Any], event: Any | None) -> Path | None:
    candidates: list[str] = []
    for key in ("cwd", "workspace_root", "repo_root"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    for key in ("workspacePaths", "workspace_paths"):
        vals = payload.get(key)
        if isinstance(vals, list):
            for item in vals:
                if isinstance(item, str) and item.strip():
                    candidates.append(item.strip())
    if event is not None:
        ev_cwd = getattr(event, "cwd", "")
        if isinstance(ev_cwd, str) and ev_cwd.strip():
            candidates.append(ev_cwd.strip())
    for raw in candidates:
        p = Path(raw)
        if p.exists():
            try:
                env = _load_hook_envelope()
                return env.find_repo_root(p)
            except Exception:
                return p
    return Path(candidates[0]) if candidates else None


def _resolve_shared_ledger_dir(ws_root: Path) -> Path:
    """Share scope ledger across linked git worktrees belonging to the same repository."""
    dot_git = ws_root / ".git"
    if dot_git.is_file():
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--git-common-dir"],
                cwd=str(ws_root),
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
                creationflags=_WIN32_NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                common_raw = Path(proc.stdout.strip())
                common_dir = common_raw if common_raw.is_absolute() else (ws_root / common_raw).resolve()
                common_ops = common_dir.parent / ".ops"
                if common_ops.is_dir():
                    return common_ops / "scope_ledgers"
        except Exception:
            pass
    return ws_root / DEFAULT_SCOPE_LEDGERS_REL_DIR


def _find_shift_card_path(ws_root: Path | None, safe_cid: str) -> Path | None:
    """Locate ``<safe_cid>.json`` under ``<ws_root>/.ops/shifts`` or configured ops runtime shifts dir."""
    if not safe_cid:
        return None
    candidates: list[Path] = []
    if ws_root is not None:
        candidates.append(ws_root / ".ops" / "shifts" / f"{safe_cid}.json")
        # Check repo-local ops config for external shifts_dir / ops_runtime_dir (e.g. D:\Fractalpus-ops\shifts)
        for cfg_name in ("fractalpus.local.json", "fractalpus.json"):
            cfg_path = ws_root / ".ops" / cfg_name
            if not cfg_path.is_file():
                continue
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(cfg, Mapping) and isinstance(cfg.get("paths"), Mapping):
                    paths_cfg = cfg["paths"]
                    sdir = paths_cfg.get("shifts_dir")
                    if isinstance(sdir, str) and sdir.strip():
                        p = Path(sdir.strip())
                        candidates.append((p if p.is_absolute() else (ws_root / p)) / f"{safe_cid}.json")
                    odir = paths_cfg.get("ops_runtime_dir")
                    if isinstance(odir, str) and odir.strip():
                        p = Path(odir.strip())
                        candidates.append((p if p.is_absolute() else (ws_root / p)) / "shifts" / f"{safe_cid}.json")
            except (OSError, json.JSONDecodeError, ValueError):
                pass
    env_shifts = os.environ.get("FRACTALPUS_SHIFTS_DIR", "").strip()
    if env_shifts:
        candidates.append(Path(env_shifts) / f"{safe_cid}.json")
    env_ops = os.environ.get("FRACTALPUS_OPS_RUNTIME_DIR", "").strip()
    if env_ops:
        candidates.append(Path(env_ops) / "shifts" / f"{safe_cid}.json")

    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _resolve_wave_key(payload: Mapping[str, Any], ws_root: Path | None) -> str:
    explicit = payload.get("wave_key") or payload.get("work_id")
    if isinstance(explicit, str) and explicit.strip():
        return _safe_key(explicit)

    cid = ""
    try:
        env = _load_hook_envelope()
        identity = env.resolve_canonical_identity(dict(payload), allow_session_binding=True)
        if identity.status == "ok" and identity.cid:
            cid = identity.cid
    except Exception:
        pass

    if cid and ws_root is not None:
        safe = _safe_key(cid)
        shift_path = _find_shift_card_path(ws_root, safe)
        if shift_path is not None:
            try:
                card = json.loads(shift_path.read_text(encoding="utf-8-sig"))
                if isinstance(card, Mapping):
                    # Prefer lane-specific identifiers (wave_key, work_id, sniper CID, or
                    # parent-namespaced slot) before bare parent_cid so sibling lanes and
                    # sequential reused-slot snipers never collide in one ledger.
                    for k in ("wave_key", "work_id"):
                        v = card.get(k)
                        if isinstance(v, str) and v.strip():
                            return _safe_key(v)
                    if card.get("sniper") is True or str(card.get("role") or "").strip().lower() == "sniper":
                        return safe
                    parent_raw = card.get("parent_cid") or card.get("parent_conversation_id")
                    parent_key = _safe_key(parent_raw) if isinstance(parent_raw, str) and parent_raw.strip() else ""
                    slot_raw = card.get("slot")
                    if isinstance(slot_raw, str) and slot_raw.strip():
                        slot_key = _safe_key(slot_raw)
                        return f"{parent_key}__{slot_key}" if parent_key else f"{safe}__{slot_key}"
                    if parent_key:
                        return parent_key
            except (OSError, json.JSONDecodeError, ValueError):
                pass

    for k in ("parent_cid", "parent_conversation_id"):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            return _safe_key(v)

    return _safe_key(cid) if cid else "unknown_wave"


def _resolve_wave_kind(payload: Mapping[str, Any], ws_root: Path | None) -> str:
    raw = payload.get("wave_kind")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    try:
        env = _load_hook_envelope()
        identity = env.resolve_canonical_identity(dict(payload), allow_session_binding=True)
    except Exception:
        # Fail closed on unexpected identity/envelope resolution errors so
        # Tier-2 PlanContractV1 verification is never bypassed silently.
        return "multi_lane"
    if identity.status == "ok" and identity.cid and ws_root is not None:
        shift_path = _find_shift_card_path(ws_root, _safe_key(identity.cid))
        if shift_path is not None:
            try:
                card = json.loads(shift_path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                # Corrupt or unreadable shift card must fail closed to multi_lane.
                return "multi_lane"
            if not isinstance(card, Mapping):
                return "multi_lane"
            wk = card.get("wave_kind")
            if isinstance(wk, str) and wk.strip():
                return wk.strip().lower()
            # Conservative fail-closed default for bus-launched multi-lane shift cards
            # written without an explicit wave_kind (e.g. launch.py / pcp_engine.py).
            if card.get("sniper") is True or str(card.get("role") or "").strip().lower() == "sniper":
                return "single_lane"
            if card.get("parent_cid") or card.get("parent_conversation_id") or card.get("epic"):
                return "multi_lane"
            lvl = str(card.get("level") or "").strip().upper()
            if lvl in {"L0", "L1", "L2"}:
                return "multi_lane"
    return "single_lane"


def _resolve_expected_work_id(payload: Mapping[str, Any], ws_root: Path | None) -> str | None:
    raw = payload.get("work_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    try:
        env = _load_hook_envelope()
        identity = env.resolve_canonical_identity(dict(payload), allow_session_binding=True)
        if identity.status == "ok" and identity.cid and ws_root is not None:
            shift_path = _find_shift_card_path(ws_root, _safe_key(identity.cid))
            if shift_path is not None:
                card = json.loads(shift_path.read_text(encoding="utf-8-sig"))
                if isinstance(card, Mapping):
                    wid = card.get("work_id")
                    if isinstance(wid, str) and wid.strip():
                        return wid.strip()
    except Exception:
        pass
    return None


def _resolve_repo_id(payload: Mapping[str, Any], ws_root: Path | None) -> str | None:
    raw = payload.get("repo")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if ws_root is not None:
        cfg_path = ws_root / ".ops" / "fractalpus.json"
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(cfg, Mapping):
                    gh = cfg.get("github")
                    if isinstance(gh, Mapping):
                        gh_repo = gh.get("repo")
                        if isinstance(gh_repo, str) and gh_repo.strip():
                            return gh_repo.strip()
            except (OSError, json.JSONDecodeError, ValueError):
                pass
    return None


def _resolve_merge_base_sha(payload: Mapping[str, Any], ws_root: Path | None) -> str | None:
    for key in ("merge_base_sha", "current_base_sha", "base_sha"):
        val = payload.get(key)
        if isinstance(val, str) and _SHA_HEX_RE.match(val.strip()):
            return val.strip().lower()
    if ws_root is None or not (ws_root / ".git").exists():
        return None
    for ref in ("origin/main", "main", "origin/master", "master"):
        try:
            proc = subprocess.run(
                ["git", "merge-base", ref, "HEAD"],
                cwd=str(ws_root),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=_WIN32_NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                sha = proc.stdout.strip().lower()
                if _SHA_HEX_RE.match(sha):
                    return sha
        except Exception:
            continue
    return None


def _has_valid_override(
    payload: Mapping[str, Any],
    ws_root: Path | None,
    *,
    wave_key: str,
    now_utc: datetime | str | None = None,
) -> bool:
    candidates: list[Mapping[str, Any]] = []
    ov = payload.get("plan_contract_override")
    if isinstance(ov, Mapping):
        candidates.append(ov)
    if ws_root is not None:
        ov_path = ws_root / OVERRIDE_REL_PATH
        if ov_path.is_file():
            try:
                loaded = json.loads(ov_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, Mapping):
                    candidates.append(loaded)
            except (OSError, json.JSONDecodeError, ValueError):
                return False
    if not candidates:
        return False
    now_dt = _normalize_now_utc(now_utc)
    for item in candidates:
        reason = item.get("reason")
        expiry = item.get("expiry")
        if not isinstance(reason, str) or not reason.strip():
            continue
        try:
            exp_dt = parse_utc_iso8601(str(expiry or ""))
        except ValueError:
            continue
        if now_dt >= exp_dt:
            continue
        ov_wave = item.get("wave_key")
        if isinstance(ov_wave, str) and ov_wave.strip() and _safe_key(ov_wave) != wave_key:
            continue
        return True
    return False


@contextmanager
def _exclusive_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    try:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + 2.0
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out locking {lock_path}")
                    time.sleep(0.01)
            try:
                yield
            finally:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_and_validate_ledger(ledger_path: Path) -> tuple[bool, str, dict[str, Any]]:
    """Read & verify monotonic append-only sequence invariants. Returns ``(ok, reason, data)``."""
    if not ledger_path.is_file():
        return (
            True,
            "ok",
            {
                "schema_version": SCOPE_LEDGER_SCHEMA_VERSION,
                "next_seq": 1,
                "entries": [],
                "canonical_files": [],
            },
        )
    try:
        raw = json.loads(ledger_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return (False, REASON_SCOPE_LEDGER_CORRUPT, {"error": str(exc)})

    if not isinstance(raw, dict):
        return (False, REASON_SCOPE_LEDGER_CORRUPT, {"error": "ledger root must be an object"})
    if raw.get("schema_version") != SCOPE_LEDGER_SCHEMA_VERSION:
        return (False, REASON_SCOPE_LEDGER_CORRUPT, {"error": "invalid schema_version"})

    next_seq = raw.get("next_seq")
    entries = raw.get("entries")
    if not isinstance(next_seq, int) or isinstance(next_seq, bool) or next_seq < 1:
        return (False, REASON_SCOPE_LEDGER_CORRUPT, {"error": "invalid next_seq"})
    if not isinstance(entries, list):
        return (False, REASON_SCOPE_LEDGER_CORRUPT, {"error": "entries must be a list"})

    if next_seq > 1 and not entries:
        return (False, REASON_SCOPE_LEDGER_SEQ_GAP, {"error": "ledger truncated"})

    expected_seq = 1
    for entry in entries:
        if not isinstance(entry, Mapping):
            return (False, REASON_SCOPE_LEDGER_CORRUPT, {"error": "entry must be an object"})
        seq = entry.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            return (False, REASON_SCOPE_LEDGER_SEQ_GAP, {"error": "non-integer seq"})
        if seq != expected_seq:
            return (
                False,
                REASON_SCOPE_LEDGER_SEQ_GAP,
                {"error": f"expected seq {expected_seq}, got {seq}"},
            )
        if not isinstance(entry.get("path"), str) or not entry["path"].strip():
            return (False, REASON_SCOPE_LEDGER_CORRUPT, {"error": "entry missing path"})
        expected_seq += 1

    if next_seq != expected_seq:
        return (
            False,
            REASON_SCOPE_LEDGER_SEQ_GAP,
            {"error": f"next_seq {next_seq} != expected {expected_seq}"},
        )

    return (True, "ok", raw)


def _format_deny(harness: Any, reason_code: str, detail: str) -> dict[str, Any]:
    msg = f"[PLAN-CONTRACT-GATE] [{reason_code}] {detail}"
    try:
        env = _load_hook_envelope()
        return env.format_hook_response(
            decision="deny",
            reason=msg,
            harness=harness,
            event_type=env.EventType.PRE_TOOL_USE,
        )
    except Exception:
        return {"decision": "deny", "reason": msg}


def _verify_any_contract(
    contracts_dir: Path,
    *,
    expected_work_id: str | None = None,
    repo: str | None,
    current_base_sha: str | None,
    target_paths: Sequence[str],
    now_utc: datetime | str | None = None,
) -> tuple[bool, str, str]:
    if not contracts_dir.is_dir():
        return (False, REASON_CONTRACT_MISSING, f"no contracts directory at {contracts_dir}")
    contract_files = sorted(
        p for p in contracts_dir.iterdir()
        if p.is_file() and p.suffix == ".json" and not p.name.startswith("scope_")
    )
    if not contract_files:
        return (False, REASON_CONTRACT_MISSING, "no sealed PlanContractV1 files in .ops/plan_contracts/")

    priority = {
        REASON_CONTRACT_SCOPE_VIOLATION: 6,
        REASON_CONTRACT_WORK_ID_MISMATCH: 5,
        REASON_CONTRACT_BASE_SHA_DRIFT: 4,
        REASON_CONTRACT_REPO_MISMATCH: 3,
        REASON_CONTRACT_EXPIRED: 2,
        REASON_CONTRACT_INVALID: 1,
    }
    best_failure: tuple[int, str, str] = (0, REASON_CONTRACT_INVALID, "no valid contract found")
    for cpath in contract_files:
        ok, code, detail = verify_contract_file(
            cpath,
            expected_work_id=expected_work_id,
            repo=repo,
            current_base_sha=current_base_sha,
            target_paths=target_paths,
            now_utc=now_utc,
        )
        if ok:
            return (True, "ok", detail)
        score = priority.get(code, 0)
        if score >= best_failure[0]:
            best_failure = (score, code, detail)
    return (False, best_failure[1], best_failure[2])


def evaluate_pre_tool_use(
    payload: Mapping[str, Any],
    *,
    event: Any | None = None,
    now_utc: datetime | str | None = None,
) -> dict[str, Any] | None:
    """Evaluate a PreToolUse payload against trust boundaries & 2-tier PlanContractV1 gate.

    Returns a deny response dict when blocked, or ``None`` when allowed.
    """
    if not isinstance(payload, Mapping) or not payload:
        return None

    env = _load_hook_envelope()
    eff_event = event if event is not None else env.parse_hook_event(dict(payload), default_event=env.EventType.PRE_TOOL_USE)
    harness = getattr(eff_event, "harness", env.Harness.ANTIGRAVITY)
    tool_name = str(getattr(eff_event, "tool_name", "") or payload.get("toolName") or "").strip().lower()
    tool_input = getattr(eff_event, "tool_input", None)
    if not isinstance(tool_input, Mapping) or not tool_input:
        for key in ("tool_input", "toolInput", "args", "arguments"):
            cand = payload.get(key)
            if isinstance(cand, Mapping) and cand:
                tool_input = cand
                break
        else:
            tool_call = payload.get("toolCall")
            if isinstance(tool_call, Mapping):
                tc_args = tool_call.get("args") or tool_call.get("arguments")
                if isinstance(tc_args, Mapping):
                    tool_input = tc_args
    if not isinstance(tool_input, Mapping):
        tool_input = {}

    if tool_name in _READ_ONLY_TOOLS:
        return None

    ws_root = _resolve_workspace_root(payload, eff_event)

    # 1. Shell tool: check protected trust-boundary writes FIRST (before any exemptions).
    if tool_name in _SHELL_TOOLS:
        cmd_text = _extract_command_text(tool_input, payload)
        shell_hit = _check_shell_protected_write(cmd_text)
        if shell_hit is not None:
            return _format_deny(harness, shell_hit[0], shell_hit[1])
        return None

    if tool_name not in _DIRECT_EDIT_TOOLS:
        return None

    raw_targets = _extract_target_paths(tool_name, tool_input, payload)
    if not raw_targets:
        return None

    active_wt_root = _resolve_active_worktree_root(ws_root, raw_targets)

    norm_targets: list[str] = []
    for raw_t in raw_targets:
        norm = normalize_guard_path(raw_t, ws_root=active_wt_root)
        if not norm:
            continue
        # Protected trust boundaries are ALWAYS denied (never exempt via .ops/** or override).
        prot_reason = classify_protected_path(norm)
        if prot_reason is not None:
            return _format_deny(
                harness,
                prot_reason,
                f"Direct agent write to protected path '{norm}' is DENIED.",
            )
        norm_targets.append(norm)

    if not norm_targets:
        return None

    # 1. Native/Python policy fast-path check for protected trust boundaries (hot path).
    s0_res = evaluate_hook_policy_s0({"target_paths": norm_targets}, ws_root=ws_root)
    if s0_res.get("protected_hit") and s0_res.get("decision") == "deny":
        return _format_deny(
            harness,
            str(s0_res.get("reason") or REASON_PLAN_CONTRACT_PROTECTED),
            f"Direct agent write to protected path is DENIED (engine={s0_res.get('engine')}).",
        )

    # 2. Bootstrap exemptions (only after protected-path denial above).
    non_exempt = [t for t in norm_targets if not _is_bootstrap_exempt_path(t)]
    if not non_exempt:
        return None

    if ws_root is None or not (ws_root / ".ops").is_dir():
        return None

    # 2b. Opt-in gate check for downstream repos (protected trust boundaries above stay ALWAYS denied).
    if not _is_plan_contract_gate_enforced(payload, ws_root):
        return None

    # 3. RED shift rotation / explicit expiring override exemption.
    if payload.get("shift_rotation") is True or os.environ.get("FRACTALPUS_SHIFT_ROTATION") == "1":
        return None
    wave_key = _resolve_wave_key(payload, ws_root)
    if _has_valid_override(payload, ws_root, wave_key=wave_key, now_utc=now_utc):
        return None

    # 4. Append-only monotonic scope ledger accounting (hook-side-effect only).
    ledger_dir = _resolve_shared_ledger_dir(ws_root)
    ledger_path = ledger_dir / f"{wave_key}.json"
    lock_path = ledger_dir / f"{wave_key}.lock"

    try:
        with _exclusive_lock(lock_path):
            ok, l_reason, ledger = _load_and_validate_ledger(ledger_path)
            if not ok:
                return _format_deny(
                    harness,
                    l_reason,
                    f"Scope ledger '{ledger_path.name}' integrity check failed: {ledger.get('error', '')}",
                )

            existing_files = {
                str(e["path"]).lower()
                for e in ledger["entries"]
                if isinstance(e, Mapping) and isinstance(e.get("path"), str)
            }
            next_seq = int(ledger["next_seq"])
            ts_utc = _normalize_now_utc(now_utc).isoformat().replace("+00:00", "Z")
            new_entries = list(ledger["entries"])
            for rel in non_exempt:
                if rel not in existing_files:
                    new_entries.append(
                        {
                            "seq": next_seq,
                            "path": rel,
                            "module": _module_key(rel),
                            "timestamp_utc": ts_utc,
                        }
                    )
                    existing_files.add(rel)
                    next_seq += 1

            cumulative_files = sorted(existing_files)
            wave_kind = _resolve_wave_kind(payload, ws_root)
            has_new_pkg = any(_is_new_package_path(t, ws_root) for t in non_exempt)
            has_arch = any(_is_architectural_path(t) for t in cumulative_files)
            non_test_modules = {_module_key(t) for t in cumulative_files if not _is_test_path(t)}

            # Monotonic latch: once a wave triggers Tier 2 (e.g. creating a new package),
            # subsequent edits after the directory exists NEVER revert to Tier 1.
            # Note (#3692): integer file counts NEVER trigger Tier 2; only genuine
            # semantic/architectural/cross-subsystem signals below gate Tier 2.
            prev_tier2 = bool(ledger.get("tier2_required", False))
            tier2_reasons: list[str] = [
                str(r) for r in (ledger.get("tier2_reasons") or []) if isinstance(r, str) and r.strip()
            ]
            if has_new_pkg and "new_package" not in tier2_reasons:
                tier2_reasons.append("new_package")
            if has_arch and "architectural_path" not in tier2_reasons:
                tier2_reasons.append("architectural_path")
            if wave_kind != "single_lane" and "wave_kind_multi_lane" not in tier2_reasons:
                tier2_reasons.append("wave_kind_multi_lane")
            if len(non_test_modules) > 1 and "multi_module" not in tier2_reasons:
                tier2_reasons.append("multi_module")

            requires_tier2 = prev_tier2 or bool(tier2_reasons)

            if not requires_tier2:
                _atomic_write_json(
                    ledger_path,
                    {
                        "schema_version": SCOPE_LEDGER_SCHEMA_VERSION,
                        "wave_key": wave_key,
                        "next_seq": next_seq,
                        "entries": new_entries,
                        "canonical_files": cumulative_files,
                        "tier2_required": False,
                        "tier2_reasons": [],
                    },
                )
                return None

            # Tier-2: fail-closed unless valid, non-expired PlanContractV1 matches.
            git_root = active_wt_root if active_wt_root is not None else ws_root
            expected_work_id = _resolve_expected_work_id(payload, git_root)
            repo = _resolve_repo_id(payload, git_root)
            merge_base_sha = _resolve_merge_base_sha(payload, git_root)
            if merge_base_sha is None and (git_root / ".git").exists():
                return _format_deny(
                    harness,
                    REASON_CONTRACT_BASE_SHA_DRIFT,
                    "Unable to resolve git merge-base SHA for Tier-2 PlanContractV1 verification (fail-closed).",
                )

            contracts_dir = git_root / DEFAULT_CONTRACTS_REL_DIR
            if not contracts_dir.is_dir() and ws_root is not None and ws_root != git_root:
                main_contracts_dir = ws_root / DEFAULT_CONTRACTS_REL_DIR
                if main_contracts_dir.is_dir():
                    contracts_dir = main_contracts_dir

            c_ok, c_reason, c_detail = _verify_any_contract(
                contracts_dir,
                expected_work_id=expected_work_id,
                repo=repo,
                current_base_sha=merge_base_sha,
                target_paths=cumulative_files,
                now_utc=now_utc,
            )
            if not c_ok:
                return _format_deny(harness, c_reason, c_detail)

            _atomic_write_json(
                ledger_path,
                {
                    "schema_version": SCOPE_LEDGER_SCHEMA_VERSION,
                    "wave_key": wave_key,
                    "next_seq": next_seq,
                    "entries": new_entries,
                    "canonical_files": cumulative_files,
                    "tier2_required": True,
                    "tier2_reasons": tier2_reasons,
                },
            )
            return None
    except Exception as exc:
        return _format_deny(
            harness,
            REASON_GATE_ERROR,
            f"FAIL-CLOSED: unexpected plan_contract_gate error ({type(exc).__name__}: {exc}).",
        )


def _find_hook_policy_s0_binary(ws_root: Path | None = None) -> Path | None:
    """Locate the native ``hook_policy_s0`` binary, or return ``None`` for Python fallback."""
    env_raw = str(os.environ.get("FRACTALPUS_HOOK_POLICY_S0_BIN") or "").strip()
    if env_raw:
        if env_raw.lower() in {"0", "none", "disabled"}:
            return None
        cand = Path(env_raw)
        return cand if cand.is_file() else None

    exe_name = "hook_policy_s0.exe" if os.name == "nt" else "hook_policy_s0"
    roots: list[Path] = []
    if ws_root is not None:
        roots.append(ws_root)
    repo_root = Path(__file__).resolve().parents[2]
    if repo_root not in roots:
        roots.append(repo_root)

    rel_candidates = (
        Path("fractalpus-native") / "hook_policy_s0" / exe_name,
        Path("fractalpus-native") / "hook_policy_s0" / "target" / "release" / exe_name,
        Path("fractalpus-native") / "hook_policy_s0" / "target" / "debug" / exe_name,
        Path("fractalpus-native") / "hook_policy_s0" / "target" / exe_name,
    )
    for root in roots:
        for rel in rel_candidates:
            cand = root / rel
            if cand.is_file():
                return cand
    return None


def _evaluate_hook_policy_python(payload: Mapping[str, Any]) -> tuple[str, str, bool, bool, list[str]]:
    """Pure-Python parity evaluator for ``evaluate_hook_policy_s0``."""
    raw_targets = payload.get("target_paths")
    targets: list[str] = [str(t) for t in raw_targets if isinstance(t, str) and t.strip()] if isinstance(raw_targets, (list, tuple)) else []
    raw_globs = payload.get("owned_globs")
    owned_globs: list[str] = [str(g) for g in raw_globs if isinstance(g, str) and g.strip()] if isinstance(raw_globs, (list, tuple)) else []

    norm_targets: list[str] = []
    protected_hit = False
    protected_reason = ""
    architectural = False

    for raw_t in targets:
        norm = normalize_guard_path(raw_t, ws_root=None)
        if not norm:
            continue
        norm_targets.append(norm)
        prot = classify_protected_path(norm)
        if prot is not None and not protected_hit:
            protected_hit = True
            protected_reason = prot
        if _is_architectural_path(norm):
            architectural = True

    if protected_hit:
        return ("deny", protected_reason, True, architectural, [])

    if not payload.get("has_contract", True):
        return ("deny", REASON_CONTRACT_MISSING, False, architectural, [])
    if not payload.get("contract_valid", True):
        return ("deny", REASON_CONTRACT_INVALID, False, architectural, [])

    expiry_epoch = float(payload.get("expiry_epoch") or 0.0)
    now_epoch = float(payload.get("now_epoch") or 0.0)
    if expiry_epoch > 0.0 and now_epoch >= expiry_epoch:
        return ("deny", REASON_CONTRACT_EXPIRED, False, architectural, [])

    expected_work_id = str(payload.get("expected_work_id") or "").strip()
    work_id = str(payload.get("work_id") or "").strip()
    if expected_work_id and work_id != expected_work_id:
        return ("deny", REASON_CONTRACT_WORK_ID_MISMATCH, False, architectural, [])

    expected_repo = str(payload.get("expected_repo") or "").strip()
    repo = str(payload.get("repo") or "").strip()
    if expected_repo and repo.lower() != expected_repo.lower():
        return ("deny", REASON_CONTRACT_REPO_MISMATCH, False, architectural, [])

    current_base_sha = str(payload.get("current_base_sha") or "").strip()
    base_sha = str(payload.get("base_sha") or "").strip()
    if current_base_sha and base_sha and not _sha_matches(base_sha, current_base_sha):
        return ("deny", REASON_CONTRACT_BASE_SHA_DRIFT, False, architectural, [])

    if owned_globs:
        out_of_scope = [t for t in norm_targets if not matches_any_glob(t, owned_globs)]
        if out_of_scope:
            return ("deny", REASON_CONTRACT_SCOPE_VIOLATION, False, architectural, out_of_scope)

    return ("allow", "ok", False, architectural, [])


def evaluate_hook_policy_s0(
    payload: Mapping[str, Any],
    *,
    ws_root: Path | None = None,
) -> dict[str, Any]:
    """Evaluate a PlanContract/hook-policy payload via native ``hook_policy_s0`` or Python fallback."""
    t0 = time.perf_counter()
    bin_path = _find_hook_policy_s0_binary(ws_root=ws_root)
    if bin_path is not None:
        try:
            proc = subprocess.run(
                [str(bin_path), "plan-contract-eval"],
                input=json.dumps(dict(payload)),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                if isinstance(data, Mapping) and data.get("decision") in {"allow", "deny"}:
                    return {
                        "ok": True,
                        "engine": "blood_s0",
                        "decision": str(data["decision"]),
                        "reason": str(data.get("reason") or ("ok" if data["decision"] == "allow" else REASON_CONTRACT_SCOPE_VIOLATION)),
                        "protected_hit": bool(data.get("protected_hit", False)),
                        "architectural": bool(data.get("architectural", False)),
                        "out_of_scope": [str(x) for x in (data.get("out_of_scope") or []) if isinstance(x, str)],
                        "latency_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)),
                    }
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            pass

    decision, reason, protected_hit, architectural, out_of_scope = _evaluate_hook_policy_python(payload)
    return {
        "ok": True,
        "engine": "python_fallback",
        "decision": decision,
        "reason": reason,
        "protected_hit": protected_hit,
        "architectural": architectural,
        "out_of_scope": out_of_scope,
        "latency_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)),
    }


__all__ = [
    "ARCHITECTURAL_PATHS",
    "ARCHITECTURAL_PREFIXES",
    "DEFAULT_CONTRACTS_REL_DIR",
    "DEFAULT_SCOPE_LEDGERS_REL_DIR",
    "FAST_PATH_MAX_CUMULATIVE_FILES",
    "GRAVITY_WELL_LOG_REL_PATH",
    "REASON_CONTRACT_BASE_SHA_DRIFT",
    "REASON_CONTRACT_EXPIRED",
    "REASON_CONTRACT_INVALID",
    "REASON_CONTRACT_MISSING",
    "REASON_CONTRACT_REPO_MISMATCH",
    "REASON_CONTRACT_SCOPE_VIOLATION",
    "REASON_CONTRACT_WORK_ID_MISMATCH",
    "REASON_GATE_ERROR",
    "REASON_GRAVITY_WELL_LOG_PROTECTED",
    "REASON_PLAN_CONTRACT_PROTECTED",
    "REASON_SCOPE_LEDGER_CORRUPT",
    "REASON_SCOPE_LEDGER_PROTECTED",
    "REASON_SCOPE_LEDGER_SEQ_GAP",
    "SCHEMA_VERSION",
    "SCOPE_LEDGER_SCHEMA_VERSION",
    "classify_protected_path",
    "compute_contract_sha256",
    "compute_scope_digest",
    "evaluate_hook_policy_s0",
    "evaluate_pre_tool_use",
    "matches_any_glob",
    "normalize_guard_path",
    "normalize_repo_path",
    "parse_utc_iso8601",
    "requires_cross_family_redteam",
    "validate_plan_contract_dict",
    "verify_contract_file",
]
