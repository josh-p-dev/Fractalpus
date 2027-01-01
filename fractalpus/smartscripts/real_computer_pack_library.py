"""Real-Computer SmartScript Pack Library (Canon Law 1 + SHA-256 Sealed).

Pure Python 3.10+ stdlib + package-qualified ``fractalpus.*`` imports only.
Provides:
- Three built-in real-computer SmartScript pack specs (``REAL_COMPUTER_PACK_SPECS``):
  1. ``real-computer-creative-studio``: Chromium CC0 asset fetch, Blender scene
     build/render, and DAW orchestral scoring via genuine OS hardware input.
  2. ``real-computer-dev-pr-verify``: Real-computer dev/PR verification via
     genuine OS hardware input and real-computer steps.
  3. ``real-computer-parallel-browser-research``: Multi-tab/parallel browser
     research with zero invented concurrency caps.
- Canon Law 1 step purity validator (``validate_canon_law_1_step_purity``).
- Recursive secret and machine-local path scrubber (``scrub_pack_payload``).
- Deterministic SHA-256 pack seal computation and fail-closed verification
  (``compute_pack_seal_sha256``, ``verify_sealed_pack_manifest``).
- Idempotent, atomic SHA-256-sealed manifest/script materialization
  (``build_real_computer_pack_manifest``, ``materialize_real_computer_packs``).
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import (
    InputParamSpec,
    SkillCondition,
    _utc_now_iso,
)
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
    generate_script_source,
)
from fractalpus.smartscripts.fleet_ops import _seed_manifest_payload

__all__ = [
    "REAL_COMPUTER_PACK_IDS",
    "REAL_COMPUTER_PACK_SPECS",
    "RealComputerPackSpec",
    "build_real_computer_pack_manifest",
    "compute_pack_seal_sha256",
    "materialize_real_computer_packs",
    "run_real_computer_pack_four_gear",
    "scrub_pack_payload",
    "validate_canon_law_1_step_purity",
    "verify_creative_studio_artifact_proof",
    "verify_sealed_pack_manifest",
]

REAL_COMPUTER_PACK_IDS: tuple[str, ...] = (
    "real-computer-creative-studio",
    "real-computer-dev-pr-verify",
    "real-computer-parallel-browser-research",
)

_UI_MODALITIES: frozenset[str] = frozenset({"ui", "desktop", "browser"})
_UI_STEP_KINDS: frozenset[str] = frozenset({"ui", "desktop", "browser", "ghost_hands"})

_CANON_LAW_1_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("blender --background", re.compile(r"\bblender\s+--background\b", re.IGNORECASE)),
    ("--python", re.compile(r"(?:^|\s)--python(?:\s|=|$)", re.IGNORECASE)),
    ("bpy", re.compile(r"\bbpy\b", re.IGNORECASE)),
    ("fluidsynth", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("reaper -renderproject", re.compile(r"\breaper\s+-renderproject\b", re.IGNORECASE)),
    ("urllib", re.compile(r"\burllib(?:\.request|\b)", re.IGNORECASE)),
    ("curl", re.compile(r"\bcurl\b", re.IGNORECASE)),
    ("Runtime.evaluate", re.compile(r"\bRuntime\.evaluate\b", re.IGNORECASE)),
    ("WM_SETTEXT", re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE)),
    ("osc://", re.compile(r"osc://|\bsend_osc\b", re.IGNORECASE)),
    ("rpc_bypass", re.compile(r"rpc_bypass", re.IGNORECASE)),
    ("private_rpc", re.compile(r"private_rpc", re.IGNORECASE)),
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{8,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{8,}"),
    re.compile(r"\b(?:api_key|token|secret|password)\s*[:=]\s*[^\s,\"']+", re.IGNORECASE),
)

_WINDOWS_USER_HOME_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s,\"']+(?:[\\/])?")
_POSIX_USER_HOME_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home)/[^/\s,\"']+(?:/)?")


@dataclass(frozen=True)
class RealComputerPackSpec:
    """Frozen specification for a built-in real-computer SmartScript pack."""

    skill_id: str
    workflow_name: str
    description: str
    category: str
    input_schema: tuple[InputParamSpec, ...]
    preconditions: tuple[SkillCondition, ...]
    steps: tuple[SmartScriptStep, ...]
    postconditions: tuple[SkillCondition, ...]


def _build_pack_specs() -> dict[str, RealComputerPackSpec]:
    creative_studio = RealComputerPackSpec(
        skill_id="real-computer-creative-studio",
        workflow_name="Real-Computer Creative Studio",
        description=(
            "End-to-end Creative Studio workflow using genuine OS hardware input: "
            "Chromium CC0 asset fetch via browser UI clicks/navigation, Blender scene "
            "build and render via desktop UI input, and DAW orchestral scoring via "
            "desktop UI input."
        ),
        category="creative-studio",
        input_schema=(
            InputParamSpec(name="asset_query", param_type="str", required=True),
            InputParamSpec(name="scene_name", param_type="str", required=True),
            InputParamSpec(name="score_title", param_type="str", required=True),
        ),
        preconditions=(
            SkillCondition(
                name="asset_query_non_empty",
                field_path="inputs.asset_query",
                operator="non_empty",
            ),
            SkillCondition(
                name="scene_name_non_empty",
                field_path="inputs.scene_name",
                operator="non_empty",
            ),
        ),
        steps=(
            SmartScriptStep(
                step_index=0,
                step_kind="browser",
                modality="browser",
                action="navigate_ui",
                params={
                    "app": "chromium",
                    "input_mode": "hardware_input",
                    "target_url": "https://polyhaven.com/assets",
                    "query": "{{asset_query}}",
                    "license_filter": "CC0",
                },
                expected_exit_code=0,
            ),
            SmartScriptStep(
                step_index=1,
                step_kind="browser",
                modality="browser",
                action="click",
                params={
                    "app": "chromium",
                    "input_mode": "hardware_input",
                    "control": "download_cc0_asset_button",
                    "query": "{{asset_query}}",
                },
                expected_exit_code=0,
            ),
            SmartScriptStep(
                step_index=2,
                step_kind="desktop",
                modality="desktop",
                action="hotkey",
                params={
                    "app": "blender",
                    "input_mode": "hardware_input",
                    "keys": ["ctrl", "n"],
                    "scene_name": "{{scene_name}}",
                },
                expected_exit_code=0,
            ),
            SmartScriptStep(
                step_index=3,
                step_kind="desktop",
                modality="desktop",
                action="click",
                params={
                    "app": "blender",
                    "input_mode": "hardware_input",
                    "menu_path": ["Render", "Render Image"],
                    "scene_name": "{{scene_name}}",
                },
                expected_exit_code=0,
            ),
            SmartScriptStep(
                step_index=4,
                step_kind="desktop",
                modality="desktop",
                action="drag",
                params={
                    "app": "daw",
                    "input_mode": "hardware_input",
                    "track": "orchestral_strings",
                    "score_title": "{{score_title}}",
                },
                expected_exit_code=0,
            ),
            SmartScriptStep(
                step_index=5,
                step_kind="desktop",
                modality="desktop",
                action="hotkey",
                params={
                    "app": "daw",
                    "input_mode": "hardware_input",
                    "keys": ["ctrl", "alt", "r"],
                    "score_title": "{{score_title}}",
                },
                expected_exit_code=0,
            ),
        ),
        postconditions=(
            SkillCondition(
                name="exit_code_zero",
                field_path="outputs.exit_code",
                operator="equals",
                expected=0,
            ),
        ),
    )

    dev_pr_verify = RealComputerPackSpec(
        skill_id="real-computer-dev-pr-verify",
        workflow_name="Real-Computer Dev & PR Verify",
        description=(
            "Real-computer developer and pull-request verification workflow using "
            "genuine OS hardware input across IDE, terminal, and browser PR checks."
        ),
        category="dev-pr-verify",
        input_schema=(
            InputParamSpec(name="repo_root", param_type="str", required=True),
            InputParamSpec(name="pr_url", param_type="str", required=True),
            InputParamSpec(name="test_command", param_type="str", required=False, default="pytest -q"),
        ),
        preconditions=(
            SkillCondition(
                name="repo_root_non_empty",
                field_path="inputs.repo_root",
                operator="non_empty",
            ),
            SkillCondition(
                name="pr_url_non_empty",
                field_path="inputs.pr_url",
                operator="non_empty",
            ),
        ),
        steps=(
            SmartScriptStep(
                step_index=0,
                step_kind="desktop",
                modality="desktop",
                action="hotkey",
                params={
                    "app": "ide",
                    "input_mode": "hardware_input",
                    "keys": ["ctrl", "`"],
                    "repo_root": "{{repo_root}}",
                },
                expected_exit_code=0,
            ),
            SmartScriptStep(
                step_index=1,
                step_kind="desktop",
                modality="desktop",
                action="type",
                params={
                    "app": "terminal",
                    "input_mode": "hardware_input",
                    "text": "{{test_command}}",
                    "press_enter": True,
                },
                expected_exit_code=0,
            ),
            SmartScriptStep(
                step_index=2,
                step_kind="browser",
                modality="browser",
                action="navigate_ui",
                params={
                    "app": "chromium",
                    "input_mode": "hardware_input",
                    "target_url": "{{pr_url}}",
                },
                expected_exit_code=0,
            ),
            SmartScriptStep(
                step_index=3,
                step_kind="browser",
                modality="browser",
                action="scroll",
                params={
                    "app": "chromium",
                    "input_mode": "hardware_input",
                    "direction": "down",
                    "inspect": "ci_checks_and_diff",
                },
                expected_exit_code=0,
            ),
        ),
        postconditions=(
            SkillCondition(
                name="exit_code_zero",
                field_path="outputs.exit_code",
                operator="equals",
                expected=0,
            ),
        ),
    )

    parallel_browser_research = RealComputerPackSpec(
        skill_id="real-computer-parallel-browser-research",
        workflow_name="Real-Computer Parallel Browser Research",
        description=(
            "Multi-tab parallel browser research workflow using genuine OS hardware "
            "input with unbounded resource-governed parallelism and zero invented caps."
        ),
        category="parallel-browser-research",
        input_schema=(
            InputParamSpec(name="research_topic", param_type="str", required=True),
            InputParamSpec(name="seed_urls", param_type="list", required=True),
        ),
        preconditions=(
            SkillCondition(
                name="research_topic_non_empty",
                field_path="inputs.research_topic",
                operator="non_empty",
            ),
        ),
        steps=(
            SmartScriptStep(
                step_index=0,
                step_kind="browser",
                modality="browser",
                action="hotkey",
                params={
                    "app": "chromium",
                    "input_mode": "hardware_input",
                    "keys": ["ctrl", "t"],
                    "parallelism_policy": "resource_governed_unbounded",
                },
                expected_exit_code=0,
            ),
            SmartScriptStep(
                step_index=1,
                step_kind="browser",
                modality="browser",
                action="navigate_ui",
                params={
                    "app": "chromium",
                    "input_mode": "hardware_input",
                    "seed_urls": "{{seed_urls}}",
                    "topic": "{{research_topic}}",
                },
                expected_exit_code=0,
            ),
            SmartScriptStep(
                step_index=2,
                step_kind="browser",
                modality="browser",
                action="scroll",
                params={
                    "app": "chromium",
                    "input_mode": "hardware_input",
                    "direction": "down",
                    "capture_notes": True,
                },
                expected_exit_code=0,
            ),
            SmartScriptStep(
                step_index=3,
                step_kind="browser",
                modality="browser",
                action="click",
                params={
                    "app": "chromium",
                    "input_mode": "hardware_input",
                    "control": "next_research_tab",
                    "topic": "{{research_topic}}",
                },
                expected_exit_code=0,
            ),
        ),
        postconditions=(
            SkillCondition(
                name="exit_code_zero",
                field_path="outputs.exit_code",
                operator="equals",
                expected=0,
            ),
        ),
    )

    specs = {
        creative_studio.skill_id: creative_studio,
        dev_pr_verify.skill_id: dev_pr_verify,
        parallel_browser_research.skill_id: parallel_browser_research,
    }
    return {skill_id: specs[skill_id] for skill_id in REAL_COMPUTER_PACK_IDS}


REAL_COMPUTER_PACK_SPECS: dict[str, RealComputerPackSpec] = _build_pack_specs()


# ---------------------------------------------------------------------------
# Canon Law 1 Purity Validation
# ---------------------------------------------------------------------------


def _collect_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str):
                out.append(k)
            _collect_strings(v, out)
    elif isinstance(value, (list, tuple)):
        if value and all(isinstance(item, str) for item in value):
            out.append(" ".join(value))
        for item in value:
            _collect_strings(item, out)


def _find_non_finite_paths(value: Any, path: str, out: list[str]) -> None:
    if isinstance(value, bool):
        return
    if isinstance(value, float) and not math.isfinite(value):
        out.append(f"{path}={value!r}")
    elif isinstance(value, dict):
        for k, v in value.items():
            _find_non_finite_paths(v, f"{path}.{k}", out)
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            _find_non_finite_paths(item, f"{path}[{i}]", out)


def validate_canon_law_1_step_purity(
    steps: Sequence[SmartScriptStep | dict[str, Any]],
) -> tuple[bool, list[str]]:
    """Validate that all steps obey Canon Law 1 (genuine OS hardware input, zero hollowing)."""
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes, bytearray)):
        return False, [f"steps must be a sequence of steps, got {type(steps).__name__}"]

    violations: list[str] = []

    for idx, raw_step in enumerate(steps):
        if isinstance(raw_step, SmartScriptStep):
            step_index = raw_step.step_index
            raw_step_kind = raw_step.step_kind
            if raw_step_kind is not None and not isinstance(raw_step_kind, str):
                violations.append(
                    f"step[{step_index}]: step_kind must be a str, got {type(raw_step_kind).__name__}"
                )
                step_kind = ""
            else:
                step_kind = (raw_step_kind or "").strip().lower()
            raw_modality = raw_step.modality
            if raw_modality is not None and not isinstance(raw_modality, str):
                violations.append(
                    f"step[{step_index}]: modality must be a str, got {type(raw_modality).__name__}"
                )
                modality = ""
            else:
                modality = (raw_modality or "").strip().lower()
            raw_action = raw_step.action
            if not isinstance(raw_action, str) or not raw_action.strip():
                violations.append(
                    f"step[{step_index}]: action must be a non-empty string"
                )
                action = ""
            else:
                action = raw_action
            if isinstance(raw_step.params, dict):
                params: dict[str, Any] = raw_step.params
            else:
                violations.append(
                    f"step[{step_index}]: params must be a dict, got {type(raw_step.params).__name__}"
                )
                params = {}
        elif isinstance(raw_step, dict):
            raw_idx = raw_step.get("step_index", idx)
            if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
                violations.append(
                    f"step[{idx}]: step_index must be an int, got {type(raw_idx).__name__}"
                )
                step_index = idx
            else:
                step_index = raw_idx
            raw_step_kind = raw_step.get("step_kind")
            if raw_step_kind is not None and not isinstance(raw_step_kind, str):
                violations.append(
                    f"step[{step_index}]: step_kind must be a str, got {type(raw_step_kind).__name__}"
                )
                step_kind = ""
            else:
                step_kind = (raw_step_kind or "").strip().lower()
            raw_modality = raw_step.get("modality")
            if raw_modality is not None and not isinstance(raw_modality, str):
                violations.append(
                    f"step[{step_index}]: modality must be a str, got {type(raw_modality).__name__}"
                )
                modality = ""
            else:
                modality = (raw_modality or "").strip().lower()
            raw_action = raw_step.get("action")
            if not isinstance(raw_action, str) or not raw_action.strip():
                violations.append(
                    f"step[{step_index}]: action must be a non-empty string"
                )
                action = ""
            else:
                action = raw_action
            raw_params = raw_step.get("params", {})
            if isinstance(raw_params, dict):
                params = raw_params
            else:
                violations.append(
                    f"step[{step_index}]: params must be a dict, got {type(raw_params).__name__}"
                )
                params = {}
            dict_non_finite: list[str] = []
            _find_non_finite_paths(
                {k: v for k, v in raw_step.items() if k != "params"},
                f"step[{step_index}]",
                dict_non_finite,
            )
            if dict_non_finite:
                violations.append(
                    f"step[{step_index}]: non-finite numeric value(s): {', '.join(dict_non_finite)}"
                )
        else:
            violations.append(f"step[{idx}]: unsupported step type {type(raw_step).__name__}")
            continue

        non_finite: list[str] = []
        _find_non_finite_paths(params, f"step[{step_index}].params", non_finite)
        if non_finite:
            violations.append(
                f"step[{step_index}]: non-finite numeric value(s): {', '.join(non_finite)}"
            )

        surface = (
            str(raw_step.get("surface", "")).strip().lower()
            if isinstance(raw_step, dict)
            else ""
        )
        action_lower = action.strip().lower()
        requires_hardware_input = (
            modality in _UI_MODALITIES
            or step_kind in _UI_STEP_KINDS
            or surface in _UI_MODALITIES
            or action_lower.startswith(("browser_", "desktop_", "ui_"))
        )
        input_mode = params.get("input_mode")
        if input_mode is None and isinstance(raw_step, dict):
            input_mode = raw_step.get("input_mode")
        if requires_hardware_input and input_mode != "hardware_input":
            violations.append(
                f"step[{step_index}]: UI/desktop/browser step missing input_mode='hardware_input'"
            )

        texts: list[str] = [action]
        if isinstance(raw_step, dict):
            _collect_strings(raw_step, texts)
        else:
            _collect_strings(params, texts)

        matched_labels: set[str] = set()
        for text in texts:
            for label, pattern in _CANON_LAW_1_FORBIDDEN_PATTERNS:
                if label not in matched_labels and pattern.search(text):
                    matched_labels.add(label)
                    violations.append(
                        f"step[{step_index}]: forbidden Canon Law 1 hollowing shortcut '{label}'"
                    )

    return len(violations) == 0, violations


# ---------------------------------------------------------------------------
# Scrubbing & Deterministic SHA-256 Sealing
# ---------------------------------------------------------------------------


def _scrub_string(text: str) -> str:
    scrubbed = text
    for pattern in _SECRET_PATTERNS:
        scrubbed = pattern.sub("<REDACTED_SECRET>", scrubbed)
    scrubbed = _WINDOWS_USER_HOME_RE.sub(
        lambda m: "<USER_HOME>/" if m.group(0).endswith(("\\", "/")) else "<USER_HOME>",
        scrubbed,
    )
    scrubbed = _POSIX_USER_HOME_RE.sub(
        lambda m: "<USER_HOME>/" if m.group(0).endswith("/") else "<USER_HOME>",
        scrubbed,
    )
    return scrubbed


def scrub_pack_payload(payload: Any) -> Any:
    """Recursively scrub secrets/tokens and machine-local user paths from *payload*."""
    if isinstance(payload, str):
        return _scrub_string(payload)
    if isinstance(payload, dict):
        return {k: scrub_pack_payload(v) for k, v in payload.items()}
    if isinstance(payload, list):
        return [scrub_pack_payload(item) for item in payload]
    if isinstance(payload, tuple):
        return tuple(scrub_pack_payload(item) for item in payload)
    return payload


def compute_pack_seal_sha256(payload: dict[str, Any]) -> str:
    """Compute deterministic SHA-256 hex digest over canonical scrubbed JSON excluding pack_seal_sha256."""
    if not isinstance(payload, dict):
        raise TypeError(f"payload must be a dict, got {type(payload).__name__}")
    filtered = {k: v for k, v in payload.items() if k != "pack_seal_sha256"}
    scrubbed = scrub_pack_payload(filtered)
    canonical = json.dumps(scrubbed, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return _sha256_hex(canonical)


def verify_sealed_pack_manifest(
    manifest_payload: dict[str, Any],
    *,
    script_path: Path | None = None,
) -> tuple[bool, str]:
    """Fail-closed verification of a sealed real-computer SmartScript manifest payload."""
    if not isinstance(manifest_payload, dict):
        return False, "manifest payload must be a dict"

    pack_seal = manifest_payload.get("pack_seal_sha256")
    if not isinstance(pack_seal, str) or not pack_seal.strip():
        return False, "missing or empty pack_seal_sha256"

    manifest_sha = manifest_payload.get("manifest_sha256")
    if not isinstance(manifest_sha, str) or not manifest_sha.strip():
        return False, "missing or empty manifest_sha256"

    try:
        expected_seal = compute_pack_seal_sha256(manifest_payload)
    except (TypeError, ValueError) as exc:
        return False, f"invalid manifest payload for sealing: {exc}"
    if pack_seal != expected_seal:
        return False, "pack_seal_sha256 mismatch (tampered or unsealed payload)"

    try:
        manifest = SmartScriptManifest.from_dict(manifest_payload)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        return False, f"invalid manifest schema: {exc}"

    if not isinstance(manifest.skill_id, str) or not manifest.skill_id.strip():
        return False, "missing or empty skill_id"

    if manifest.compute_sha256() != manifest.manifest_sha256:
        return False, "manifest_sha256 mismatch"

    if script_path is not None:
        integrity_ok, reason = manifest.verify_integrity(script_path)
        if not integrity_ok:
            return False, f"script integrity verification failed: {reason}"

    pure, violations = validate_canon_law_1_step_purity(manifest.steps)
    if not pure:
        return False, f"canon law 1 violation: {'; '.join(violations)}"

    return True, "ok"


# ---------------------------------------------------------------------------
# Atomic I/O Helpers
# ---------------------------------------------------------------------------


def _atomic_write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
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


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> Path:
    return _atomic_write_text(
        path,
        json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
    )


# ---------------------------------------------------------------------------
# Manifest Construction & Idempotent Materialization
# ---------------------------------------------------------------------------


def build_real_computer_pack_manifest(
    skill_id: str,
    *,
    version: int = 1,
) -> tuple[SmartScriptManifest, str]:
    """Build and SHA-256-seal a ``SmartScriptManifest`` and its generated Python script."""
    if not isinstance(skill_id, str) or not skill_id.strip():
        raise ValueError("skill_id must be a non-empty string")
    if skill_id not in REAL_COMPUTER_PACK_SPECS:
        raise ValueError(f"Unknown real-computer pack skill_id: {skill_id}")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError(f"version must be a positive int, got {version!r}")

    spec = REAL_COMPUTER_PACK_SPECS[skill_id]
    scrubbed_steps = [
        replace(step, params=scrub_pack_payload(dict(step.params)))
        for step in spec.steps
    ]

    pure, violations = validate_canon_law_1_step_purity(scrubbed_steps)
    if not pure:
        raise ValueError(
            f"Real-computer pack '{skill_id}' failed Canon Law 1 purity check: {'; '.join(violations)}"
        )

    script_filename = f"v{int(version)}_script.py"
    manifest = SmartScriptManifest(
        skill_id=spec.skill_id,
        workflow_name=spec.workflow_name,
        version=int(version),
        schema_version="2.0",
        input_schema=list(spec.input_schema),
        preconditions=list(spec.preconditions),
        steps=scrubbed_steps,
        postconditions=list(spec.postconditions),
        source_trajectory_ids=[f"real_computer_pack:{spec.skill_id}:v{int(version)}"],
        provenance="seeded",
        verified_run_count=0,
        enabled=True,
        degraded=False,
        compiled_at_utc=_utc_now_iso(),
        script_filename=script_filename,
    )

    script_source = generate_script_source(manifest)
    manifest.script_sha256 = _sha256_hex(script_source)
    manifest.manifest_sha256 = manifest.compute_sha256()
    return manifest, script_source


def _build_sealed_seed_payload(manifest: SmartScriptManifest) -> dict[str, Any]:
    payload = scrub_pack_payload(_seed_manifest_payload(manifest))
    payload["pack_seal_sha256"] = compute_pack_seal_sha256(payload)
    return payload


def materialize_real_computer_packs(
    store_dir: Path | str,
    *,
    skill_ids: Sequence[str] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Idempotently materialize SHA-256-sealed real-computer SmartScript packs into *store_dir*."""
    if isinstance(store_dir, str):
        if not store_dir.strip():
            raise ValueError("store_dir must not be empty or whitespace")
    elif not isinstance(store_dir, Path):
        raise TypeError(f"store_dir must be a Path or str, got {type(store_dir).__name__}")
    if not isinstance(overwrite, bool):
        raise TypeError(f"overwrite must be a bool, got {type(overwrite).__name__}")
    base_store = Path(store_dir)

    if skill_ids is None:
        target_ids = list(REAL_COMPUTER_PACK_IDS)
    else:
        if not isinstance(skill_ids, Sequence) or isinstance(skill_ids, (str, bytes, bytearray)):
            raise TypeError(
                f"skill_ids must be a sequence of strings, got {type(skill_ids).__name__}"
            )
        target_ids = []
        seen: set[str] = set()
        for raw_id in skill_ids:
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ValueError(f"skill_id must be a non-empty string, got {raw_id!r}")
            sid = raw_id.strip()
            if sid not in REAL_COMPUTER_PACK_SPECS:
                raise ValueError(f"Unknown real-computer pack skill_id: {sid}")
            if sid not in seen:
                seen.add(sid)
                target_ids.append(sid)

    materialized: list[str] = []
    refreshed: list[str] = []
    skipped: list[str] = []
    sealed_digests: dict[str, str] = {}

    for skill_id in target_ids:
        skill_dir = base_store / skill_id
        manifest_path = skill_dir / "v1.manifest.json"
        script_path = skill_dir / "v1_script.py"
        active_path = skill_dir / "active.json"

        fresh_manifest, fresh_script = build_real_computer_pack_manifest(skill_id, version=1)
        fresh_payload = _build_sealed_seed_payload(fresh_manifest)

        if not overwrite and (
            active_path.exists()
            or script_path.exists()
            or any(skill_dir.glob("v*.manifest.json"))
        ):
            try:
                active_data = json.loads(active_path.read_text(encoding="utf-8"))
                if not isinstance(active_data, dict) or active_data.get("active_version") != 1:
                    skipped.append(skill_id)
                    continue
                existing_payload = json.loads(manifest_path.read_text(encoding="utf-8"))
                seal_ok, _ = verify_sealed_pack_manifest(
                    existing_payload, script_path=script_path
                )
                existing = SmartScriptManifest.from_dict(existing_payload)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                skipped.append(skill_id)
                continue

            if (
                not seal_ok
                or not existing.enabled
                or existing.rollback_disabled
                or existing.degraded
                or existing.skill_id != skill_id
                or existing.version != 1
                or existing.source_trajectory_ids != fresh_manifest.source_trajectory_ids
            ):
                skipped.append(skill_id)
                continue

            comparable = replace(fresh_manifest, compiled_at_utc=existing.compiled_at_utc)
            if existing.script_sha256 == _sha256_hex(generate_script_source(comparable)):
                skipped.append(skill_id)
                sealed_digests[skill_id] = str(existing_payload["pack_seal_sha256"])
                continue

            _atomic_write_text(script_path, fresh_script)
            _atomic_write_json(manifest_path, fresh_payload)
            refreshed.append(skill_id)
            sealed_digests[skill_id] = str(fresh_payload["pack_seal_sha256"])
            continue

        _atomic_write_text(script_path, fresh_script)
        _atomic_write_json(manifest_path, fresh_payload)
        _atomic_write_json(
            active_path,
            {"skill_id": skill_id, "active_version": 1, "versions": [1]},
        )
        materialized.append(skill_id)
        sealed_digests[skill_id] = str(fresh_payload["pack_seal_sha256"])

    return {
        "store_dir": str(base_store),
        "materialized": materialized,
        "refreshed": refreshed,
        "skipped": skipped,
        "sealed_digests": sealed_digests,
    }


