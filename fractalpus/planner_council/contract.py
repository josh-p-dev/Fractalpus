"""Canonical PlanContractV1 schema, pure-stdlib seal/verifier, and scope accounting.

100% pure Python 3.10+ stdlib with ZERO ``fractalpus.*`` or third-party imports.
Designed to be loaded directly under ``python -I -S -B`` by hooks and bus gates
for deterministic fail-closed verification in <5ms with zero live LLM calls.
"""

import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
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
    # Umbrella glob like 'fractalpus/**' whose literal prefix covers 'fractalpus/bus/'.
    return pref.startswith(lit)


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


def requires_plan_contract(
    touched_paths: Sequence[str],
    planned_globs: Sequence[str] = (),
    *,
    is_multi_lane: bool = False,
    touches_architecture: bool = False,
    repo_root: str | Path | None = None,
    max_fast_path_files: int | None = None,
) -> bool:
    """Coupling and blast-radius gate determining whether a sealed PlanContractV1 is mandatory.

    Returns False (fast-path) only when changes stay within an existing single
    module with no new package/organ, not multi-lane, and not architectural.
    Never gates solely on an arbitrary file-count cutoff (``max_fast_path_files``
    is retained as a backwards-compatible ignored keyword).
    """
    _ = max_fast_path_files
    if is_multi_lane or touches_architecture:
        return True

    modules: set[str] = set()
    for raw in touched_paths:
        try:
            norm = normalize_repo_path(raw)
        except ValueError:
            return True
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

    return len(modules) > 1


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
    prior_art_citations: tuple[str, ...] = ()
    graveyard_citations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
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
        if self.prior_art_citations:
            payload["prior_art_citations"] = list(self.prior_art_citations)
        if self.graveyard_citations:
            payload["graveyard_citations"] = list(self.graveyard_citations)
        return payload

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
        raw_prior_art = data.get("prior_art_citations")
        prior_art = (
            tuple(str(x).strip() for x in raw_prior_art if str(x).strip())
            if isinstance(raw_prior_art, (list, tuple))
            else ()
        )
        raw_graveyard = data.get("graveyard_citations")
        graveyard = (
            tuple(str(x).strip() for x in raw_graveyard if str(x).strip())
            if isinstance(raw_graveyard, (list, tuple))
            else ()
        )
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
            prior_art_citations=prior_art,
            graveyard_citations=graveyard,
        )

    @classmethod
    def load(cls, path: str | Path) -> "PlanContractV1":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("PlanContractV1 JSON root must be an object")  # noqa: TRY004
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
    prior_art_citations: Sequence[str] = (),
    graveyard_citations: Sequence[str] = (),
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
    cleaned_prior_art = [str(x).strip() for x in prior_art_citations if str(x).strip()]
    if cleaned_prior_art:
        draft["prior_art_citations"] = cleaned_prior_art
    cleaned_graveyard = [str(x).strip() for x in graveyard_citations if str(x).strip()]
    if cleaned_graveyard:
        draft["graveyard_citations"] = cleaned_graveyard
    draft["approval_receipt"]["contract_sha256"] = compute_contract_sha256(draft)
    return PlanContractV1.from_dict(draft)


def validate_plan_seal_native(
    *,
    work_id: str,
    expected_hash: str,
    computed_hash: str,
    council_seats: Sequence[str],
    independent_verifier: str,
    a2_skeptic_verdict: str,
    required_quorum: int = 1,
    force_reject: bool = False,
) -> dict[str, Any]:
    """Validate plan-council seal hash and quorum via `plan_seal_s0` native bridge."""
    from fractalpus.planner_council.native_plan_seal_bridge import evaluate_plan_seal

    unique_seats = {str(s).strip().lower() for s in council_seats if str(s).strip()}
    return evaluate_plan_seal(
        {
            "work_id": str(work_id).strip(),
            "expected_hash": str(expected_hash).strip().lower(),
            "computed_hash": str(computed_hash).strip().lower(),
            "council_seat_count": len(unique_seats),
            "required_quorum": int(required_quorum),
            "has_independent_verifier": bool(str(independent_verifier).strip()),
            "skeptic_verdict": str(a2_skeptic_verdict).strip().upper(),
            "force_reject": bool(force_reject),
        }
    )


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


