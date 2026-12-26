"""I/O, template rendering, DAG plan building, and anchor-ring helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import json
import os
from pathlib import Path
import re
import tempfile
from typing import TYPE_CHECKING, Any

from fractalpus.smartscripts._primitives import (
    InputParamSpec,
    _slugify,
)
from fractalpus.smartscripts.dag import (
    DagNode,
    compile_dag,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    CerebellumError,
    DesktopAnchor,
    TrajectoryStep,
    populate_desktop_anchor_ring,
)

from .constants import (
    _TEMPLATE_VAR_RE,
    _facade_attr,
)

if TYPE_CHECKING:
    from .models import OutcomeLabel


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _read_json_or_jsonl(path: Path) -> list[Any]:
    text = path.read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped:
        return []
    if path.suffix.lower() == ".jsonl":
        items: list[Any] = []
        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise CerebellumError(
                    f"Malformed JSONL in {path} line {line_no}: {exc}"
                ) from exc
        return items
    try:
        parsed = json.loads(stripped)
        return [parsed]
    except json.JSONDecodeError:
        items = []
        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            items.append(json.loads(line))
        return items


def _collect_raw_text_fragments(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        if value:
            out.append(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            out.append(str(k))
            _collect_raw_text_fragments(v, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_raw_text_fragments(item, out)


def _step_to_raw_fragments(step: TrajectoryStep) -> list[str]:
    fragments: list[str] = [step.action]
    _collect_raw_text_fragments(step.params, fragments)
    _collect_raw_text_fragments(step.metadata, fragments)
    _collect_raw_text_fragments(step.expected_outputs, fragments)
    _collect_raw_text_fragments(step.outputs, fragments)

    if step.desktop_anchor is not None:
        fragments.extend(
            [
                step.desktop_anchor.window_title_pattern,
                step.desktop_anchor.process_name,
                step.desktop_anchor.app_id,
                step.desktop_anchor.uia_automation_id,
                step.desktop_anchor.uia_name,
            ]
        )
        fragments.extend(step.desktop_anchor.uia_path)
    if step.browser_anchor is not None:
        fragments.extend(
            [
                step.browser_anchor.url_pattern,
                step.browser_anchor.css_selector,
                step.browser_anchor.ax_role,
                step.browser_anchor.ax_name,
                step.browser_anchor.data_testid,
            ]
        )
        _collect_raw_text_fragments(step.browser_anchor.dom_assertion, fragments)
    if step.cli_anchor is not None:
        fragments.append(" ".join(step.cli_anchor.argv))
        fragments.append(step.cli_anchor.cwd_pattern)
        fragments.append(step.cli_anchor.stdout_contains)
        fragments.append(step.cli_anchor.stdout_regex)
    if step.sub_playbook_anchor is not None:
        fragments.append(step.sub_playbook_anchor.target_playbook_id)
        fragments.append(step.sub_playbook_anchor.output_namespace)
        _collect_raw_text_fragments(step.sub_playbook_anchor.input_bindings, fragments)
    if step.hybrid_anchor is not None:
        if step.hybrid_anchor.prompt_template:
            fragments.append(step.hybrid_anchor.prompt_template)
        _collect_raw_text_fragments(step.hybrid_anchor.expected_schema, fragments)

    return [f for f in fragments if f]


def _render_template_str(template: str, inputs: Mapping[str, Any]) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in inputs:
            return str(inputs[key])
        parts = key.split(".")
        cur: Any = inputs
        for part in parts:
            if isinstance(cur, Mapping) and part in cur:
                cur = cur[part]
            else:
                return match.group(0)
        return str(cur)

    return _TEMPLATE_VAR_RE.sub(_replace, template)


def _render_template_value(value: Any, inputs: Mapping[str, Any]) -> Any:
    if isinstance(value, str):
        full = _TEMPLATE_VAR_RE.fullmatch(value)
        if full is not None:
            key = full.group(1)
            if key in inputs:
                return copy.deepcopy(inputs[key])
        return _render_template_str(value, inputs)
    if isinstance(value, dict):
        return {k: _render_template_value(v, inputs) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_template_value(item, inputs) for item in value]
    return copy.deepcopy(value)


def _render_step_with_inputs(step: TrajectoryStep, inputs: Mapping[str, Any]) -> TrajectoryStep:
    rendered = copy.deepcopy(step)
    rendered.params = _render_template_value(rendered.params, inputs)
    if rendered.browser_anchor is not None and rendered.browser_anchor.url_pattern:
        rendered.browser_anchor.url_pattern = _render_template_str(
            rendered.browser_anchor.url_pattern, inputs
        )
    if rendered.cli_anchor is not None:
        rendered.cli_anchor.argv = [
            _render_template_str(arg, inputs) for arg in rendered.cli_anchor.argv
        ]
        if rendered.cli_anchor.cwd_pattern:
            rendered.cli_anchor.cwd_pattern = _render_template_str(
                rendered.cli_anchor.cwd_pattern, inputs
            )
    if rendered.desktop_anchor is not None and rendered.desktop_anchor.window_title_pattern:
        rendered.desktop_anchor.window_title_pattern = _render_template_str(
            rendered.desktop_anchor.window_title_pattern, inputs
        )
    if rendered.sub_playbook_anchor is not None and rendered.sub_playbook_anchor.input_bindings:
        rendered.sub_playbook_anchor.input_bindings = _render_template_value(
            rendered.sub_playbook_anchor.input_bindings, inputs
        )
    return rendered


def _extract_template_vars_from_step(step: TrajectoryStep) -> set[str]:
    found: set[str] = set()
    for frag in _step_to_raw_fragments(step):
        for match in _TEMPLATE_VAR_RE.finditer(frag):
            found.add(match.group(1))
    return found


def _build_dag_plan_dict(
    plan_id: str,
    steps: Sequence[TrajectoryStep],
    *,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a validated ``smartscript.v2`` DagPlan dict with ``det`` and ``call`` nodes.

    Strictly omits G9 timer triggers (no ``jev_s1`` timer nodes).
    """
    nodes: list[DagNode] = []
    prev_id: str | None = None

    for idx, step in enumerate(steps):
        node_id = f"step_{idx}_{_slugify(step.modality)}_{_slugify(step.action)}".replace("-", "_")
        deps: tuple[str, ...] = (prev_id,) if prev_id is not None else ()
        if step.modality == "smartscript" and step.sub_playbook_anchor is not None:
            anchor = step.sub_playbook_anchor
            sha_pin = anchor.target_sha256.strip().lower()
            if sha_pin.startswith("sha256:"):
                sha_pin = sha_pin[7:].strip()
            ref = f"{anchor.target_playbook_id}@sha256:{sha_pin}"
            spec: dict[str, Any] = {
                "ref": ref,
                "target_playbook_id": anchor.target_playbook_id,
                "target_sha256": sha_pin,
                "input_bindings": copy.deepcopy(anchor.input_bindings),
                "output_namespace": anchor.output_namespace,
                "step_index": idx,
                "step": step.to_dict(),
            }
            nodes.append(DagNode(id=node_id, kind="call", depends_on=deps, spec=spec))
        else:
            cmd_ref = f"{step.modality}:{step.action}"
            spec = {
                "ref": cmd_ref,
                "modality": step.modality,
                "action": step.action,
                "step_index": idx,
                "effect_class": "pure" if step.modality in {"cli", "fs"} else "ui",
                "idempotent": step.modality == "cli" or (step.modality == "fs" and step.action != "fs_write"),
                "step": step.to_dict(),
            }
            if step.cli_anchor is not None and step.cli_anchor.argv:
                spec["argv"] = list(step.cli_anchor.argv)
            nodes.append(DagNode(id=node_id, kind="det", depends_on=deps, spec=spec))
        prev_id = node_id

    plan = compile_dag(
        plan_id=plan_id,
        nodes=nodes,
        metadata=dict(metadata or {}),
    )
    return plan.to_dict()


