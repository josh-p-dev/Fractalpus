"""Live-SWE ephemeral helper to core PR promotion flywheel (pure Python stdlib)."""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._io import append_jsonl_locked, read_jsonl_safe, sha256_canonical_json, utc_now_iso
from .events import emit_event
from .immutable_rails import (
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_path_immutable,
    normalize_repo_relpath,
)
from .lineage import EvoTraceRejector

EPHEMERAL_RECEIPTS_RELPATH = "rsi/ephemeral_helpers.jsonl"
DEFAULT_PROMOTION_TARGET_DIR = "scripts"
ALLOWLISTED_CORE_DIRS: tuple[str, ...] = (
    "scripts",
    "fractalpus/smartscripts",
    "fractalpus/rsi",
    "tests/regressions",
)

_SECRET_TOKEN_RE = re.compile(
    r"(?:"
    r"ghp_[A-Za-z0-9]{10,}"
    r"|gho_[A-Za-z0-9]{10,}"
    r"|sk-[A-Za-z0-9_\-]{12,}"
    r"|AIza[0-9A-Za-z_\-]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|Bearer\s+[A-Za-z0-9\-._~+/]+=*"
    r")"
)

_SECRET_KV_RE = re.compile(
    r"""(?i)\b(?:api_key|token|secret|password)\s*[:=]\s*['"]?[A-Za-z0-9_\-./+]{8,}['"]?"""
)

_WINDOWS_USER_PATH_RE = re.compile(
    r"(?i)\b[a-z]:[\\/]users[\\/][a-z0-9._\- ]+[\\/]"
)

_POSIX_USER_PATH_RE = re.compile(
    r"(?:/home/[A-Za-z0-9._\-]+/|/Users/[A-Za-z0-9._\-]+/)"
)

_SNAKE_NON_ALNUM_RE = re.compile(r"[^a-zA-Z0-9]+")
_HEX_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _emit_rsi_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    surface: str,
    event: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed
        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    eff_ops: Path | str | None = ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    if not eff_ops:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi.ephemeral_promoter"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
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
            phase=f"{surface}:{event}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={
                "action": action,
                "surface": surface,
                "event": event,
                **(detail or {}),
            },
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _is_unsafe_relpath(raw: str) -> bool:
    if not raw or "\x00" in raw:
        return True
    posix = raw.replace("\\", "/")
    if posix.startswith("/") or re.match(r"^[A-Za-z]:/", posix):
        return True
    parts = [p for p in posix.split("/") if p]
    return ".." in parts


def _is_allowlisted_target(relpath: str) -> bool:
    norm = normalize_repo_relpath(relpath)
    if not norm or _is_unsafe_relpath(norm):
        return False
    norm_lower = norm.lower()
    for base in ALLOWLISTED_CORE_DIRS:
        base_norm = normalize_repo_relpath(base).lower()
        if norm_lower == base_norm or norm_lower.startswith(base_norm + "/"):
            return True
    return False