def _resolve_lock_timeout_seconds(timeout_seconds: float | None = None) -> float:
    """Resolve lock timeout from caller arg, env var, or safe default (seconds)."""
    if timeout_seconds is not None:
        val = float(timeout_seconds)
        if val <= 0:
            raise ValueError(f"lock_timeout_seconds must be positive, got {timeout_seconds!r}")
        return val
    env_raw = os.environ.get("FRACTALPUS_PLAN_COUNCIL_LOCK_TIMEOUT_SECONDS", "").strip()
    if env_raw:
        try:
            val = float(env_raw)
        except ValueError as exc:
            raise ValueError(
                f"FRACTALPUS_PLAN_COUNCIL_LOCK_TIMEOUT_SECONDS must be a positive float, got {env_raw!r}"
            ) from exc
        if val <= 0:
            raise ValueError(
                f"FRACTALPUS_PLAN_COUNCIL_LOCK_TIMEOUT_SECONDS must be a positive float, got {env_raw!r}"
            )
        return val
    return 30.0


@contextmanager
def _interprocess_file_lock(
    lock_path: Path,
    *,
    timeout_seconds: float | None = None,
) -> Iterator[None]:
    """Cross-platform pure-stdlib exclusive file lock with bounded timeout (msvcrt/fcntl)."""
    eff_timeout = _resolve_lock_timeout_seconds(timeout_seconds)
    deadline = time.monotonic() + eff_timeout
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    try:
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"interprocess_file_lock_timeout:{lock_path}:timeout_seconds={eff_timeout}"
                        ) from exc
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

            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"interprocess_file_lock_timeout:{lock_path}:timeout_seconds={eff_timeout}"
                        ) from exc
                    time.sleep(0.01)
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
    lock_timeout_seconds: float | None = None,
) -> ScopeTouchResult:
    """Atomically record cumulative touched paths under lock and enforce PlanContractV1."""
    root = Path(repo_root)
    safe_id = _sanitize_work_id(work_id)
    state_path = default_scope_state_path(root, safe_id)
    lock_path = state_path.with_suffix(".lock")

    with _interprocess_file_lock(lock_path, timeout_seconds=lock_timeout_seconds):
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


_PLACEHOLDER_CITATIONS: frozenset[str] = frozenset(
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
        "...",
    }
)
_ANGLE_PLACEHOLDER_RE = re.compile(r"^<[^<>]+>$")


def _has_wildcard(pattern: str) -> bool:
    return any(ch in pattern for ch in "*?[")


def _literal_suffix(segment: str) -> str:
    out: list[str] = []
    for ch in reversed(segment):
        if ch in "*?[]":
            break
        out.append(ch)
    return "".join(reversed(out))


def _segments_can_overlap(seg_a: str, seg_b: str) -> bool:
    if seg_a == seg_b:
        return True
    wild_a = _has_wildcard(seg_a)
    wild_b = _has_wildcard(seg_b)
    if not wild_a and not wild_b:
        return False
    if not wild_a and wild_b:
        return bool(_glob_to_regex(seg_b).match(seg_a))
    if wild_a and not wild_b:
        return bool(_glob_to_regex(seg_a).match(seg_b))
    pref_a = _literal_prefix(seg_a)
    pref_b = _literal_prefix(seg_b)
    if pref_a and pref_b and not (pref_a.startswith(pref_b) or pref_b.startswith(pref_a)):
        return False
    suf_a = _literal_suffix(seg_a)
    suf_b = _literal_suffix(seg_b)
    return not (suf_a and suf_b and not (suf_a.endswith(suf_b) or suf_b.endswith(suf_a)))


@dataclass(frozen=True)
class OwnershipConflict:
    """Pairwise file-ownership overlap conflict between two lanes."""

    lane_a: str
    lane_b: str
    pattern_a: str
    pattern_b: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane_a": self.lane_a,
            "lane_b": self.lane_b,
            "pattern_a": self.pattern_a,
            "pattern_b": self.pattern_b,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DisjointOwnershipProof:
    """Deterministic proof that lane glob sets are pairwise disjoint."""

    ok: bool
    conflicts: tuple[OwnershipConflict, ...]
    lane_count: int
    normalized_lanes: dict[str, tuple[str, ...]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "conflicts": [c.to_dict() for c in self.conflicts],
            "lane_count": self.lane_count,
            "normalized_lanes": {k: list(v) for k, v in self.normalized_lanes.items()},
        }


def _is_dir_prefix_pattern(raw: str | Path) -> bool:
    """Return True if raw explicitly designates a directory prefix via trailing slash."""
    text = str(raw if raw is not None else "").strip().replace("\\", "/")
    return text.endswith("/")


