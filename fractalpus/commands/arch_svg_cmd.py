"""Cellular CLI command: ``fractalpus arch-svg`` (living SVG & Pareto generator)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from fractalpus.architect.living_svg_pareto_generator import (
    ParetoPoint,
    PrivacyViolationError,
    VALID_DOMINANCE_MODES,
    VALID_X_METRICS,
    audit_text_privacy,
    compute_pareto_frontier,
    discover_architecture_snapshot,
    render_architecture_svg,
    render_pareto_chart_svg,
    verify_svg_privacy,
)
from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.arch_svg_cmd"
CONSUMER_ID = "fractalpus.cli"
DEFAULT_ARCHITECTURE_TITLE = (
    "Fractalpus Living Architecture — 4-System Yin-Yang & 4-Tier Topology"
)
DEFAULT_PARETO_TITLE = "Release-Over-Release Pareto Frontier"


def _emit_cli_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = True,
    provenance: str = "live_execution",
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    detail: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Best-effort fail-open organ activation emission for CLI invocations."""
    decision_contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus arch-svg {phase}",
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": provenance,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=changed,
            tokens_saved_est=tokens_saved_est,
            cost_usd_saved=cost_usd_saved,
            provenance=provenance,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception:
        pass
    return decision_contract, decision_effect


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _emit_error(
    *,
    command: str,
    error: str,
    exit_code: int,
    as_json: bool,
    decision_contract: dict[str, Any],
    decision_effect: dict[str, Any],
    privacy_audit: dict[str, Any] | None = None,
    violations: list[str] | None = None,
) -> int:
    if as_json:
        payload: dict[str, Any] = {
            "command": command,
            "ok": False,
            "error": error,
            "exit_code": exit_code,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        if privacy_audit is not None:
            payload["privacy_audit"] = privacy_audit
        if violations is not None:
            payload["violations"] = violations
        _emit_json(payload)
    else:
        print(f"Error: {error}", file=sys.stderr)
    return exit_code


def _safe_basename(path_arg: str, *, fallback: str = "file") -> str:
    name = Path(path_arg).name
    if not name or audit_text_privacy(name):
        return fallback
    return name


def _safe_error_message(message: str, *, fallback: str) -> str:
    cleaned = message.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
    if not cleaned or len(cleaned) > 200 or audit_text_privacy(cleaned):
        return fallback
    return cleaned


def _audit_nested_value_privacy(
    value: Any,
    *,
    location: str,
    findings: list[str],
    seen: set[str],
) -> None:
    if isinstance(value, str):
        for category in audit_text_privacy(value):
            entry = f"{category}:{location}"
            if entry not in seen:
                seen.add(entry)
                findings.append(entry)
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                _audit_nested_value_privacy(
                    key,
                    location="metadata_key",
                    findings=findings,
                    seen=seen,
                )
            _audit_nested_value_privacy(
                item,
                location="metadata_value",
                findings=findings,
                seen=seen,
            )
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            _audit_nested_value_privacy(
                item,
                location=location,
                findings=findings,
                seen=seen,
            )


def _audit_points_privacy(points: list[ParetoPoint]) -> list[str]:
    findings: list[str] = []
    seen: set[str] = set()
    for point in points:
        _audit_nested_value_privacy(
            point.release,
            location="release",
            findings=findings,
            seen=seen,
        )
        _audit_nested_value_privacy(
            point.label,
            location="label",
            findings=findings,
            seen=seen,
        )
        _audit_nested_value_privacy(
            point.metadata,
            location="metadata_value",
            findings=findings,
            seen=seen,
        )
    return findings


def _write_svg_output(output_arg: str, svg: str) -> tuple[str, int]:
    out_path = Path(output_arg)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    normalized = svg.replace("\r\n", "\n").replace("\r", "\n")
    svg_bytes_data = normalized.encode("utf-8")

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=out_path.parent,
            prefix=".arch_svg_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(svg_bytes_data)
            handle.flush()
        os.replace(tmp_path, out_path)
        tmp_path = None
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    return _safe_basename(output_arg, fallback="output.svg"), len(svg_bytes_data)


def _load_points_payload(
    path_arg: str | None,
    inline_arg: str | None,
) -> list[ParetoPoint]:
    if path_arg is not None and inline_arg is not None:
        raise ValueError("Provide only one of --input or --points-json.")
    if inline_arg is not None:
        raw: Any = json.loads(inline_arg)
    elif path_arg is not None:
        raw = json.loads(Path(path_arg).read_text(encoding="utf-8"))
    else:
        raw = []

    if isinstance(raw, dict):
        if "points" not in raw:
            raise ValueError("Pareto JSON object must contain a 'points' list.")
        raw = raw["points"]
    if not isinstance(raw, list):
        raise ValueError(
            "Pareto payload must be a JSON list or an object with a 'points' list."
        )

    points: list[ParetoPoint] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"Pareto point at index {index} must be a JSON object.")
        points.append(ParetoPoint.from_dict(item))
    return points