@dataclass(frozen=True)
class EphemeralHelperReceipt:
    """Immutable execution receipt for an ephemeral helper script run."""

    helper_path: str
    content_sha256: str
    task_id: str
    repo_id: str
    exit_code: int
    stdout_digest: str
    ts_utc: str
    command_summary: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "helper_path", _require_non_empty_str(self.helper_path, "helper_path"))
        object.__setattr__(
            self, "content_sha256", _require_non_empty_str(self.content_sha256, "content_sha256")
        )
        object.__setattr__(self, "task_id", _require_non_empty_str(self.task_id, "task_id"))
        object.__setattr__(self, "repo_id", _require_non_empty_str(self.repo_id, "repo_id"))
        if isinstance(self.exit_code, bool) or not isinstance(self.exit_code, int):
            raise ValueError("exit_code must be an int (not bool)")
        object.__setattr__(
            self, "stdout_digest", _require_non_empty_str(self.stdout_digest, "stdout_digest")
        )
        object.__setattr__(self, "ts_utc", _require_non_empty_str(self.ts_utc, "ts_utc"))
        if not isinstance(self.command_summary, str):
            raise ValueError("command_summary must be a string")

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a plain JSON-safe dictionary."""
        return {
            "helper_path": self.helper_path,
            "content_sha256": self.content_sha256,
            "task_id": self.task_id,
            "repo_id": self.repo_id,
            "exit_code": self.exit_code,
            "stdout_digest": self.stdout_digest,
            "ts_utc": self.ts_utc,
            "command_summary": self.command_summary,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EphemeralHelperReceipt:
        """Construct and validate a receipt from a mapping."""
        if not isinstance(data, Mapping):
            raise ValueError("Receipt data must be a mapping")
        return cls(
            helper_path=data.get("helper_path", ""),
            content_sha256=data.get("content_sha256", ""),
            task_id=data.get("task_id", ""),
            repo_id=data.get("repo_id", ""),
            exit_code=data.get("exit_code"),  # type: ignore[arg-type]
            stdout_digest=data.get("stdout_digest", ""),
            ts_utc=data.get("ts_utc", ""),
            command_summary=str(data.get("command_summary", "")),
        )


def default_receipts_path(ops_dir: Path | str) -> Path:
    """Return ``<ops_dir>/rsi/ephemeral_helpers.jsonl``."""
    return Path(ops_dir) / EPHEMERAL_RECEIPTS_RELPATH


def _receipt_idempotency_key(receipt: EphemeralHelperReceipt) -> str:
    return sha256_canonical_json(
        {
            "content_sha256": receipt.content_sha256,
            "task_id": receipt.task_id,
            "repo_id": receipt.repo_id,
            "exit_code": receipt.exit_code,
            "stdout_digest": receipt.stdout_digest,
            "ts_utc": receipt.ts_utc,
        }
    )[:24]


def record_helper_receipt(ops_dir: Path | str, receipt: EphemeralHelperReceipt) -> bool:
    """Append an ephemeral helper receipt with deterministic deduplication."""
    ikey = _receipt_idempotency_key(receipt)
    record = receipt.to_dict()
    record["idempotency_key"] = ikey
    return append_jsonl_locked(
        default_receipts_path(ops_dir),
        record,
        idempotency_key=ikey,
    )


def load_helper_receipts(
    ops_dir: Path | str,
    *,
    strict: bool = False,
) -> list[EphemeralHelperReceipt]:
    """Load valid ephemeral helper receipts.

    When ``strict=True``, raise ``ValueError`` on the first malformed record
    instead of silently skipping it.
    """
    raw_records = read_jsonl_safe(default_receipts_path(ops_dir))
    receipts: list[EphemeralHelperReceipt] = []
    for idx, raw in enumerate(raw_records):
        try:
            receipts.append(EphemeralHelperReceipt.from_dict(raw))
        except (ValueError, TypeError) as exc:
            if strict:
                raise ValueError(f"malformed helper receipt at index {idx}: {exc}") from exc
            continue
    return receipts


def scan_for_leaks(content: str) -> list[str]:
    """Scan helper content for secret tokens, credential assignments, and user paths."""
    if not content:
        return []
    reasons: list[str] = []
    if _SECRET_TOKEN_RE.search(content):
        reasons.append("secret_token_pattern")
    if _SECRET_KV_RE.search(content):
        reasons.append("secret_kv_assignment")
    if _WINDOWS_USER_PATH_RE.search(content):
        reasons.append("hardcoded_windows_user_path")
    if _POSIX_USER_PATH_RE.search(content):
        reasons.append("hardcoded_posix_user_path")
    return reasons


def compute_proposed_target_path(
    helper_path: str,
    target_dir: str = DEFAULT_PROMOTION_TARGET_DIR,
) -> str:
    """Sanitize a helper filename into a safe snake_case ``.py`` path inside ``target_dir``."""
    raw_dir = str(target_dir).strip()
    if _is_unsafe_relpath(raw_dir):
        raise ValueError(f"Unsafe target_dir: {target_dir!r}")
    norm_dir = normalize_repo_relpath(raw_dir)
    if not norm_dir:
        raise ValueError("target_dir must not be empty")

    raw_helper = str(helper_path).replace("\\", "/").strip()
    base = posixpath.basename(raw_helper)
    if not base or base in (".", ".."):
        stem = "promoted_helper"
    else:
        stem = posixpath.splitext(base)[0]
    sanitized = _SNAKE_NON_ALNUM_RE.sub("_", stem).strip("_").lower()
    if not sanitized:
        sanitized = "promoted_helper"
    return f"{norm_dir}/{sanitized}.py"


def detect_promotable_helpers(
    ops_dir: Path | str,
    *,
    min_disjoint_tasks: int = 2,
) -> list[dict[str, Any]]:
    """Return helpers passing ``exit_code == 0`` on at least ``min_disjoint_tasks`` distinct tasks."""
    threshold = max(1, int(min_disjoint_tasks))
    grouped: dict[str, list[EphemeralHelperReceipt]] = {}
    for receipt in load_helper_receipts(ops_dir):
        if receipt.exit_code != 0:
            continue
        if not receipt.stdout_digest or not receipt.task_id or not receipt.repo_id:
            continue
        ok, _reasons = verify_receipt_integrity(receipt)
        if not ok:
            continue
        grouped.setdefault(receipt.content_sha256, []).append(receipt)

    promotable: list[dict[str, Any]] = []
    for content_sha in sorted(grouped):
        runs = grouped[content_sha]
        distinct_tasks = sorted({r.task_id for r in runs})
        if len(distinct_tasks) < threshold:
            continue
        distinct_repos = sorted({r.repo_id for r in runs})
        stdout_digests = sorted({r.stdout_digest for r in runs})
        promotable.append(
            {
                "content_sha256": content_sha,
                "helper_path": runs[0].helper_path,
                "distinct_tasks": distinct_tasks,
                "distinct_repos": distinct_repos,
                "distinct_task_count": len(distinct_tasks),
                "receipt_count": len(runs),
                "stdout_digests": stdout_digests,
                "receipts": [r.to_dict() for r in runs],
            }
        )
    _emit_rsi_decision_effect(
        action="detect_promotable_helpers",
        consumer_id="fractalpus.rsi.autopr_and_cli_consumer",
        activation_mechanism="fractalpus/rsi/ephemeral_promoter.py:detect_promotable_helpers",
        surface="stop",
        event="rsi.ephemeral_promoter.promotion_evaluated",
        before=f"helpers_grouped:{len(grouped)}",
        after=f"promotable:{len(promotable)}",
        receipt_id=f"detect-helpers:{len(grouped)}:{len(promotable)}",
        effective=len(promotable) > 0,
        ops_dir=ops_dir,
        detail={"grouped_count": len(grouped), "promotable_count": len(promotable)},
    )
    return promotable


def propose_helper_promotion(
    ops_dir: Path | str,
    content_sha256: str,
    *,
    helper_content: str,
    target_relpath: str | None = None,
    target_dir: str = DEFAULT_PROMOTION_TARGET_DIR,
    repo_root: Path | str | None = None,
    evotrace_rejector: EvoTraceRejector | None = None,
    override_revert_reason: str | None = None,
    external_evidence: str | None = None,
    min_disjoint_tasks: int = 2,
) -> dict[str, Any]:
    """Validate and emit a ``rsi.mutation_proposed`` event for an eligible ephemeral helper.

    Never mutates repository source files. Raises ``ImmutableRailViolation`` (exit 3)
    if the target path or content violates an immutable safety rail.
    """
    def _reject(reasons: list[str], extra: dict[str, Any] | None = None) -> dict[str, Any]:
        _emit_rsi_decision_effect(
            action="propose_helper_promotion",
            consumer_id="fractalpus.rsi.autopr_and_cli_consumer",
            activation_mechanism="fractalpus/rsi/ephemeral_promoter.py:propose_helper_promotion",
            surface="stop",
            event="rsi.ephemeral_promoter.promotion_evaluated",
            before=f"helper:{content_sha256[:12]}:unproposed",
            after=f"ineligible:{','.join(reasons)}",
            receipt_id=f"propose-reject:{content_sha256[:12]}",
            effective=False,
            ops_dir=ops_dir,
            detail={"eligible": False, "proposed": False, "reasons": reasons},
        )
        out: dict[str, Any] = {
            "eligible": False,
            "proposed": False,
            "reasons": reasons,
        }
        if extra:
            out.update(extra)
        return out

    if target_relpath is not None:
        raw_target = str(target_relpath).strip()
        if _is_unsafe_relpath(raw_target):
            return _reject([f"unsafe_target_path:{raw_target}"])
        candidate_target = normalize_repo_relpath(raw_target, repo_root=repo_root)
    else:
        if _is_unsafe_relpath(str(target_dir)):
            return _reject([f"unsafe_target_dir:{target_dir}"])
        candidate_target = compute_proposed_target_path(
            f"helper_{content_sha256[:12]}.py", target_dir=target_dir
        )

    # Immutable rail check MUST run first and fail closed with exit code 3.
    check_path_immutable(candidate_target, repo_root=repo_root, ops_dir=ops_dir)
    assert_mutation_allowed(
        [candidate_target],
        diff_text=helper_content,
        repo_root=repo_root,
        ops_dir=ops_dir,
    )

    if not _is_allowlisted_target(candidate_target):
        return _reject([f"target_outside_allowlist:{candidate_target}"])

    candidates = detect_promotable_helpers(ops_dir, min_disjoint_tasks=min_disjoint_tasks)
    match = next((c for c in candidates if c["content_sha256"] == content_sha256), None)
    if match is None:
        return _reject([f"insufficient_disjoint_tasks:<{max(1, int(min_disjoint_tasks))}"])

    if not isinstance(helper_content, str) or not helper_content.strip():
        return _reject(["empty_helper_content"])

    leak_reasons = scan_for_leaks(helper_content)
    if leak_reasons:
        return _reject([f"leak_detected:{r}" for r in leak_reasons])

    actual_sha = hashlib.sha256(helper_content.encode("utf-8")).hexdigest()
    if actual_sha.lower() != content_sha256.lower():
        return _reject(["content_sha256_mismatch"])

    if evotrace_rejector is not None:
        check_result = evotrace_rejector.check_added_lines(
            helper_content.splitlines(),
            override_revert_reason=override_revert_reason,
            external_evidence=external_evidence,
        )
        rejected = False
        reintroduced: list[str] = []
        if isinstance(check_result, Mapping):
            rejected = bool(check_result.get("rejected"))
            reintroduced = list(check_result.get("reintroduced_lines", []))
        elif hasattr(check_result, "rejected"):
            rejected = bool(check_result.rejected)
            reintroduced = list(getattr(check_result, "reintroduced_lines", []))
        elif isinstance(check_result, tuple) and len(check_result) >= 2:
            rejected = not bool(check_result[0])
            reintroduced = list(check_result[1])
        if rejected:
            return _reject(["evotrace_churn_rejected"], {"reintroduced_lines": reintroduced})

    if target_relpath is None:
        candidate_target = compute_proposed_target_path(
            match["helper_path"], target_dir=target_dir
        )
        check_path_immutable(candidate_target, repo_root=repo_root, ops_dir=ops_dir)
        assert_mutation_allowed(
            [candidate_target],
            diff_text=helper_content,
            repo_root=repo_root,
            ops_dir=ops_dir,
        )
        if not _is_allowlisted_target(candidate_target):
            return _reject([f"target_outside_allowlist:{candidate_target}"])

    mutation_id = f"liveswe-{content_sha256[:12]}"
    proposed_diff_sha256 = hashlib.sha256(helper_content.encode("utf-8")).hexdigest()
    payload = {
        "mutation_id": mutation_id,
        "content_sha256": content_sha256,
        "target_path": candidate_target,
        "distinct_tasks": match["distinct_tasks"],
        "distinct_repos": match["distinct_repos"],
        "receipt_count": match["receipt_count"],
        "stdout_digests": match["stdout_digests"],
        "proposed_diff_sha256": proposed_diff_sha256,
        "ts_utc": utc_now_iso(),
    }
    evt = emit_event(
        ops_dir,
        "rsi.mutation_proposed",
        source="ephemeral_promoter",
        payload=payload,
        idempotency_key=mutation_id,
    )
    _emit_rsi_decision_effect(
        action="propose_helper_promotion",
        consumer_id="fractalpus.rsi.autopr_and_cli_consumer",
        activation_mechanism="fractalpus/rsi/ephemeral_promoter.py:propose_helper_promotion",
        surface="stop",
        event="rsi.ephemeral_promoter.promotion_evaluated",
        before=f"helper:{content_sha256[:12]}:unproposed",
        after=f"proposed:{mutation_id}:{candidate_target}",
        receipt_id=f"propose-helper:{mutation_id}",
        effective=True,
        ops_dir=ops_dir,
        detail={"eligible": True, "proposed": True, "target_path": candidate_target},
    )
    return {
        "eligible": True,
        "proposed": True,
        "mutation_id": mutation_id,
        "target_path": candidate_target,
        "event": evt,
        "reasons": [],
    }


def verify_receipt_integrity(receipt: EphemeralHelperReceipt) -> tuple[bool, tuple[str, ...]]:
    """Fail-closed integrity check for an :class:`EphemeralHelperReceipt`."""
    reasons: list[str] = []
    if not isinstance(receipt, EphemeralHelperReceipt):
        return False, ("invalid_receipt_type",)
    if not _HEX_SHA256_RE.match(receipt.content_sha256):
        reasons.append("invalid_content_sha256")
    if _is_unsafe_relpath(receipt.helper_path):
        reasons.append("unsafe_helper_path")
    if scan_for_leaks(receipt.helper_path):
        reasons.append("host_path_leak_in_helper_path")
    if scan_for_leaks(receipt.command_summary):
        reasons.append("leak_in_command_summary")
    return len(reasons) == 0, tuple(reasons)


def create_promotion_snapshot(
    repo_root: Path | str,
    target_relpath: str,
) -> dict[str, Any]:
    """Capture pre-promotion state for *target_relpath* so rollback can restore it."""
    raw_target = str(target_relpath).strip()
    if _is_unsafe_relpath(raw_target):
        raise ValueError(f"unsafe_target_path:{raw_target}")
    norm_target = normalize_repo_relpath(raw_target, repo_root=repo_root)
    if not _is_allowlisted_target(norm_target):
        raise ValueError(f"target_outside_allowlist:{norm_target}")

    root = Path(repo_root).resolve()
    dest = (root / norm_target).resolve()
    if root not in dest.parents:
        raise ValueError(f"target_escapes_repo_root:{norm_target}")

    existed = dest.exists()
    content_bytes = dest.read_bytes() if existed else b""
    content_sha = hashlib.sha256(content_bytes).hexdigest() if existed else None
    return {
        "target_relpath": norm_target,
        "existed": existed,
        "content_utf8": content_bytes.decode("utf-8") if existed else None,
        "content_sha256": content_sha,
    }


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Write *data* atomically via temp file + flush + fsync + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def rollback_promotion_snapshot(
    repo_root: Path | str,
    snapshot: Mapping[str, Any],
) -> dict[str, Any]:
    """Fail-closed restore of *target_relpath* from a verified pre-promotion snapshot."""
    if not isinstance(snapshot, Mapping):
        raise ValueError("invalid_snapshot: must be a mapping")
    raw_target = snapshot.get("target_relpath")
    if not isinstance(raw_target, str) or _is_unsafe_relpath(raw_target.strip()):
        raise ValueError(f"invalid_snapshot_target_path:{raw_target!r}")
    norm_target = normalize_repo_relpath(raw_target.strip(), repo_root=repo_root)
    if not _is_allowlisted_target(norm_target):
        raise ValueError(f"snapshot_target_outside_allowlist:{norm_target}")
    existed = snapshot.get("existed")
    if not isinstance(existed, bool):
        raise ValueError("invalid_snapshot_existed_flag")

    root = Path(repo_root).resolve()
    dest = (root / norm_target).resolve()
    if root not in dest.parents:
        raise ValueError(f"snapshot_target_escapes_repo_root:{norm_target}")

    if existed:
        raw_content = snapshot.get("content_utf8")
        recorded_sha = snapshot.get("content_sha256")
        if not isinstance(raw_content, str) or not isinstance(recorded_sha, str):
            raise ValueError("invalid_snapshot_content_or_digest")
        if not _HEX_SHA256_RE.match(recorded_sha):
            raise ValueError("invalid_snapshot_sha256_format")
        encoded = raw_content.encode("utf-8")
        actual_sha = hashlib.sha256(encoded).hexdigest()
        if actual_sha.lower() != recorded_sha.lower():
            raise ValueError("snapshot_digest_mismatch")
        _atomic_write_bytes(dest, encoded)
        return {"restored": True, "removed": False, "target_relpath": norm_target}

    if dest.exists():
        dest.unlink()
    return {"restored": True, "removed": True, "target_relpath": norm_target}


def apply_helper_promotion_with_rollback(
    repo_root: Path | str,
    ops_dir: Path | str,
    *,
    target_relpath: str,
    helper_content: str,
    receipt: EphemeralHelperReceipt,
    post_write_hook: Any = None,
) -> dict[str, Any]:
    """Promote *helper_content* to *target_relpath* with fail-closed snapshot rollback."""
    ok, reasons = verify_receipt_integrity(receipt)
    if not ok:
        raise ValueError(f"invalid_promotion_receipt:{','.join(reasons)}")
    if not isinstance(helper_content, str) or not helper_content.strip():
        raise ValueError("empty_helper_content")
    leak_reasons = scan_for_leaks(helper_content)
    if leak_reasons:
        raise ValueError(f"leak_detected:{','.join(leak_reasons)}")
    actual_sha = hashlib.sha256(helper_content.encode("utf-8")).hexdigest()
    if actual_sha.lower() != receipt.content_sha256.lower():
        raise ValueError("receipt_content_sha256_mismatch")

    snapshot = create_promotion_snapshot(repo_root, target_relpath)
    norm_target = snapshot["target_relpath"]
    check_path_immutable(norm_target, repo_root=repo_root, ops_dir=ops_dir)
    assert_mutation_allowed(
        [norm_target],
        diff_text=helper_content,
        repo_root=repo_root,
        ops_dir=ops_dir,
    )

    root = Path(repo_root).resolve()
    dest = (root / norm_target).resolve()
    try:
        _atomic_write_bytes(dest, helper_content.encode("utf-8"))
        if post_write_hook is not None:
            post_write_hook(dest)
    except Exception:
        rollback_promotion_snapshot(repo_root, snapshot)
        raise

    return {
        "promoted": True,
        "target_relpath": norm_target,
        "content_sha256": actual_sha,
        "snapshot": snapshot,
    }


__all__ = [
    "ALLOWLISTED_CORE_DIRS",
    "DEFAULT_PROMOTION_TARGET_DIR",
    "EPHEMERAL_RECEIPTS_RELPATH",
    "EphemeralHelperReceipt",
    "IMMUTABLE_RAIL_EXIT_CODE",
    "ImmutableRailViolation",
    "apply_helper_promotion_with_rollback",
    "compute_proposed_target_path",
    "create_promotion_snapshot",
    "default_receipts_path",
    "detect_promotable_helpers",
    "load_helper_receipts",
    "propose_helper_promotion",
    "record_helper_receipt",
    "rollback_promotion_snapshot",
    "scan_for_leaks",
    "verify_receipt_integrity",
]