def globs_can_overlap(glob_a: str, glob_b: str) -> tuple[bool, str]:
    """Conservative overlap check between two repo-relative paths, directory prefixes, or globs."""
    dir_a = _is_dir_prefix_pattern(glob_a)
    dir_b = _is_dir_prefix_pattern(glob_b)
    norm_a = normalize_repo_path(glob_a)
    norm_b = normalize_repo_path(glob_b)
    if norm_a == norm_b:
        return (True, "exact_match")

    if dir_a or dir_b:
        pref_a = f"{norm_a}/"
        pref_b = f"{norm_b}/"
        if dir_a and (norm_b.startswith(pref_a) or pref_b.startswith(pref_a)):
            return (True, "directory_prefix_overlap")
        if dir_b and (norm_a.startswith(pref_b) or pref_a.startswith(pref_b)):
            return (True, "directory_prefix_overlap")
        if dir_a:
            norm_a = f"{norm_a}/**"
        if dir_b:
            norm_b = f"{norm_b}/**"

    wild_a = _has_wildcard(norm_a)
    wild_b = _has_wildcard(norm_b)
    if not wild_a and not wild_b:
        return (False, "disjoint")
    if not wild_a and wild_b:
        return (True, "glob_matches_literal") if matches_any_glob(norm_a, [norm_b]) else (False, "disjoint")
    if wild_a and not wild_b:
        return (True, "glob_matches_literal") if matches_any_glob(norm_b, [norm_a]) else (False, "disjoint")

    if norm_a == "**" or norm_b == "**":
        return (True, "wildcard_overlap")
    if norm_a.endswith("/**") and norm_b.startswith(norm_a[:-2]):
        return (True, "prefix_subsumption")
    if norm_b.endswith("/**") and norm_a.startswith(norm_b[:-2]):
        return (True, "prefix_subsumption")

    parts_a = norm_a.split("/")
    parts_b = norm_b.split("/")
    has_dd_a = any("**" in part for part in parts_a)
    has_dd_b = any("**" in part for part in parts_b)

    if not has_dd_a and not has_dd_b:
        if len(parts_a) != len(parts_b):
            return (False, "disjoint")
        for seg_a, seg_b in zip(parts_a, parts_b):
            if not _segments_can_overlap(seg_a, seg_b):
                return (False, "disjoint")
        return (True, "wildcard_overlap")

    first_dd_a = next((i for i, p in enumerate(parts_a) if "**" in p), len(parts_a))
    first_dd_b = next((i for i, p in enumerate(parts_b) if "**" in p), len(parts_b))
    for seg_a, seg_b in zip(parts_a[:first_dd_a], parts_b[:first_dd_b]):
        if not _segments_can_overlap(seg_a, seg_b):
            return (False, "disjoint")

    last_dd_a = len(parts_a) - 1 - next(
        (i for i, p in enumerate(reversed(parts_a)) if "**" in p),
        len(parts_a),
    )
    last_dd_b = len(parts_b) - 1 - next(
        (i for i, p in enumerate(reversed(parts_b)) if "**" in p),
        len(parts_b),
    )
    tail_a = parts_a[last_dd_a + 1 :] if has_dd_a else parts_a
    tail_b = parts_b[last_dd_b + 1 :] if has_dd_b else parts_b
    for seg_a, seg_b in zip(reversed(tail_a), reversed(tail_b)):
        if not _segments_can_overlap(seg_a, seg_b):
            return (False, "disjoint")

    return (True, "wildcard_overlap")