def _normalize_outcome_labels(
    outcome_labels: Mapping[str, OutcomeLabel] | Path | str | Sequence[Any] | None,
) -> dict[str, OutcomeLabel]:
    from .ingest import load_outcome_labels
    from .models import OutcomeLabel

    if outcome_labels is None:
        return {}
    if isinstance(outcome_labels, Mapping):
        if outcome_labels and all(isinstance(v, OutcomeLabel) for v in outcome_labels.values()):
            return dict(outcome_labels)  # type: ignore[arg-type]
    return load_outcome_labels(outcome_labels)


def _auto_populate_step_anchor_ring(
    step: TrajectoryStep,
    raw_step: Mapping[str, Any] | None = None,
) -> None:
    """Automatically populate multi-scale visual-anchor rings from frame/context metadata.

    Strips transient raw frame bytes from ``step.metadata`` so compiled DAGs
    never retain raw screenshots (Hard Privacy Rail).
    """
    meta = step.metadata if isinstance(step.metadata, dict) else {}
    src = raw_step if isinstance(raw_step, Mapping) else {}

    frame_rgb = src.get("frame_rgb") if src.get("frame_rgb") is not None else meta.get("frame_rgb")
    image_bytes = (
        src.get("image_bytes")
        or src.get("frame_bytes")
        or src.get("screenshot_bytes")
        or meta.get("image_bytes")
        or meta.get("frame_bytes")
        or meta.get("screenshot_bytes")
    )
    bbox = (
        src.get("target_bbox")
        or src.get("bbox")
        or meta.get("target_bbox")
        or meta.get("bbox")
    )
    siblings = (
        src.get("siblings")
        if src.get("siblings") is not None
        else meta.get("siblings")
    )
    ring_meta = src.get("anchor_ring") if isinstance(src.get("anchor_ring"), Mapping) else meta.get("anchor_ring")

    if step.modality == "desktop" and not step.sensitive_redacted:
        if step.desktop_anchor is None:
            step.desktop_anchor = DesktopAnchor()
        anchor = step.desktop_anchor
        if isinstance(ring_meta, Mapping):
            if not anchor.inner_ring_dhash and ring_meta.get("inner_ring_dhash"):
                anchor.inner_ring_dhash = str(ring_meta["inner_ring_dhash"])
            if not anchor.outer_ring_dhash and ring_meta.get("outer_ring_dhash"):
                anchor.outer_ring_dhash = str(ring_meta["outer_ring_dhash"])
            if not anchor.pixel_hash_anchor and anchor.inner_ring_dhash:
                anchor.pixel_hash_anchor = anchor.inner_ring_dhash
            if anchor.roi_norm_milli is None and isinstance(ring_meta.get("roi_norm_milli"), (list, tuple)):
                raw_roi = ring_meta["roi_norm_milli"]
                if len(raw_roi) == 4:
                    anchor.roi_norm_milli = (int(raw_roi[0]), int(raw_roi[1]), int(raw_roi[2]), int(raw_roi[3]))
            if not anchor.sibling_offsets and isinstance(ring_meta.get("sibling_offsets"), (list, tuple)):
                anchor.sibling_offsets = list(ring_meta["sibling_offsets"])
        if frame_rgb is not None or isinstance(image_bytes, (bytes, bytearray)):
            _facade_attr("populate_desktop_anchor_ring", populate_desktop_anchor_ring)(
                anchor,
                bbox=bbox if isinstance(bbox, (list, tuple)) and len(bbox) == 4 else None,
                frame_rgb=frame_rgb if isinstance(frame_rgb, (tuple, list)) and len(frame_rgb) == 3 else None,
                image_bytes=bytes(image_bytes) if isinstance(image_bytes, (bytes, bytearray)) else None,
                siblings=siblings if isinstance(siblings, (list, tuple)) else None,
            )

    # Hard Privacy Rail: never persist transient raw frames in compiled metadata.
    if isinstance(step.metadata, dict):
        for transient_key in ("frame_rgb", "image_bytes", "frame_bytes", "screenshot_bytes"):
            step.metadata.pop(transient_key, None)


def _infer_step_input_specs(steps: Sequence[TrajectoryStep]) -> list[InputParamSpec]:
    vars_found: set[str] = set()
    for step in steps:
        vars_found.update(_extract_template_vars_from_step(step))
    return [InputParamSpec(name=name, param_type="str", required=True) for name in sorted(vars_found)]