def verify_creative_studio_artifact_proof(
    artifacts: Sequence[dict[str, Any]],
    *,
    pack_id: str = "real-computer-creative-studio",
    steps: Sequence[SmartScriptStep | dict[str, Any]] | None = None,
    stage_b_paused: bool = True,
) -> dict[str, Any]:
    """Verify non-empty rendered pixel/audio/asset proof receipts with Bucket-A privacy.

    Scrubs machine-local usernames/paths and secrets from all receipt fields and
    never marks real captures as committable to git.
    """
    if not isinstance(artifacts, Sequence) or isinstance(artifacts, (str, bytes, bytearray)):
        return {
            "ok": False,
            "pack_id": str(pack_id),
            "error": f"artifacts must be a sequence of dicts, got {type(artifacts).__name__}",
            "verified_artifacts": [],
            "bucket_a_private": True,
            "stage_b_paused": bool(stage_b_paused),
            "commit_allowed": False,
        }

    violations: list[str] = []
    if steps is not None:
        pure, step_violations = validate_canon_law_1_step_purity(steps)
        if not pure:
            violations.extend(step_violations)

    if not artifacts:
        violations.append("no artifacts provided; bare-ok proof is rejected")

    verified_artifacts: list[dict[str, Any]] = []
    for idx, raw in enumerate(artifacts):
        if not isinstance(raw, dict):
            violations.append(f"artifact[{idx}]: must be a dict, got {type(raw).__name__}")
            continue
        modality = str(raw.get("modality") or "").strip().lower()
        if modality not in {"pixel", "image", "audio", "asset"}:
            violations.append(
                f"artifact[{idx}]: unsupported modality {modality!r}; expected pixel/image/audio/asset"
            )
            continue

        raw_path = raw.get("path")
        raw_bytes = raw.get("bytes_content")
        size_bytes = 0
        digest = ""
        if isinstance(raw_path, (str, Path)) and str(raw_path).strip():
            path_obj = Path(raw_path)
            if not path_obj.is_file():
                violations.append(f"artifact[{idx}]: missing file for modality '{modality}'")
                continue
            data = path_obj.read_bytes()
            size_bytes = len(data)
            if size_bytes == 0:
                violations.append(f"artifact[{idx}]: empty zero-byte file for modality '{modality}'")
                continue
            digest = _sha256_hex(data.decode("latin-1"))
            display_path = _scrub_string(str(path_obj))
        elif isinstance(raw_bytes, (bytes, bytearray)):
            size_bytes = len(raw_bytes)
            if size_bytes == 0:
                violations.append(f"artifact[{idx}]: empty byte payload for modality '{modality}'")
                continue
            digest = _sha256_hex(bytes(raw_bytes).decode("latin-1"))
            display_path = "<in_memory>"
        else:
            violations.append(
                f"artifact[{idx}]: missing media evidence (path or bytes_content) for modality '{modality}'"
            )
            continue

        verified_artifacts.append(
            scrub_pack_payload(
                {
                    "modality": modality,
                    "path": display_path,
                    "size_bytes": size_bytes,
                    "sha256": digest,
                    "local_only": True,
                }
            )
        )

    ok = len(violations) == 0 and len(verified_artifacts) > 0
    return scrub_pack_payload(
        {
            "ok": ok,
            "pack_id": str(pack_id),
            "verified_count": len(verified_artifacts),
            "verified_artifacts": verified_artifacts,
            "violations": violations,
            "bucket_a_private": True,
            "stage_b_paused": bool(stage_b_paused),
            "commit_allowed": False,
        }
    )


def run_real_computer_pack_four_gear(
    pack_id: str,
    **kwargs: Any,
) -> Any:
    """Thin delegation helper to the 4-gear real-computer SmartScript runner."""
    from fractalpus.smartscripts.four_gear_real_computer_runner import (
        run_four_gear_real_computer_pack,
    )

    return run_four_gear_real_computer_pack(pack_id, **kwargs)

