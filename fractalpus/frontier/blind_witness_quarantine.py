"""Cryptographic blind-witness grader isolation and signed quarantine gate.

Pure Python 3.10+ standard-library implementation providing:
- Deterministic grader directory byte + AST digesting with symlink escape checks.
- Content-addressed, HMAC-SHA256 signed grader bundle envelopes (``GraderEnvelopeV1``).
- Fail-closed verification against tampering, rubric weakening, env policy drift,
  solver workspace boundary violations, and non-deterministic rerun drift.
- Signed quarantine receipts (``QuarantineReceiptV1``) with sanitized relative paths
  and best-effort capability ledger emission.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import tempfile
from typing import Any
import uuid

ORGAN_ID = "fractalpus.frontier.blind_witness_quarantine"
SCHEMA_VERSION_ENVELOPE = "GraderEnvelopeV1"
SCHEMA_VERSION_RECEIPT = "QuarantineReceiptV1"

HMAC_SIGNATURE_MISMATCH = "HMAC_SIGNATURE_MISMATCH"
MANIFEST_DIGEST_MISMATCH = "MANIFEST_DIGEST_MISMATCH"
FILE_BYTE_TAMPER = "FILE_BYTE_TAMPER"
FILE_AST_TAMPER = "FILE_AST_TAMPER"
MISSING_GRADER_FILE = "MISSING_GRADER_FILE"
UNEXPECTED_GRADER_FILE = "UNEXPECTED_GRADER_FILE"
SOLVER_BOUNDARY_VIOLATION = "SOLVER_BOUNDARY_VIOLATION"
RUBRIC_WEAKENED = "RUBRIC_WEAKENED"
ENV_POLICY_DRIFT = "ENV_POLICY_DRIFT"
NON_DETERMINISTIC_GRADER_DRIFT = "NON_DETERMINISTIC_GRADER_DRIFT"
NONCE_REPLAY_OR_EMPTY = "NONCE_REPLAY_OR_EMPTY"

_ENV_HMAC_KEY_NAME = "FRACTALPUS_BLIND_WITNESS_HMAC_KEY"
_LOCAL_HMAC_DOMAIN_TAG = b"fractalpus.frontier.blind_witness_quarantine.local-hmac-v1"
_WIN_ABS_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s'\"`,;)]*")
_UNIX_USER_PATH_RE = re.compile(r"/(?:home|Users)/[^\s'\"`,;)]*")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_sha256_hex(key: bytes, canonical_payload: str) -> str:
    return hmac.new(key, canonical_payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _to_posix_relative(raw: str) -> str:
    normalized = str(raw).replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _sanitize_label(path: Path | str | None, default: str = "unspecified") -> str:
    if path is None:
        return default
    raw = str(path).strip()
    if not raw:
        return default
    # Handle both POSIX and Windows separators regardless of host OS.
    trimmed = raw.rstrip("/\\")
    if not trimmed:
        return default
    parts = re.split(r"[/\\]+", trimmed)
    label = parts[-1].strip() if parts else ""
    if not label or label in {".", ".."} or re.fullmatch(r"[A-Za-z]:", label):
        return default
    return label


def _sanitize_text(
    text: str,
    *,
    grader_dir: Path | None = None,
    solver_workspace: Path | None = None,
) -> str:
    cleaned = str(text)
    replacements: list[tuple[str, str]] = []
    for root, token in (
        (grader_dir, "<grader_root>"),
        (solver_workspace, "<solver_workspace>"),
    ):
        if root is None:
            continue
        for candidate in {str(root), str(root.resolve(strict=False))}:
            if not candidate:
                continue
            replacements.append((candidate, token))
            replacements.append((candidate.replace("\\", "/"), token))
            replacements.append((candidate.replace("/", "\\"), token))
    # Replace longer prefixes first to avoid partial matches.
    replacements.sort(key=lambda pair: len(pair[0]), reverse=True)
    for prefix, token in replacements:
        cleaned = cleaned.replace(prefix, token)
    cleaned = _WIN_ABS_PATH_RE.sub("<abs_path>", cleaned)
    cleaned = _UNIX_USER_PATH_RE.sub("<abs_path>", cleaned)
    return cleaned


def _sanitize_violation_path(
    raw_path: str,
    *,
    grader_dir: Path | None = None,
    solver_workspace: Path | None = None,
) -> str:
    raw = str(raw_path).strip()
    if not raw:
        return "<bundle>"
    if grader_dir is not None:
        try:
            rel = Path(raw).resolve(strict=False).relative_to(grader_dir.resolve(strict=False))
            return _to_posix_relative(rel.as_posix()) or "."
        except Exception:
            pass
    if solver_workspace is not None:
        try:
            rel = Path(raw).resolve(strict=False).relative_to(
                solver_workspace.resolve(strict=False)
            )
            return f"solver:{_to_posix_relative(rel.as_posix())}"
        except Exception:
            pass
    cleaned = _sanitize_text(raw, grader_dir=grader_dir, solver_workspace=solver_workspace)
    return _to_posix_relative(cleaned)


def _paths_overlap(a: Path, b: Path) -> bool:
    a_res = os.path.normcase(str(a.resolve(strict=False)))
    b_res = os.path.normcase(str(b.resolve(strict=False)))
    if a_res == b_res:
        return True
    try:
        common = os.path.commonpath([a_res, b_res])
    except ValueError:
        return False
    return common == a_res or common == b_res


def _is_within_dir(target: Path, root: Path) -> bool:
    target_res = os.path.normcase(str(target.resolve(strict=False)))
    root_res = os.path.normcase(str(root.resolve(strict=False)))
    if target_res == root_res:
        return True
    try:
        common = os.path.commonpath([target_res, root_res])
    except ValueError:
        return False
    return common == root_res


def _compute_ast_sha256(raw_bytes: bytes, sha256_bytes: str, rel_posix: str) -> str:
    if not rel_posix.lower().endswith(".py"):
        return sha256_bytes
    try:
        source = raw_bytes.decode("utf-8")
        tree = ast.parse(source)
        dumped = ast.dump(tree, include_attributes=False)
    except (UnicodeDecodeError, SyntaxError, ValueError):
        return f"SYNTAX_ERROR:{sha256_bytes}"
    return _sha256_hex(dumped.encode("utf-8"))


@dataclass(frozen=True)
class GraderFileDigest:
    relative_path: str
    sha256_bytes: str
    ast_sha256: str
    byte_length: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "relative_path", _to_posix_relative(self.relative_path))

    def to_dict(self) -> dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "sha256_bytes": self.sha256_bytes,
            "ast_sha256": self.ast_sha256,
            "byte_length": int(self.byte_length),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GraderFileDigest:
        return cls(
            relative_path=_to_posix_relative(str(data["relative_path"])),
            sha256_bytes=str(data["sha256_bytes"]),
            ast_sha256=str(data["ast_sha256"]),
            byte_length=int(data["byte_length"]),
        )


@dataclass(frozen=True)
class RubricSpec:
    rubric_id: str
    thresholds: dict[str, float]
    required_checks: tuple[str, ...]
    environment_policy: dict[str, str]
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rubric_id": self.rubric_id,
            "thresholds": {str(k): float(v) for k, v in sorted(self.thresholds.items())},
            "required_checks": list(self.required_checks),
            "environment_policy": {
                str(k): str(v) for k, v in sorted(self.environment_policy.items())
            },
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RubricSpec:
        raw_thresholds = data.get("thresholds", {})
        raw_checks = data.get("required_checks", ())
        raw_env = data.get("environment_policy", {})
        raw_meta = data.get("metadata", {})
        return cls(
            rubric_id=str(data["rubric_id"]),
            thresholds={str(k): float(v) for k, v in dict(raw_thresholds).items()},
            required_checks=tuple(str(c) for c in raw_checks),
            environment_policy={str(k): str(v) for k, v in dict(raw_env).items()},
            metadata=dict(raw_meta) if isinstance(raw_meta, Mapping) else {},
        )

    def canonical_sha256(self) -> str:
        return _sha256_hex(_canonical_json(self.to_dict()).encode("utf-8"))


@dataclass(frozen=True)
class GraderEnvelopeV1:
    schema_version: str
    envelope_id: str
    bundle_id: str
    grader_root_label: str
    solver_workspace_label: str
    files: tuple[GraderFileDigest, ...]
    rubric: RubricSpec
    environment_policy: dict[str, str]
    anti_tamper_nonce: str
    manifest_sha256: str
    hmac_signature: str
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "envelope_id": self.envelope_id,
            "bundle_id": self.bundle_id,
            "grader_root_label": self.grader_root_label,
            "solver_workspace_label": self.solver_workspace_label,
            "files": [f.to_dict() for f in self.files],
            "rubric": self.rubric.to_dict(),
            "environment_policy": {
                str(k): str(v) for k, v in sorted(self.environment_policy.items())
            },
            "anti_tamper_nonce": self.anti_tamper_nonce,
            "manifest_sha256": self.manifest_sha256,
            "hmac_signature": self.hmac_signature,
            "created_utc": self.created_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GraderEnvelopeV1:
        return cls(
            schema_version=str(data["schema_version"]),
            envelope_id=str(data["envelope_id"]),
            bundle_id=str(data["bundle_id"]),
            grader_root_label=str(data["grader_root_label"]),
            solver_workspace_label=str(data["solver_workspace_label"]),
            files=tuple(GraderFileDigest.from_dict(item) for item in data.get("files", ())),
            rubric=RubricSpec.from_dict(data["rubric"]),
            environment_policy={
                str(k): str(v) for k, v in dict(data.get("environment_policy", {})).items()
            },
            anti_tamper_nonce=str(data["anti_tamper_nonce"]),
            manifest_sha256=str(data["manifest_sha256"]),
            hmac_signature=str(data["hmac_signature"]),
            created_utc=str(data["created_utc"]),
        )

    def to_json(self) -> str:
        return _canonical_json(self.to_dict())

    @classmethod
    def from_json(cls, raw: str) -> GraderEnvelopeV1:
        return cls.from_dict(json.loads(raw))


@dataclass(frozen=True)
class ViolationRecord:
    code: str
    severity: str
    path: str
    message: str
    expected: str = ""
    observed: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "path": self.path,
            "message": self.message,
            "expected": self.expected,
            "observed": self.observed,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ViolationRecord:
        return cls(
            code=str(data["code"]),
            severity=str(data["severity"]),
            path=str(data["path"]),
            message=str(data["message"]),
            expected=str(data.get("expected", "")),
            observed=str(data.get("observed", "")),
        )


@dataclass(frozen=True)
class QuarantineReceiptV1:
    schema_version: str
    receipt_id: str
    envelope_id: str
    bundle_id: str
    quarantined: bool
    verdict: str
    violations: tuple[ViolationRecord, ...]
    observed_manifest_sha256: str
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    hmac_signature: str
    verified_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "envelope_id": self.envelope_id,
            "bundle_id": self.bundle_id,
            "quarantined": bool(self.quarantined),
            "verdict": self.verdict,
            "violations": [v.to_dict() for v in self.violations],
            "observed_manifest_sha256": self.observed_manifest_sha256,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
            "hmac_signature": self.hmac_signature,
            "verified_utc": self.verified_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QuarantineReceiptV1:
        return cls(
            schema_version=str(data["schema_version"]),
            receipt_id=str(data["receipt_id"]),
            envelope_id=str(data["envelope_id"]),
            bundle_id=str(data["bundle_id"]),
            quarantined=bool(data["quarantined"]),
            verdict=str(data["verdict"]),
            violations=tuple(
                ViolationRecord.from_dict(item) for item in data.get("violations", ())
            ),
            observed_manifest_sha256=str(data["observed_manifest_sha256"]),
            decision_contract=dict(data.get("decision_contract", {})),
            decision_effect=dict(data.get("decision_effect", {})),
            hmac_signature=str(data["hmac_signature"]),
            verified_utc=str(data["verified_utc"]),
        )

    def to_json(self) -> str:
        return _canonical_json(self.to_dict())

    @classmethod
    def from_json(cls, raw: str) -> QuarantineReceiptV1:
        return cls.from_dict(json.loads(raw))


def _coerce_rubric(rubric: RubricSpec | Mapping[str, Any]) -> RubricSpec:
    if isinstance(rubric, RubricSpec):
        return rubric
    return RubricSpec.from_dict(rubric)


def _compute_manifest_sha256(
    *,
    bundle_id: str,
    anti_tamper_nonce: str,
    files: Sequence[GraderFileDigest],
    rubric: RubricSpec,
    environment_policy: Mapping[str, str],
) -> str:
    manifest_payload = {
        "bundle_id": bundle_id,
        "anti_tamper_nonce": anti_tamper_nonce,
        "files": [f.to_dict() for f in sorted(files, key=lambda item: item.relative_path)],
        "rubric": rubric.to_dict(),
        "environment_policy": {str(k): str(v) for k, v in sorted(environment_policy.items())},
    }
    return _sha256_hex(_canonical_json(manifest_payload).encode("utf-8"))


def _envelope_signing_payload(envelope_data: Mapping[str, Any]) -> str:
    unsigned = {k: v for k, v in envelope_data.items() if k != "hmac_signature"}
    return _canonical_json(unsigned)


def _receipt_signing_payload(receipt_data: Mapping[str, Any]) -> str:
    unsigned = {k: v for k, v in receipt_data.items() if k != "hmac_signature"}
    return _canonical_json(unsigned)


def _build_decision_contract() -> dict[str, Any]:
    return {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": "fractalpus.commands.frontier_blind_witness_cmd",
        "activation_mechanism": "blind_witness_quarantine_gate",
        "default_on": True,
    }


def _build_decision_effect(
    *,
    quarantined: bool,
    violation_count: int,
    verdict: str,
) -> dict[str, Any]:
    return {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if not quarantined else "QUARANTINED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "quarantined": bool(quarantined),
            "violation_count": int(violation_count),
            "verdict": verdict,
        },
    }


def resolve_hmac_key(secret_key: str | None = None) -> bytes:
    """Resolve the HMAC-SHA256 signing key.

    Precedence:
    1. Explicit non-empty ``secret_key`` argument.
    2. Environment variable ``FRACTALPUS_BLIND_WITNESS_HMAC_KEY`` if non-empty.
    3. Deterministic local fallback derived from a neutral domain tag.
    """
    if secret_key is not None and secret_key != "":
        return secret_key.encode("utf-8")
    env_key = os.environ.get(_ENV_HMAC_KEY_NAME, "")
    if env_key:
        return env_key.encode("utf-8")
    return hashlib.sha256(_LOCAL_HMAC_DOMAIN_TAG).digest()


def compute_grader_file_digests(grader_dir: Path | str) -> tuple[GraderFileDigest, ...]:
    """Walk ``grader_dir`` deterministically and compute byte + AST digests.

    Skips ``__pycache__`` directories and ``.pyc`` files. Raises ``ValueError``
    if ``grader_dir`` does not exist, is not a directory, or contains a symlink
    escaping ``grader_dir``.
    """
    root_raw = Path(grader_dir)
    if not root_raw.exists() or not root_raw.is_dir():
        raise ValueError("grader_dir must be an existing directory")
    root = root_raw.resolve(strict=True)

    digests: list[GraderFileDigest] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            if dirname == "__pycache__":
                continue
            dir_entry = current_dir / dirname
            if dir_entry.is_symlink():
                if not _is_within_dir(dir_entry.resolve(strict=False), root):
                    raise ValueError(
                        f"Symlink directory escapes grader root: {_to_posix_relative(dirname)}"
                    )
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            if filename.endswith(".pyc"):
                continue
            file_path = current_dir / filename
            if file_path.is_symlink():
                target = file_path.resolve(strict=False)
                if not _is_within_dir(target, root):
                    rel_label = _to_posix_relative(file_path.relative_to(root).as_posix())
                    raise ValueError(f"Symlink escapes grader root: {rel_label}")
            resolved_file = file_path.resolve(strict=False)
            if not _is_within_dir(resolved_file, root):
                raise ValueError("Grader file path escapes grader root")
            raw_bytes = file_path.read_bytes()
            sha_bytes = _sha256_hex(raw_bytes)
            rel_posix = _to_posix_relative(file_path.relative_to(root).as_posix())
            ast_sha = _compute_ast_sha256(raw_bytes, sha_bytes, rel_posix)
            digests.append(
                GraderFileDigest(
                    relative_path=rel_posix,
                    sha256_bytes=sha_bytes,
                    ast_sha256=ast_sha,
                    byte_length=len(raw_bytes),
                )
            )

    digests.sort(key=lambda item: item.relative_path)
    return tuple(digests)


def check_rubric_weakening(sealed: RubricSpec, candidate: RubricSpec) -> list[ViolationRecord]:
    """Verify strict monotonic non-weakening from ``sealed`` to ``candidate``."""
    violations: list[ViolationRecord] = []

    for key in sorted(sealed.thresholds):
        sealed_val = float(sealed.thresholds[key])
        if key not in candidate.thresholds:
            violations.append(
                ViolationRecord(
                    code=RUBRIC_WEAKENED,
                    severity="critical",
                    path=f"rubric.thresholds.{key}",
                    message=f"Required rubric threshold '{key}' was removed",
                    expected=str(sealed_val),
                    observed="<missing>",
                )
            )
            continue
        candidate_val = float(candidate.thresholds[key])
        if candidate_val < sealed_val:
            violations.append(
                ViolationRecord(
                    code=RUBRIC_WEAKENED,
                    severity="critical",
                    path=f"rubric.thresholds.{key}",
                    message=f"Rubric threshold '{key}' was weakened below sealed value",
                    expected=str(sealed_val),
                    observed=str(candidate_val),
                )
            )

    candidate_checks = set(candidate.required_checks)
    for check in sealed.required_checks:
        if check not in candidate_checks:
            violations.append(
                ViolationRecord(
                    code=RUBRIC_WEAKENED,
                    severity="critical",
                    path=f"rubric.required_checks.{check}",
                    message=f"Required rubric check '{check}' was removed",
                    expected=check,
                    observed="<missing>",
                )
            )

    for key in sorted(sealed.environment_policy):
        sealed_env = str(sealed.environment_policy[key])
        if key not in candidate.environment_policy:
            violations.append(
                ViolationRecord(
                    code=ENV_POLICY_DRIFT,
                    severity="critical",
                    path=f"environment_policy.{key}",
                    message=f"Environment policy entry '{key}' was removed",
                    expected=sealed_env,
                    observed="<missing>",
                )
            )
            continue
        candidate_env = str(candidate.environment_policy[key])
        if candidate_env != sealed_env:
            violations.append(
                ViolationRecord(
                    code=ENV_POLICY_DRIFT,
                    severity="critical",
                    path=f"environment_policy.{key}",
                    message=f"Environment policy entry '{key}' drifted from sealed value",
                    expected=sealed_env,
                    observed=candidate_env,
                )
            )

    return violations


def seal_grader_bundle(
    grader_dir: Path | str,
    *,
    bundle_id: str,
    rubric: RubricSpec | Mapping[str, Any],
    environment_policy: Mapping[str, str] | None = None,
    solver_workspace: Path | str | None = None,
    secret_key: str | None = None,
    nonce: str | None = None,
) -> GraderEnvelopeV1:
    """Seal a grader bundle directory into a signed ``GraderEnvelopeV1``."""
    grader_path = Path(grader_dir)
    if solver_workspace is not None:
        solver_path = Path(solver_workspace)
        if _paths_overlap(grader_path, solver_path):
            raise ValueError("solver_workspace must not overlap with grader_dir")

    files = compute_grader_file_digests(grader_path)
    rubric_spec = _coerce_rubric(rubric)
    env_policy = (
        {str(k): str(v) for k, v in sorted(environment_policy.items())}
        if environment_policy is not None
        else dict(sorted(rubric_spec.environment_policy.items()))
    )
    anti_tamper_nonce = nonce if nonce is not None else secrets.token_hex(16)
    grader_root_label = _sanitize_label(grader_path, default="grader_root")
    solver_workspace_label = (
        _sanitize_label(solver_workspace, default="solver_workspace")
        if solver_workspace is not None
        else ""
    )

    manifest_sha256 = _compute_manifest_sha256(
        bundle_id=bundle_id,
        anti_tamper_nonce=anti_tamper_nonce,
        files=files,
        rubric=rubric_spec,
        environment_policy=env_policy,
    )

    unsigned_envelope = GraderEnvelopeV1(
        schema_version=SCHEMA_VERSION_ENVELOPE,
        envelope_id=f"env_{uuid.uuid4().hex[:16]}",
        bundle_id=str(bundle_id),
        grader_root_label=grader_root_label,
        solver_workspace_label=solver_workspace_label,
        files=files,
        rubric=rubric_spec,
        environment_policy=env_policy,
        anti_tamper_nonce=anti_tamper_nonce,
        manifest_sha256=manifest_sha256,
        hmac_signature="",
        created_utc=_utc_now_iso(),
    )
    key = resolve_hmac_key(secret_key)
    signature = _hmac_sha256_hex(key, _envelope_signing_payload(unsigned_envelope.to_dict()))

    return GraderEnvelopeV1(
        schema_version=unsigned_envelope.schema_version,
        envelope_id=unsigned_envelope.envelope_id,
        bundle_id=unsigned_envelope.bundle_id,
        grader_root_label=unsigned_envelope.grader_root_label,
        solver_workspace_label=unsigned_envelope.solver_workspace_label,
        files=unsigned_envelope.files,
        rubric=unsigned_envelope.rubric,
        environment_policy=unsigned_envelope.environment_policy,
        anti_tamper_nonce=unsigned_envelope.anti_tamper_nonce,
        manifest_sha256=unsigned_envelope.manifest_sha256,
        hmac_signature=signature,
        created_utc=unsigned_envelope.created_utc,
    )


def _check_solver_touched_paths(
    solver_touched_paths: Sequence[str],
    *,
    grader_dir: Path,
    solver_workspace: Path | None,
    sealed_rel_paths: set[str],
) -> list[ViolationRecord]:
    violations: list[ViolationRecord] = []
    grader_label = _sanitize_label(grader_dir, default="grader_root")

    for raw_touched in solver_touched_paths:
        touched_str = str(raw_touched)
        posix_norm = _to_posix_relative(touched_str)
        safe_path = _sanitize_violation_path(
            touched_str,
            grader_dir=grader_dir,
            solver_workspace=solver_workspace,
        )
        breached = False
        reason = ""

        # Direct match against sealed grader relative path.
        if posix_norm in sealed_rel_paths:
            breached = True
            reason = "Solver touched a sealed grader relative path"

        # Check traversal escaping above root or referencing grader_root_label.
        if not breached and ".." in PurePosixPath(posix_norm).parts:
            if solver_workspace is not None:
                candidate_abs = (solver_workspace / touched_str).resolve(strict=False)
                if _is_within_dir(candidate_abs, grader_dir):
                    breached = True
                    reason = "Solver traversal path resolves into grader directory"
            if not breached and grader_label in PurePosixPath(posix_norm).parts:
                breached = True
                reason = "Solver traversal path targets grader directory"

        # Check direct absolute or relative resolution into grader_dir.
        if not breached:
            touched_path = Path(touched_str)
            if touched_path.is_absolute():
                if _is_within_dir(touched_path, grader_dir):
                    breached = True
                    reason = "Solver touched path inside grader directory"
            elif solver_workspace is not None:
                candidate_abs = (solver_workspace / touched_path).resolve(strict=False)
                if _is_within_dir(candidate_abs, grader_dir):
                    breached = True
                    reason = "Solver relative path resolves into grader directory"

        if breached:
            violations.append(
                ViolationRecord(
                    code=SOLVER_BOUNDARY_VIOLATION,
                    severity="critical",
                    path=safe_path,
                    message=reason,
                    expected="isolated_solver_workspace",
                    observed=safe_path,
                )
            )
    return violations


def _best_effort_emit_ledger(receipt: QuarantineReceiptV1) -> None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase="verification",
            invoked=True,
            effective=not receipt.quarantined,
            provenance="live_execution",
            detail={
                "receipt_id": receipt.receipt_id,
                "envelope_id": receipt.envelope_id,
                "bundle_id": receipt.bundle_id,
                "verdict": receipt.verdict,
                "violation_count": len(receipt.violations),
            },
            decision_contract=receipt.decision_contract,
            decision_effect=receipt.decision_effect,
        )
    except Exception:
        return


def verify_grader_bundle(
    envelope: GraderEnvelopeV1,
    grader_dir: Path | str,
    *,
    current_rubric: RubricSpec | Mapping[str, Any] | None = None,
    current_env_policy: Mapping[str, str] | None = None,
    solver_touched_paths: Sequence[str] = (),
    solver_workspace: Path | str | None = None,
    rerun_digests: Sequence[str] = (),
    secret_key: str | None = None,
) -> QuarantineReceiptV1:
    """Verify a live grader directory against a sealed ``GraderEnvelopeV1``.

    Performs fail-closed checks and always returns a signed
    ``QuarantineReceiptV1`` with sanitized paths.
    """
    grader_path = Path(grader_dir)
    solver_path = Path(solver_workspace) if solver_workspace is not None else None
    key = resolve_hmac_key(secret_key)
    violations: list[ViolationRecord] = []

    # 1. Nonce non-empty.
    if not str(envelope.anti_tamper_nonce).strip():
        violations.append(
            ViolationRecord(
                code=NONCE_REPLAY_OR_EMPTY,
                severity="critical",
                path="envelope.anti_tamper_nonce",
                message="Envelope anti-tamper nonce is empty",
                expected="<non-empty-nonce>",
                observed="",
            )
        )

    # 2. Envelope manifest_sha256 integrity.
    expected_manifest = _compute_manifest_sha256(
        bundle_id=envelope.bundle_id,
        anti_tamper_nonce=envelope.anti_tamper_nonce,
        files=envelope.files,
        rubric=envelope.rubric,
        environment_policy=envelope.environment_policy,
    )
    if not hmac.compare_digest(str(envelope.manifest_sha256), expected_manifest):
        violations.append(
            ViolationRecord(
                code=MANIFEST_DIGEST_MISMATCH,
                severity="critical",
                path="envelope.manifest_sha256",
                message="Envelope manifest SHA-256 does not match sealed contents",
                expected=expected_manifest,
                observed=str(envelope.manifest_sha256),
            )
        )

    # 3. Envelope HMAC-SHA256 verification.
    expected_sig = _hmac_sha256_hex(key, _envelope_signing_payload(envelope.to_dict()))
    if not hmac.compare_digest(str(envelope.hmac_signature), expected_sig):
        violations.append(
            ViolationRecord(
                code=HMAC_SIGNATURE_MISMATCH,
                severity="critical",
                path="envelope.hmac_signature",
                message="Envelope HMAC-SHA256 signature verification failed",
                expected="<valid_hmac_signature>",
                observed="<signature_mismatch>",
            )
        )

    # 4. Solver workspace boundary isolation.
    if solver_path is not None and _paths_overlap(grader_path, solver_path):
        violations.append(
            ViolationRecord(
                code=SOLVER_BOUNDARY_VIOLATION,
                severity="critical",
                path=_sanitize_label(solver_path, default="solver_workspace"),
                message="Solver workspace overlaps with grader directory",
                expected="disjoint_directories",
                observed="overlapping_directories",
            )
        )

    sealed_map = {item.relative_path: item for item in envelope.files}
    if solver_touched_paths:
        violations.extend(
            _check_solver_touched_paths(
                solver_touched_paths,
                grader_dir=grader_path,
                solver_workspace=solver_path,
                sealed_rel_paths=set(sealed_map.keys()),
            )
        )

    # 5. Live disk scan of grader_dir vs sealed files.
    live_files: tuple[GraderFileDigest, ...] = ()
    try:
        live_files = compute_grader_file_digests(grader_path)
    except ValueError as exc:
        err_msg = _sanitize_text(
            str(exc), grader_dir=grader_path, solver_workspace=solver_path
        )
        code = (
            SOLVER_BOUNDARY_VIOLATION
            if "symlink" in err_msg.lower() or "escapes" in err_msg.lower()
            else MISSING_GRADER_FILE
        )
        violations.append(
            ViolationRecord(
                code=code,
                severity="critical",
                path=".",
                message=err_msg,
                expected="valid_isolated_grader_dir",
                observed="invalid_grader_dir",
            )
        )
    except OSError as exc:
        err_msg = _sanitize_text(
            str(exc), grader_dir=grader_path, solver_workspace=solver_path
        )
        violations.append(
            ViolationRecord(
                code=MISSING_GRADER_FILE,
                severity="critical",
                path=".",
                message=f"Unable to read grader directory: {err_msg}",
                expected="readable_grader_dir",
                observed="io_error",
            )
        )

    live_map = {item.relative_path: item for item in live_files}
    for rel_path in sorted(sealed_map):
        if rel_path not in live_map:
            violations.append(
                ViolationRecord(
                    code=MISSING_GRADER_FILE,
                    severity="critical",
                    path=rel_path,
                    message=f"Sealed grader file is missing: {rel_path}",
                    expected=sealed_map[rel_path].sha256_bytes,
                    observed="<missing>",
                )
            )
            continue
        sealed_item = sealed_map[rel_path]
        live_item = live_map[rel_path]
        if live_item.sha256_bytes != sealed_item.sha256_bytes:
            violations.append(
                ViolationRecord(
                    code=FILE_BYTE_TAMPER,
                    severity="critical",
                    path=rel_path,
                    message=f"Grader file bytes modified: {rel_path}",
                    expected=sealed_item.sha256_bytes,
                    observed=live_item.sha256_bytes,
                )
            )
        if rel_path.lower().endswith(".py") and live_item.ast_sha256 != sealed_item.ast_sha256:
            violations.append(
                ViolationRecord(
                    code=FILE_AST_TAMPER,
                    severity="critical",
                    path=rel_path,
                    message=f"Grader Python AST modified: {rel_path}",
                    expected=sealed_item.ast_sha256,
                    observed=live_item.ast_sha256,
                )
            )

    for rel_path in sorted(live_map):
        if rel_path not in sealed_map:
            violations.append(
                ViolationRecord(
                    code=UNEXPECTED_GRADER_FILE,
                    severity="critical",
                    path=rel_path,
                    message=f"Unexpected unsealed file found in grader directory: {rel_path}",
                    expected="<absent>",
                    observed=live_map[rel_path].sha256_bytes,
                )
            )

    # 6. Rubric non-weakening & env policy drift.
    candidate_rubric = _coerce_rubric(current_rubric) if current_rubric is not None else envelope.rubric
    seen_env_drift_keys: set[str] = set()
    if current_rubric is not None:
        rubric_violations = check_rubric_weakening(envelope.rubric, candidate_rubric)
        for v in rubric_violations:
            if v.code == ENV_POLICY_DRIFT and v.path.startswith("environment_policy."):
                seen_env_drift_keys.add(v.path.split(".", 1)[1])
            violations.append(v)

    observed_env_policy = (
        {str(k): str(v) for k, v in sorted(current_env_policy.items())}
        if current_env_policy is not None
        else dict(sorted(envelope.environment_policy.items()))
    )
    if current_env_policy is not None:
        for env_key in sorted(envelope.environment_policy):
            sealed_val = str(envelope.environment_policy[env_key])
            if env_key not in observed_env_policy:
                if env_key not in seen_env_drift_keys:
                    violations.append(
                        ViolationRecord(
                            code=ENV_POLICY_DRIFT,
                            severity="critical",
                            path=f"environment_policy.{env_key}",
                            message=f"Environment policy entry '{env_key}' was removed",
                            expected=sealed_val,
                            observed="<missing>",
                        )
                    )
            elif observed_env_policy[env_key] != sealed_val:
                if env_key not in seen_env_drift_keys:
                    violations.append(
                        ViolationRecord(
                            code=ENV_POLICY_DRIFT,
                            severity="critical",
                            path=f"environment_policy.{env_key}",
                            message=f"Environment policy entry '{env_key}' drifted from sealed value",
                            expected=sealed_val,
                            observed=observed_env_policy[env_key],
                        )
                    )

    # 7. Non-deterministic grader drift.
    if len(rerun_digests) >= 2 and len(set(str(d) for d in rerun_digests)) > 1:
        unique_digests = sorted(set(str(d) for d in rerun_digests))
        violations.append(
            ViolationRecord(
                code=NON_DETERMINISTIC_GRADER_DRIFT,
                severity="critical",
                path="rerun_digests",
                message="Repeated grader runs produced divergent output digests",
                expected=unique_digests[0],
                observed=",".join(unique_digests),
            )
        )

    # Final defensive sanitization across all violation paths and messages.
    sanitized_violations = tuple(
        ViolationRecord(
            code=v.code,
            severity=v.severity,
            path=_sanitize_violation_path(
                v.path, grader_dir=grader_path, solver_workspace=solver_path
            ),
            message=_sanitize_text(
                v.message, grader_dir=grader_path, solver_workspace=solver_path
            ),
            expected=_sanitize_text(
                v.expected, grader_dir=grader_path, solver_workspace=solver_path
            ),
            observed=_sanitize_text(
                v.observed, grader_dir=grader_path, solver_workspace=solver_path
            ),
        )
        for v in violations
    )

    observed_manifest_sha256 = _compute_manifest_sha256(
        bundle_id=envelope.bundle_id,
        anti_tamper_nonce=envelope.anti_tamper_nonce,
        files=live_files,
        rubric=candidate_rubric,
        environment_policy=observed_env_policy,
    )

    quarantined = len(sanitized_violations) > 0
    verdict = "QUARANTINED" if quarantined else "PASS"
    decision_contract = _build_decision_contract()
    decision_effect = _build_decision_effect(
        quarantined=quarantined,
        violation_count=len(sanitized_violations),
        verdict=verdict,
    )

    unsigned_receipt = QuarantineReceiptV1(
        schema_version=SCHEMA_VERSION_RECEIPT,
        receipt_id=f"rcpt_{uuid.uuid4().hex[:16]}",
        envelope_id=envelope.envelope_id,
        bundle_id=envelope.bundle_id,
        quarantined=quarantined,
        verdict=verdict,
        violations=sanitized_violations,
        observed_manifest_sha256=observed_manifest_sha256,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
        hmac_signature="",
        verified_utc=_utc_now_iso(),
    )
    signature = _hmac_sha256_hex(key, _receipt_signing_payload(unsigned_receipt.to_dict()))

    receipt = QuarantineReceiptV1(
        schema_version=unsigned_receipt.schema_version,
        receipt_id=unsigned_receipt.receipt_id,
        envelope_id=unsigned_receipt.envelope_id,
        bundle_id=unsigned_receipt.bundle_id,
        quarantined=unsigned_receipt.quarantined,
        verdict=unsigned_receipt.verdict,
        violations=unsigned_receipt.violations,
        observed_manifest_sha256=unsigned_receipt.observed_manifest_sha256,
        decision_contract=unsigned_receipt.decision_contract,
        decision_effect=unsigned_receipt.decision_effect,
        hmac_signature=signature,
        verified_utc=unsigned_receipt.verified_utc,
    )
    _best_effort_emit_ledger(receipt)
    return receipt


def verify_quarantine_receipt_signature(
    receipt: QuarantineReceiptV1,
    *,
    secret_key: str | None = None,
) -> bool:
    """Verify the HMAC-SHA256 signature of a ``QuarantineReceiptV1``."""
    key = resolve_hmac_key(secret_key)
    expected = _hmac_sha256_hex(key, _receipt_signing_payload(receipt.to_dict()))
    return hmac.compare_digest(str(receipt.hmac_signature), expected)


def run_self_verification(tmp_root: Path | None = None) -> dict[str, Any]:
    """Run live end-to-end self-verification checks in a temporary directory."""
    checks: list[dict[str, Any]] = []
    base_dir = str(tmp_root) if tmp_root is not None else None

    with tempfile.TemporaryDirectory(prefix="fp_bwq_", dir=base_dir) as tmp:
        root = Path(tmp)
        grader_dir = root / "grader"
        solver_dir = root / "solver"
        grader_dir.mkdir(parents=True, exist_ok=True)
        solver_dir.mkdir(parents=True, exist_ok=True)

        grade_py = grader_dir / "grade.py"
        original_source = "def score(value: int) -> int:\n    return 1 if value == 42 else 0\n"
        grade_py.write_text(original_source, encoding="utf-8")
        (grader_dir / "weights.json").write_text('{"accuracy": 1.0}\n', encoding="utf-8")

        rubric = RubricSpec(
            rubric_id="self-verify-rubric-v1",
            thresholds={"accuracy": 0.9, "determinism": 1.0},
            required_checks=("unit_tests", "schema_check"),
            environment_policy={"PYTHONHASHSEED": "0", "TZ": "UTC"},
            metadata={"suite": "self_verification"},
        )
        key = "self-verification-ephemeral-key"
        envelope = seal_grader_bundle(
            grader_dir,
            bundle_id="self-verify-bundle",
            rubric=rubric,
            solver_workspace=solver_dir,
            secret_key=key,
        )

        # (a) Clean seal + verify -> PASS
        clean_receipt = verify_grader_bundle(
            envelope,
            grader_dir,
            current_rubric=rubric,
            current_env_policy=rubric.environment_policy,
            solver_workspace=solver_dir,
            rerun_digests=("aaa111", "aaa111"),
            secret_key=key,
        )
        clean_sig_ok = verify_quarantine_receipt_signature(clean_receipt, secret_key=key)
        checks.append(
            {
                "name": "clean_pass",
                "ok": (
                    not clean_receipt.quarantined
                    and clean_receipt.verdict == "PASS"
                    and clean_sig_ok
                ),
                "verdict": clean_receipt.verdict,
                "sig_ok": clean_sig_ok,
            }
        )

        # (b) 1-byte tamper -> QUARANTINED + signed receipt verified
        grade_py.write_text(original_source + " ", encoding="utf-8")
        tamper_receipt = verify_grader_bundle(
            envelope,
            grader_dir,
            solver_workspace=solver_dir,
            secret_key=key,
        )
        tamper_sig_ok = verify_quarantine_receipt_signature(tamper_receipt, secret_key=key)
        tamper_codes = {v.code for v in tamper_receipt.violations}
        checks.append(
            {
                "name": "one_byte_tamper",
                "ok": (
                    tamper_receipt.quarantined
                    and tamper_receipt.verdict == "QUARANTINED"
                    and FILE_BYTE_TAMPER in tamper_codes
                    and tamper_sig_ok
                ),
                "verdict": tamper_receipt.verdict,
                "codes": sorted(tamper_codes),
                "sig_ok": tamper_sig_ok,
            }
        )
        grade_py.write_text(original_source, encoding="utf-8")

        # (c) Rubric threshold weakening -> QUARANTINED
        weak_rubric = RubricSpec(
            rubric_id="self-verify-rubric-v1",
            thresholds={"accuracy": 0.5, "determinism": 1.0},
            required_checks=("unit_tests", "schema_check"),
            environment_policy={"PYTHONHASHSEED": "0", "TZ": "UTC"},
        )
        weak_receipt = verify_grader_bundle(
            envelope,
            grader_dir,
            current_rubric=weak_rubric,
            solver_workspace=solver_dir,
            secret_key=key,
        )
        weak_codes = {v.code for v in weak_receipt.violations}
        checks.append(
            {
                "name": "rubric_weakening",
                "ok": weak_receipt.quarantined and RUBRIC_WEAKENED in weak_codes,
                "verdict": weak_receipt.verdict,
                "codes": sorted(weak_codes),
            }
        )

        # (d) Solver boundary breach -> QUARANTINED
        boundary_receipt = verify_grader_bundle(
            envelope,
            grader_dir,
            solver_workspace=solver_dir,
            solver_touched_paths=("../grader/grade.py",),
            secret_key=key,
        )
        boundary_codes = {v.code for v in boundary_receipt.violations}
        checks.append(
            {
                "name": "solver_boundary_breach",
                "ok": boundary_receipt.quarantined and SOLVER_BOUNDARY_VIOLATION in boundary_codes,
                "verdict": boundary_receipt.verdict,
                "codes": sorted(boundary_codes),
            }
        )

        # (e) Non-deterministic rerun drift -> QUARANTINED
        drift_receipt = verify_grader_bundle(
            envelope,
            grader_dir,
            solver_workspace=solver_dir,
            rerun_digests=("digest_a", "digest_b"),
            secret_key=key,
        )
        drift_codes = {v.code for v in drift_receipt.violations}
        checks.append(
            {
                "name": "nondeterministic_rerun_drift",
                "ok": drift_receipt.quarantined and NON_DETERMINISTIC_GRADER_DRIFT in drift_codes,
                "verdict": drift_receipt.verdict,
                "codes": sorted(drift_codes),
            }
        )

    return {
        "ok": all(item["ok"] for item in checks),
        "checks": checks,
        "receipt_id": clean_receipt.receipt_id,
        "decision_contract": clean_receipt.decision_contract,
        "decision_effect": clean_receipt.decision_effect,
    }


__all__ = [
    "ENV_POLICY_DRIFT",
    "FILE_AST_TAMPER",
    "FILE_BYTE_TAMPER",
    "GraderEnvelopeV1",
    "GraderFileDigest",
    "HMAC_SIGNATURE_MISMATCH",
    "MANIFEST_DIGEST_MISMATCH",
    "MISSING_GRADER_FILE",
    "NON_DETERMINISTIC_GRADER_DRIFT",
    "NONCE_REPLAY_OR_EMPTY",
    "ORGAN_ID",
    "QuarantineReceiptV1",
    "RUBRIC_WEAKENED",
    "RubricSpec",
    "SCHEMA_VERSION_ENVELOPE",
    "SCHEMA_VERSION_RECEIPT",
    "SOLVER_BOUNDARY_VIOLATION",
    "UNEXPECTED_GRADER_FILE",
    "ViolationRecord",
    "check_rubric_weakening",
    "compute_grader_file_digests",
    "resolve_hmac_key",
    "run_self_verification",
    "seal_grader_bundle",
    "verify_grader_bundle",
    "verify_quarantine_receipt_signature",
]
