"""Canonical PlanContractV1 schema, pure-stdlib seal/verifier, and scope accounting.

100% pure Python 3.10+ stdlib with ZERO ``fractalpus.*`` or third-party imports.
Designed to be loaded directly under ``python -I -S -B`` by hooks and bus gates
for deterministic fail-closed verification in <5ms with zero live LLM calls.
"""

from contextlib import contextmanager
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

SCHEMA_VERSION = "PlanContractV1"
DEFAULT_CONTRACTS_REL_DIR = ".ops/plan_contracts"
FAST_PATH_MAX_CUMULATIVE_FILES = 20

ARCHITECTURAL_PREFIXES: tuple[str, ...] = (
    ".github/workflows/",
    "hooks/",
    "bus/",
    "autopilot/",
    "fractalpus/bus/",
    "fractalpus/autopilot/",
    "fractalpus/hooks/",
    "fractalpus-native/hooks/",
)
ARCHITECTURAL_PATHS: frozenset[str] = frozenset(
    {
        "ci.yml",
        ".github/workflows/ci.yml",
    }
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
_SHA_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_WORK_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sanitize_work_id(work_id: str) -> str:
    cleaned = _SAFE_WORK_ID_RE.sub("_", str(work_id or "").strip()).strip("._-")
    if not cleaned:
        raise ValueError("work_id must contain at least one alphanumeric character")
    return cleaned


def normalize_repo_path(raw: str | Path) -> str:
    """Normalize a repo-relative path or glob, failing closed on traversal."""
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
    """Compute deterministic SHA-256 over canonical sorted owned_globs + work_id + base_sha."""
    canonical_globs = sorted({normalize_repo_path(g) for g in owned_globs})
    payload = {
        "base_sha": str(base_sha).strip().lower(),
        "owned_globs": canonical_globs,
        "work_id": str(work_id).strip(),
    }
    return _sha256_hex(_canonical_json(payload))


def compute_contract_sha256(contract_dict: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 over all contract fields excluding contract_sha256 itself."""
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
    """Parse a timezone-aware ISO-8601 timestamp and normalize to UTC."""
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


def _is_architectural_path(norm_path: str) -> bool:
    low = norm_path.lower()
    if low in ARCHITECTURAL_PATHS or low.endswith("/ci.yml"):
        return True
    return any(low.startswith(prefix) for prefix in ARCHITECTURAL_PREFIXES)


def _literal_prefix(norm_glob: str) -> str:
    """Return the normalized substring before the first wildcard character."""
    out: list[str] = []
    for ch in norm_glob:
        if ch in "*?[":
            break
        out.append(ch)
    return "".join(out)


def _glob_can_overlap_prefix(norm_glob: str, protected_prefix: str) -> bool:
    """Conservative overlap check between a glob pattern and a protected directory prefix."""
    low = norm_glob.lower()
    pref = protected_prefix.lower()
    if low.startswith(pref):
        return True
    lit = _literal_prefix(low)
    if not lit:
        # Leading wildcard (e.g. '**' or '*/bus/**') can match protected prefixes.
        return True
    if pref.startswith(lit):
        # Umbrella glob like 'fractalpus/**' whose literal prefix covers 'fractalpus/bus/'.
        return True
    return False


def _glob_covered_by(planned_glob: str, owned_globs: Sequence[str]) -> bool:
    """Conservative check that a planned glob is subsumed by at least one owned glob."""
    try:
        plan_norm = normalize_repo_path(planned_glob)
    except ValueError:
        return False
    has_wildcard = any(ch in plan_norm for ch in "*?[")
    if not has_wildcard:
        return matches_any_glob(plan_norm, owned_globs)
    plan_lit = _literal_prefix(plan_norm)
    for raw_owned in owned_globs:
        try:
            owned_norm = normalize_repo_path(raw_owned)
        except ValueError:
            continue
        if plan_norm == owned_norm:
            return True
        if owned_norm == "**" or (
            owned_norm.endswith("/**") and plan_norm.startswith(owned_norm[:-2])
        ):
            return True
        if owned_norm.endswith("/*") and "/" not in plan_norm[len(owned_norm) - 1 :] and (
            plan_lit.startswith(owned_norm[:-1]) and "**" not in plan_norm
        ):
            return True
    return False


def _module_key(norm_path: str) -> str:
    """Return canonical module identity for single-module fast-path enforcement."""
    parts = norm_path.split("/")
    if len(parts) >= 3 and parts[0] in {"fractalpus", "fractalpus-native"}:
        return f"{parts[0]}/{parts[1]}"
    if len(parts) >= 2:
        return parts[0]
    return "<root>"


def _is_security_rail_path(norm_path: str) -> bool:
    low = norm_path.lower()
    return any(keyword in low for keyword in SECURITY_KEYWORDS)


def requires_cross_family_redteam(owned_globs: Sequence[str]) -> bool:
    """Return True when hooks/, bus/, fractalpus-native/, or security rails are in scope.

    Conservatively returns True for umbrella/wildcard globs (e.g. ``fractalpus/**``)
    whose overlap with protected scopes cannot be excluded.
    """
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


def is_new_package_or_organ(rel_path: str, repo_root: str | Path | None = None) -> bool:
    """Detect paths introducing a new package/organ under fractalpus/ or fractalpus-native/."""
    try:
        norm = normalize_repo_path(rel_path)
    except ValueError:
        return True
    parts = norm.split("/")
    if len(parts) >= 3 and parts[0] in {"fractalpus", "fractalpus-native"}:
        pkg_dir = parts[1]
        if any(ch in pkg_dir for ch in "*?"):
            return False
        if repo_root is not None:
            candidate = Path(repo_root) / parts[0] / pkg_dir
            if not candidate.exists():
                return True
        elif parts[-1] in {"__init__.py", "Cargo.toml", "package.blood"} and len(parts) == 3:
            return True
    return False


def resolve_fast_path_max_files(
    repo_root: str | Path | None = None,
    *,
    default: int = FAST_PATH_MAX_CUMULATIVE_FILES,
) -> int:
    """Resolve ``topology.sniper_max_files`` from config + ``.ops`` overlay (pure stdlib)."""
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
    resolved = default
    for rel in ("fractalpus.config.json", ".ops/fractalpus.json"):
        cfg_path = root / rel
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, Mapping):
            continue
        topology = data.get("topology")
        if not isinstance(topology, Mapping):
            continue
        val = topology.get("sniper_max_files")
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            resolved = val
    return resolved


def requires_plan_contract(
    touched_paths: Sequence[str],
    planned_globs: Sequence[str] = (),
    *,
    is_multi_lane: bool = False,
    touches_architecture: bool = False,
    repo_root: str | Path | None = None,
    max_fast_path_files: int | None = None,
) -> bool:
    """Founder Branch 2 threshold determining whether a sealed PlanContractV1 is mandatory.

    Returns False (fast-path) only when cumulative files stay within the resolved
    ``topology.sniper_max_files`` threshold (via ``resolve_fast_path_max_files``)
    inside an existing single module with no new package/organ, not multi-lane,
    and not architectural.
    """
    if is_multi_lane or touches_architecture:
        return True

    threshold = (
        max_fast_path_files
        if max_fast_path_files is not None
        else resolve_fast_path_max_files(repo_root)
    )

    unique_paths: set[str] = set()
    modules: set[str] = set()
    for raw in touched_paths:
        try:
            norm = normalize_repo_path(raw)
        except ValueError:
            return True
        unique_paths.add(norm)
        modules.add(_module_key(norm))
        if _is_architectural_path(norm) or is_new_package_or_organ(norm, repo_root=repo_root):
            return True

    for raw in planned_globs:
        try:
            norm = normalize_repo_path(raw)
        except ValueError:
            return True
        if _is_architectural_path(norm) or is_new_package_or_organ(norm, repo_root=repo_root):
            return True
        modules.add(_module_key(norm))
        if not any(ch in norm for ch in "*?"):
            unique_paths.add(norm)

    if len(modules) > 1:
        return True
    return len(unique_paths) > threshold


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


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
    """Fail-closed structural & cryptographic validation of a PlanContractV1 mapping."""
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
        verdict = receipt.get("a2_skeptic_verdict")
        if verdict != "SEALED":
            errors.append("approval_receipt.a2_skeptic_not_sealed")
        sealed_utc = receipt.get("sealed_utc")
        try:
            parse_utc_iso8601(str(sealed_utc or ""))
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

    expiry = data.get("expiry")
    try:
        parse_utc_iso8601(str(expiry or ""))
    except ValueError:
        errors.append("invalid_expiry")

    return tuple(errors)


@dataclass(frozen=True)
class PlanContractV1:
    """Canonical immutable PlanContractV1 artifact."""

    work_id: str
    repo: str
    base_sha: str
    owned_globs: tuple[str, ...]
    scope_digest: str
    intent: str
    alternatives_rejected: tuple[str, ...]
    invariants: tuple[str, ...]
    verification: tuple[str, ...]
    consumer_wiring_proof: dict[str, Any]
    approval_receipt: dict[str, Any]
    expiry: str
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "work_id": self.work_id,
            "repo": self.repo,
            "base_sha": self.base_sha,
            "owned_globs": list(self.owned_globs),
            "scope_digest": self.scope_digest,
            "intent": self.intent,
            "alternatives_rejected": list(self.alternatives_rejected),
            "invariants": list(self.invariants),
            "verification": list(self.verification),
            "consumer_wiring_proof": dict(self.consumer_wiring_proof),
            "approval_receipt": dict(self.approval_receipt),
            "expiry": self.expiry,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=True) + "\n"

    def save_atomic(self, path: str | Path) -> Path:
        target = Path(path)
        _atomic_write_json(target, self.to_dict())
        return target

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PlanContractV1":
        errors = validate_plan_contract_dict(data)
        if errors:
            raise ValueError(f"Invalid PlanContractV1: {', '.join(errors)}")
        return cls(
            schema_version=str(data["schema_version"]),
            work_id=str(data["work_id"]).strip(),
            repo=str(data["repo"]).strip(),
            base_sha=str(data["base_sha"]).strip().lower(),
            owned_globs=tuple(sorted({normalize_repo_path(g) for g in data["owned_globs"]})),
            scope_digest=str(data["scope_digest"]).strip().lower(),
            intent=str(data["intent"]).strip(),
            alternatives_rejected=tuple(str(x).strip() for x in data["alternatives_rejected"]),
            invariants=tuple(str(x).strip() for x in data["invariants"]),
            verification=tuple(str(x).strip() for x in data["verification"]),
            consumer_wiring_proof={
                "producer_paths": [str(x).strip() for x in data["consumer_wiring_proof"]["producer_paths"]],
                "runtime_callers": [str(x).strip() for x in data["consumer_wiring_proof"]["runtime_callers"]],
                "autonomic_trigger": str(data["consumer_wiring_proof"]["autonomic_trigger"]).strip(),
            },
            approval_receipt=dict(data["approval_receipt"]),
            expiry=str(data["expiry"]).strip(),
        )

    @classmethod
    def load(cls, path: str | Path) -> "PlanContractV1":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("PlanContractV1 JSON root must be an object")
        return cls.from_dict(raw)


def seal_plan_contract(
    *,
    work_id: str,
    repo: str,
    base_sha: str,
    owned_globs: Sequence[str],
    intent: str,
    alternatives_rejected: Sequence[str],
    invariants: Sequence[str],
    verification: Sequence[str],
    consumer_wiring_proof: Mapping[str, Any],
    council_seats: Sequence[str],
    independent_verifier: str,
    a2_skeptic_verdict: str,
    expiry: str,
    cross_family_sha256: str | None = None,
    sealed_utc: str | None = None,
) -> PlanContractV1:
    """Build, cryptographically seal, and fail-closed validate a PlanContractV1."""
    norm_work_id = str(work_id).strip()
    norm_repo = str(repo).strip()
    norm_sha = str(base_sha).strip().lower()
    norm_globs = sorted({normalize_repo_path(g) for g in owned_globs})
    scope_digest = compute_scope_digest(norm_globs, norm_work_id, norm_sha)
    sealed_ts = (
        sealed_utc.strip()
        if isinstance(sealed_utc, str) and sealed_utc.strip()
        else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )

    draft: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "work_id": norm_work_id,
        "repo": norm_repo,
        "base_sha": norm_sha,
        "owned_globs": norm_globs,
        "scope_digest": scope_digest,
        "intent": str(intent).strip(),
        "alternatives_rejected": [str(x).strip() for x in alternatives_rejected],
        "invariants": [str(x).strip() for x in invariants],
        "verification": [str(x).strip() for x in verification],
        "consumer_wiring_proof": {
            "producer_paths": [str(x).strip() for x in consumer_wiring_proof.get("producer_paths", ())],
            "runtime_callers": [str(x).strip() for x in consumer_wiring_proof.get("runtime_callers", ())],
            "autonomic_trigger": str(consumer_wiring_proof.get("autonomic_trigger", "")).strip(),
        },
        "approval_receipt": {
            "council_seats": [str(s).strip() for s in council_seats],
            "independent_verifier": str(independent_verifier).strip(),
            "a2_skeptic_verdict": str(a2_skeptic_verdict).strip().upper(),
            "cross_family_sha256": (
                str(cross_family_sha256).strip().lower()
                if cross_family_sha256 is not None
                else None
            ),
            "sealed_utc": sealed_ts,
        },
        "expiry": str(expiry).strip(),
    }
    draft["approval_receipt"]["contract_sha256"] = compute_contract_sha256(draft)
    return PlanContractV1.from_dict(draft)


@dataclass(frozen=True)
class ContractVerificationResult:
    """Deterministic result from verify_plan_contract."""

    ok: bool
    reason: str
    missing_requirements: tuple[str, ...] = ()
    contract_sha256: str | None = None
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "missing_requirements": list(self.missing_requirements),
            "contract_sha256": self.contract_sha256,
            "latency_ms": round(self.latency_ms, 3),
        }


def _normalize_repo_id(repo: str) -> str:
    text = str(repo or "").strip().replace("\\", "/").rstrip("/")
    return text.lower()


def verify_plan_contract(
    contract_path: str | Path,
    repo: str | None = None,
    current_base_sha: str | None = None,
    target_paths: Sequence[str] = (),
    now_utc: datetime | str | None = None,
    *,
    expected_work_id: str | None = None,
    planned_globs: Sequence[str] = (),
) -> ContractVerificationResult:
    """Fail-closed pure-stdlib PlanContractV1 verifier (<5ms target, zero LLM calls)."""
    t0 = time.perf_counter()

    def _done(
        ok: bool,
        reason: str,
        missing: Sequence[str] = (),
        sha: str | None = None,
    ) -> ContractVerificationResult:
        return ContractVerificationResult(
            ok=ok,
            reason=reason,
            missing_requirements=tuple(missing),
            contract_sha256=sha,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )

    path = Path(contract_path)
    if not path.is_file():
        return _done(False, "contract_missing", (f"contract_not_found:{path}",))

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return _done(False, "contract_unreadable", (f"json_error:{exc}",))

    if not isinstance(raw, Mapping):
        return _done(False, "contract_invalid", ("contract_not_mapping",))

    validation_errors = list(validate_plan_contract_dict(raw))
    if validation_errors:
        return _done(False, "contract_invalid", validation_errors)

    receipt = raw["approval_receipt"]
    sha = str(receipt["contract_sha256"]).strip().lower()

    try:
        now_dt = _normalize_now_utc(now_utc)
        expiry_dt = parse_utc_iso8601(str(raw["expiry"]))
    except ValueError as exc:
        return _done(False, "invalid_timestamp", (str(exc),), sha=sha)

    if now_dt >= expiry_dt:
        return _done(False, "contract_expired", ("expiry_elapsed",), sha=sha)

    if expected_work_id is not None and str(raw["work_id"]).strip() != str(expected_work_id).strip():
        return _done(
            False,
            "work_id_mismatch",
            (f"expected_work_id:{expected_work_id}",),
            sha=sha,
        )

    if repo is not None and _normalize_repo_id(repo) != _normalize_repo_id(str(raw["repo"])):
        return _done(False, "repo_mismatch", (f"expected_repo:{raw['repo']}",), sha=sha)

    if current_base_sha is not None and not _sha_matches(str(raw["base_sha"]), current_base_sha):
        return _done(False, "base_sha_mismatch", (f"expected_base_sha:{raw['base_sha']}",), sha=sha)

    owned_globs = [str(g) for g in raw["owned_globs"]]
    out_of_scope: list[str] = []
    for target in target_paths:
        if not matches_any_glob(target, owned_globs):
            out_of_scope.append(f"out_of_scope:{target}")
    for pglob in planned_globs:
        if not _glob_covered_by(pglob, owned_globs):
            out_of_scope.append(f"planned_out_of_scope:{pglob}")
    if out_of_scope:
        return _done(False, "scope_violation", out_of_scope, sha=sha)

    return _done(True, "ok", (), sha=sha)


@dataclass(frozen=True)
class ScopeTouchResult:
    """Result from cumulative scope accounting & optional contract gate check."""

    ok: bool
    work_id: str
    cumulative_paths: tuple[str, ...]
    cumulative_count: int
    requires_contract: bool
    reason: str
    state_path: str
    missing_requirements: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "work_id": self.work_id,
            "cumulative_paths": list(self.cumulative_paths),
            "cumulative_count": self.cumulative_count,
            "requires_contract": self.requires_contract,
            "reason": self.reason,
            "state_path": self.state_path,
            "missing_requirements": list(self.missing_requirements),
        }


def default_contract_path(repo_root: str | Path, work_id: str) -> Path:
    safe_id = _sanitize_work_id(work_id)
    return Path(repo_root) / DEFAULT_CONTRACTS_REL_DIR / f"contract_{safe_id}.json"


def default_scope_state_path(repo_root: str | Path, work_id: str) -> Path:
    safe_id = _sanitize_work_id(work_id)
    return Path(repo_root) / DEFAULT_CONTRACTS_REL_DIR / f"scope_{safe_id}.json"


@contextmanager
def _interprocess_file_lock(lock_path: Path) -> Iterator[None]:
    """Cross-platform pure-stdlib exclusive file lock (msvcrt on Windows, fcntl on POSIX)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    try:
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    break
                except OSError:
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


def record_and_check_scope_touch(
    repo_root: str | Path,
    work_id: str,
    touched_paths: Sequence[str],
    *,
    planned_globs: Sequence[str] = (),
    is_multi_lane: bool = False,
    touches_architecture: bool = False,
    contract_path: str | Path | None = None,
    repo: str | None = None,
    current_base_sha: str | None = None,
    now_utc: datetime | str | None = None,
    max_fast_path_files: int | None = None,
) -> ScopeTouchResult:
    """Atomically record cumulative touched paths under lock and enforce PlanContractV1."""
    root = Path(repo_root)
    safe_id = _sanitize_work_id(work_id)
    state_path = default_scope_state_path(root, safe_id)
    lock_path = state_path.with_suffix(".lock")

    with _interprocess_file_lock(lock_path):
        existing_paths: set[str] = set()
        if state_path.is_file():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                return ScopeTouchResult(
                    ok=False,
                    work_id=work_id,
                    cumulative_paths=(),
                    cumulative_count=0,
                    requires_contract=True,
                    reason="scope_state_corrupt",
                    state_path=str(state_path),
                    missing_requirements=(f"corrupt_scope_state:{exc}",),
                )
            if not isinstance(loaded, Mapping) or not isinstance(loaded.get("touched_paths"), list):
                return ScopeTouchResult(
                    ok=False,
                    work_id=work_id,
                    cumulative_paths=(),
                    cumulative_count=0,
                    requires_contract=True,
                    reason="scope_state_invalid",
                    state_path=str(state_path),
                    missing_requirements=("invalid_scope_state_schema",),
                )
            for item in loaded["touched_paths"]:
                if isinstance(item, str) and item.strip():
                    existing_paths.add(normalize_repo_path(item))

        for raw in touched_paths:
            existing_paths.add(normalize_repo_path(raw))

        cumulative = tuple(sorted(existing_paths))
        _atomic_write_json(
            state_path,
            {
                "schema_version": "PlanScopeStateV1",
                "work_id": work_id,
                "touched_paths": list(cumulative),
                "cumulative_count": len(cumulative),
                "updated_utc": _normalize_now_utc(now_utc).isoformat().replace("+00:00", "Z"),
            },
        )

        needs_contract = requires_plan_contract(
            cumulative,
            planned_globs,
            is_multi_lane=is_multi_lane,
            touches_architecture=touches_architecture,
            repo_root=root,
            max_fast_path_files=max_fast_path_files,
        )
        if not needs_contract:
            return ScopeTouchResult(
                ok=True,
                work_id=work_id,
                cumulative_paths=cumulative,
                cumulative_count=len(cumulative),
                requires_contract=False,
                reason="fast_path_within_threshold",
                state_path=str(state_path),
            )

        target_contract = Path(contract_path) if contract_path is not None else default_contract_path(root, safe_id)
        verification = verify_plan_contract(
            target_contract,
            repo=repo,
            current_base_sha=current_base_sha,
            target_paths=cumulative,
            now_utc=now_utc,
            expected_work_id=work_id,
            planned_globs=planned_globs,
        )
        return ScopeTouchResult(
            ok=verification.ok,
            work_id=work_id,
            cumulative_paths=cumulative,
            cumulative_count=len(cumulative),
            requires_contract=True,
            reason=verification.reason,
            state_path=str(state_path),
            missing_requirements=verification.missing_requirements,
        )


__all__ = [
    "ARCHITECTURAL_PATHS",
    "ARCHITECTURAL_PREFIXES",
    "CORE_REDTEAM_PREFIXES",
    "ContractVerificationResult",
    "DEFAULT_CONTRACTS_REL_DIR",
    "FAST_PATH_MAX_CUMULATIVE_FILES",
    "PlanContractV1",
    "REQUIRED_CONTRACT_FIELDS",
    "SCHEMA_VERSION",
    "ScopeTouchResult",
    "compute_contract_sha256",
    "compute_scope_digest",
    "default_contract_path",
    "default_scope_state_path",
    "is_new_package_or_organ",
    "matches_any_glob",
    "normalize_repo_path",
    "parse_utc_iso8601",
    "record_and_check_scope_touch",
    "requires_cross_family_redteam",
    "requires_plan_contract",
    "resolve_fast_path_max_files",
    "seal_plan_contract",
    "validate_plan_contract_dict",
    "verify_plan_contract",
]