def prove_disjoint_ownership(lane_globs: Mapping[str, Sequence[str]]) -> DisjointOwnershipProof:
    """Prove that all lanes own pairwise disjoint path/directory/glob sets."""
    sorted_lanes = sorted(str(lane).strip() for lane in lane_globs)
    normalized_lanes: dict[str, tuple[str, ...]] = {}
    check_lanes: dict[str, tuple[str, ...]] = {}
    for raw_lane in sorted(lane_globs, key=lambda item: str(item).strip()):
        lane_key = str(raw_lane).strip()
        globs = lane_globs[raw_lane]
        norm_set: set[str] = set()
        check_set: set[str] = set()
        for g in globs:
            norm = normalize_repo_path(g)
            norm_set.add(norm)
            check_set.add(f"{norm}/" if _is_dir_prefix_pattern(g) else norm)
        normalized_lanes[lane_key] = tuple(sorted(norm_set))
        check_lanes[lane_key] = tuple(sorted(check_set))

    conflicts: list[OwnershipConflict] = []
    lane_names = list(normalized_lanes.keys())
    for idx_a in range(len(lane_names)):
        lane_a = lane_names[idx_a]
        pats_a = check_lanes[lane_a]
        for idx_b in range(idx_a + 1, len(lane_names)):
            lane_b = lane_names[idx_b]
            pats_b = check_lanes[lane_b]
            for pat_a in pats_a:
                for pat_b in pats_b:
                    overlaps, reason = globs_can_overlap(pat_a, pat_b)
                    if overlaps:
                        conflicts.append(
                            OwnershipConflict(
                                lane_a=lane_a,
                                lane_b=lane_b,
                                pattern_a=pat_a,
                                pattern_b=pat_b,
                                reason=reason,
                            )
                        )

    _ = sorted_lanes
    return DisjointOwnershipProof(
        ok=len(conflicts) == 0,
        conflicts=tuple(conflicts),
        lane_count=len(normalized_lanes),
        normalized_lanes=normalized_lanes,
    )


def _is_placeholder_citation(value: Any) -> bool:
    if not isinstance(value, str):
        return True
    cleaned = value.strip()
    if not cleaned:
        return True
    low = cleaned.lower()
    if low in _PLACEHOLDER_CITATIONS:
        return True
    return bool(_ANGLE_PLACEHOLDER_RE.match(cleaned))


def validate_recall_citations(
    prior_art_citations: Sequence[str] | None,
    graveyard_citations: Sequence[str] | None,
    *,
    require_citations: bool = True,
) -> tuple[str, ...]:
    """Validate prior-art and graveyard recall citations, rejecting placeholders."""
    errors: list[str] = []

    def _check(field_name: str, items: Sequence[str] | None) -> None:
        if items is None or len(items) == 0:
            if require_citations:
                errors.append(f"missing_{field_name}")
            return
        for idx, item in enumerate(items):
            if _is_placeholder_citation(item):
                errors.append(f"placeholder_{field_name}[{idx}]")

    _check("prior_art_citations", prior_art_citations)
    _check("graveyard_citations", graveyard_citations)
    return tuple(errors)


@dataclass(frozen=True)
class DualCheckArbitrationVerdict:
    """Deterministic verdict from Dual-Check Skeptic arbitration."""

    verdict: str
    ok: bool
    a1_status: str
    a2_verdict: str
    cross_family_verdict: str | None
    ownership_proof: DisjointOwnershipProof | None
    prior_art_citations: tuple[str, ...]
    graveyard_citations: tuple[str, ...]
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "ok": self.ok,
            "a1_status": self.a1_status,
            "a2_verdict": self.a2_verdict,
            "cross_family_verdict": self.cross_family_verdict,
            "ownership_proof": (
                self.ownership_proof.to_dict() if self.ownership_proof is not None else None
            ),
            "prior_art_citations": list(self.prior_art_citations),
            "graveyard_citations": list(self.graveyard_citations),
            "reasons": list(self.reasons),
        }


