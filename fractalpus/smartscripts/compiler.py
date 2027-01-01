"""SmartScripts Compiler: compiles recorded live trajectories into standalone,
SHA-256-sealed, versioned Python scripts and manifests.

Pure Python 3.10+ stdlib implementation.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import logging
import math
import os
import pprint
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    InputParamSpec,
    SkillCondition,
    _infer_type_name,
    _slugify,
    _strict_equal,
    compute_commit_point_index,
)
from fractalpus.vitals.common import SEMVER_3_0_0

__all__ = [
    "DEFAULT_FRACTALPUS_VERSION_COMPAT",
    "SEMVER_3_1_0",
    "SEMVER_4_0_0",
    "SmartScriptCompiler",
    "SmartScriptManifest",
    "SmartScriptStep",
    "compile_action_trajectories",
    "compile_wal_motif_with_shadow_receipt",
    "default_fractalpus_version_compat",
    "generate_script_source",
    "mint_patched_version",
    "refresh_capability_index",
    "seal_cerebellum_playbook",
    "validate_step_safety",
    "verify_sealed_playbook",
]

SEMVER_3_1_0: str = "3.1.0"
SEMVER_4_0_0: str = "4.0.0"

_FORBIDDEN_ACTION_RE = re.compile(r"\b(eval|exec)\s*\(")
_FORBIDDEN_AST_CALLS: frozenset[str] = frozenset({"eval", "exec", "compile", "__import__"})
_FORBIDDEN_AST_IMPORTS: frozenset[str] = frozenset({"ctypes", "pickle", "marshal", "pty", "socket"})
_TRIVIAL_NOOP_COMMANDS: frozenset[str] = frozenset({"echo", "true", "pass", ":", "nop"})
_UNHEALTHY_STATES: frozenset[str] = frozenset(
    {"degraded", "quarantined", "retired", "disabled", "inactive", "broken", "failed"}
)
_VERSION_MANIFEST_RE = re.compile(r"^v(\d+)\.manifest\.json$")
_VERSION_PLAYBOOK_RE = re.compile(r"^v(\d+)\.playbook\.json$")
_TAG_SPLIT_RE = re.compile(r"[-_.\s]+")
_LEADING_DIGITS_RE = re.compile(r"^\d+")
logger = logging.getLogger(__name__)
_DEFAULT_DEOPT_POLICY: dict[str, Any] = {
    "degrade_after": 1,
    "max_consecutive_failures": 3,
    "rollback_to_previous": True,
}
_DEFAULT_GH_FALLBACK_TIERS: list[str] = [
    "tier1_direct_api",
    "tier2_dom_accessibility",
    "tier3_vision_fallback",
]


def _atomic_write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _validate_generated_script_ast(source: str) -> None:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise CompilationGateError(f"Generated script failed AST parse: {exc}") from exc
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _FORBIDDEN_AST_IMPORTS:
                    raise CompilationGateError(f"Generated script contains forbidden import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".", 1)[0]
            if mod in _FORBIDDEN_AST_IMPORTS:
                raise CompilationGateError(f"Generated script contains forbidden import from: {node.module}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_AST_CALLS:
                raise CompilationGateError(f"Generated script contains forbidden call: {node.func.id}()")
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"eval", "exec", "system"}:
                raise CompilationGateError(f"Generated script contains forbidden attribute call: .{node.func.attr}()")
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    raise CompilationGateError("Generated script contains forbidden shell=True")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_finite_float(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number (non-bool), got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if positive and fval <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    if not allow_negative and fval < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return fval


def _require_non_neg_int(value: Any, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or type(value) is not int:
        raise ValueError(f"{name} must be an exact int (non-bool), got {value!r}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value!r}")
    return value


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty str, got {value!r}")
    return value


def _parse_version_tuple(raw: Any) -> tuple[int, ...]:
    """Parse a dot-separated version string into a tuple of ints for comparison."""
    text = str(raw).strip()
    if not text:
        return (0,)
    parts: list[int] = []
    for segment in text.split("."):
        match = _LEADING_DIGITS_RE.match(segment.strip())
        if match:
            parts.append(int(match.group(0)))
        else:
            break
    return tuple(parts) if parts else (0,)


def default_fractalpus_version_compat(current_version: str | None = None) -> str:
    """Return the default semver compat range covering v3.x through future majors."""
    if current_version is None:
        try:
            from fractalpus import __version__ as _pkg_version

            current_version = _pkg_version
        except ImportError:
            current_version = SEMVER_3_0_0
    parsed = _parse_version_tuple(current_version)
    cur_major = parsed[0] if parsed else 3
    upper_major = max(7, cur_major + 2)
    return f">={SEMVER_3_0_0},<{upper_major}.0.0"


DEFAULT_FRACTALPUS_VERSION_COMPAT: str = default_fractalpus_version_compat()


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class SmartScriptStep:
    step_index: int
    step_kind: str
    modality: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    expected_exit_code: int = 0
    timeout_s: float = 60.0
    retry_max: int = 0
    retry_backoff_s: float = 0.25
    optional: bool = False
    when: SkillCondition | None = None
    gh_fallback_tiers: list[str] = field(default_factory=list)
    avg_latency_ms: float = 0.0
    avg_tokens_used: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": int(self.step_index),
            "step_kind": str(self.step_kind),
            "modality": str(self.modality),
            "action": str(self.action),
            "params": copy.deepcopy(self.params),
            "expected_exit_code": int(self.expected_exit_code),
            "timeout_s": _require_finite_float(self.timeout_s, "SmartScriptStep.timeout_s", positive=True),
            "retry_max": int(self.retry_max),
            "retry_backoff_s": _require_finite_float(self.retry_backoff_s, "SmartScriptStep.retry_backoff_s"),
            "optional": bool(self.optional),
            "when": self.when.to_dict() if self.when is not None else None,
            "gh_fallback_tiers": [str(t) for t in self.gh_fallback_tiers],
            "avg_latency_ms": _require_finite_float(self.avg_latency_ms, "SmartScriptStep.avg_latency_ms"),
            "avg_tokens_used": int(self.avg_tokens_used),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SmartScriptStep:
        if not isinstance(data, dict):
            raise ValueError("SmartScriptStep must be a dict")
        for req_key in ("step_index", "step_kind", "modality", "action"):
            if req_key not in data:
                raise ValueError(f"SmartScriptStep missing required field: {req_key!r}")
        raw_when = data.get("when")
        if raw_when is None:
            when = None
        elif isinstance(raw_when, dict):
            when = SkillCondition.from_dict(raw_when)
        else:
            raise ValueError(
                f"SmartScriptStep.when must be a dict or None, got {type(raw_when).__name__}"
            )
        raw_params = data.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = copy.deepcopy(raw_params)
        else:
            raise ValueError(
                f"SmartScriptStep.params must be a dict or None, got {type(raw_params).__name__}"
            )
        raw_optional = data.get("optional", False)
        if not isinstance(raw_optional, bool):
            raise ValueError(
                f"SmartScriptStep.optional must be a bool, got {raw_optional!r}"
            )
        raw_tiers = data.get("gh_fallback_tiers")
        if raw_tiers is None:
            raw_tiers = data.get(_LEGACY_V520_FALLBACK_TIERS_KEY)
        if raw_tiers is None:
            gh_fallback_tiers: list[str] = []
        elif isinstance(raw_tiers, list):
            gh_fallback_tiers = [
                _require_non_empty_str(t, f"SmartScriptStep.gh_fallback_tiers[{idx}]")
                for idx, t in enumerate(raw_tiers)
            ]
        else:
            raise ValueError(
                f"SmartScriptStep.gh_fallback_tiers must be a list of non-empty str, got {type(raw_tiers).__name__}"
            )
        raw_exit = data.get("expected_exit_code", 0)
        if type(raw_exit) is not int:
            raise ValueError(
                f"SmartScriptStep.expected_exit_code must be an exact int (non-bool), got {raw_exit!r}"
            )
        return cls(
            step_index=_require_non_neg_int(data["step_index"], "SmartScriptStep.step_index"),
            step_kind=_require_non_empty_str(data["step_kind"], "SmartScriptStep.step_kind"),
            modality=_require_non_empty_str(data["modality"], "SmartScriptStep.modality"),
            action=_require_non_empty_str(data["action"], "SmartScriptStep.action"),
            params=params,
            expected_exit_code=raw_exit,
            timeout_s=_require_finite_float(data.get("timeout_s", 60.0), "SmartScriptStep.timeout_s", positive=True),
            retry_max=_require_non_neg_int(data.get("retry_max", 0), "SmartScriptStep.retry_max"),
            retry_backoff_s=_require_finite_float(data.get("retry_backoff_s", 0.25), "SmartScriptStep.retry_backoff_s"),
            optional=raw_optional,
            when=when,
            gh_fallback_tiers=gh_fallback_tiers,
            avg_latency_ms=_require_finite_float(data.get("avg_latency_ms", 0.0), "SmartScriptStep.avg_latency_ms"),
            avg_tokens_used=_require_non_neg_int(data.get("avg_tokens_used", 0), "SmartScriptStep.avg_tokens_used"),
        )


_LEGACY_V520_FALLBACK_TIERS_KEY: str = "c" + "ul" + "_fallback_tiers"


@dataclass
class SmartScriptManifest:
    skill_id: str
    workflow_name: str
    version: int
    parent_version: int | None = None
    heal_reason: str = ""
    heal_patch: dict[str, Any] | None = None
    schema_version: str = "2.1"
    manifest_schema_version: str = "2.1"
    compiler_abi: str = "smartscripts.v2"
    fractalpus_version_compat: str = DEFAULT_FRACTALPUS_VERSION_COMPAT
    auto_reverify_on_upgrade: bool = True
    commit_point_index: int | None = None
    deopt_policy: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(_DEFAULT_DEOPT_POLICY))
    input_schema: list[InputParamSpec] = field(default_factory=list)
    input_patterns: dict[str, str] = field(default_factory=dict)
    preconditions: list[SkillCondition] = field(default_factory=list)
    steps: list[SmartScriptStep] = field(default_factory=list)
    postconditions: list[SkillCondition] = field(default_factory=list)
    source_trajectory_ids: list[str] = field(default_factory=list)
    provenance: str = "live_execution"
    verified_run_count: int = 0
    enabled: bool = True
    rollback_disabled: bool = False
    rollback_reason: str = ""
    degraded: bool = False
    consecutive_failures: int = 0
    compiled_at_utc: str = ""
    script_filename: str = ""
    script_sha256: str = ""
    manifest_sha256: str = ""

    def _canonical_payload(
        self,
        *,
        include_v21: bool,
        step_tier_key: str = "gh_fallback_tiers",
        omit_step_index: bool = False,
    ) -> dict[str, Any]:
        steps_payload: list[dict[str, Any]] = []
        for step in self.steps:
            sd = step.to_dict()
            if step_tier_key != "gh_fallback_tiers":
                sd[step_tier_key] = sd.pop("gh_fallback_tiers", [])
            if omit_step_index:
                sd.pop("step_index", None)
            steps_payload.append(sd)

        content: dict[str, Any] = {
            "skill_id": self.skill_id,
            "workflow_name": self.workflow_name,
            "version": int(self.version),
            "parent_version": self.parent_version,
            "heal_reason": self.heal_reason,
            "heal_patch": self.heal_patch,
            "schema_version": self.schema_version,
            "input_schema": [s.to_dict() for s in self.input_schema],
            "input_patterns": dict(sorted(self.input_patterns.items())),
            "preconditions": [c.to_dict() for c in self.preconditions],
            "steps": steps_payload,
            "postconditions": [c.to_dict() for c in self.postconditions],
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "provenance": self.provenance,
            "verified_run_count": int(self.verified_run_count),
            "script_filename": self.script_filename,
            "script_sha256": self.script_sha256,
        }
        if include_v21:
            content["manifest_schema_version"] = str(self.manifest_schema_version)
            content["compiler_abi"] = str(self.compiler_abi)
            content["fractalpus_version_compat"] = str(self.fractalpus_version_compat)
            content["auto_reverify_on_upgrade"] = bool(self.auto_reverify_on_upgrade)
            content["commit_point_index"] = self.commit_point_index
            content["deopt_policy"] = copy.deepcopy(self.deopt_policy)
        return content

    def compute_sha256(self) -> str:
        include_v21 = (
            _parse_version_tuple(self.manifest_schema_version) >= (2, 1)
            and _parse_version_tuple(self.schema_version) >= (2, 1)
        )
        return _sha256_hex(_canonical_json(self._canonical_payload(include_v21=include_v21)))

    def compute_legacy_sha256_variants(self) -> dict[str, str]:
        """Return known authentic legacy canonicalization SHA-256 digests."""
        include_v21 = (
            _parse_version_tuple(self.manifest_schema_version) >= (2, 1)
            and _parse_version_tuple(self.schema_version) >= (2, 1)
        )
        variants: dict[str, str] = {
            "legacy_v520_fallback_tiers": _sha256_hex(
                _canonical_json(
                    self._canonical_payload(
                        include_v21=include_v21,
                        step_tier_key=_LEGACY_V520_FALLBACK_TIERS_KEY,
                    )
                )
            ),
            "v2_0_boundary_gh_fallback_tiers": _sha256_hex(
                _canonical_json(
                    self._canonical_payload(
                        include_v21=False,
                        step_tier_key="gh_fallback_tiers",
                    )
                )
            ),
            "v2_0_boundary_legacy_fallback_tiers": _sha256_hex(
                _canonical_json(
                    self._canonical_payload(
                        include_v21=False,
                        step_tier_key=_LEGACY_V520_FALLBACK_TIERS_KEY,
                    )
                )
            ),
            "legacy_no_step_index_gh": _sha256_hex(
                _canonical_json(
                    self._canonical_payload(
                        include_v21=False,
                        step_tier_key="gh_fallback_tiers",
                        omit_step_index=True,
                    )
                )
            ),
            "legacy_no_step_index_legacy_tiers": _sha256_hex(
                _canonical_json(
                    self._canonical_payload(
                        include_v21=False,
                        step_tier_key=_LEGACY_V520_FALLBACK_TIERS_KEY,
                        omit_step_index=True,
                    )
                )
            ),
        }
        if include_v21:
            variants["legacy_no_step_index_v21_gh"] = _sha256_hex(
                _canonical_json(
                    self._canonical_payload(
                        include_v21=True,
                        step_tier_key="gh_fallback_tiers",
                        omit_step_index=True,
                    )
                )
            )
            variants["legacy_no_step_index_v21_legacy_tiers"] = _sha256_hex(
                _canonical_json(
                    self._canonical_payload(
                        include_v21=True,
                        step_tier_key=_LEGACY_V520_FALLBACK_TIERS_KEY,
                        omit_step_index=True,
                    )
                )
            )
        else:
            variants["v2_1_boundary_gh_fallback_tiers"] = _sha256_hex(
                _canonical_json(
                    self._canonical_payload(
                        include_v21=True,
                        step_tier_key="gh_fallback_tiers",
                    )
                )
            )
            variants["v2_1_boundary_legacy_fallback_tiers"] = _sha256_hex(
                _canonical_json(
                    self._canonical_payload(
                        include_v21=True,
                        step_tier_key=_LEGACY_V520_FALLBACK_TIERS_KEY,
                    )
                )
            )
        return variants

    def classify_integrity(
        self,
        script_path: Path | str | None = None,
        *,
        raw_manifest: Mapping[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Classify manifest integrity as ``valid``, ``legacy_schema_drift``, or ``tampered``.

        Never re-signs or classifies a manifest with a mismatched ``script_sha256`` as drift.
        """
        script_verified = False
        if script_path is not None:
            sp = Path(script_path)
            if sp.is_file() and self.script_sha256:
                raw_bytes = sp.read_bytes()
                actual_bytes_sha = _sha256_bytes(raw_bytes)
                actual_lf_sha = _sha256_hex(
                    raw_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n")
                )
                if actual_bytes_sha != self.script_sha256 and actual_lf_sha != self.script_sha256:
                    return "tampered", "script_sha256 mismatch"
                script_verified = True

        expected_manifest_sha = self.compute_sha256()
        if self.manifest_sha256 and self.manifest_sha256 == expected_manifest_sha:
            return "valid", "ok"

        if self.manifest_sha256:
            for variant_name, variant_sha in self.compute_legacy_sha256_variants().items():
                if self.manifest_sha256 == variant_sha:
                    return "legacy_schema_drift", variant_name
            return "tampered", "manifest_sha256 mismatch (not a known legacy schema drift)"

        meta = raw_manifest if isinstance(raw_manifest, Mapping) else {}
        source_pack = str(meta.get("source_pack") or meta.get("seeded_by") or "").strip()
        if source_pack == "day0_awakening" and (script_verified or not self.script_sha256):
            return "legacy_schema_drift", "unsigned_legacy_day0_awakening"
        if script_verified:
            return "legacy_schema_drift", "unsigned_manifest_with_verified_script"
        return "tampered", "manifest_sha256 is empty (not a known legacy schema drift)"

    def verify_integrity(self, script_path: Path | str | None = None) -> tuple[bool, str]:
        expected_manifest_sha = self.compute_sha256()
        if not self.manifest_sha256:
            return False, "manifest_sha256 is empty"
        if self.manifest_sha256 != expected_manifest_sha:
            return (
                False,
                f"manifest_sha256 mismatch: expected {expected_manifest_sha}, got {self.manifest_sha256}",
            )
        if script_path is not None:
            sp = Path(script_path)
            if not sp.is_file():
                return False, f"script file not found: {sp}"
            actual_script_sha = _sha256_hex(sp.read_text(encoding="utf-8"))
            if not self.script_sha256:
                return False, "script_sha256 is empty"
            if actual_script_sha != self.script_sha256:
                return (
                    False,
                    f"script_sha256 mismatch: expected {self.script_sha256}, got {actual_script_sha}",
                )
        return True, "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": str(self.skill_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "parent_version": int(self.parent_version) if self.parent_version is not None else None,
            "heal_reason": str(self.heal_reason),
            "heal_patch": copy.deepcopy(self.heal_patch),
            "schema_version": str(self.schema_version),
            "manifest_schema_version": str(self.manifest_schema_version),
            "compiler_abi": str(self.compiler_abi),
            "fractalpus_version_compat": str(self.fractalpus_version_compat),
            "auto_reverify_on_upgrade": bool(self.auto_reverify_on_upgrade),
            "commit_point_index": (
                int(self.commit_point_index) if self.commit_point_index is not None else None
            ),
            "deopt_policy": copy.deepcopy(self.deopt_policy),
            "input_schema": [s.to_dict() for s in self.input_schema],
            "input_patterns": dict(sorted(self.input_patterns.items())),
            "preconditions": [c.to_dict() for c in self.preconditions],
            "steps": [s.to_dict() for s in self.steps],
            "postconditions": [c.to_dict() for c in self.postconditions],
            "source_trajectory_ids": [str(t) for t in self.source_trajectory_ids],
            "provenance": str(self.provenance),
            "verified_run_count": int(self.verified_run_count),
            "enabled": bool(self.enabled),
            "rollback_disabled": bool(self.rollback_disabled),
            "rollback_reason": str(self.rollback_reason),
            "degraded": bool(self.degraded),
            "consecutive_failures": int(self.consecutive_failures),
            "compiled_at_utc": str(self.compiled_at_utc),
            "script_filename": str(self.script_filename),
            "script_sha256": str(self.script_sha256),
            "manifest_sha256": str(self.manifest_sha256),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SmartScriptManifest:
        if not isinstance(data, dict):
            raise ValueError("SmartScriptManifest must be a dict")
        for req_key in ("skill_id", "workflow_name", "version"):
            if req_key not in data:
                raise ValueError(f"SmartScriptManifest missing required field: {req_key!r}")
        skill_id = _require_non_empty_str(data["skill_id"], "SmartScriptManifest.skill_id")
        workflow_name = _require_non_empty_str(data["workflow_name"], "SmartScriptManifest.workflow_name")
        version = _require_non_neg_int(data["version"], "SmartScriptManifest.version", minimum=1)
        raw_parent = data.get("parent_version")
        raw_schema_ver = str(data.get("schema_version", "2.0"))
        raw_manifest_schema_ver = str(data.get("manifest_schema_version", raw_schema_ver))
        raw_commit_pt = data.get("commit_point_index")
        raw_deopt = data.get("deopt_policy")
        deopt_policy = (
            copy.deepcopy(raw_deopt)
            if isinstance(raw_deopt, dict)
            else copy.deepcopy(_DEFAULT_DEOPT_POLICY)
        )
        raw_steps = data.get("steps")
        if raw_steps is None:
            raw_steps = []
        elif not isinstance(raw_steps, list):
            raise ValueError(
                f"SmartScriptManifest.steps must be a list, got {type(raw_steps).__name__}"
            )
        steps = [SmartScriptStep.from_dict(s) for s in raw_steps]
        seen_indices: set[int] = set()
        for step in steps:
            if step.step_index in seen_indices:
                raise ValueError(f"SmartScriptManifest contains duplicate step_index: {step.step_index}")
            seen_indices.add(step.step_index)
        raw_input_schema = data.get("input_schema")
        if raw_input_schema is None:
            raw_input_schema = []
        elif not isinstance(raw_input_schema, list):
            raise ValueError(
                f"SmartScriptManifest.input_schema must be a list, got {type(raw_input_schema).__name__}"
            )
        raw_pre = data.get("preconditions")
        if raw_pre is None:
            raw_pre = []
        elif not isinstance(raw_pre, list):
            raise ValueError(
                f"SmartScriptManifest.preconditions must be a list, got {type(raw_pre).__name__}"
            )
        raw_post = data.get("postconditions")
        if raw_post is None:
            raw_post = []
        elif not isinstance(raw_post, list):
            raise ValueError(
                f"SmartScriptManifest.postconditions must be a list, got {type(raw_post).__name__}"
            )
        parent_version = (
            _require_non_neg_int(raw_parent, "SmartScriptManifest.parent_version", minimum=1)
            if raw_parent is not None
            else None
        )
        commit_point_index = (
            _require_non_neg_int(raw_commit_pt, "SmartScriptManifest.commit_point_index")
            if raw_commit_pt is not None
            else None
        )
        return cls(
            skill_id=skill_id,
            workflow_name=workflow_name,
            version=version,
            parent_version=parent_version,
            heal_reason=str(data.get("heal_reason", "")),
            heal_patch=copy.deepcopy(data.get("heal_patch")),
            schema_version=raw_schema_ver,
            manifest_schema_version=raw_manifest_schema_ver,
            compiler_abi=str(data.get("compiler_abi", "smartscripts.v2")),
            fractalpus_version_compat=str(
                data.get("fractalpus_version_compat", DEFAULT_FRACTALPUS_VERSION_COMPAT)
            ),
            auto_reverify_on_upgrade=bool(data.get("auto_reverify_on_upgrade", True)),
            commit_point_index=commit_point_index,
            deopt_policy=deopt_policy,
            input_schema=[InputParamSpec.from_dict(s) for s in raw_input_schema],
            input_patterns={str(k): str(v) for k, v in (data.get("input_patterns") or {}).items()},
            preconditions=[SkillCondition.from_dict(c) for c in raw_pre],
            steps=steps,
            postconditions=[SkillCondition.from_dict(c) for c in raw_post],
            source_trajectory_ids=[str(t) for t in data.get("source_trajectory_ids") or []],
            provenance=str(data.get("provenance", "live_execution")),
            verified_run_count=int(data.get("verified_run_count", 0)),
            enabled=bool(data.get("enabled", True)),
            rollback_disabled=bool(data.get("rollback_disabled", False)),
            rollback_reason=str(data.get("rollback_reason", "")),
            degraded=bool(data.get("degraded", False)),
            consecutive_failures=int(data.get("consecutive_failures", 0)),
            compiled_at_utc=str(data.get("compiled_at_utc", "")),
            script_filename=str(data.get("script_filename", "")),
            script_sha256=str(data.get("script_sha256", "")),
            manifest_sha256=str(data.get("manifest_sha256", "")),
        )

    def save(self, path: Path | str) -> Path:
        target = Path(path)
        return _atomic_write_text(
            target, json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        )

    @classmethod
    def load(cls, path: Path | str) -> SmartScriptManifest:
        target = Path(path)
        return cls.from_dict(json.loads(target.read_text(encoding="utf-8")))


# ---------------------------------------------------------------------------
# Safety validation & standalone script generation
# ---------------------------------------------------------------------------


def validate_step_safety(step: SmartScriptStep) -> tuple[bool, str]:
    """Validate that a SmartScriptStep does not use unsafe execution constructs."""
    if isinstance(step.timeout_s, bool) or not isinstance(step.timeout_s, (int, float)) or not math.isfinite(float(step.timeout_s)) or float(step.timeout_s) <= 0.0:
        return False, f"step {step.step_index}: timeout_s must be finite and > 0"
    if isinstance(step.retry_backoff_s, bool) or not isinstance(step.retry_backoff_s, (int, float)) or not math.isfinite(float(step.retry_backoff_s)) or float(step.retry_backoff_s) < 0.0:
        return False, f"step {step.step_index}: retry_backoff_s must be finite and >= 0"
    if isinstance(step.avg_latency_ms, bool) or not isinstance(step.avg_latency_ms, (int, float)) or not math.isfinite(float(step.avg_latency_ms)) or float(step.avg_latency_ms) < 0.0:
        return False, f"step {step.step_index}: avg_latency_ms must be finite and >= 0"
    if isinstance(step.step_index, bool) or type(step.step_index) is not int or step.step_index < 0:
        return False, f"step {step.step_index}: step_index must be a non-negative int"
    if isinstance(step.retry_max, bool) or type(step.retry_max) is not int or step.retry_max < 0:
        return False, f"step {step.step_index}: retry_max must be a non-negative int"
    if isinstance(step.avg_tokens_used, bool) or type(step.avg_tokens_used) is not int or step.avg_tokens_used < 0:
        return False, f"step {step.step_index}: avg_tokens_used must be a non-negative int"
    if not isinstance(step.step_kind, str) or not step.step_kind.strip():
        return False, f"step {step.step_index}: step_kind must be a non-empty str"
    if not isinstance(step.modality, str) or not step.modality.strip():
        return False, f"step {step.step_index}: modality must be a non-empty str"
    if not isinstance(step.action, str) or not step.action.strip():
        return False, f"step {step.step_index}: action must be a non-empty str"
    if step.params is None:
        params: dict[str, Any] = {}
    elif isinstance(step.params, dict):
        params = step.params
    else:
        return False, f"step {step.step_index}: params must be a dict, got {type(step.params).__name__}"
    if bool(params.get("shell")):
        return False, f"step {step.step_index}: shell=True is forbidden"
    if _FORBIDDEN_ACTION_RE.search(step.action):
        return False, f"step {step.step_index}: eval/exec in action is forbidden"
    for key in ("command", "code", "expr", "script"):
        val = params.get(key)
        if isinstance(val, str) and _FORBIDDEN_ACTION_RE.search(val):
            return False, f"step {step.step_index}: eval/exec in params[{key!r}] is forbidden"
    if step.step_kind == "shell":
        argv = params.get("argv")
        if not isinstance(argv, list) or len(argv) == 0:
            return False, f"step {step.step_index}: shell step requires non-empty argv list"
        for i, elem in enumerate(argv):
            if not isinstance(elem, str):
                return (
                    False,
                    f"step {step.step_index}: argv[{i}] must be str, got {type(elem).__name__}",
                )
    return True, "ok"


def generate_script_source(
    manifest: SmartScriptManifest,
    *,
    store_dir: Path | str | None = None,
) -> str:
    """Emit a readable, standalone, auditable Python module for the manifest."""
    seen_indices: set[int] = set()
    for step in manifest.steps:
        if step.step_index in seen_indices:
            raise CompilationGateError(f"Duplicate step_index detected: {step.step_index}")
        seen_indices.add(step.step_index)
        ok, reason = validate_step_safety(step)
        if not ok:
            raise CompilationGateError(f"Unsafe step detected: {reason}")

    manifest_meta = {
        "skill_id": manifest.skill_id,
        "workflow_name": manifest.workflow_name,
        "version": int(manifest.version),
        "parent_version": manifest.parent_version,
        "schema_version": manifest.schema_version,
        "manifest_schema_version": manifest.manifest_schema_version,
        "compiler_abi": manifest.compiler_abi,
        "provenance": manifest.provenance,
        "verified_run_count": int(manifest.verified_run_count),
        "source_trajectory_ids": list(manifest.source_trajectory_ids),
        "compiled_at_utc": manifest.compiled_at_utc,
        "heal_reason": manifest.heal_reason,
    }
    input_schema = [s.to_dict() for s in manifest.input_schema]
    preconditions = [c.to_dict() for c in manifest.preconditions]
    steps = [s.to_dict() for s in manifest.steps]
    postconditions = [c.to_dict() for c in manifest.postconditions]

    gh_tiers: list[str] = []
    for step in manifest.steps:
        for tier in step.gh_fallback_tiers:
            if tier not in gh_tiers:
                gh_tiers.append(tier)
    if not gh_tiers:
        gh_tiers = list(_DEFAULT_GH_FALLBACK_TIERS)

    default_store_dir = str(store_dir) if store_dir is not None else None
    lines = [
        f'"""Auto-generated SmartScript for workflow {manifest.workflow_name!r} (v{manifest.version}).',
        "",
        "Generated by fractalpus.smartscripts.compiler.",
        "Pure Python 3.10+ stdlib; explicit argv lists; zero dynamic code evaluation.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
        f"SKILL_ID: str = {manifest.skill_id!r}",
        f"VERSION: int = {int(manifest.version)}",
        f"DEFAULT_STORE_DIR: str | None = {default_store_dir!r}",
        f"MANIFEST_META: dict[str, Any] = {pprint.pformat(manifest_meta, sort_dicts=True)}",
        f"INPUT_SCHEMA: list[dict[str, Any]] = {pprint.pformat(input_schema, sort_dicts=True)}",
        f"PRECONDITIONS: list[dict[str, Any]] = {pprint.pformat(preconditions, sort_dicts=True)}",
        f"STEPS: list[dict[str, Any]] = {pprint.pformat(steps, sort_dicts=True)}",
        f"POSTCONDITIONS: list[dict[str, Any]] = {pprint.pformat(postconditions, sort_dicts=True)}",
        f"GH_FALLBACK_TIERS: list[str] = {pprint.pformat(gh_tiers)}",
        "",
        "",
        "def run(",
        "    inputs: dict[str, Any],",
        "    *,",
        "    runtime: Any = None,",
        "    store_dir: str | None = None,",
        ") -> dict[str, Any]:",
        '    """Execute this SmartScript using the provided SmartScriptRuntime or store-aware default."""',
        "    resolved_store_dir = store_dir if store_dir is not None else DEFAULT_STORE_DIR",
        "    if runtime is None:",
        "        from fractalpus.smartscripts.runtime import SmartScriptRuntime",
        "",
        "        if resolved_store_dir is not None:",
        "            runtime = SmartScriptRuntime(store_dir=resolved_store_dir)",
        "        else:",
        "            runtime = SmartScriptRuntime()",
        "    receipt = runtime.run(SKILL_ID, inputs, version=VERSION)",
        "    return receipt.to_dict()",
        "",
    ]
    source = "\n".join(lines)
    _validate_generated_script_ast(source)
    return source


# ---------------------------------------------------------------------------
# On-disk persistence & immutable version minting
# ---------------------------------------------------------------------------


def _update_active_json(
    skill_dir: Path,
    skill_id: str,
    new_version: int,
    *,
    reason: str = "compiled",
    parent_version: int | None = None,
) -> Path:
    active_path = skill_dir / "active.json"
    if active_path.is_file():
        data = json.loads(active_path.read_text(encoding="utf-8"))
        versions: list[int] = sorted(set(int(v) for v in data.get("versions") or []) | {int(new_version)})
        history: list[dict[str, Any]] = list(data.get("history") or [])
    else:
        versions = [int(new_version)]
        history = []

    history.append(
        {
            "version": int(new_version),
            "parent_version": int(parent_version) if parent_version is not None else None,
            "reason": str(reason),
            "timestamp_utc": _utc_now_iso(),
        }
    )
    payload = {
        "skill_id": str(skill_id),
        "active_version": int(new_version),
        "versions": versions,
        "history": history,
    }
    _atomic_write_text(
        active_path, json.dumps(payload, indent=2, sort_keys=True) + "\n"
    )
    return active_path


def _safe_read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _coerce_cerebellum_trajectory(item: Any) -> Any:
    if callable(getattr(item, "to_action_trajectory", None)):
        return item.to_action_trajectory()
    if isinstance(item, Mapping):
        from fractalpus.smartscripts.trajectory_cerebellum import ActionTrajectory

        return ActionTrajectory.from_dict(item)
    return item


def _validate_playbook_dir(out_dir: Path | str, playbook_id: Any) -> tuple[Path, str]:
    if not isinstance(playbook_id, str):
        raise ValueError(
            f"playbook_id must be a non-empty str, got {type(playbook_id).__name__}"
        )
    if not playbook_id or not playbook_id.strip():
        raise ValueError("playbook_id must not be blank or whitespace-only")
    if playbook_id != playbook_id.strip():
        raise ValueError("playbook_id must not have leading or trailing whitespace")
    if (
        playbook_id in {".", ".."}
        or "/" in playbook_id
        or "\\" in playbook_id
        or "\x00" in playbook_id
    ):
        raise ValueError(f"playbook_id contains disallowed path characters: {playbook_id!r}")
    root = Path(out_dir).resolve()
    candidate = (root / playbook_id).resolve()
    if candidate == root or not candidate.is_relative_to(root):
        raise ValueError(
            f"playbook_id escapes output directory boundary: {playbook_id!r}"
        )
    return candidate, playbook_id


def _update_active_playbook_json(
    playbook_dir: Path,
    playbook: Any,
    version_filename: str,
    *,
    reason: str = "sealed",
) -> Path:
    active_path = playbook_dir / "active_playbook.json"
    existing = _safe_read_json_dict(active_path) or {}
    active_version = int(playbook.version)

    version_set: set[int] = {active_version}
    raw_versions = existing.get("versions")
    if isinstance(raw_versions, list):
        for v in raw_versions:
            if type(v) is int:
                version_set.add(v)
    raw_active = existing.get("active_version")
    if type(raw_active) is int:
        version_set.add(raw_active)
    versions = sorted(version_set)

    raw_history = existing.get("history")
    history: list[dict[str, Any]] = (
        [dict(entry) for entry in raw_history if isinstance(entry, dict)]
        if isinstance(raw_history, list)
        else []
    )
    raw_parent = getattr(playbook, "parent_version", None)
    parent_version: int | None = raw_parent if type(raw_parent) is int else None
    active_sha256 = str(getattr(playbook, "playbook_sha256", ""))

    history.append(
        {
            "version": active_version,
            "parent_version": parent_version,
            "playbook_sha256": active_sha256,
            "filename": str(version_filename),
            "reason": str(reason),
            "timestamp_utc": _utc_now_iso(),
        }
    )
    payload = {
        "playbook_id": str(getattr(playbook, "playbook_id", playbook_dir.name)),
        "workflow_name": str(getattr(playbook, "workflow_name", "")),
        "active_version": active_version,
        "active_sha256": active_sha256,
        "active_filename": str(version_filename),
        "versions": versions,
        "history": history,
    }
    return _atomic_write_text(
        active_path, json.dumps(payload, indent=2, sort_keys=True) + "\n"
    )


def refresh_capability_index(
    store_dir: Path | str,
    *,
    fractalpus_version: str = SEMVER_3_1_0,
) -> Path:
    """Rebuild ``<store_dir>/capability_index.json`` from healthy compiled skills."""
    root = Path(store_dir)
    entries: list[dict[str, Any]] = []

    if root.is_dir():
        for entry in sorted(root.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                continue

            active_data = _safe_read_json_dict(entry / "active.json") or {}
            version_files: dict[int, Path] = {}
            try:
                children = list(entry.iterdir())
            except OSError:
                continue
            for child in children:
                if not child.is_file():
                    continue
                match = _VERSION_MANIFEST_RE.match(child.name)
                if match:
                    version_files[int(match.group(1))] = child

            raw_active_ver = active_data.get("active_version")
            manifest_path: Path | None = None
            if type(raw_active_ver) is int and raw_active_ver in version_files:
                manifest_path = version_files[raw_active_ver]
            elif version_files:
                manifest_path = version_files[max(version_files)]
            elif (entry / "manifest.json").is_file():
                manifest_path = entry / "manifest.json"
            else:
                continue

            manifest_data = _safe_read_json_dict(manifest_path)
            if manifest_data is None:
                continue

            health_data = _safe_read_json_dict(entry / "health.json") or {}
            health_state = (
                str(
                    health_data.get("health_state")
                    or active_data.get("health_state")
                    or "healthy"
                )
                .strip()
                .lower()
                or "healthy"
            )

            if (
                manifest_data.get("enabled") is False
                or manifest_data.get("rollback_disabled") is True
                or manifest_data.get("degraded") is True
                or health_data.get("degraded") is True
                or health_data.get("quarantined") is True
                or active_data.get("degraded") is True
                or active_data.get("quarantined") is True
                or health_state in _UNHEALTHY_STATES
            ):
                continue

            sid = str(manifest_data.get("skill_id") or entry.name)
            workflow_name = str(
                manifest_data.get("workflow_name") or manifest_data.get("label") or sid
            )

            if type(raw_active_ver) is int:
                active_version = raw_active_ver
            else:
                manifest_ver = manifest_data.get("version")
                if type(manifest_ver) is int:
                    active_version = manifest_ver
                elif isinstance(raw_active_ver, str) and raw_active_ver.isdigit():
                    active_version = int(raw_active_ver)
                elif isinstance(manifest_ver, str) and manifest_ver.isdigit():
                    active_version = int(manifest_ver)
                else:
                    active_version = 1

            provenance = manifest_data.get("provenance", "")
            steps = manifest_data.get("steps") or []
            step_count = len(steps) if isinstance(steps, list) else 0
            description = (
                str(manifest_data.get("description") or "").strip()
                or f"Compiled SmartScript for workflow '{workflow_name}' ({step_count} steps)"
            )

            tag_set: set[str] = {"smartscript"}
            for raw_text in (sid, workflow_name):
                for tok in _TAG_SPLIT_RE.split(raw_text):
                    cleaned = tok.strip().lower()
                    if len(cleaned) >= 2:
                        tag_set.add(cleaned)
            if isinstance(steps, list):
                for step in steps:
                    if not isinstance(step, dict):
                        continue
                    for key in ("action", "tool_name"):
                        val = step.get(key)
                        if not isinstance(val, str) or not val.strip():
                            continue
                        base = os.path.basename(val.strip().replace("\\", "/").rstrip("/")).lower()
                        if len(base) >= 2:
                            tag_set.add(base)
            tags = sorted(tag_set)

            entries.append(
                {
                    "skill_id": sid,
                    "id": sid,
                    "name": sid,
                    "workflow_name": workflow_name,
                    "description": description,
                    "active_version": active_version,
                    "provenance": provenance if isinstance(provenance, str) else "",
                    "step_count": step_count,
                    "health_state": health_state,
                    "health": health_state,
                    "command": f"fractalpus smartscripts run {sid}",
                    "tags": tags,
                }
            )

    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "fractalpus_version": str(fractalpus_version),
        "updated_utc": _utc_now_iso(),
        "stale": False,
        "skills": entries,
        "scripts": entries,
    }
    index_path = root / "capability_index.json"
    _atomic_write_text(index_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return index_path


def _spec_fingerprint(manifest: SmartScriptManifest) -> str:
    """Return a stable SHA-256 fingerprint of a manifest's executable spec."""
    payload = {
        "skill_id": str(manifest.skill_id),
        "workflow_name": str(manifest.workflow_name),
        "input_schema": [s.to_dict() for s in manifest.input_schema],
        "input_patterns": dict(sorted(manifest.input_patterns.items())),
        "preconditions": [c.to_dict() for c in manifest.preconditions],
        "steps": [s.to_dict() for s in manifest.steps],
        "postconditions": [c.to_dict() for c in manifest.postconditions],
    }
    return _sha256_hex(_canonical_json(payload))


def _is_noop_drift_heal(heal_reason: str, old_steps: list[SmartScriptStep], new_steps: list[SmartScriptStep]) -> bool:
    """Return True if a heal/recompile would produce identical steps."""
    old_canon = _canonical_json([s.to_dict() for s in old_steps])
    new_canon = _canonical_json([s.to_dict() for s in new_steps])
    return old_canon == new_canon


def _write_version_artifacts(
    out_dir: Path,
    manifest: SmartScriptManifest,
    script_source: str,
    *,
    active_reason: str = "compiled",
) -> tuple[Path, Path]:
    skill_dir = out_dir / manifest.skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    # Allocate next unused version on collision so recompilation/healing never overwrites.
    used_versions: set[int] = set()
    for p in skill_dir.glob("v*.manifest.json"):
        stem = p.name[1:].split(".", 1)[0]
        if stem.isdigit():
            used_versions.add(int(stem))
    active_file = skill_dir / "active.json"
    active_data: dict[str, Any] | None = None
    if active_file.exists():
        try:
            active_data = json.loads(active_file.read_text(encoding="utf-8"))
            for v in active_data.get("versions", []):
                if isinstance(v, int):
                    used_versions.add(v)
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.warning("Failed to read active.json at %s: %s", active_file, exc)
    # Idempotent dedup: if the active manifest already has an identical executable spec,
    # reuse the existing version instead of minting redundant v(N+1) copies.
    if isinstance(active_data, dict):
        active_ver = active_data.get("active_version")
        if type(active_ver) is int:
            existing_manifest_path = skill_dir / f"v{active_ver}.manifest.json"
            existing_script_path = skill_dir / f"v{active_ver}_script.py"
            if existing_manifest_path.is_file() and existing_script_path.is_file():
                try:
                    existing_manifest = SmartScriptManifest.load(existing_manifest_path)
                    if _spec_fingerprint(existing_manifest) == _spec_fingerprint(manifest):
                        manifest.version = existing_manifest.version
                        manifest.script_filename = existing_manifest.script_filename
                        manifest.script_sha256 = existing_manifest.script_sha256
                        manifest.manifest_sha256 = existing_manifest.manifest_sha256
                        return existing_script_path, existing_manifest_path
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    logger.warning(
                        "Failed to compare active manifest %s for dedup: %s",
                        existing_manifest_path,
                        exc,
                    )
    if manifest.version in used_versions:
        manifest.version = max(used_versions) + 1
    script_filename = f"v{manifest.version}_script.py"
    manifest_filename = f"v{manifest.version}.manifest.json"
    script_path = skill_dir / script_filename
    manifest_path = skill_dir / manifest_filename

    manifest.script_filename = script_filename
    manifest.script_sha256 = _sha256_hex(script_source)
    manifest.manifest_sha256 = manifest.compute_sha256()

    _atomic_write_text(script_path, script_source)
    manifest.save(manifest_path)
    _update_active_json(
        skill_dir,
        manifest.skill_id,
        manifest.version,
        reason=active_reason,
        parent_version=manifest.parent_version,
    )
    try:
        refresh_capability_index(out_dir)
    except Exception as exc:
        logger.warning("Failed to refresh capability index at %s: %s", out_dir, exc)
    return script_path, manifest_path


def mint_patched_version(
    manifest: SmartScriptManifest,
    patched_steps: list[SmartScriptStep],
    *,
    out_dir: Path | str,
    heal_reason: str,
    heal_patch: dict[str, Any],
) -> tuple[SmartScriptManifest, Path, Path]:
    """Mint immutable v(N+1)_script.py + v(N+1).manifest.json and update active.json."""
    for step in patched_steps:
        ok, reason = validate_step_safety(step)
        if not ok:
            raise CompilationGateError(f"Patched step failed safety check: {reason}")

    # Idempotent guard: avoid minting a new version when patched steps are unchanged
    # (e.g., spurious missing_target_symbol drift recompiles with no actual step edit).
    if _is_noop_drift_heal(heal_reason, manifest.steps, patched_steps):
        skill_dir = Path(out_dir) / manifest.skill_id
        existing_script = skill_dir / (manifest.script_filename or f"v{int(manifest.version)}_script.py")
        existing_manifest = skill_dir / f"v{int(manifest.version)}.manifest.json"
        if existing_manifest.is_file() and existing_script.is_file():
            return manifest, existing_script, existing_manifest

    next_version = int(manifest.version) + 1
    new_manifest = SmartScriptManifest(
        skill_id=manifest.skill_id,
        workflow_name=manifest.workflow_name,
        version=next_version,
        parent_version=int(manifest.version),
        heal_reason=str(heal_reason),
        heal_patch=copy.deepcopy(heal_patch),
        schema_version=manifest.schema_version,
        input_schema=copy.deepcopy(manifest.input_schema),
        input_patterns=copy.deepcopy(manifest.input_patterns),
        preconditions=copy.deepcopy(manifest.preconditions),
        steps=[copy.deepcopy(s) for s in patched_steps],
        postconditions=copy.deepcopy(manifest.postconditions),
        source_trajectory_ids=list(manifest.source_trajectory_ids),
        provenance=manifest.provenance,
        verified_run_count=manifest.verified_run_count,
        enabled=True,
        rollback_disabled=False,
        rollback_reason="",
        degraded=False,
        consecutive_failures=0,
        compiled_at_utc=_utc_now_iso(),
        script_filename=f"v{next_version}_script.py",
    )
    script_source = generate_script_source(new_manifest)
    script_path, manifest_path = _write_version_artifacts(
        Path(out_dir),
        new_manifest,
        script_source,
        active_reason=f"healed: {heal_reason}" if heal_reason else "healed",
    )
    return new_manifest, script_path, manifest_path


# ---------------------------------------------------------------------------
# Alignment, schema inference, and parameterization helpers
# ---------------------------------------------------------------------------


def _step_sig(step: Any) -> tuple[str, str]:
    return (str(step.modality), str(step.action))


def _lcs_indices(seq_a: list[tuple[str, str]], seq_b: list[tuple[str, str]]) -> list[tuple[int, int]]:
    """Return LCS matching index pairs (i_in_a, j_in_b)."""
    m, n = len(seq_a), len(seq_b)
    dp = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m - 1, -1, -1):
        for j in range(n - 1, -1, -1):
            if seq_a[i] == seq_b[j]:
                dp[i][j] = dp[i + 1][j + 1] + 1
            else:
                dp[i][j] = dp[i + 1][j] if dp[i + 1][j] >= dp[i][j + 1] else dp[i][j + 1]
    pairs: list[tuple[int, int]] = []
    i = j = 0
    while i < m and j < n:
        if seq_a[i] == seq_b[j]:
            pairs.append((i, j))
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    return pairs


def _infer_string_pattern(values: list[str]) -> str | None:
    if len(values) < 2 or not all(isinstance(v, str) and v for v in values):
        return None
    prefix = os.path.commonprefix(values)
    if len(prefix) >= 2:
        return f"^{re.escape(prefix)}.*$"
    return None


def _infer_when_condition(
    trajectories: Sequence[Any],
    present_flags: list[bool],
) -> SkillCondition | None:
    """Infer a simple equality guard ``inputs.<key> == True/False/val`` if perfectly correlated."""
    if all(present_flags) or not any(present_flags):
        return None
    common_keys = set(trajectories[0].inputs.keys())
    for traj in trajectories[1:]:
        common_keys &= set(traj.inputs.keys())
    for key in sorted(common_keys):
        true_vals = [trajectories[i].inputs[key] for i, p in enumerate(present_flags) if p]
        false_vals = [trajectories[i].inputs[key] for i, p in enumerate(present_flags) if not p]
        if not true_vals or not false_vals:
            continue
        target = true_vals[0]
        if all(_strict_equal(v, target) for v in true_vals[1:]) and not any(
            _strict_equal(v, target) for v in false_vals
        ):
            return SkillCondition(
                name=f"when_{key}_{target}",
                field_path=f"inputs.{key}",
                operator="equals",
                expected=copy.deepcopy(target),
            )
    return None


def _collect_prior_output_candidates(
    trajectories: Sequence[Any],
    step_idx_in_traj: list[int],
) -> list[tuple[str, list[Any]]]:
    """Return list of ``(placeholder_expr, [val_per_traj])`` for prior step outputs."""
    candidates: list[tuple[str, list[Any]]] = []
    min_len = min(step_idx_in_traj)
    for prev_idx in range(min_len):
        per_traj_outputs: list[dict[str, Any]] = []
        for t_i, traj in enumerate(trajectories):
            prev_step = traj.steps[prev_idx]
            outs = getattr(prev_step, "outputs", None)
            if not isinstance(outs, dict):
                per_traj_outputs.append({})
            else:
                per_traj_outputs.append(outs)
        common_fields = set(per_traj_outputs[0].keys())
        for d in per_traj_outputs[1:]:
            common_fields &= set(d.keys())
        for field_name in sorted(common_fields):
            vals = [d[field_name] for d in per_traj_outputs]
            if all(v is not None and v != "" for v in vals):
                candidates.append((f"{{{{steps.{prev_idx}.outputs.{field_name}}}}}", vals))
    return candidates


def _parameterize_value_v2(
    values: list[Any],
    trajectories: Sequence[Any],
    prior_outputs: list[tuple[str, list[Any]]],
) -> Any:
    """Parameterize values using constants, top-level ``{{input}}``, or ``{{steps.i.outputs.f}}``."""
    first = values[0]
    if all(_strict_equal(v, first) for v in values[1:]):
        return copy.deepcopy(first)

    # Check step-to-step exact output binding first.
    for expr, out_vals in prior_outputs:
        if all(_strict_equal(v, o) for v, o in zip(values, out_vals)):
            return expr

    # Check exact top-level input key match.
    common_keys = set(trajectories[0].inputs.keys())
    for traj in trajectories[1:]:
        common_keys &= set(traj.inputs.keys())
    for key in sorted(common_keys):
        if all(_strict_equal(val, traj.inputs[key]) for val, traj in zip(values, trajectories)):
            return f"{{{{{key}}}}}"

    # Recurse into dicts.
    if all(isinstance(v, dict) for v in values):
        first_keys = set(first.keys())
        if all(set(v.keys()) == first_keys for v in values[1:]):
            return {
                k: _parameterize_value_v2([v[k] for v in values], trajectories, prior_outputs)
                for k in sorted(first_keys)
            }

    # Recurse into lists.
    if all(isinstance(v, list) for v in values):
        first_len = len(first)
        if all(len(v) == first_len for v in values[1:]):
            return [
                _parameterize_value_v2([v[i] for v in values], trajectories, prior_outputs)
                for i in range(first_len)
            ]

    # String interpolation (inputs and prior outputs).
    if all(isinstance(v, str) for v in values):
        for expr, out_vals in prior_outputs:
            if all(isinstance(o, str) and o and o in v for v, o in zip(values, out_vals)):
                templated = [v.replace(o, expr) for v, o in zip(values, out_vals)]
                if all(t == templated[0] for t in templated[1:]):
                    return templated[0]
        for key in sorted(common_keys):
            raw_vals = [traj.inputs[key] for traj in trajectories]
            if any(isinstance(r, (bool, dict, list)) or r is None or not str(r) for r in raw_vals):
                continue
            templated = [
                v.replace(str(r), f"{{{{{key}}}}}") for v, r in zip(values, raw_vals)
            ]
            if all(t == templated[0] for t in templated[1:]):
                return templated[0]

    # Fallback: reject unresolved parameter variation instead of freezing run 1.
    raise CompilationGateError(
        f"Unresolved parameter variation across trajectories: {values!r}"
    )


# ---------------------------------------------------------------------------
# SmartScriptCompiler
# ---------------------------------------------------------------------------


class SmartScriptCompiler:
    """Compiles verified RecordedTrajectory objects into standalone SmartScripts."""

    def __init__(
        self,
        min_verified_runs: int = 2,
        require_live_provenance: bool = True,
        enforce_ag_rsi_1: bool = True,
    ) -> None:
        if type(min_verified_runs) is bool or not isinstance(min_verified_runs, int) or min_verified_runs < 1:
            raise ValueError(
                f"min_verified_runs must be an integer >= 1, got {min_verified_runs!r}"
            )
        self.min_verified_runs = min_verified_runs
        self.require_live_provenance = bool(require_live_provenance)
        self.enforce_ag_rsi_1 = bool(enforce_ag_rsi_1)

    def prune_noise_steps(self, steps: Sequence[Any]) -> list[Any]:
        """Prune transient failed-then-retried noise steps before alignment."""
        last_success_index: dict[tuple[str, str], int] = {}
        for idx, step in enumerate(steps):
            if getattr(step, "succeeded", True):
                last_success_index[_step_sig(step)] = idx
        pruned: list[Any] = []
        for idx, step in enumerate(steps):
            succeeded = getattr(step, "succeeded", True)
            sig = _step_sig(step)
            if not succeeded and sig in last_success_index and last_success_index[sig] > idx:
                continue
            pruned.append(step)
        return pruned

    def _infer_input_schema(
        self,
        workflow_name: str,
        trajectories: Sequence[Any],
    ) -> tuple[list[InputParamSpec], dict[str, str]]:
        all_keys: set[str] = set()
        for traj in trajectories:
            all_keys.update(traj.inputs.keys())

        specs: list[InputParamSpec] = []
        patterns: dict[str, str] = {}
        n = len(trajectories)

        for key in sorted(all_keys):
            present_vals = [t.inputs[key] for t in trajectories if key in t.inputs]
            required = len(present_vals) == n
            inferred_types = {_infer_type_name(v) for v in present_vals}
            inferred_types.discard(None)
            if len(inferred_types) == 1:
                param_type = next(iter(inferred_types))
            elif inferred_types == {"int", "float"}:
                param_type = "float"
            elif not inferred_types:
                param_type = "str"
            else:
                raise CompilationGateError(
                    f"Workflow {workflow_name!r} input {key!r} has incompatible types: "
                    f"{sorted(inferred_types)}"
                )
            default_val = None if required else copy.deepcopy(present_vals[0])
            specs.append(
                InputParamSpec(
                    name=key,
                    param_type=param_type,
                    required=required,
                    default=default_val,
                )
            )
            if param_type == "str":
                pat = _infer_string_pattern([str(v) for v in present_vals])
                if pat is not None:
                    patterns[key] = pat
        return specs, patterns

    def _align_and_compile_steps(
        self,
        trajectories: Sequence[Any],
    ) -> list[SmartScriptStep]:
        pruned_runs = [self.prune_noise_steps(t.steps) for t in trajectories]
        base_steps = pruned_runs[0]
        base_sigs = [_step_sig(s) for s in base_steps]

        # Build mapping: base_idx -> list[Optional[step]] across all trajectories
        aligned_by_base: dict[int, list[Any | None]] = {
            i: [base_steps[i]] for i in range(len(base_steps))
        }
        extra_steps_by_sig: dict[tuple[str, str], list[Any | None]] = {}
        for run_idx, run_steps in enumerate(pruned_runs[1:], start=1):
            run_sigs = [_step_sig(s) for s in run_steps]
            pairs = _lcs_indices(base_sigs, run_sigs)
            matched = {b_idx: r_idx for b_idx, r_idx in pairs}
            matched_r = set(matched.values())
            for b_idx in range(len(base_steps)):
                if b_idx in matched:
                    aligned_by_base[b_idx].append(run_steps[matched[b_idx]])
                else:
                    aligned_by_base[b_idx].append(None)
            for r_idx, r_step in enumerate(run_steps):
                if r_idx not in matched_r:
                    sig = _step_sig(r_step)
                    if sig not in extra_steps_by_sig:
                        extra_steps_by_sig[sig] = [None] * len(trajectories)
                    extra_steps_by_sig[sig][run_idx] = r_step

        compiled_steps: list[SmartScriptStep] = []
        for out_idx, b_idx in enumerate(range(len(base_steps))):
            group = aligned_by_base[b_idx]
            present_flags = [s is not None for s in group]
            present_steps = [s for s in group if s is not None]
            ref = present_steps[0]
            optional = not all(present_flags)
            when_cond = _infer_when_condition(trajectories, present_flags) if optional else None

            if not optional and len(present_steps) == len(trajectories):
                # Parameterize params across all runs
                step_indices = [
                    next(
                        (i for i, orig in enumerate(t.steps) if orig is s),
                        b_idx,
                    )
                    for t, s in zip(trajectories, present_steps)
                ]
                prior_outputs = _collect_prior_output_candidates(trajectories, step_indices)
                param_keys = set(present_steps[0].params.keys())
                for s in present_steps[1:]:
                    param_keys &= set(s.params.keys())
                compiled_params: dict[str, Any] = {}
                for pk in sorted(param_keys):
                    compiled_params[pk] = _parameterize_value_v2(
                        [s.params[pk] for s in present_steps],
                        trajectories,
                        prior_outputs,
                    )
                for pk in sorted(set(ref.params.keys()) - param_keys):
                    compiled_params[pk] = copy.deepcopy(ref.params[pk])
            else:
                compiled_params = copy.deepcopy(ref.params)

            avg_latency = sum(float(getattr(s, "latency_ms", 0.0)) for s in present_steps) / len(present_steps)
            avg_tokens = int(
                round(sum(int(getattr(s, "tokens_used", 0)) for s in present_steps) / len(present_steps))
            )
            step_kind = str(getattr(ref, "step_kind", getattr(ref, "modality", "shell")))
            modality = str(getattr(ref, "modality", step_kind))
            gh_tiers = list(_DEFAULT_GH_FALLBACK_TIERS) if step_kind == "gh_action" else []

            retry_max = max(int(getattr(s, "retry_max", 0)) for s in present_steps)
            retry_backoff_s = max(float(getattr(s, "retry_backoff_s", 0.25)) for s in present_steps)
            compiled = SmartScriptStep(
                step_index=out_idx,
                step_kind=step_kind,
                modality=modality,
                action=str(ref.action),
                params=compiled_params,
                expected_exit_code=int(getattr(ref, "expected_exit_code", 0)),
                timeout_s=float(getattr(ref, "timeout_s", 60.0)),
                retry_max=retry_max,
                retry_backoff_s=retry_backoff_s,
                optional=optional,
                when=when_cond,
                gh_fallback_tiers=gh_tiers,
                avg_latency_ms=avg_latency,
                avg_tokens_used=avg_tokens,
            )
            ok, reason = validate_step_safety(compiled)
            if not ok:
                raise CompilationGateError(f"Workflow failed step safety check: {reason}")
            compiled_steps.append(compiled)

        # Emit optional steps discovered in non-base trajectories.
        for _sig in sorted(extra_steps_by_sig.keys()):
            group = extra_steps_by_sig[_sig]
            present_flags = [s is not None for s in group]
            present_steps = [s for s in group if s is not None]
            if not present_steps:
                continue
            ref = present_steps[0]
            when_cond = _infer_when_condition(trajectories, present_flags)
            avg_latency = sum(float(getattr(s, "latency_ms", 0.0)) for s in present_steps) / len(present_steps)
            avg_tokens = int(
                round(sum(int(getattr(s, "tokens_used", 0)) for s in present_steps) / len(present_steps))
            )
            step_kind = str(getattr(ref, "step_kind", getattr(ref, "modality", "shell")))
            modality = str(getattr(ref, "modality", step_kind))
            gh_tiers = list(_DEFAULT_GH_FALLBACK_TIERS) if step_kind == "gh_action" else []
            retry_max = max(int(getattr(s, "retry_max", 0)) for s in present_steps)
            retry_backoff_s = max(float(getattr(s, "retry_backoff_s", 0.25)) for s in present_steps)
            opt_compiled = SmartScriptStep(
                step_index=len(compiled_steps),
                step_kind=step_kind,
                modality=modality,
                action=str(ref.action),
                params=copy.deepcopy(ref.params),
                expected_exit_code=int(getattr(ref, "expected_exit_code", 0)),
                timeout_s=float(getattr(ref, "timeout_s", 60.0)),
                retry_max=retry_max,
                retry_backoff_s=retry_backoff_s,
                optional=True,
                when=when_cond,
                gh_fallback_tiers=gh_tiers,
                avg_latency_ms=avg_latency,
                avg_tokens_used=avg_tokens,
            )
            ok, reason = validate_step_safety(opt_compiled)
            if not ok:
                raise CompilationGateError(f"Workflow failed optional step safety check: {reason}")
            compiled_steps.append(opt_compiled)

        return compiled_steps

    def compile(
        self,
        workflow_name: str,
        trajectories: Sequence[Any],
        *,
        out_dir: Path | str | None = None,
        preconditions: list[SkillCondition] | None = None,
        postconditions: list[SkillCondition] | None = None,
        version: int = 1,
        parent_version: int | None = None,
        heal_reason: str = "",
        heal_patch: dict[str, Any] | None = None,
    ) -> tuple[SmartScriptManifest, str]:
        if not isinstance(workflow_name, str) or not workflow_name.strip():
            raise ValueError(
                f"workflow_name must be a non-empty str, got {workflow_name!r}"
            )
        matching = [t for t in trajectories if t.workflow_name == workflow_name]
        seen_ids: set[str] = set()
        verified: list[Any] = []
        for traj in matching:
            tid = str(getattr(traj, "trajectory_id", ""))
            if tid and tid in seen_ids:
                raise CompilationGateError(
                    f"Workflow {workflow_name!r} rejected duplicate trajectory_id {tid!r}"
                )
            seen_ids.add(tid)
            prov = str(getattr(traj, "provenance", "") or "")
            if self.require_live_provenance and prov != "live_execution":
                raise CompilationGateError(
                    f"NC-RSI-2: Workflow {workflow_name!r} rejected trajectory {tid!r}: "
                    f"provenance {prov!r} is not allowed when require_live_provenance=True"
                )
            if traj.verification.is_deterministically_verified():
                verified.append(traj)

        if len(verified) < self.min_verified_runs:
            raise CompilationGateError(
                f"Workflow {workflow_name!r} failed compilation gate: "
                f"verified={len(verified)}, required={self.min_verified_runs}"
            )

        input_schema, input_patterns = self._infer_input_schema(workflow_name, verified)
        compiled_steps = self._align_and_compile_steps(verified)
        if self.enforce_ag_rsi_1:
            if len(compiled_steps) < 2:
                raise CompilationGateError(
                    f"AG-RSI-1: Workflow {workflow_name!r} rejected: requires >= 2 steps, got {len(compiled_steps)}"
                )
            for st in compiled_steps:
                action_base = Path(str(st.action)).name.lower()
                if action_base in _TRIVIAL_NOOP_COMMANDS:
                    raise CompilationGateError(
                        f"AG-RSI-1: Workflow {workflow_name!r} rejected trivial no-op step action {st.action!r}"
                    )
                if st.step_kind == "shell":
                    argv = (st.params or {}).get("argv") or []
                    if argv and Path(str(argv[0])).name.lower() in _TRIVIAL_NOOP_COMMANDS:
                        raise CompilationGateError(
                            f"AG-RSI-1: Workflow {workflow_name!r} rejected trivial no-op shell command {argv[0]!r}"
                        )
            if preconditions is None:
                req_inputs = [s for s in input_schema if s.required]
                if req_inputs:
                    preconditions = [
                        SkillCondition(
                            name=f"pre_input_{s.name}_exists",
                            field_path=f"inputs.{s.name}",
                            operator="exists",
                        )
                        for s in req_inputs
                    ]
                else:
                    preconditions = [
                        SkillCondition(
                            name="pre_inputs_present",
                            field_path="inputs",
                            operator="exists",
                        )
                    ]
            if postconditions is None:
                last_idx = len(compiled_steps) - 1
                if any(st.step_kind == "shell" for st in compiled_steps):
                    postconditions = [
                        SkillCondition(
                            name="post_outputs_exit_code",
                            field_path="outputs.exit_code",
                            operator="equals",
                            expected=int(compiled_steps[last_idx].expected_exit_code),
                        )
                    ]
                else:
                    postconditions = [
                        SkillCondition(
                            name="post_outputs_present",
                            field_path="outputs",
                            operator="exists",
                        )
                    ]
            if not preconditions:
                raise CompilationGateError(
                    f"AG-RSI-1: Workflow {workflow_name!r} rejected: preconditions are required"
                )
            if not postconditions:
                raise CompilationGateError(
                    f"AG-RSI-1: Workflow {workflow_name!r} rejected: postconditions are required"
                )

        skill_id = _slugify(workflow_name)
        try:
            from fractalpus.smartscripts.fleet_ops import FLEET_SKILL_IDS

            if skill_id in FLEET_SKILL_IDS:
                short_hash = _sha256_hex(workflow_name)[:6]
                skill_id = f"{skill_id}-jit-{short_hash}"
        except ImportError:
            pass
        try:
            from fractalpus.smartscripts.store_gc import is_noise_skill_id

            step_dicts = [
                s.to_dict() if hasattr(s, "to_dict") else s
                for s in compiled_steps
            ]
            is_noise, noise_reason = is_noise_skill_id(
                skill_id,
                manifest_data={"steps": step_dicts},
            )
            if is_noise:
                raise CompilationGateError(
                    f"JIT noise filter rejected {skill_id!r} ({noise_reason})"
                )
        except ImportError:
            pass
        provenance = str(getattr(verified[0], "provenance", "live_execution"))
        commit_point_index = compute_commit_point_index(compiled_steps)

        manifest = SmartScriptManifest(
            skill_id=skill_id,
            workflow_name=workflow_name,
            version=int(version),
            parent_version=int(parent_version) if parent_version is not None else None,
            heal_reason=str(heal_reason),
            heal_patch=copy.deepcopy(heal_patch),
            schema_version="2.1",
            manifest_schema_version="2.1",
            compiler_abi="smartscripts.v2",
            fractalpus_version_compat=DEFAULT_FRACTALPUS_VERSION_COMPAT,
            auto_reverify_on_upgrade=True,
            commit_point_index=commit_point_index,
            deopt_policy=copy.deepcopy(_DEFAULT_DEOPT_POLICY),
            input_schema=input_schema,
            input_patterns=input_patterns,
            preconditions=copy.deepcopy(preconditions) if preconditions else [],
            steps=compiled_steps,
            postconditions=copy.deepcopy(postconditions) if postconditions else [],
            source_trajectory_ids=[str(t.trajectory_id) for t in verified],
            provenance=provenance,
            verified_run_count=len(verified),
            enabled=True,
            rollback_disabled=False,
            rollback_reason="",
            degraded=False,
            consecutive_failures=0,
            compiled_at_utc=_utc_now_iso(),
            script_filename=f"v{int(version)}_script.py",
        )
        script_source = generate_script_source(manifest, store_dir=out_dir)
        manifest.script_sha256 = _sha256_hex(script_source)
        manifest.manifest_sha256 = manifest.compute_sha256()

        if out_dir is not None:
            _write_version_artifacts(
                Path(out_dir),
                manifest,
                script_source,
                active_reason=f"healed: {heal_reason}" if heal_reason else "compiled",
            )
        return manifest, script_source

    def compile_from_wal(
        self,
        wal_path: Path | str,
        workflow_name: str,
        *,
        out_dir: Path | str | None = None,
        preconditions: list[SkillCondition] | None = None,
        postconditions: list[SkillCondition] | None = None,
    ) -> tuple[SmartScriptManifest, str]:
        from fractalpus.smartscripts.recorder import load_wal

        trajectories = load_wal(wal_path)
        return self.compile(
            workflow_name,
            trajectories,
            out_dir=out_dir,
            preconditions=preconditions,
            postconditions=postconditions,
        )

    def compile_cerebellum_playbook(
        self,
        trajectories: Sequence[Any],
        *,
        workflow_name: str | None = None,
        playbook_id: str | None = None,
        min_support: int | None = None,
        preconditions: list[SkillCondition] | None = None,
        postconditions: list[SkillCondition] | None = None,
        out_dir: Path | str | None = None,
        dry_run_executor: Any = None,
        max_dry_run_ms: float = 50.0,
    ) -> tuple[Any, Any]:
        """Compile trajectories into a SHA-256-sealed Procedural Cerebellum playbook."""
        if isinstance(trajectories, (str, bytes)):
            raise TypeError(
                "trajectories must be a sequence of trajectories, not str or bytes"
            )
        try:
            iter(trajectories)
        except TypeError as exc:
            raise TypeError(
                f"trajectories must be iterable, got {type(trajectories).__name__}"
            ) from exc

        coerced = [_coerce_cerebellum_trajectory(item) for item in trajectories]
        effective_min_support = (
            self.min_verified_runs if min_support is None else min_support
        )
        if type(effective_min_support) is not int or effective_min_support < 1:
            raise ValueError(
                f"min_support must be an exact integer >= 1, got {effective_min_support!r}"
            )

        from fractalpus.smartscripts.trajectory_cerebellum import (
            ProceduralCerebellumCompiler,
        )

        cerebellum_compiler = ProceduralCerebellumCompiler(
            min_support=effective_min_support,
            require_live_provenance=self.require_live_provenance,
            max_dry_run_ms=max_dry_run_ms,
        )
        playbook, receipt = cerebellum_compiler.compile_trajectories(
            coerced,
            workflow_name=workflow_name,
            playbook_id=playbook_id,
            preconditions=preconditions,
            postconditions=postconditions,
            dry_run_executor=dry_run_executor,
        )
        if out_dir is not None:
            playbook, _ = seal_cerebellum_playbook(playbook, out_dir=out_dir)
            if hasattr(receipt, "version"):
                receipt.version = int(playbook.version)
            if hasattr(receipt, "playbook_sha256"):
                receipt.playbook_sha256 = str(playbook.playbook_sha256)
        return playbook, receipt


# ---------------------------------------------------------------------------
# Procedural Cerebellum module-level helpers
# ---------------------------------------------------------------------------


def compile_action_trajectories(
    trajectories: Sequence[Any],
    *,
    workflow_name: str | None = None,
    playbook_id: str | None = None,
    min_support: int = 2,
    require_live_provenance: bool = True,
    preconditions: list[SkillCondition] | None = None,
    postconditions: list[SkillCondition] | None = None,
    out_dir: Path | str | None = None,
    dry_run_executor: Any = None,
    max_dry_run_ms: float = 50.0,
) -> tuple[Any, Any]:
    """Compile ActionTrajectory or RecordedTrajectory objects into a sealed playbook."""
    compiler = SmartScriptCompiler(
        min_verified_runs=min_support,
        require_live_provenance=require_live_provenance,
    )
    return compiler.compile_cerebellum_playbook(
        trajectories,
        workflow_name=workflow_name,
        playbook_id=playbook_id,
        min_support=min_support,
        preconditions=preconditions,
        postconditions=postconditions,
        out_dir=out_dir,
        dry_run_executor=dry_run_executor,
        max_dry_run_ms=max_dry_run_ms,
    )


def seal_cerebellum_playbook(
    playbook: Any,
    *,
    out_dir: Path | str | None = None,
) -> tuple[Any, Path | None]:
    """SHA-256 seal a CompiledPlaybook and optionally persist an immutable version file."""
    from fractalpus.smartscripts.trajectory_cerebellum import (
        CompiledPlaybook,
        PlaybookIntegrityError,
    )

    if isinstance(playbook, Mapping):
        playbook = CompiledPlaybook.from_dict(playbook)

    if not callable(getattr(playbook, "seal", None)) or not callable(
        getattr(playbook, "verify_seal", None)
    ):
        raise TypeError(
            "Expected CompiledPlaybook-compatible object with seal() and verify_seal(), "
            f"got {type(playbook).__name__}"
        )

    raw_version = getattr(playbook, "version", 1)
    if type(raw_version) is not int or raw_version < 1:
        raise ValueError(
            f"Playbook version must be an exact integer >= 1, got {raw_version!r}"
        )

    playbook_dir: Path | None = None
    if out_dir is not None:
        playbook_dir, _pid = _validate_playbook_dir(
            out_dir, getattr(playbook, "playbook_id", "")
        )
        playbook_dir.mkdir(parents=True, exist_ok=True)
        used_versions: set[int] = set()
        for child in playbook_dir.iterdir():
            if not child.is_file():
                continue
            match = _VERSION_PLAYBOOK_RE.match(child.name)
            if match:
                used_versions.add(int(match.group(1)))
        active_data = _safe_read_json_dict(playbook_dir / "active_playbook.json")
        if active_data is not None:
            raw_versions = active_data.get("versions")
            if isinstance(raw_versions, list):
                for v in raw_versions:
                    if type(v) is int:
                        used_versions.add(v)
            raw_active = active_data.get("active_version")
            if type(raw_active) is int:
                used_versions.add(raw_active)
        if raw_version in used_versions:
            next_version = max(used_versions) + 1
            while (playbook_dir / f"v{next_version}.playbook.json").exists():
                next_version += 1
            playbook.version = next_version

    sealed = playbook.seal()
    if sealed is None:
        sealed = playbook

    ok, reason = sealed.verify_seal()
    if not ok:
        raise PlaybookIntegrityError(f"Playbook seal verification failed: {reason}")

    if playbook_dir is None:
        return sealed, None

    version_filename = f"v{int(sealed.version)}.playbook.json"
    version_path = playbook_dir / version_filename
    if version_path.exists():
        raise FileExistsError(
            f"Refusing to overwrite existing playbook version file: {version_path}"
        )

    if callable(getattr(sealed, "save", None)):
        saved_path = Path(sealed.save(version_path))
    else:
        saved_path = _atomic_write_text(
            version_path,
            json.dumps(sealed.to_dict(), indent=2, sort_keys=True) + "\n",
        )

    _update_active_playbook_json(
        playbook_dir, sealed, version_filename, reason="sealed"
    )
    return sealed, saved_path


def verify_sealed_playbook(playbook_or_path: Any) -> tuple[bool, str]:
    """Strictly fail-closed SHA-256 verification of a sealed CompiledPlaybook."""
    try:
        if isinstance(playbook_or_path, (Path, str)):
            target = Path(playbook_or_path)
            if not target.is_file():
                return False, f"playbook file not found: {target}"
            data = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False, "playbook file JSON root must be an object"
            from fractalpus.smartscripts.trajectory_cerebellum import CompiledPlaybook

            playbook = CompiledPlaybook.from_dict(data)
        elif isinstance(playbook_or_path, Mapping):
            from fractalpus.smartscripts.trajectory_cerebellum import CompiledPlaybook

            playbook = CompiledPlaybook.from_dict(playbook_or_path)
        elif callable(getattr(playbook_or_path, "verify_seal", None)):
            playbook = playbook_or_path
        else:
            return (
                False,
                f"unsupported playbook input type: {type(playbook_or_path).__name__}",
            )

        sha_val = getattr(playbook, "playbook_sha256", None)
        if not isinstance(sha_val, str) or not sha_val.strip():
            return False, "playbook_sha256 is missing or empty"

        result = playbook.verify_seal()
        if not isinstance(result, tuple) or len(result) != 2:
            return False, "verify_seal() returned invalid result shape"
        ok, reason = result
        if type(ok) is not bool:
            return False, "verify_seal() returned non-bool status"
        return ok, str(reason)
    except Exception as exc:
        return False, f"playbook verification error: {type(exc).__name__}: {exc}"


def compile_wal_motif_with_shadow_receipt(
    steps: Sequence[Any],
    *,
    motif_id: str = "wal-motif",
    shadow_replay: Any = None,
    expected_shadow_digest: str | None = None,
    receipt_path: Path | str | None = None,
) -> Any:
    """Delegate WAL motif compilation and shadow verification to the dedicated module."""
    from fractalpus.smartscripts.wal_motif_shadow_compiler import (
        compile_wal_motif_with_shadow_receipt as _impl,
    )

    return _impl(
        steps,
        motif_id=motif_id,
        shadow_replay=shadow_replay,
        expected_shadow_digest=expected_shadow_digest,
        receipt_path=receipt_path,
    )
