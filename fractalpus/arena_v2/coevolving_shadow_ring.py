"""Co-evolving Challenger-Solver adversarial shadow evaluation ring (Arena v2).

Implements a CURE (arXiv:2506.03136) / GAME (arXiv:2505.03392) style
co-evolving shadow evaluation ring that:

1. Maintains strict, fail-closed cryptographic and path-level isolation from
   sealed holdout benchmarks (``HoldoutIsolationViolation``).
2. Ratchets challenge difficulty strictly upward when solver pass rate exceeds
   ``config.saturation_threshold`` (no arbitrary upper slot or tier limits).
3. Synthesizes executable specification-grounded probes via
   ``procedural_mutator.generate_bug_topology`` with bug hints stripped.
4. Enforces three anti-Goodhart admission gates on every candidate probe:
   clean baseline pass, at least one mutant killed, and clean immutable safety
   rails (``check_diff_immutable``).
5. Emits and verifies 4-gate ``DecisionContractV1`` / ``DecisionEffectV1``
   receipts on every round via ``evaluate_decision_effect_gates``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import difflib
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import sys
import tempfile
import threading
from typing import Any
import unittest

from fractalpus.arena_v2.procedural_mutator import (
    BUG_KINDS,
    ContaminationAuditor,
    MutatedHoldoutInstance,
    derive_release_seed,
    generate_bug_topology,
)
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    evaluate_decision_effect_gates,
)
from fractalpus.octopus_ledger.emitter import record_organ_activation
from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    check_diff_immutable,
)

__all__ = (
    "AdmissionDecision",
    "CoevolvingShadowRing",
    "HOLDOUT_SEAL_SHA256",
    "HoldoutIsolationViolation",
    "ProbeCandidate",
    "RoundReceipt",
    "ShadowHoldoutProbe",
    "ShadowRingConfig",
    "build_holdout_seal",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_DIFF_GIT_RE = re.compile(
    r'^diff --git\s+(?:"a/([^"]+)"|a/(\S+))\s+(?:"b/([^"]+)"|b/(\S+))\s*$',
    re.MULTILINE,
)
_DIFF_HEADER_RE = re.compile(
    r'^(?:---|\+\+\+)\s+(?:"(?:[ab]/)?([^"\t\r\n]+)"|(?:[ab]/)?([^\t\r\n]+))',
    re.MULTILINE,
)
_ORACLE_IMPORT_LOCK = threading.Lock()
_PLACEHOLDER_ACTORS = frozenset(
    {"", "none", "n/a", "na", "null", "unknown", "self", "producer", "tbd"}
)
_SELF_CERT_FLAGS = (
    "self_certified",
    "certified_by_producer",
    "producer_self_certified",
    "producer_only",
    "synthetic_test",
    "dry_run",
    "fixture",
)


def build_holdout_seal(payload: Mapping[str, Any]) -> str:
    """Return the deterministic lowercase 64-hex SHA-256 of canonical JSON payload."""
    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a Mapping")
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


_CANONICAL_SEALED_HOLDOUT_MANIFEST: dict[str, Any] = {
    "schema_version": "1.0",
    "sentinel_id": "fractalpus.arena_v2.sealed_holdout_manifest",
    "isolation_policy": "fail_closed_zero_access",
    "protected_families": [
        "bug_topology",
        "monolith_graph",
        "rule_slop_trap",
        "dom_layout",
    ],
    "protocol": "CURE_GAME_shadow_ring_v1",
}

HOLDOUT_SEAL_SHA256: str = build_holdout_seal(_CANONICAL_SEALED_HOLDOUT_MANIFEST)


class HoldoutIsolationViolation(RuntimeError):
    """Raised fail-closed on holdout seal drift or sealed holdout access/collision."""


@dataclass(frozen=True)
class ShadowRingConfig:
    """Immutable configuration for ``CoevolvingShadowRing``."""

    saturation_threshold: float = 0.85
    initial_difficulty: int = 1
    release_tag: str = "shadow-ring-v1"
    salt: str = ""
    holdout_seal_sha256: str = HOLDOUT_SEAL_SHA256
    sealed_holdout_digests: frozenset[str] = frozenset()
    sealed_holdout_seeds: frozenset[int] = frozenset()
    sealed_holdout_paths: frozenset[str] = frozenset()
    producer_id: str = "fractalpus.arena_v2.coevolving_shadow_ring"
    consumer_id: str = "fractalpus.arena_v2.shadow_holdout_gate"
    activation_mechanism: str = (
        "fractalpus/arena_v2/coevolving_shadow_ring.py:CoevolvingShadowRing.run_round"
    )
    ops_dir: Path | str | None = None
    novelty_threshold: float = 0.85

    def __post_init__(self) -> None:
        if (
            isinstance(self.saturation_threshold, bool)
            or not isinstance(self.saturation_threshold, (int, float))
            or not math.isfinite(self.saturation_threshold)
            or not (0.0 <= float(self.saturation_threshold) <= 1.0)
        ):
            raise ValueError(
                "saturation_threshold must be a finite float in [0.0, 1.0]"
            )
        if (
            isinstance(self.novelty_threshold, bool)
            or not isinstance(self.novelty_threshold, (int, float))
            or not math.isfinite(self.novelty_threshold)
            or not (0.0 <= float(self.novelty_threshold) <= 1.0)
        ):
            raise ValueError("novelty_threshold must be a finite float in [0.0, 1.0]")
        if (
            isinstance(self.initial_difficulty, bool)
            or not isinstance(self.initial_difficulty, int)
            or self.initial_difficulty < 1
        ):
            raise ValueError("initial_difficulty must be an integer >= 1")
        if not isinstance(self.release_tag, str) or not self.release_tag.strip():
            raise ValueError("release_tag must be a non-empty string")
        if not isinstance(
            self.holdout_seal_sha256, str
        ) or not _SHA256_HEX_RE.fullmatch(self.holdout_seal_sha256):
            raise ValueError(
                "holdout_seal_sha256 must be a 64-char lowercase hex SHA-256"
            )
        if not isinstance(self.producer_id, str) or not self.producer_id.strip():
            raise ValueError("producer_id must be a non-empty string")
        if not isinstance(self.consumer_id, str) or not self.consumer_id.strip():
            raise ValueError("consumer_id must be a non-empty string")
        if self.consumer_id.strip() == self.producer_id.strip():
            raise ValueError("consumer_id must be distinct from producer_id")
        if (
            not isinstance(self.activation_mechanism, str)
            or not self.activation_mechanism.strip()
        ):
            raise ValueError("activation_mechanism must be a non-empty string")


@dataclass(frozen=True)
class ProbeCandidate:
    """Candidate adversarial probe awaiting admission into the shadow ring."""

    probe_id: str
    target_path: str
    diff_text: str = ""
    before_text: str | None = None
    after_text: str | None = None
    probe_fn: Callable[[Any], bool] | None = None
    baseline_target: Any = None
    mutant_targets: Sequence[Any] = ()
    seed: int | None = None
    digest: str | None = None
    source_paths: tuple[str, ...] = ()
    difficulty_tier: int = 1
    bug_kind: str = "boundary_condition"
    instance: MutatedHoldoutInstance | None = None
    oracle_source: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AdmissionDecision:
    """Result of evaluating a ``ProbeCandidate`` through isolation and anti-Goodhart gates."""

    probe_id: str
    admitted: bool
    rejection_reasons: tuple[str, ...]
    baseline_passed: bool
    mutants_tested: int
    mutants_killed: int
    immutable_rails_clean: bool
    holdout_isolated: bool
    difficulty_tier: int
    bug_kind: str
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe_id": self.probe_id,
            "admitted": self.admitted,
            "rejection_reasons": list(self.rejection_reasons),
            "baseline_passed": self.baseline_passed,
            "mutants_tested": self.mutants_tested,
            "mutants_killed": self.mutants_killed,
            "immutable_rails_clean": self.immutable_rails_clean,
            "holdout_isolated": self.holdout_isolated,
            "difficulty_tier": self.difficulty_tier,
            "bug_kind": self.bug_kind,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class ShadowHoldoutProbe:
    """Admitted probe retained in the active co-evolving shadow ring."""

    probe_id: str
    seed: int
    digest: str
    target_path: str
    difficulty_tier: int
    bug_kind: str
    mutants_killed: int
    probe_fn: Callable[[Any], bool] | None
    instance: MutatedHoldoutInstance | None
    metadata: dict[str, Any]
    oracle_source: str | None = None


@dataclass(frozen=True)
class RoundReceipt:
    """Attested receipt for one co-evolutionary shadow ring round."""

    round_index: int
    solver_pass_rate: float
    saturation_threshold: float
    previous_difficulty: int
    new_difficulty: int
    ratcheted: bool
    holdout_seal_pre_sha256: str
    holdout_seal_post_sha256: str
    seal_verified: bool
    synthesized_count: int
    admitted_probes: tuple[str, ...]
    rejected_probes: tuple[dict[str, Any], ...]
    active_ring_size: int
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    decision_record: dict[str, Any]
    gate_evaluation: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "round_index": self.round_index,
            "solver_pass_rate": self.solver_pass_rate,
            "saturation_threshold": self.saturation_threshold,
            "previous_difficulty": self.previous_difficulty,
            "new_difficulty": self.new_difficulty,
            "ratcheted": self.ratcheted,
            "holdout_seal_pre_sha256": self.holdout_seal_pre_sha256,
            "holdout_seal_post_sha256": self.holdout_seal_post_sha256,
            "seal_verified": self.seal_verified,
            "synthesized_count": self.synthesized_count,
            "admitted_probes": list(self.admitted_probes),
            "rejected_probes": [dict(item) for item in self.rejected_probes],
            "active_ring_size": self.active_ring_size,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
            "decision_record": dict(self.decision_record),
            "gate_evaluation": dict(self.gate_evaluation),
        }


def _normalize_posix_path(raw: str) -> str:
    """Normalize Windows/POSIX paths into collapsed slash-delimited form."""
    text = raw.strip().replace("\\", "/")
    text = re.sub(r"/+", "/", text)
    if not text:
        return ""
    norm = posixpath.normpath(text)
    if norm == ".":
        return ""
    while norm.startswith("./"):
        norm = norm[2:]
    if norm != "/":
        norm = norm.rstrip("/")
    return norm


def _strip_leading_parent_segments(norm_path: str) -> str:
    cur = norm_path
    while cur.startswith("../"):
        cur = cur[3:]
    return cur


def _paths_collide(candidate_raw: str, sealed_raw: str) -> bool:
    cand = _normalize_posix_path(candidate_raw)
    sealed = _normalize_posix_path(sealed_raw)
    if not cand or not sealed:
        return False
    cand_cf = cand.casefold().rstrip("/")
    sealed_cf = sealed.casefold().rstrip("/")
    if not cand_cf or not sealed_cf:
        return False

    cand_no_drive = _WIN_DRIVE_RE.sub("", cand_cf).lstrip("/")
    sealed_no_drive = _WIN_DRIVE_RE.sub("", sealed_cf).lstrip("/")
    cand_stripped = _strip_leading_parent_segments(cand_no_drive)
    sealed_stripped = _strip_leading_parent_segments(sealed_no_drive)
    if not cand_stripped or not sealed_stripped:
        return False

    if cand_cf == sealed_cf or cand_no_drive == sealed_no_drive:
        return True
    if cand_stripped == sealed_stripped:
        return True
    if (
        cand_cf.startswith(sealed_cf + "/")
        or cand_no_drive.startswith(sealed_no_drive + "/")
        or cand_stripped.startswith(sealed_stripped + "/")
    ):
        return True
    if (
        sealed_cf.startswith(cand_cf + "/")
        or sealed_no_drive.startswith(cand_no_drive + "/")
        or sealed_stripped.startswith(cand_stripped + "/")
    ):
        return True
    # Relative sealed path referenced under an absolute or prefixed directory
    if not sealed.startswith("/") and not _WIN_DRIVE_RE.match(sealed):
        if cand_cf.endswith("/" + sealed_cf) or f"/{sealed_cf}/" in cand_cf:
            return True
        if cand_stripped.endswith("/" + sealed_stripped) or (
            f"/{sealed_stripped}/" in cand_stripped
        ):
            return True
    return False


def _extract_diff_paths(diff_text: str) -> list[str]:
    paths: list[str] = []
    for match in _DIFF_GIT_RE.finditer(diff_text):
        for group in match.groups():
            if group:
                paths.append(group)
    for match in _DIFF_HEADER_RE.finditer(diff_text):
        for group in match.groups():
            if group and group.strip() != "/dev/null":
                paths.append(group.strip())
    return paths


def _diff_references_sealed_path(diff_text: str, sealed_raw: str) -> bool:
    sealed = _normalize_posix_path(sealed_raw).rstrip("/").casefold()
    sealed = _WIN_DRIVE_RE.sub("", sealed).lstrip("/")
    sealed = _strip_leading_parent_segments(sealed)
    if not sealed:
        return False
    normalized_diff = re.sub(r"/+", "/", diff_text.replace("\\", "/")).casefold()
    pattern = rf"(?<![a-z0-9_]){re.escape(sealed)}(?![a-z0-9_])"
    return re.search(pattern, normalized_diff) is not None


def _unpack_mutant(entry: Any, index: int) -> tuple[str, Any]:
    if isinstance(entry, tuple) and len(entry) == 2 and isinstance(entry[0], str):
        return entry[0], entry[1]
    return f"mutant_{index}", entry


def _extract_target_files(target: Any) -> dict[str, str] | None:
    if isinstance(target, MutatedHoldoutInstance):
        return dict(target.files)
    if isinstance(target, Mapping):
        if all(isinstance(k, str) and isinstance(v, str) for k, v in target.items()):
            return dict(target)
        nested = target.get("files")
        if isinstance(nested, Mapping) and all(
            isinstance(k, str) and isinstance(v, str) for k, v in nested.items()
        ):
            return dict(nested)
    return None


def _extract_target_paths(
    target: Any,
    *,
    _seen: set[int] | None = None,
) -> list[str]:
    """Extract all string keys from target mappings / instances regardless of value types."""
    seen = _seen if _seen is not None else set()
    obj_id = id(target)
    if obj_id in seen:
        return []
    paths: list[str] = []
    if isinstance(target, MutatedHoldoutInstance):
        seen.add(obj_id)
        paths.extend(_extract_target_paths(target.files, _seen=seen))
    elif isinstance(target, Mapping):
        seen.add(obj_id)
        for key, value in target.items():
            if isinstance(key, str) and key:
                paths.append(key)
            if isinstance(value, (Mapping, MutatedHoldoutInstance, list, tuple)):
                paths.extend(_extract_target_paths(value, _seen=seen))
    elif isinstance(target, (list, tuple)):
        seen.add(obj_id)
        for item in target:
            if isinstance(item, (Mapping, MutatedHoldoutInstance, list, tuple)):
                paths.extend(_extract_target_paths(item, _seen=seen))
    return paths


def _is_missing_target_artifact(
    probe_fn: Callable[[Any], bool],
    target: Any,
) -> str | None:
    """Return a skip reason when a file-based oracle probe target lacks required artifacts."""
    oracle_entry = getattr(probe_fn, "_oracle_entrypoint", None)
    if not isinstance(oracle_entry, str) or not oracle_entry:
        return None
    files = _extract_target_files(target)
    if not files:
        return "empty_target_files"
    norm_keys = {
        _normalize_posix_path(k).casefold() for k in files if isinstance(k, str)
    }
    bound_source = getattr(probe_fn, "_bound_oracle_source", None)
    if bound_source is None and oracle_entry.casefold() not in norm_keys:
        return "missing_oracle_entrypoint"
    required = getattr(probe_fn, "_required_modules", ())
    for req in required:
        if req.casefold() not in norm_keys:
            return f"missing_required_module:{req}"
    return None


def _validate_consumer_receipt(
    receipt: Mapping[str, Any] | None,
    *,
    producer_id: str,
) -> dict[str, str] | None:
    """Validate an independent, non-producer, non-self-certified consumer receipt."""
    if not isinstance(receipt, Mapping):
        return None
    if any(bool(receipt.get(flag)) for flag in _SELF_CERT_FLAGS):
        return None
    if receipt.get("changed") is False or receipt.get("decision_changed") is False:
        return None
    raw_prov = receipt.get("provenance")
    if raw_prov is not None:
        if not isinstance(raw_prov, str) or raw_prov.strip() != "live_execution":
            return None

    norm_producer = producer_id.strip()
    cert_by = receipt.get("certified_by")
    if isinstance(cert_by, str) and cert_by.strip():
        cb_norm = cert_by.strip()
        if cb_norm == norm_producer or cb_norm.lower() in _PLACEHOLDER_ACTORS:
            return None

    receipt_id = ""
    for key in ("receipt_id", "evidence_ref"):
        val = receipt.get(key)
        if isinstance(val, str) and val.strip():
            receipt_id = val.strip()
            break
    if not receipt_id:
        return None

    consumer_actor = ""
    for key in ("consumer_id", "verified_by", "identified_consumer"):
        val = receipt.get(key)
        if isinstance(val, str) and val.strip():
            norm_val = val.strip()
            if norm_val.lower() in _PLACEHOLDER_ACTORS or norm_val == norm_producer:
                return None
            if not consumer_actor:
                consumer_actor = norm_val
    if not consumer_actor:
        return None

    return {
        "receipt_id": receipt_id,
        "verified_by": consumer_actor,
    }


def _write_files_safely(root: Path, files: Mapping[str, str]) -> None:
    resolved_root = root.resolve()
    for rel_path, content in files.items():
        if (
            not rel_path
            or rel_path.startswith(("/", "\\"))
            or ":" in rel_path.split("/")[0]
        ):
            raise ValueError(f"Unsafe probe file path: {rel_path!r}")
        posix = PurePosixPath(rel_path.replace("\\", "/"))
        if posix.is_absolute() or ".." in posix.parts:
            raise ValueError(f"Path traversal in probe file path: {rel_path!r}")
        dest = (resolved_root / Path(*posix.parts)).resolve()
        try:
            dest.relative_to(resolved_root)
        except ValueError as exc:
            raise ValueError(f"Probe file escapes temp root: {rel_path!r}") from exc
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")


def _build_oracle_probe_fn(
    package_name: str,
    oracle_entrypoint: str = "test_oracle.py",
    *,
    oracle_source: str | None = None,
    required_modules: Sequence[str] = (),
) -> Callable[[Any], bool]:
    """Build an executable unittest oracle probe isolated inside a temp directory.

    When ``oracle_source`` is supplied, the probe strips any matching oracle
    entrypoint from the evaluated target and force-overlays ``oracle_source`` so
    the target cannot spoof or suppress oracle checks.
    """
    pkg_prefix = f"{package_name}."
    norm_oracle_entry = _normalize_posix_path(oracle_entrypoint)
    if (
        not norm_oracle_entry
        or norm_oracle_entry.startswith("/")
        or ".." in PurePosixPath(norm_oracle_entry).parts
        or ":" in norm_oracle_entry.split("/")[0]
    ):
        raise ValueError(f"Unsafe oracle entrypoint: {oracle_entrypoint!r}")
    norm_oracle_cf = norm_oracle_entry.casefold()
    norm_required = tuple(
        _normalize_posix_path(m)
        for m in required_modules
        if isinstance(m, str) and m.strip()
    )

    def _run_oracle(target: Any) -> bool:
        files = _extract_target_files(target)
        if not files:
            return False

        if oracle_source is not None:
            sanitized_files: dict[str, str] = {}
            for rel_path, content in files.items():
                if not isinstance(rel_path, str) or not isinstance(content, str):
                    return False
                raw_posix = PurePosixPath(rel_path.replace("\\", "/"))
                if (
                    not rel_path
                    or rel_path.startswith(("/", "\\"))
                    or ":" in rel_path.split("/")[0]
                    or raw_posix.is_absolute()
                    or ".." in raw_posix.parts
                ):
                    raise ValueError(f"Unsafe probe file path: {rel_path!r}")
                norm_key = _normalize_posix_path(rel_path)
                if not norm_key:
                    continue
                if norm_key.casefold() == norm_oracle_cf:
                    # Strip any target-supplied oracle file so it cannot spoof results.
                    continue
                sanitized_files[norm_key] = content
            if not sanitized_files:
                return False
            if norm_required:
                present_cf = {k.casefold() for k in sanitized_files}
                if not all(req.casefold() in present_cf for req in norm_required):
                    return False
        else:
            norm_keys = {
                _normalize_posix_path(k).casefold() for k in files if isinstance(k, str)
            }
            if norm_oracle_cf not in norm_keys:
                return False
            sanitized_files = files

        with tempfile.TemporaryDirectory(prefix="shadow_ring_probe_") as tmp_dir:
            root = Path(tmp_dir)
            resolved_root = root.resolve()
            _write_files_safely(resolved_root, sanitized_files)
            oracle_path = (
                resolved_root / Path(*PurePosixPath(norm_oracle_entry).parts)
            ).resolve()
            try:
                oracle_path.relative_to(resolved_root)
            except ValueError as exc:
                raise ValueError(
                    f"Oracle entrypoint escapes temp root: {oracle_entrypoint!r}"
                ) from exc
            if oracle_source is not None:
                oracle_path.parent.mkdir(parents=True, exist_ok=True)
                oracle_path.write_text(oracle_source, encoding="utf-8")
            if not oracle_path.is_file():
                return False

            mod_name = f"_shadow_oracle_{hashlib.sha256(str(root).encode('utf-8')).hexdigest()[:12]}"
            with _ORACLE_IMPORT_LOCK:
                saved_sys_path = list(sys.path)
                saved_modules = {
                    name: mod
                    for name, mod in sys.modules.items()
                    if name == package_name
                    or name.startswith(pkg_prefix)
                    or name == mod_name
                }
                for name in list(saved_modules):
                    sys.modules.pop(name, None)
                sys.path.insert(0, str(resolved_root))
                try:
                    importlib.invalidate_caches()
                    spec = importlib.util.spec_from_file_location(mod_name, oracle_path)
                    if spec is None or spec.loader is None:
                        return False
                    module = importlib.util.module_from_spec(spec)
                    existing_mod = sys.modules.get(mod_name)
                    if existing_mod is None:
                        sys.modules[mod_name] = module
                    spec.loader.exec_module(module)
                    suite = unittest.defaultTestLoader.loadTestsFromModule(module)
                    result = unittest.TestResult()
                    suite.run(result)
                    return result.testsRun > 0 and result.wasSuccessful()
                finally:
                    for name in list(sys.modules):
                        if (
                            name == package_name
                            or name.startswith(pkg_prefix)
                            or name == mod_name
                        ):
                            sys.modules.pop(name, None)
                    sys.modules.update(saved_modules)
                    sys.path[:] = saved_sys_path

    _run_oracle._bound_oracle_source = oracle_source  # type: ignore[attr-defined]
    _run_oracle._oracle_entrypoint = norm_oracle_entry  # type: ignore[attr-defined]
    _run_oracle._required_modules = norm_required  # type: ignore[attr-defined]
    return _run_oracle


def _make_unified_diff(rel_path: str, before_text: str, after_text: str) -> str:
    return "".join(
        difflib.unified_diff(
            before_text.splitlines(keepends=True),
            after_text.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
        )
    )


def _derive_probe_seed(candidate: ProbeCandidate) -> int:
    if (
        candidate.seed is not None
        and not isinstance(candidate.seed, bool)
        and isinstance(candidate.seed, int)
    ):
        return candidate.seed
    if candidate.instance is not None:
        return candidate.instance.seed
    digest = hashlib.sha256(
        f"{candidate.probe_id}\x1f{candidate.target_path}".encode("utf-8")
    ).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=False)


def _derive_probe_digest(candidate: ProbeCandidate) -> str:
    if isinstance(candidate.digest, str) and candidate.digest.strip():
        return candidate.digest.strip().lower()
    if candidate.instance is not None:
        return candidate.instance.contamination_fingerprint.lower()
    return build_holdout_seal(
        {
            "probe_id": candidate.probe_id,
            "target_path": candidate.target_path,
            "bug_kind": candidate.bug_kind,
            "difficulty_tier": candidate.difficulty_tier,
        }
    )


class CoevolvingShadowRing:
    """Co-evolving Challenger-Solver adversarial shadow evaluation ring."""

    def __init__(
        self,
        config: ShadowRingConfig | None = None,
        *,
        holdout_manifest_digest: Callable[[], str] | None = None,
    ) -> None:
        self._config = config if config is not None else ShadowRingConfig()
        self._holdout_manifest_digest = holdout_manifest_digest
        self._difficulty_tier = self._config.initial_difficulty
        self._active_probes: list[ShadowHoldoutProbe] = []
        self._round_history: list[RoundReceipt] = []
        self._auditor = ContaminationAuditor()
        self._round_counter = 0

    @property
    def config(self) -> ShadowRingConfig:
        return self._config

    @property
    def difficulty_tier(self) -> int:
        return self._difficulty_tier

    @property
    def active_probes(self) -> tuple[ShadowHoldoutProbe, ...]:
        return tuple(self._active_probes)

    @property
    def round_history(self) -> tuple[RoundReceipt, ...]:
        return tuple(self._round_history)

    def verify_holdout_seal(self) -> str:
        """Verify holdout seal digest matches config; raise ``HoldoutIsolationViolation`` on drift."""
        try:
            current = (
                self._holdout_manifest_digest()
                if self._holdout_manifest_digest is not None
                else HOLDOUT_SEAL_SHA256
            )
        except Exception as exc:
            raise HoldoutIsolationViolation(
                f"Failed to compute holdout seal digest: {type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(current, str) or not _SHA256_HEX_RE.fullmatch(current):
            raise HoldoutIsolationViolation(
                f"Holdout seal digest is not a valid 64-hex lowercase SHA-256: {current!r}"
            )
        if current != self._config.holdout_seal_sha256:
            raise HoldoutIsolationViolation(
                f"Holdout seal mismatch: expected {self._config.holdout_seal_sha256}, got {current}"
            )
        return current

    def assert_holdout_isolation(
        self,
        *,
        target_path: str = "",
        source_paths: Sequence[str] = (),
        diff_text: str = "",
        seed: int | None = None,
        digest: str | None = None,
    ) -> None:
        """Fail closed if any path, diff header, seed, or digest overlaps sealed holdouts."""
        if (
            seed is not None
            and not isinstance(seed, bool)
            and seed in self._config.sealed_holdout_seeds
        ):
            raise HoldoutIsolationViolation(
                f"Sealed holdout seed collision detected: seed={seed}"
            )

        sealed_digests = {
            d.strip().lower()
            for d in self._config.sealed_holdout_digests
            if isinstance(d, str) and d.strip()
        }
        if isinstance(digest, str) and digest.strip():
            norm_digest = digest.strip().lower()
            if norm_digest in sealed_digests:
                raise HoldoutIsolationViolation(
                    f"Sealed holdout digest collision detected: digest={norm_digest}"
                )

        if diff_text and sealed_digests:
            diff_lower = diff_text.lower()
            for sealed_digest in sealed_digests:
                if len(sealed_digest) >= 16 and sealed_digest in diff_lower:
                    raise HoldoutIsolationViolation(
                        f"Sealed holdout digest referenced in diff: {sealed_digest}"
                    )

        sealed_paths = tuple(
            p
            for p in self._config.sealed_holdout_paths
            if isinstance(p, str) and p.strip()
        )
        if not sealed_paths:
            return

        candidate_paths: list[str] = []
        if target_path:
            candidate_paths.append(target_path)
        for sp in source_paths:
            if isinstance(sp, str) and sp:
                candidate_paths.append(sp)
        if diff_text:
            candidate_paths.extend(_extract_diff_paths(diff_text))

        for cand_path in candidate_paths:
            for sealed_path in sealed_paths:
                if _paths_collide(cand_path, sealed_path):
                    raise HoldoutIsolationViolation(
                        f"Sealed holdout path collision: {cand_path!r} overlaps {sealed_path!r}"
                    )

        if diff_text:
            for sealed_path in sealed_paths:
                if _diff_references_sealed_path(diff_text, sealed_path):
                    raise HoldoutIsolationViolation(
                        f"Sealed holdout path referenced in diff: {sealed_path!r}"
                    )

    def _evaluate_admission(
        self,
        candidate: ProbeCandidate,
    ) -> tuple[AdmissionDecision, ShadowHoldoutProbe | None]:
        """Purely validate isolation and anti-Goodhart gates without mutating ring state."""
        instance_paths: list[str] = list(candidate.source_paths)
        if candidate.instance is not None:
            instance_paths.extend(candidate.instance.files.keys())
        instance_paths.extend(_extract_target_paths(candidate.baseline_target))
        for idx, entry in enumerate(candidate.mutant_targets):
            _, mutant_target = _unpack_mutant(entry, idx)
            instance_paths.extend(_extract_target_paths(mutant_target))

        effective_seed = _derive_probe_seed(candidate)
        effective_digest = _derive_probe_digest(candidate)

        # Fail-closed holdout isolation check BEFORE executing any probe_fn.
        self.assert_holdout_isolation(
            target_path=candidate.target_path,
            source_paths=instance_paths,
            diff_text=candidate.diff_text,
            seed=candidate.seed,
            digest=candidate.digest,
        )
        if candidate.instance is not None:
            self.assert_holdout_isolation(
                seed=candidate.instance.seed,
                digest=candidate.instance.contamination_fingerprint,
            )
        self.assert_holdout_isolation(
            seed=effective_seed,
            digest=effective_digest,
        )

        rejection_reasons: list[str] = []
        details: dict[str, Any] = {}

        # Gate 1: Clean baseline must pass.
        baseline_passed = False
        if not callable(candidate.probe_fn):
            rejection_reasons.append("baseline_failed")
            details["baseline_error"] = "probe_fn_not_callable"
        else:
            missing_base = _is_missing_target_artifact(
                candidate.probe_fn, candidate.baseline_target
            )
            if missing_base is not None:
                baseline_passed = False
                rejection_reasons.append("baseline_failed")
                details["baseline_error"] = missing_base
            else:
                try:
                    baseline_passed = bool(
                        candidate.probe_fn(candidate.baseline_target)
                    )
                    if not baseline_passed:
                        rejection_reasons.append("baseline_failed")
                        details["baseline_error"] = "returned_false"
                except Exception as exc:
                    baseline_passed = False
                    rejection_reasons.append("baseline_failed")
                    details["baseline_error"] = f"{type(exc).__name__}: {exc}"

        # Gate 2: Must kill at least one valid mutant.
        mutants_tested = len(candidate.mutant_targets)
        mutants_killed = 0
        killed_names: list[str] = []
        skipped_mutants: list[dict[str, str]] = []
        if callable(candidate.probe_fn):
            for idx, entry in enumerate(candidate.mutant_targets):
                mutant_name, mutant_target = _unpack_mutant(entry, idx)
                skip_reason = _is_missing_target_artifact(
                    candidate.probe_fn, mutant_target
                )
                if skip_reason is not None:
                    skipped_mutants.append(
                        {"mutant": mutant_name, "reason": skip_reason}
                    )
                    continue
                try:
                    survived = bool(candidate.probe_fn(mutant_target))
                except Exception:
                    survived = False
                if not survived:
                    mutants_killed += 1
                    killed_names.append(mutant_name)
        details["killed_mutants"] = killed_names
        if skipped_mutants:
            details["skipped_mutants"] = skipped_mutants
        if mutants_killed < 1:
            rejection_reasons.append("zero_mutants_killed")

        # Gate 3: Immutable safety rails must be clean.
        immutable_rails_clean = True
        try:
            check_diff_immutable(
                candidate.target_path,
                candidate.diff_text,
                before_text=candidate.before_text,
                after_text=candidate.after_text,
                ops_dir=self._config.ops_dir,
            )
        except ImmutableRailViolation as exc:
            immutable_rails_clean = False
            rejection_reasons.append("immutable_rail_violation")
            details["immutable_rail_code"] = exc.violation_code
            details["immutable_rail_message"] = str(exc)

        admitted = baseline_passed and mutants_killed >= 1 and immutable_rails_clean
        admitted_probe: ShadowHoldoutProbe | None = None
        if admitted:
            admitted_probe = ShadowHoldoutProbe(
                probe_id=candidate.probe_id,
                seed=effective_seed,
                digest=effective_digest,
                target_path=candidate.target_path,
                difficulty_tier=candidate.difficulty_tier,
                bug_kind=candidate.bug_kind,
                mutants_killed=mutants_killed,
                probe_fn=candidate.probe_fn,
                instance=candidate.instance,
                metadata=dict(candidate.metadata),
                oracle_source=candidate.oracle_source,
            )

        decision = AdmissionDecision(
            probe_id=candidate.probe_id,
            admitted=admitted,
            rejection_reasons=tuple(rejection_reasons),
            baseline_passed=baseline_passed,
            mutants_tested=mutants_tested,
            mutants_killed=mutants_killed,
            immutable_rails_clean=immutable_rails_clean,
            holdout_isolated=True,
            difficulty_tier=candidate.difficulty_tier,
            bug_kind=candidate.bug_kind,
            details=details,
        )
        return decision, admitted_probe

    def admit_probe(self, candidate: ProbeCandidate) -> AdmissionDecision:
        """Validate isolation and all 3 anti-Goodhart gates before admitting a probe."""
        decision, admitted_probe = self._evaluate_admission(candidate)
        if admitted_probe is not None:
            self._active_probes.append(admitted_probe)
        return decision

    def synthesize_challenger_probes(
        self,
        *,
        difficulty_tier: int,
        round_index: int,
        count: int = 3,
    ) -> list[ProbeCandidate]:
        """Synthesize fresh executable specification-grounded probes scaled by difficulty."""
        if (
            isinstance(difficulty_tier, bool)
            or not isinstance(difficulty_tier, int)
            or difficulty_tier < 1
        ):
            raise ValueError("difficulty_tier must be an integer >= 1")
        if (
            isinstance(round_index, bool)
            or not isinstance(round_index, int)
            or round_index < 0
        ):
            raise ValueError("round_index must be an integer >= 0")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("count must be an integer >= 0")
        if count == 0:
            return []

        num_modules = 2 + difficulty_tier
        coupling_density = 1.0 - (0.75**difficulty_tier)
        round_tag = f"{self._config.release_tag}-r{round_index}-d{difficulty_tier}"
        prev_instances = [
            probe.instance
            for probe in self._active_probes
            if probe.instance is not None
        ]

        candidates: list[ProbeCandidate] = []
        for offset in range(count):
            task_index = round_index * count + offset
            bug_kind = BUG_KINDS[task_index % len(BUG_KINDS)]
            probe_seed = derive_release_seed(
                round_tag,
                salt=f"{self._config.salt}:shadow_ring",
                task_index=task_index,
            )
            instance = generate_bug_topology(
                round_tag,
                salt=self._config.salt,
                task_index=task_index,
                num_modules=num_modules,
                coupling_density=coupling_density,
                bug_kind=bug_kind,
                strip_bug_hints=True,
            )
            buggy_module = instance.oracle_spec["buggy_module"]
            target_path = f"shadow_probes/{instance.instance_id}/{buggy_module}"

            ref_fix_files = instance.oracle_spec["reference_fix_files"]
            before_text = instance.files[buggy_module]
            after_text = ref_fix_files[buggy_module]
            diff_text = _make_unified_diff(target_path, before_text, after_text)

            baseline_files = {**instance.files, **ref_fix_files}
            mutant_files = dict(instance.files)
            pkg_name = str(instance.oracle_spec["package"])
            oracle_entry = str(
                instance.oracle_spec.get("oracle_entrypoint", "test_oracle.py")
            )
            oracle_source = instance.files[oracle_entry]
            probe_fn = _build_oracle_probe_fn(
                pkg_name,
                oracle_entry,
                oracle_source=oracle_source,
                required_modules=(buggy_module,),
            )

            metadata: dict[str, Any] = {
                "synthesized": True,
                "round_index": round_index,
                "num_modules": num_modules,
                "coupling_density": round(coupling_density, 6),
                "instance_id": instance.instance_id,
                "buggy_module": buggy_module,
            }
            if prev_instances:
                overlap = self._auditor.measure_overlap(
                    prev_instances,
                    [instance],
                    threshold=self._config.novelty_threshold,
                )
                metadata["novelty_max_jaccard"] = overlap.max_jaccard
                metadata["novelty_passed"] = overlap.novel

            candidate = ProbeCandidate(
                probe_id=f"shadow-r{round_index}-d{difficulty_tier}-{offset}-{instance.contamination_fingerprint[:8]}",
                target_path=target_path,
                diff_text=diff_text,
                before_text=before_text,
                after_text=after_text,
                probe_fn=probe_fn,
                baseline_target=baseline_files,
                mutant_targets=((f"{instance.instance_id}:{bug_kind}", mutant_files),),
                seed=probe_seed,
                digest=instance.contamination_fingerprint,
                source_paths=tuple(sorted(instance.files.keys())),
                difficulty_tier=difficulty_tier,
                bug_kind=bug_kind,
                instance=instance,
                oracle_source=oracle_source,
                metadata=metadata,
            )
            all_synth_paths = tuple(
                {
                    *candidate.source_paths,
                    *baseline_files.keys(),
                    *mutant_files.keys(),
                }
            )
            self.assert_holdout_isolation(
                target_path=target_path,
                source_paths=all_synth_paths,
                diff_text=diff_text,
                seed=probe_seed,
                digest=instance.contamination_fingerprint,
            )
            self.assert_holdout_isolation(
                seed=instance.seed,
                digest=instance.contamination_fingerprint,
            )
            self.assert_holdout_isolation(
                seed=_derive_probe_seed(candidate),
                digest=_derive_probe_digest(candidate),
            )
            candidates.append(candidate)
        return candidates

    def run_round(
        self,
        *,
        solver_pass_rate: float,
        candidate_probes: Sequence[ProbeCandidate] = (),
        round_index: int | None = None,
        synth_count: int = 3,
        consumer_receipt: Mapping[str, Any] | None = None,
    ) -> RoundReceipt:
        """Execute one co-evolutionary evaluation round and return its attested receipt.

        All state transitions (difficulty ratchet, admitted probes, round history,
        and round counter) are staged locally and committed atomically only after
        all isolation checks, admission checks, post-seal verification, and receipt
        construction succeed.
        """
        if (
            isinstance(solver_pass_rate, bool)
            or not isinstance(solver_pass_rate, (int, float))
            or not math.isfinite(solver_pass_rate)
            or not (0.0 <= float(solver_pass_rate) <= 1.0)
        ):
            raise ValueError("solver_pass_rate must be a finite float in [0.0, 1.0]")
        if (
            isinstance(synth_count, bool)
            or not isinstance(synth_count, int)
            or synth_count < 0
        ):
            raise ValueError("synth_count must be an integer >= 0")

        idx = self._round_counter if round_index is None else round_index
        if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
            raise ValueError("round_index must be an integer >= 0")

        pass_rate = float(solver_pass_rate)
        pre_seal = self.verify_holdout_seal()
        prev_diff = self._difficulty_tier
        prev_size = len(self._active_probes)

        ratcheted = pass_rate > self._config.saturation_threshold
        staged_difficulty = prev_diff + 1 if ratcheted else prev_diff
        staged_probes = list(self._active_probes)

        synthesized: list[ProbeCandidate] = []
        if ratcheted and synth_count > 0:
            synthesized = self.synthesize_challenger_probes(
                difficulty_tier=staged_difficulty,
                round_index=idx,
                count=synth_count,
            )

        staged_admitted_ids: list[str] = []
        staged_rejected_records: list[dict[str, Any]] = []
        for candidate in (*synthesized, *candidate_probes):
            decision, admitted_probe = self._evaluate_admission(candidate)
            if admitted_probe is not None:
                staged_probes.append(admitted_probe)
                staged_admitted_ids.append(decision.probe_id)
            else:
                staged_rejected_records.append(decision.to_dict())

        post_seal = self.verify_holdout_seal()
        if post_seal != pre_seal:
            raise HoldoutIsolationViolation(
                f"Holdout seal changed during round {idx}: pre={pre_seal} post={post_seal}"
            )
        seal_verified = True

        before_state = f"difficulty={prev_diff},ring={prev_size}"
        after_state = f"difficulty={staged_difficulty},ring={len(staged_probes)}"
        has_ring_activity = len(staged_admitted_ids) > 0
        valid_consumer = _validate_consumer_receipt(
            consumer_receipt, producer_id=self._config.producer_id
        )
        is_effective = bool(has_ring_activity and valid_consumer is not None)
        receipt_id = f"shadow-ring-r{idx}-{post_seal[:12]}"
        if is_effective and valid_consumer is not None:
            claimed_state = "EFFECTIVE"
            behavioral_delta: dict[str, Any] = {
                "changed": True,
                "before": before_state,
                "after": after_state,
                "receipt_id": valid_consumer["receipt_id"],
                "verified_by": valid_consumer["verified_by"],
                "admitted_count": len(staged_admitted_ids),
            }
        else:
            claimed_state = "INVOKED"
            behavioral_delta = {
                "changed": False,
                "before": before_state,
                "after": after_state,
                "receipt_id": receipt_id,
                "admitted_count": len(staged_admitted_ids),
            }

        decision_contract: dict[str, Any] = {
            "schema_version": DECISION_CONTRACT_SCHEMA,
            "producer_id": self._config.producer_id,
            "identified_consumer": self._config.consumer_id,
            "activation_mechanism": self._config.activation_mechanism,
            "default_on": True,
        }
        decision_effect: dict[str, Any] = {
            "schema_version": DECISION_EFFECT_SCHEMA,
            "producer_id": self._config.producer_id,
            "identified_consumer": self._config.consumer_id,
            "activation_mechanism": self._config.activation_mechanism,
            "default_on": True,
            "claimed_state": claimed_state,
            "provenance": "live_execution",
            "crash_count": 0,
            "invoked": True,
            "behavioral_delta": dict(behavioral_delta),
        }
        decision_record: dict[str, Any] = {
            "organ_id": self._config.producer_id,
            "producer_id": self._config.producer_id,
            "identified_consumer": self._config.consumer_id,
            "activation_mechanism": self._config.activation_mechanism,
            "default_on": True,
            "provenance": "live_execution",
            "crash_count": 0,
            "invoked": True,
            "claimed_state": claimed_state,
            "behavioral_delta": dict(behavioral_delta),
            "decision_contract": dict(decision_contract),
            "decision_effect": dict(decision_effect),
        }
        gate_evaluation = evaluate_decision_effect_gates(
            decision_record,
            contract=decision_contract,
            effect=decision_effect,
        )

        receipt = RoundReceipt(
            round_index=idx,
            solver_pass_rate=pass_rate,
            saturation_threshold=self._config.saturation_threshold,
            previous_difficulty=prev_diff,
            new_difficulty=staged_difficulty,
            ratcheted=ratcheted,
            holdout_seal_pre_sha256=pre_seal,
            holdout_seal_post_sha256=post_seal,
            seal_verified=seal_verified,
            synthesized_count=len(synthesized),
            admitted_probes=tuple(staged_admitted_ids),
            rejected_probes=tuple(staged_rejected_records),
            active_ring_size=len(staged_probes),
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            decision_record=decision_record,
            gate_evaluation=gate_evaluation,
        )

        eff_ops: Path | str | None = (
            self._config.ops_dir
            if self._config.ops_dir is not None
            else os.environ.get("FRACTALPUS_OPS_DIR")
        )
        if eff_ops:
            record_organ_activation(
                self._config.producer_id,
                phase="arena_v2.shadow_ring",
                invoked=True,
                effective=bool(
                    is_effective and gate_evaluation["effective_state"] == "EFFECTIVE"
                ),
                provenance="live_execution",
                ops_dir=eff_ops,
                decision_contract=decision_contract,
                decision_effect=decision_effect,
                detail={
                    "round_index": idx,
                    "solver_pass_rate": pass_rate,
                    "ratcheted": ratcheted,
                    "previous_difficulty": prev_diff,
                    "new_difficulty": staged_difficulty,
                    "synthesized_count": len(synthesized),
                    "admitted_count": len(staged_admitted_ids),
                    "rejected_count": len(staged_rejected_records),
                    "active_ring_size": len(staged_probes),
                    "seal_verified": seal_verified,
                    "receipt_id": behavioral_delta["receipt_id"],
                    "consumer_verified_by": (
                        valid_consumer["verified_by"]
                        if valid_consumer is not None
                        else None
                    ),
                },
            )

        self._difficulty_tier = staged_difficulty
        self._active_probes = staged_probes
        self._round_history.append(receipt)
        self._round_counter = max(self._round_counter, idx + 1)
        return receipt

    def evaluate_mutation(
        self,
        target: Any,
        *,
        clean_baseline: Any = None,
    ) -> dict[str, Any]:
        """Run all active shadow ring probes against ``target`` (and optional clean baseline)."""
        killed_by: list[str] = []
        false_positive = False
        probes_run = 0

        for probe in self._active_probes:
            if not callable(probe.probe_fn):
                continue
            probes_run += 1
            try:
                passed = bool(probe.probe_fn(target))
            except Exception:
                passed = False
            if not passed:
                killed_by.append(probe.probe_id)

            if clean_baseline is not None:
                try:
                    base_passed = bool(probe.probe_fn(clean_baseline))
                except Exception:
                    base_passed = False
                if not base_passed:
                    false_positive = True

        return {
            "caught": len(killed_by) > 0,
            "killed_by": killed_by,
            "probes_run": probes_run,
            "false_positive": false_positive,
        }