def arbitrate_dual_check(
    *,
    a1_proposal: Mapping[str, Any] | None,
    a2_critique: Mapping[str, Any] | None,
    cross_family_report: Mapping[str, Any] | None = None,
    requires_cross_family: bool = False,
    lane_globs: Mapping[str, Sequence[str]] | None = None,
    prior_art_citations: Sequence[str] | None = None,
    graveyard_citations: Sequence[str] | None = None,
    require_citations: bool = False,
) -> DualCheckArbitrationVerdict:
    """Fail-closed Dual-Check Skeptic arbitration over A1, A2, cross-family, ownership, and citations."""
    reasons: list[str] = []

    if not isinstance(a1_proposal, Mapping):
        a1_status = "MISSING"
        reasons.append("missing_a1_proposal")
    else:
        raw_status = str(a1_proposal.get("status", "PROPOSED") or "PROPOSED").strip().upper()
        a1_status = raw_status
        if a1_status in {"REJECTED", "FAILED", "ERROR", "BLOCKED"}:
            reasons.append(f"a1_not_ready:{a1_status}")

    if not isinstance(a2_critique, Mapping):
        a2_verdict = "MISSING"
        reasons.append("missing_a2_critique")
    else:
        a2_verdict = str(a2_critique.get("verdict", "") or "").strip().upper() or "MISSING"
        if a2_verdict not in {"SEALED", "APPROVE", "APPROVED", "PASS", "PASSED"}:
            reasons.append(f"a2_verdict_not_sealed:{a2_verdict}")
        blocking = a2_critique.get("blocking_issues")
        if isinstance(blocking, (list, tuple)) and any(str(x).strip() for x in blocking):
            reasons.append("a2_blocking_issues")

    cf_verdict: str | None = None
    if cross_family_report is not None:
        if not isinstance(cross_family_report, Mapping):
            cf_verdict = "INVALID"
            reasons.append("invalid_cross_family_report")
        else:
            cf_verdict = (
                str(cross_family_report.get("verdict", "") or "").strip().upper() or "MISSING"
            )
            if cf_verdict not in {"SEALED", "APPROVE", "APPROVED", "PASS", "PASSED", "OK"}:
                reasons.append(f"cross_family_not_approved:{cf_verdict}")
    elif requires_cross_family:
        cf_verdict = "MISSING"
        reasons.append("missing_cross_family_report")

    ownership_proof: DisjointOwnershipProof | None = None
    if lane_globs is not None:
        ownership_proof = prove_disjoint_ownership(lane_globs)
        if not ownership_proof.ok:
            reasons.append("ownership_conflict")

    eff_prior_art = prior_art_citations
    if eff_prior_art is None and isinstance(a1_proposal, Mapping):
        raw_pa = a1_proposal.get("prior_art_citations")
        if isinstance(raw_pa, (list, tuple)):
            eff_prior_art = [str(x) for x in raw_pa]

    eff_graveyard = graveyard_citations
    if eff_graveyard is None and isinstance(a1_proposal, Mapping):
        raw_gy = a1_proposal.get("graveyard_citations")
        if isinstance(raw_gy, (list, tuple)):
            eff_graveyard = [str(x) for x in raw_gy]

    citation_errors = validate_recall_citations(
        eff_prior_art,
        eff_graveyard,
        require_citations=require_citations,
    )
    reasons.extend(citation_errors)

    norm_prior_art = tuple(
        str(x).strip() for x in (eff_prior_art or ()) if isinstance(x, str) and x.strip()
    )
    norm_graveyard = tuple(
        str(x).strip() for x in (eff_graveyard or ()) if isinstance(x, str) and x.strip()
    )

    ok = len(reasons) == 0
    verdict = "SEALED" if ok else "REJECTED"
    return DualCheckArbitrationVerdict(
        verdict=verdict,
        ok=ok,
        a1_status=a1_status,
        a2_verdict=a2_verdict,
        cross_family_verdict=cf_verdict,
        ownership_proof=ownership_proof,
        prior_art_citations=norm_prior_art,
        graveyard_citations=norm_graveyard,
        reasons=tuple(reasons),
    )