def _handle_architecture(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    repo_root = str(getattr(args, "repo_root", "."))
    output_arg: str | None = getattr(args, "output", None)
    title = str(getattr(args, "title", DEFAULT_ARCHITECTURE_TITLE))

    try:
        snapshot = discover_architecture_snapshot(repo_root)
        svg = render_architecture_svg(snapshot=snapshot, title=title)
        audit = verify_svg_privacy(svg)
        if not audit.safe or not audit.xml_well_formed:
            audit_dict = audit.to_dict()
            violations = list(audit.violations)
            error_msg = _safe_error_message(
                audit.error,
                fallback="Generated architecture SVG failed privacy/XML verification.",
            )
            contract, effect = _emit_cli_activation(
                phase="architecture",
                before="source=repo_root",
                after="blocked=privacy_violation",
                receipt_id=f"arch-svg:architecture:blocked:{len(violations)}",
                changed=False,
                detail={
                    "error_type": "PrivacyAuditFailed",
                    "violation_count": len(violations),
                },
            )
            return _emit_error(
                command="architecture",
                error=error_msg,
                exit_code=1,
                as_json=as_json,
                decision_contract=contract,
                decision_effect=effect,
                privacy_audit=audit_dict,
                violations=violations,
            )
    except PrivacyViolationError as exc:
        violations = list(getattr(exc, "violations", ()))
        error_msg = _safe_error_message(
            str(exc),
            fallback="Architecture SVG failed privacy verification.",
        )
        contract, effect = _emit_cli_activation(
            phase="architecture",
            before="source=repo_root",
            after="blocked=privacy_violation",
            receipt_id=f"arch-svg:architecture:blocked:{len(violations)}",
            changed=False,
            detail={
                "error_type": "PrivacyViolationError",
                "violation_count": len(violations),
            },
        )
        return _emit_error(
            command="architecture",
            error=error_msg,
            exit_code=1,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
            violations=violations,
        )
    except FileNotFoundError:
        contract, effect = _emit_cli_activation(
            phase="architecture",
            before="source=repo_root",
            after="error=FileNotFoundError",
            receipt_id="arch-svg:architecture:error:FileNotFoundError",
            changed=False,
            detail={"error_type": "FileNotFoundError"},
        )
        return _emit_error(
            command="architecture",
            error="Repository root directory not found.",
            exit_code=2,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
        )
    except UnicodeDecodeError:
        contract, effect = _emit_cli_activation(
            phase="architecture",
            before="source=repo_root",
            after="error=UnicodeDecodeError",
            receipt_id="arch-svg:architecture:error:UnicodeDecodeError",
            changed=False,
            detail={"error_type": "UnicodeDecodeError"},
        )
        return _emit_error(
            command="architecture",
            error="Failed to decode UTF-8 input.",
            exit_code=2,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
        )
    except ValueError as exc:
        contract, effect = _emit_cli_activation(
            phase="architecture",
            before="source=repo_root",
            after="error=ValueError",
            receipt_id="arch-svg:architecture:error:ValueError",
            changed=False,
            detail={"error_type": "ValueError"},
        )
        return _emit_error(
            command="architecture",
            error=_safe_error_message(str(exc), fallback="Invalid input value."),
            exit_code=2,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
        )
    except OSError:
        contract, effect = _emit_cli_activation(
            phase="architecture",
            before="source=repo_root",
            after="error=OSError",
            receipt_id="arch-svg:architecture:error:OSError",
            changed=False,
            detail={"error_type": "OSError"},
        )
        return _emit_error(
            command="architecture",
            error="Failed to read input file.",
            exit_code=2,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
        )

    svg = svg.replace("\r\n", "\n").replace("\r", "\n")
    svg_bytes = len(svg.encode("utf-8"))
    output_name: str | None = None
    if output_arg:
        try:
            output_name, svg_bytes = _write_svg_output(output_arg, svg)
        except OSError:
            contract, effect = _emit_cli_activation(
                phase="architecture",
                before="source=repo_root",
                after="error=OSError",
                receipt_id="arch-svg:architecture:write_error:OSError",
                changed=False,
                detail={"error_type": "OSError"},
            )
            return _emit_error(
                command="architecture",
                error="Failed to write SVG output.",
                exit_code=2,
                as_json=as_json,
                decision_contract=contract,
                decision_effect=effect,
            )

    snapshot_dict = snapshot.to_dict()
    audit_dict = audit.to_dict()
    contract, effect = _emit_cli_activation(
        phase="architecture",
        before=f"source=repo_root,crates={len(snapshot.blood_crates)}",
        after=f"svg_bytes={svg_bytes},wrote_file={output_name is not None}",
        receipt_id=f"arch-svg:architecture:{len(snapshot.blood_crates)}:{svg_bytes}",
        changed=output_name is not None,
        detail={
            "blood_crates": len(snapshot.blood_crates),
            "python_subsystems": len(snapshot.python_subsystems),
            "cli_commands": len(snapshot.cli_commands),
            "svg_bytes": svg_bytes,
            "privacy_safe": bool(audit.safe),
        },
    )

    if as_json:
        payload: dict[str, Any] = {
            "command": "architecture",
            "svg_bytes": svg_bytes,
            "privacy_audit": audit_dict,
            "snapshot": snapshot_dict,
            "decision_contract": contract,
            "decision_effect": effect,
        }
        if output_name is not None:
            payload["output_path"] = output_name
        else:
            payload["svg"] = svg
        _emit_json(payload)
    elif output_name is not None:
        print(f"Wrote {svg_bytes} bytes to {output_name}")
    else:
        print(svg, end="")
    return 0


def _handle_pareto(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    input_arg: str | None = getattr(args, "input", None)
    inline_arg: str | None = getattr(args, "points_json", None)
    output_arg: str | None = getattr(args, "output", None)
    title = str(getattr(args, "title", DEFAULT_PARETO_TITLE))
    x_metric = str(getattr(args, "x_metric", "cost_usd"))
    dominance_mode = str(getattr(args, "dominance_mode", "3d"))
    source_role = (
        "inline"
        if inline_arg is not None
        else ("input" if input_arg is not None else "none")
    )

    try:
        points = _load_points_payload(input_arg, inline_arg)
        metadata_violations = _audit_points_privacy(points)
        if metadata_violations:
            contract, effect = _emit_cli_activation(
                phase="pareto",
                before=f"source={source_role},x_metric={x_metric},mode={dominance_mode}",
                after="blocked=privacy_violation",
                receipt_id=f"arch-svg:pareto:blocked:{len(metadata_violations)}",
                changed=False,
                detail={
                    "error_type": "PrivacyAuditFailed",
                    "violation_count": len(metadata_violations),
                },
            )
            return _emit_error(
                command="pareto",
                error="Pareto point metadata failed privacy verification.",
                exit_code=1,
                as_json=as_json,
                decision_contract=contract,
                decision_effect=effect,
                violations=metadata_violations,
            )

        pareto_result = compute_pareto_frontier(
            points,
            x_metric=x_metric,
            dominance_mode=dominance_mode,
        )
        svg = render_pareto_chart_svg(
            points,
            title=title,
            x_metric=x_metric,
            dominance_mode=dominance_mode,
        )
        audit = verify_svg_privacy(svg)
        if not audit.safe or not audit.xml_well_formed:
            audit_dict = audit.to_dict()
            violations = list(audit.violations)
            error_msg = _safe_error_message(
                audit.error,
                fallback="Generated Pareto SVG failed privacy/XML verification.",
            )
            contract, effect = _emit_cli_activation(
                phase="pareto",
                before=f"source={source_role},x_metric={x_metric},mode={dominance_mode}",
                after="blocked=privacy_violation",
                receipt_id=f"arch-svg:pareto:blocked:{len(violations)}",
                changed=False,
                detail={
                    "error_type": "PrivacyAuditFailed",
                    "violation_count": len(violations),
                },
            )
            return _emit_error(
                command="pareto",
                error=error_msg,
                exit_code=1,
                as_json=as_json,
                decision_contract=contract,
                decision_effect=effect,
                privacy_audit=audit_dict,
                violations=violations,
            )
    except PrivacyViolationError as exc:
        violations = list(getattr(exc, "violations", ()))
        error_msg = _safe_error_message(
            str(exc),
            fallback="Pareto SVG failed privacy verification.",
        )
        contract, effect = _emit_cli_activation(
            phase="pareto",
            before=f"source={source_role},x_metric={x_metric},mode={dominance_mode}",
            after="blocked=privacy_violation",
            receipt_id=f"arch-svg:pareto:blocked:{len(violations)}",
            changed=False,
            detail={
                "error_type": "PrivacyViolationError",
                "violation_count": len(violations),
            },
        )
        return _emit_error(
            command="pareto",
            error=error_msg,
            exit_code=1,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
            violations=violations,
        )
    except FileNotFoundError:
        contract, effect = _emit_cli_activation(
            phase="pareto",
            before=f"source={source_role},x_metric={x_metric},mode={dominance_mode}",
            after="error=FileNotFoundError",
            receipt_id="arch-svg:pareto:error:FileNotFoundError",
            changed=False,
            detail={"error_type": "FileNotFoundError"},
        )
        return _emit_error(
            command="pareto",
            error="Pareto input file not found.",
            exit_code=2,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
        )
    except json.JSONDecodeError:
        contract, effect = _emit_cli_activation(
            phase="pareto",
            before=f"source={source_role},x_metric={x_metric},mode={dominance_mode}",
            after="error=JSONDecodeError",
            receipt_id="arch-svg:pareto:error:JSONDecodeError",
            changed=False,
            detail={"error_type": "JSONDecodeError"},
        )
        return _emit_error(
            command="pareto",
            error="Invalid JSON payload.",
            exit_code=2,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
        )
    except UnicodeDecodeError:
        contract, effect = _emit_cli_activation(
            phase="pareto",
            before=f"source={source_role},x_metric={x_metric},mode={dominance_mode}",
            after="error=UnicodeDecodeError",
            receipt_id="arch-svg:pareto:error:UnicodeDecodeError",
            changed=False,
            detail={"error_type": "UnicodeDecodeError"},
        )
        return _emit_error(
            command="pareto",
            error="Failed to decode UTF-8 input.",
            exit_code=2,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
        )
    except OverflowError:
        contract, effect = _emit_cli_activation(
            phase="pareto",
            before=f"source={source_role},x_metric={x_metric},mode={dominance_mode}",
            after="error=OverflowError",
            receipt_id="arch-svg:pareto:error:OverflowError",
            changed=False,
            detail={"error_type": "OverflowError"},
        )
        return _emit_error(
            command="pareto",
            error="Numeric value out of finite range.",
            exit_code=2,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
        )
    except ValueError as exc:
        contract, effect = _emit_cli_activation(
            phase="pareto",
            before=f"source={source_role},x_metric={x_metric},mode={dominance_mode}",
            after="error=ValueError",
            receipt_id="arch-svg:pareto:error:ValueError",
            changed=False,
            detail={"error_type": "ValueError"},
        )
        return _emit_error(
            command="pareto",
            error=_safe_error_message(str(exc), fallback="Invalid Pareto input value."),
            exit_code=2,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
        )
    except OSError:
        contract, effect = _emit_cli_activation(
            phase="pareto",
            before=f"source={source_role},x_metric={x_metric},mode={dominance_mode}",
            after="error=OSError",
            receipt_id="arch-svg:pareto:error:OSError",
            changed=False,
            detail={"error_type": "OSError"},
        )
        return _emit_error(
            command="pareto",
            error="Failed to read input file.",
            exit_code=2,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
        )

    svg = svg.replace("\r\n", "\n").replace("\r", "\n")
    svg_bytes = len(svg.encode("utf-8"))
    output_name: str | None = None
    if output_arg:
        try:
            output_name, svg_bytes = _write_svg_output(output_arg, svg)
        except OSError:
            contract, effect = _emit_cli_activation(
                phase="pareto",
                before=f"source={source_role},points={len(points)},mode={dominance_mode}",
                after="error=OSError",
                receipt_id="arch-svg:pareto:write_error:OSError",
                changed=False,
                detail={"error_type": "OSError"},
            )
            return _emit_error(
                command="pareto",
                error="Failed to write SVG output.",
                exit_code=2,
                as_json=as_json,
                decision_contract=contract,
                decision_effect=effect,
            )

    pareto_dict = pareto_result.to_dict()
    audit_dict = audit.to_dict()
    contract, effect = _emit_cli_activation(
        phase="pareto",
        before=(
            f"source={source_role},points={len(points)},"
            f"x_metric={x_metric},mode={dominance_mode}"
        ),
        after=(
            f"frontier={len(pareto_result.frontier)},"
            f"dominated={len(pareto_result.dominated)},"
            f"svg_bytes={svg_bytes}"
        ),
        receipt_id=(
            f"arch-svg:pareto:{len(points)}:"
            f"{len(pareto_result.frontier)}:{x_metric}:{dominance_mode}"
        ),
        changed=output_name is not None,
        detail={
            "points": len(points),
            "frontier": len(pareto_result.frontier),
            "dominated": len(pareto_result.dominated),
            "x_metric": x_metric,
            "dominance_mode": dominance_mode,
            "svg_bytes": svg_bytes,
            "privacy_safe": bool(audit.safe),
        },
    )

    if as_json:
        payload: dict[str, Any] = {
            "command": "pareto",
            "svg_bytes": svg_bytes,
            "privacy_audit": audit_dict,
            "pareto": pareto_dict,
            "decision_contract": contract,
            "decision_effect": effect,
        }
        if output_name is not None:
            payload["output_path"] = output_name
        else:
            payload["svg"] = svg
        _emit_json(payload)
    elif output_name is not None:
        print(f"Wrote {svg_bytes} bytes to {output_name}")
    else:
        print(svg, end="")
    return 0


def _handle_verify_privacy(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    file_arg: str | None = getattr(args, "file", None)
    use_stdin = bool(getattr(args, "stdin", False))

    if bool(file_arg) == use_stdin:
        contract, effect = _emit_cli_activation(
            phase="verify-privacy",
            before="source=invalid",
            after="error=ValueError",
            receipt_id="arch-svg:verify-privacy:invalid_args",
            changed=False,
            detail={"error_type": "ValueError"},
        )
        return _emit_error(
            command="verify-privacy",
            error="Specify exactly one of --file or --stdin.",
            exit_code=2,
            as_json=as_json,
            decision_contract=contract,
            decision_effect=effect,
        )

    if use_stdin:
        source_role = "stdin"
        source_label = "stdin"
        try:
            svg_text = sys.stdin.read()
        except (OSError, UnicodeDecodeError) as exc:
            error_type = type(exc).__name__
            contract, effect = _emit_cli_activation(
                phase="verify-privacy",
                before="source=stdin",
                after=f"error={error_type}",
                receipt_id=f"arch-svg:verify-privacy:error:{error_type}",
                changed=False,
                detail={"error_type": error_type},
            )
            return _emit_error(
                command="verify-privacy",
                error="Failed to read input stream.",
                exit_code=2,
                as_json=as_json,
                decision_contract=contract,
                decision_effect=effect,
            )
    else:
        assert file_arg is not None
        source_role = "file"
        source_label = _safe_basename(file_arg, fallback="file")
        try:
            file_path = Path(file_arg)
            if not file_path.is_file():
                raise FileNotFoundError("SVG file not found.")
            svg_text = file_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            contract, effect = _emit_cli_activation(
                phase="verify-privacy",
                before="source=file",
                after="error=FileNotFoundError",
                receipt_id="arch-svg:verify-privacy:error:FileNotFoundError",
                changed=False,
                detail={"error_type": "FileNotFoundError"},
            )
            return _emit_error(
                command="verify-privacy",
                error="SVG file not found.",
                exit_code=2,
                as_json=as_json,
                decision_contract=contract,
                decision_effect=effect,
            )
        except UnicodeDecodeError:
            contract, effect = _emit_cli_activation(
                phase="verify-privacy",
                before="source=file",
                after="error=UnicodeDecodeError",
                receipt_id="arch-svg:verify-privacy:error:UnicodeDecodeError",
                changed=False,
                detail={"error_type": "UnicodeDecodeError"},
            )
            return _emit_error(
                command="verify-privacy",
                error="Failed to decode UTF-8 input.",
                exit_code=2,
                as_json=as_json,
                decision_contract=contract,
                decision_effect=effect,
            )
        except OSError:
            contract, effect = _emit_cli_activation(
                phase="verify-privacy",
                before="source=file",
                after="error=OSError",
                receipt_id="arch-svg:verify-privacy:error:OSError",
                changed=False,
                detail={"error_type": "OSError"},
            )
            return _emit_error(
                command="verify-privacy",
                error="Failed to read input file.",
                exit_code=2,
                as_json=as_json,
                decision_contract=contract,
                decision_effect=effect,
            )

    audit = verify_svg_privacy(svg_text)
    audit_dict = audit.to_dict()
    is_ok = bool(audit.safe and audit.xml_well_formed)
    try:
        byte_count = len(svg_text.encode("utf-8"))
    except UnicodeEncodeError:
        byte_count = 0
    contract, effect = _emit_cli_activation(
        phase="verify-privacy",
        before=f"source={source_role},bytes={byte_count}",
        after=f"safe={audit.safe},xml_well_formed={audit.xml_well_formed}",
        receipt_id=f"arch-svg:verify-privacy:{int(is_ok)}:{len(audit.violations)}",
        changed=False,
        detail={
            "safe": bool(audit.safe),
            "xml_well_formed": bool(audit.xml_well_formed),
            "violation_count": len(audit.violations),
        },
    )

    if as_json:
        payload: dict[str, Any] = {
            "command": "verify-privacy",
            "source": source_label,
            "safe": bool(audit.safe),
            "xml_well_formed": bool(audit.xml_well_formed),
            "privacy_audit": audit_dict,
            "decision_contract": contract,
            "decision_effect": effect,
        }
        _emit_json(payload)
    elif is_ok:
        print(f"SVG privacy audit passed ({source_label}).")
    else:
        details: list[str] = []
        if not audit.xml_well_formed:
            details.append(
                _safe_error_message(
                    audit.error,
                    fallback="XML is not well-formed.",
                )
            )
        if audit.violations:
            details.extend(audit.violations)
        summary = "; ".join(details) if details else "privacy verification failed."
        print(f"SVG privacy audit failed ({source_label}): {summary}", file=sys.stderr)

    return 0 if is_ok else 1


def cmd_arch_svg(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "arch_svg_cmd", None) or "architecture"
    if subcmd == "architecture":
        return _handle_architecture(args)
    if subcmd == "pareto":
        return _handle_pareto(args)
    if subcmd == "verify-privacy":
        return _handle_verify_privacy(args)
    raise ValueError(f"Unknown arch-svg subcommand: {subcmd!r}")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "arch-svg",
        help="Generate privacy-verified living architecture and Pareto frontier SVGs.",
    )
    p_root.set_defaults(func=cmd_arch_svg, arch_svg_cmd="architecture")
    sub = p_root.add_subparsers(dest="arch_svg_cmd")

    p_arch = sub.add_parser(
        "architecture",
        help="Render the living architecture SVG from live repo discovery.",
    )
    p_arch.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory to inspect (default: '.').",
    )
    p_arch.add_argument(
        "--output",
        default=None,
        help="Optional UTF-8 output path for the generated SVG.",
    )
    p_arch.add_argument(
        "--title",
        default=DEFAULT_ARCHITECTURE_TITLE,
        help="Diagram title text.",
    )
    p_arch.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print deterministic JSON output.",
    )
    p_arch.set_defaults(func=cmd_arch_svg, arch_svg_cmd="architecture")

    p_pareto = sub.add_parser(
        "pareto",
        help="Render a release-over-release Pareto frontier SVG.",
    )
    p_pareto.add_argument(
        "--input",
        default=None,
        help="Path to JSON file containing a list or {'points': [...]}.",
    )
    p_pareto.add_argument(
        "--points-json",
        default=None,
        help="Inline JSON string containing a list or {'points': [...]}.",
    )
    p_pareto.add_argument(
        "--output",
        default=None,
        help="Optional UTF-8 output path for the generated SVG.",
    )
    p_pareto.add_argument(
        "--title",
        default=DEFAULT_PARETO_TITLE,
        help="Chart title text.",
    )
    p_pareto.add_argument(
        "--x-metric",
        choices=VALID_X_METRICS,
        default="cost_usd",
        help="Horizontal axis metric (default: cost_usd).",
    )
    p_pareto.add_argument(
        "--dominance-mode",
        choices=VALID_DOMINANCE_MODES,
        default="3d",
        help="Pareto dominance mode: '2d' or '3d' (default: 3d).",
    )
    p_pareto.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print deterministic JSON output.",
    )
    p_pareto.set_defaults(func=cmd_arch_svg, arch_svg_cmd="pareto")

    p_verify = sub.add_parser(
        "verify-privacy",
        help="Verify an SVG is well-formed XML and free of local paths/secrets/embeds.",
    )
    p_verify.add_argument(
        "--file",
        default=None,
        help="Path to an SVG file to audit.",
    )
    p_verify.add_argument(
        "--stdin",
        action="store_true",
        help="Read SVG content from standard input.",
    )
    p_verify.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print deterministic JSON output.",
    )
    p_verify.set_defaults(func=cmd_arch_svg, arch_svg_cmd="verify-privacy")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="arch-svg",
    help="Generate privacy-verified living architecture and Pareto frontier SVGs.",
    register_parser=register_parser,
    handler=cmd_arch_svg,
    group="architect",
)