def render_frozen_plan_md(
    contract: PlanContractV1,
    *,
    ownership_proof: DisjointOwnershipProof | None = None,
    arbitration: DualCheckArbitrationVerdict | None = None,
    prior_art_citations: Sequence[str] | None = None,
    graveyard_citations: Sequence[str] | None = None,
) -> str:
    """Render a deterministic frozen plan.md from a sealed PlanContractV1."""
    contract_sha = str(contract.approval_receipt.get("contract_sha256", "")).strip()
    eff_prior_art = (
        tuple(str(x).strip() for x in prior_art_citations if str(x).strip())
        if prior_art_citations is not None
        else contract.prior_art_citations
    )
    eff_graveyard = (
        tuple(str(x).strip() for x in graveyard_citations if str(x).strip())
        if graveyard_citations is not None
        else contract.graveyard_citations
    )

    lines: list[str] = [
        f"# Frozen Plan: {contract.work_id}",
        "",
        f"- **work_id**: `{contract.work_id}`",
        f"- **repo**: `{contract.repo}`",
        f"- **base_sha**: `{contract.base_sha}`",
        f"- **scope_digest**: `{contract.scope_digest}`",
        f"- **contract_sha256**: `{contract_sha}`",
        f"- **expiry**: `{contract.expiry}`",
        "",
        "## Intent",
        "",
        contract.intent,
        "",
        "## Disjoint File-Ownership Proof",
        "",
    ]
    if ownership_proof is not None:
        lines.append(
            f"- **status**: `{'OK' if ownership_proof.ok else 'CONFLICT'}` "
            f"(lanes={ownership_proof.lane_count}, conflicts={len(ownership_proof.conflicts)})"
        )
        for lane_name, globs in ownership_proof.normalized_lanes.items():
            lines.append(f"- **{lane_name}**: {', '.join(f'`{g}`' for g in globs)}")
        for conflict in ownership_proof.conflicts:
            lines.append(
                f"- **conflict**: `{conflict.lane_a}` (`{conflict.pattern_a}`) vs "
                f"`{conflict.lane_b}` (`{conflict.pattern_b}`) [{conflict.reason}]"
            )
    else:
        lines.append("- **status**: `SINGLE_CONTRACT_SCOPE`")
        for g in contract.owned_globs:
            lines.append(f"- `{g}`")

    lines.extend(["", "## Prior-Art & Graveyard Recall Citations", ""])
    lines.append("### Prior Art")
    if eff_prior_art:
        for item in eff_prior_art:
            lines.append(f"- {item}")
    else:
        lines.append("- *(none recorded)*")
    lines.append("")
    lines.append("### Graveyard Recall")
    if eff_graveyard:
        for item in eff_graveyard:
            lines.append(f"- {item}")
    else:
        lines.append("- *(none recorded)*")

    lines.extend(["", "## Alternatives Rejected", ""])
    for item in contract.alternatives_rejected:
        lines.append(f"- {item}")

    lines.extend(["", "## Invariants", ""])
    for item in contract.invariants:
        lines.append(f"- {item}")

    lines.extend(["", "## Verification Commands", ""])
    for cmd in contract.verification:
        lines.append(f"- `{cmd}`")

    cwp = contract.consumer_wiring_proof
    lines.extend(["", "## Consumer Wiring Proof", ""])
    lines.append(
        "- **producer_paths**: "
        + ", ".join(f"`{p}`" for p in cwp.get("producer_paths", ()))
    )
    lines.append(
        "- **runtime_callers**: "
        + ", ".join(f"`{c}`" for c in cwp.get("runtime_callers", ()))
    )
    lines.append(f"- **autonomic_trigger**: `{cwp.get('autonomic_trigger', '')}`")

    lines.extend(["", "## Dual-Check Skeptic Arbitration Verdict", ""])
    if arbitration is not None:
        lines.append(f"- **verdict**: `{arbitration.verdict}` (ok=`{arbitration.ok}`)")
        lines.append(f"- **a1_status**: `{arbitration.a1_status}`")
        lines.append(f"- **a2_verdict**: `{arbitration.a2_verdict}`")
        if arbitration.cross_family_verdict is not None:
            lines.append(f"- **cross_family_verdict**: `{arbitration.cross_family_verdict}`")
        if arbitration.reasons:
            lines.append("- **reasons**: " + ", ".join(f"`{r}`" for r in arbitration.reasons))
    else:
        a2_v = str(contract.approval_receipt.get("a2_skeptic_verdict", "")).strip()
        verifier = str(contract.approval_receipt.get("independent_verifier", "")).strip()
        lines.append(f"- **verdict**: `{a2_v}`")
        lines.append(f"- **independent_verifier**: `{verifier}`")

    return "\n".join(lines) + "\n"


compile_frozen_plan_markdown = render_frozen_plan_md


__all__ = [
    "ARCHITECTURAL_PATHS",
    "ARCHITECTURAL_PREFIXES",
    "CORE_REDTEAM_PREFIXES",
    "DEFAULT_CONTRACTS_REL_DIR",
    "FAST_PATH_MAX_CUMULATIVE_FILES",
    "REQUIRED_CONTRACT_FIELDS",
    "SCHEMA_VERSION",
    "ContractVerificationResult",
    "DisjointOwnershipProof",
    "DualCheckArbitrationVerdict",
    "OwnershipConflict",
    "PlanContractV1",
    "ScopeTouchResult",
    "arbitrate_dual_check",
    "compile_frozen_plan_markdown",
    "compute_contract_sha256",
    "compute_scope_digest",
    "default_contract_path",
    "default_scope_state_path",
    "globs_can_overlap",
    "is_new_package_or_organ",
    "matches_any_glob",
    "normalize_repo_path",
    "parse_utc_iso8601",
    "prove_disjoint_ownership",
    "record_and_check_scope_touch",
    "render_frozen_plan_md",
    "requires_cross_family_redteam",
    "requires_plan_contract",
    "seal_plan_contract",
    "validate_plan_contract_dict",
    "validate_plan_seal_native",
    "validate_recall_citations",
    "verify_plan_contract",
]
