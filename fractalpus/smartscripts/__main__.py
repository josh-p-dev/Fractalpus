"""Command-line interface for Fractalpus SmartScripts Engine."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .compiler import SmartScriptCompiler
from .healer import SelfHealingEngine, _parse_flag_hints, main as healer_main
from .recorder import (
    TrajectoryRecorder,
    append_session_step,
    finish_session,
    start_session,
)
from .runtime import SmartScriptRuntime, SmartScriptStore

DEFAULT_STORE_DIR = ".ops/smartscripts"
DEFAULT_WAL_PATH = ".ops/smartscripts/trajectories.wal.jsonl"
DEFAULT_SESSION_DIR = ".ops/smartscripts/sessions"


def _parse_typed_value(raw: str) -> Any:
    lowered = raw.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def _parse_conditions(raw_items: Sequence[str] | None) -> list[Any]:
    if not raw_items:
        return []
    from ._primitives import SkillCondition

    result: list[SkillCondition] = []
    for raw in raw_items:
        text = str(raw).strip()
        if not text:
            continue
        if text.startswith("{"):
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError(f"Invalid condition JSON: expected object, got {type(data).__name__}")
            field_path = str(data["field_path"])
            raw_op = str(data.get("operator", data.get("op", "equals")))
            op = "equals" if raw_op == "eq" else raw_op
            result.append(
                SkillCondition(
                    name=str(data.get("name", field_path)),
                    field_path=field_path,
                    operator=op,
                    expected=data.get("expected", data.get("value")),
                )
            )
        elif "=" in text:
            field_path, val = text.split("=", 1)
            fp = field_path.strip()
            result.append(
                SkillCondition(
                    name=fp,
                    field_path=fp,
                    operator="equals",
                    expected=_parse_typed_value(val.strip()),
                )
            )
        else:
            raise ValueError(f"Invalid condition {raw!r}: expected JSON object or field_path=value")
    return result


def _parse_inputs(pairs: Sequence[str] | None) -> dict[str, Any]:
    inputs: dict[str, Any] = {}
    if not pairs:
        return inputs
    for item in pairs:
        if "=" not in item:
            raise ValueError(f"Invalid --input {item!r}: expected key=value")
        key, value = item.split("=", 1)
        if not key:
            raise ValueError(f"Invalid --input {item!r}: key cannot be empty")
        inputs[key] = _parse_typed_value(value)
    return inputs


def _strip_leading_dashdash(argv: Sequence[str] | None) -> list[str]:
    items = list(argv or [])
    if items and items[0] == "--":
        items = items[1:]
    return items


def _emit_output(payload: Any, *, as_json: bool, summary: str | None = None) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    elif summary is not None:
        print(summary)
    else:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _emit_error(message: str, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps({"error": message}, sort_keys=True))
    else:
        print(f"error: {message}", file=sys.stderr)


def _cmd_record(args: argparse.Namespace) -> int:
    cmd = _strip_leading_dashdash(args.cmd)
    if not cmd:
        _emit_error("record requires a command after --", as_json=args.json)
        return 2
    inputs = _parse_inputs(args.input)
    with TrajectoryRecorder(
        args.workflow,
        wal_path=args.wal,
        inputs=inputs,
    ) as recorder:
        step = recorder.run_shell(cmd)
        trajectory = recorder.finish(verified=step.succeeded)
    payload = trajectory.to_dict()
    summary = (
        f"recorded workflow={trajectory.workflow_name} "
        f"trajectory_id={trajectory.trajectory_id} "
        f"exit_code={step.exit_code} succeeded={step.succeeded}"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0 if step.succeeded else 1


def _cmd_record_start(args: argparse.Namespace) -> int:
    inputs = _parse_inputs(args.input)
    result = start_session(
        args.workflow,
        session_dir=args.session_dir,
        wal_path=args.wal,
        inputs=inputs,
    )
    session_id = result.get("session_id", "") if isinstance(result, dict) else str(result)
    summary = f"started session={session_id} workflow={args.workflow}"
    _emit_output(result, as_json=args.json, summary=summary)
    return 0


def _cmd_record_step(args: argparse.Namespace) -> int:
    cmd = _strip_leading_dashdash(args.cmd)
    if not cmd:
        _emit_error("record-step requires a command after --", as_json=args.json)
        return 2
    step = append_session_step(
        args.session,
        session_dir=args.session_dir,
        argv=cmd,
    )
    payload = step.to_dict()
    summary = (
        f"session={args.session} step={step.step_index} "
        f"exit_code={step.exit_code} succeeded={step.succeeded}"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0 if step.succeeded else 1


def _cmd_record_finish(args: argparse.Namespace) -> int:
    trajectory = finish_session(args.session, session_dir=args.session_dir)
    payload = trajectory.to_dict()
    summary = (
        f"finished session={args.session} "
        f"trajectory_id={trajectory.trajectory_id} "
        f"steps={len(trajectory.steps)}"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0


def _cmd_compile(args: argparse.Namespace) -> int:
    require_live = True
    if args.allow_synthetic:
        require_live = False
    elif args.require_live:
        require_live = True

    out_dir = args.out_dir or args.store_dir or DEFAULT_STORE_DIR
    motif_id = getattr(args, "motif_id", None)
    workflow = getattr(args, "workflow", None)

    if not workflow and not motif_id:
        _emit_error("compile requires --workflow or --motif-id", as_json=args.json)
        return 2

    if motif_id:
        from datetime import datetime, timezone

        from . import miner as miner_mod
        from ._primitives import SkillCondition
        from .compiler import (
            InputParamSpec,
            SmartScriptManifest,
            SmartScriptStep,
            _write_version_artifacts,
            generate_script_source,
        )

        store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
        compiled = miner_mod.compile_motif_to_store(
            motif_id,
            store_dir=store_dir,
            out_dir=args.out_dir,
            allow_synthetic=not require_live,
        )
        skill_id = str(compiled["skill_id"])
        skill_dir = Path(compiled["skill_dir"])
        motif_manifest = compiled.get("manifest") if isinstance(compiled.get("manifest"), dict) else {}

        # Materialize v1 manifest + script for SmartScriptStore / shadow-verify / run
        # when compile_motif_to_store only emitted manifest.json.
        v1_manifest_path = skill_dir / "v1.manifest.json"
        v1_script_path = skill_dir / "v1_script.py"
        if not v1_manifest_path.is_file():
            raw_steps = motif_manifest.get("steps") or []
            steps: list[SmartScriptStep] = []
            for idx, raw_step in enumerate(raw_steps):
                if not isinstance(raw_step, dict):
                    continue
                argv = list(raw_step.get("argv_template") or [])
                if not argv:
                    skeleton = str(raw_step.get("command_skeleton") or "").strip()
                    if skeleton:
                        argv = skeleton.split()
                if argv:
                    step_kind = "shell"
                    params: dict[str, Any] = {"argv": argv}
                else:
                    step_kind = "python_callable"
                    params = {}
                steps.append(
                    SmartScriptStep(
                        step_index=int(raw_step.get("index", idx)),
                        step_kind=step_kind,
                        modality="cli" if step_kind == "shell" else "python",
                        action=str(raw_step.get("signature") or raw_step.get("tool_name") or f"step_{idx}"),
                        params=params,
                        expected_exit_code=0,
                        avg_tokens_used=250,
                    )
                )

            pre_conds = _parse_conditions(getattr(args, "precondition", None))
            post_conds = _parse_conditions(getattr(args, "postcondition", None))
            input_schema: list[InputParamSpec] = []
            if not pre_conds:
                input_schema.append(
                    InputParamSpec(
                        name="motif_ready",
                        param_type="bool",
                        required=False,
                        default=True,
                    )
                )
                pre_conds = [
                    SkillCondition(
                        name="motif_ready",
                        field_path="inputs.motif_ready",
                        operator="equals",
                        expected=True,
                    )
                ]
            if not post_conds:
                post_conds = [
                    SkillCondition(
                        name="exit_code_zero",
                        field_path="outputs.exit_code",
                        operator="equals",
                        expected=0,
                    )
                ]

            v1_provenance = "synthetic_test" if not require_live else "live_execution"
            metrics = motif_manifest.get("metrics") if isinstance(motif_manifest.get("metrics"), dict) else {}
            v1_manifest = SmartScriptManifest(
                skill_id=skill_id,
                workflow_name=str(motif_manifest.get("label") or skill_id),
                version=1,
                provenance=v1_provenance,
                verified_run_count=max(1, int(metrics.get("support", 1) or 1)),
                input_schema=input_schema,
                preconditions=pre_conds,
                steps=steps,
                postconditions=post_conds,
                compiled_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                script_filename="v1_script.py",
                commit_point_index=(
                    int(motif_manifest["commit_point_index"])
                    if isinstance(motif_manifest.get("commit_point_index"), int)
                    else None
                ),
            )
            source = generate_script_source(v1_manifest)
            # Write artifacts directly under skill_dir (supports custom --out-dir too).
            if skill_dir == Path(store_dir) / skill_id:
                v1_script_path, v1_manifest_path = _write_version_artifacts(Path(store_dir), v1_manifest, source)
            else:
                skill_dir.mkdir(parents=True, exist_ok=True)
                v1_script_path.write_text(source, encoding="utf-8")
                v1_manifest.script_sha256 = SmartScriptManifest.compute_sha256(v1_script_path)
                v1_manifest.save(v1_manifest_path)

        payload: dict[str, Any] = {
            "skill_id": skill_id,
            "motif_id": motif_id,
            "skill_dir": str(skill_dir),
            "manifest_path": str(compiled.get("manifest_path", v1_manifest_path)),
            "script_path": str(v1_script_path),
            "manifest": motif_manifest,
        }
        summary = (
            f"compiled motif_id={motif_id} skill_id={skill_id} "
            f"script={v1_script_path}"
        )
        _emit_output(payload, as_json=args.json, summary=summary)
        return 0

    compiler = SmartScriptCompiler(
        min_verified_runs=args.min_runs,
        require_live_provenance=require_live,
    )

    pre_conds = _parse_conditions(getattr(args, "precondition", None))
    post_conds = _parse_conditions(getattr(args, "postcondition", None))
    compile_kwargs: dict[str, Any] = {"out_dir": out_dir}
    if pre_conds:
        compile_kwargs["preconditions"] = pre_conds
    if post_conds:
        compile_kwargs["postconditions"] = post_conds

    manifest, script_result = compiler.compile_from_wal(
        args.wal,
        workflow,
        **compile_kwargs,
    )

    script_path = Path(out_dir) / manifest.skill_id / f"v{manifest.version}_script.py"
    if isinstance(script_result, Path):
        script_path = script_result
    elif isinstance(script_result, str):
        # compile_from_wal() returns (manifest, script_source: str).
        # Only treat it as a path if it is a single-line existing file path.
        looks_like_path = "\n" not in script_result and len(script_result) < 260
        if looks_like_path:
            candidate = Path(script_result)
            try:
                is_existing = candidate.exists()
            except OSError:
                is_existing = False
        else:
            candidate = None
            is_existing = False
        if is_existing and candidate is not None:
            script_path = candidate
        else:
            script_path.parent.mkdir(parents=True, exist_ok=True)
            if not script_path.exists():
                script_path.write_text(script_result, encoding="utf-8")

    payload = {
        "skill_id": manifest.skill_id,
        "manifest": manifest.to_dict(),
        "script_path": str(script_path),
    }
    if motif_id:
        payload["motif_id"] = motif_id
    summary = (
        f"compiled skill_id={manifest.skill_id} version={manifest.version} "
        f"steps={len(manifest.steps)} script={script_path}"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0


def _resolve_store_dir(store_dir: str | None, sandbox: str | None) -> str:
    if store_dir is not None and store_dir != DEFAULT_STORE_DIR:
        return store_dir
    if sandbox is not None:
        return str(Path(sandbox) / ".ops" / "smartscripts")
    return DEFAULT_STORE_DIR


def _cmd_mine(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    use_jev = not bool(getattr(args, "no_jev", False))
    if getattr(args, "jev", False):
        use_jev = True
    try:
        from . import miner as miner_mod
    except ImportError as exc:
        _emit_error(f"miner unavailable: {exc}", as_json=args.json)
        return 1

    result = miner_mod.mine_traces(
        args.traces,
        cursor_path=args.cursor,
        store_dir=store_dir,
        min_support=args.min_support,
        min_success=args.min_success,
        max_freedom=args.max_freedom,
        no_jev=not use_jev,
        use_jev=use_jev,
    )
    if isinstance(result, dict):
        admitted = result.get("admitted")
        if isinstance(admitted, list):
            result.setdefault("motifs", admitted)
            if admitted and isinstance(admitted[0], dict) and "motif_id" in admitted[0]:
                result.setdefault("motif_id", admitted[0]["motif_id"])
    summary = f"mined motifs from {args.traces}"
    _emit_output(result, as_json=args.json, summary=summary)
    return 0


def _cmd_shadow_verify(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    try:
        from . import runtime as runtime_mod
    except ImportError as exc:
        _emit_error(f"runtime unavailable: {exc}", as_json=args.json)
        return 1

    fixtures: list[dict[str, Any]] | None = None
    if args.fixtures:
        loaded = json.loads(Path(args.fixtures).read_text(encoding="utf-8"))
        if not isinstance(loaded, list):
            raise ValueError(f"fixtures file {args.fixtures!r} must contain a JSON list")
        fixtures = loaded

    result = runtime_mod.shadow_verify_skill(
        args.skill_id,
        store_dir=store_dir,
        version=args.version,
        fixtures=fixtures,
        auto_activate=bool(args.auto_activate),
        allow_synthetic=bool(args.allow_synthetic),
        check_shadowing=not bool(args.skip_shadowing),
    )
    ok = bool(result.get("verified", result.get("ok", result.get("passed", False)))) if isinstance(result, dict) else bool(result)
    summary = f"shadow-verify skill_id={args.skill_id} ok={ok}"
    _emit_output(result, as_json=args.json, summary=summary)
    return 0 if ok else 1


def _cmd_list(args: argparse.Namespace) -> int:
    store = SmartScriptStore(_resolve_store_dir(args.store_dir, getattr(args, "sandbox", None)))
    skills = store.list_skills()
    state_filter = getattr(args, "state", None)
    if state_filter:
        skills = [
            skill
            for skill in skills
            if str(skill.get("state", "")).lower() == state_filter.lower()
        ]
    if not skills:
        summary = "no smartscripts found"
    else:
        lines = []
        for skill in skills:
            sid = skill.get("skill_id", "?")
            ver = skill.get("active_version", "?")
            wf = skill.get("workflow_name", "")
            lines.append(f"{sid} (v{ver}) {wf}".strip())
        summary = "\n".join(lines)
    _emit_output(skills, as_json=args.json, summary=summary)
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    store = SmartScriptStore(store_dir)
    if args.skill_id:
        manifest, manifest_path, script_path = store.load_manifest(args.skill_id)
        integrity_ok, integrity_msg = manifest.verify_integrity(script_path)
        payload: dict[str, Any] = {
            "skill_id": manifest.skill_id,
            "version": manifest.version,
            "workflow_name": manifest.workflow_name,
            "manifest_path": str(manifest_path),
            "script_path": str(script_path),
            "integrity_ok": integrity_ok,
            "integrity_message": integrity_msg,
        }
        summary = (
            f"status skill_id={manifest.skill_id} version={manifest.version} "
            f"integrity_ok={integrity_ok}"
        )
        _emit_output(payload, as_json=args.json, summary=summary)
        return 0 if integrity_ok else 1

    skills = store.list_skills()
    payload = {"store_dir": store_dir, "count": len(skills), "skills": skills}
    summary = f"store={store_dir} skills={len(skills)}"
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0


def _cmd_reverify(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    try:
        from . import runtime as runtime_mod
    except ImportError as exc:
        _emit_error(f"runtime unavailable: {exc}", as_json=args.json)
        return 1

    reverify_fn = getattr(runtime_mod, "reverify_skill", None) or getattr(runtime_mod, "reverify", None)
    if reverify_fn is not None:
        result = reverify_fn(
            skill_id=args.skill_id,
            verify_all=args.all,
            store_dir=store_dir,
            if_version_changed=args.if_version_changed,
            current_version=args.current_version,
        )
        summary = f"reverify skill_id={args.skill_id or 'all'}"
        _emit_output(result, as_json=args.json, summary=summary)
        return 0

    store = SmartScriptStore(store_dir)
    targets = [args.skill_id] if args.skill_id else [s.get("skill_id") for s in store.list_skills() if s.get("skill_id")]
    results = []
    all_ok = True
    for sid in targets:
        manifest, _, script_path = store.load_manifest(sid)
        ok, msg = manifest.verify_integrity(script_path)
        if not ok:
            all_ok = False
        results.append({"skill_id": sid, "version": manifest.version, "integrity_ok": ok, "message": msg})
    payload = {"results": results, "all_ok": all_ok}
    summary = f"reverify count={len(results)} all_ok={all_ok}"
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0 if all_ok else 1


def _cmd_graduate(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    try:
        from . import graduation as grad_mod
    except ImportError as exc:
        _emit_error(f"graduation unavailable: {exc}", as_json=args.json)
        return 1

    result = grad_mod.prepare_graduation(
        args.skill_id,
        store_dir=store_dir,
        dry_run=args.dry_run,
        open_pr=args.open_pr,
    )
    eligible = bool(result.get("eligible", False))
    summary = (
        f"graduate skill_id={args.skill_id} eligible={eligible} "
        f"dry_run={args.dry_run} open_pr={args.open_pr}"
    )
    _emit_output(result, as_json=args.json, summary=summary)
    return 0 if eligible else 1


def _cmd_retire(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    store = SmartScriptStore(store_dir)
    retire_fn = getattr(store, "retire", None)
    if retire_fn is not None:
        result = retire_fn(args.skill_id, reason=args.reason)
        summary = f"retired skill_id={args.skill_id} reason={args.reason}"
        _emit_output(result, as_json=args.json, summary=summary)
        return 0

    result = {"skill_id": args.skill_id, "retired": False, "reason": args.reason, "error": "store.retire not implemented"}
    _emit_output(result, as_json=args.json, summary=f"retire unavailable for {args.skill_id}")
    return 1


def _cmd_inspect(args: argparse.Namespace) -> int:
    store = SmartScriptStore(_resolve_store_dir(args.store_dir, getattr(args, "sandbox", None)))
    manifest, manifest_path, script_path = store.load_manifest(
        args.skill_id,
        version=args.version,
    )
    integrity_ok, integrity_msg = manifest.verify_integrity(script_path)
    payload = {
        "manifest": manifest.to_dict(),
        "manifest_path": str(manifest_path),
        "script_path": str(script_path),
        "integrity_ok": integrity_ok,
        "integrity_message": integrity_msg,
    }
    summary = (
        f"skill_id={manifest.skill_id} version={manifest.version} "
        f"workflow={manifest.workflow_name} steps={len(manifest.steps)} "
        f"integrity_ok={integrity_ok} ({integrity_msg})"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0 if integrity_ok else 1


def _cmd_run(args: argparse.Namespace) -> int:
    inputs = _parse_inputs(args.input)
    sandbox = getattr(args, "sandbox", None)
    if sandbox is not None:
        inputs["repo_root"] = str(Path(sandbox).resolve())
    dry_run = bool(getattr(args, "dry_run", False))
    if dry_run:
        inputs.setdefault("dry_run", True)

    store_dir = _resolve_store_dir(args.store_dir, sandbox)
    healer: SelfHealingEngine | None = None
    if args.auto_heal:
        flag_hints = _parse_flag_hints(getattr(args, "flag_hint", []))
        from .fleet_ops import build_fleet_repair_callback, get_fleet_catalog

        catalog = get_fleet_catalog()
        merged: dict[str, str] = {}
        spec = catalog.get(args.skill_id)
        if spec is not None:
            merged.update(spec.default_flag_hints)
        merged.update(flag_hints)
        flag_hints = merged
        repair_callback = build_fleet_repair_callback(flag_hints)
        healer = SelfHealingEngine(flag_hints=flag_hints, repair_callback=repair_callback)

    runtime = SmartScriptRuntime(store_dir=store_dir, healer=healer)
    receipt = runtime.run(
        args.skill_id,
        inputs,
        version=args.version,
        auto_heal=args.auto_heal,
        dry_run=dry_run,
        require_live_provenance=not bool(getattr(args, "allow_synthetic", False)),
    )
    payload = receipt.to_dict()
    deopt_obj = payload.get("deopt_payload") if isinstance(payload.get("deopt_payload"), dict) else {}
    bailout_kind = (
        payload.get("bailout_kind")
        or payload.get("deopt_kind")
        or deopt_obj.get("deopt_code")
        or ""
    )
    if not bailout_kind and not receipt.success:
        err_text = str(payload.get("error", ""))
        if "POST_COMMIT_DEOPT" in err_text:
            bailout_kind = "POST_COMMIT_DEOPT"
        elif "DEOPT_BAILOUT" in err_text:
            bailout_kind = "DEOPT_BAILOUT"
    if bailout_kind in ("DEOPT_BAILOUT", "POST_COMMIT_DEOPT"):
        deopt_payload = {
            "event": bailout_kind,
            "skill_id": receipt.skill_id,
            "version": receipt.version,
            "receipt": payload,
        }
        _emit_output(
            deopt_payload,
            as_json=args.json,
            summary=f"{bailout_kind} skill_id={receipt.skill_id} version={receipt.version}",
        )
        return 1
    summary = (
        f"run skill_id={receipt.skill_id} version={receipt.version} "
        f"success={receipt.success} healed={receipt.healed} "
        f"latency_ms={receipt.latency_ms:.1f} tokens_used={receipt.tokens_used}"
    )
    _emit_output(payload, as_json=args.json, summary=summary)
    return 0 if receipt.success else 1


def _cmd_rollback(args: argparse.Namespace) -> int:
    store = SmartScriptStore(_resolve_store_dir(args.store_dir, getattr(args, "sandbox", None)))
    result = store.rollback(
        args.skill_id,
        args.to_version,
        reason=args.reason,
    )
    summary = (
        f"rolled back skill_id={args.skill_id} to_version={args.to_version} "
        f"reason={args.reason}"
    )
    _emit_output(result, as_json=args.json, summary=summary)
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    runtime = SmartScriptRuntime(store_dir=_resolve_store_dir(args.store_dir, getattr(args, "sandbox", None)))
    stats = runtime.get_stats()
    _emit_output(stats, as_json=args.json)
    return 0


def _cmd_heal(args: argparse.Namespace) -> int:
    rest = list(getattr(args, "rest", []))
    if not rest and getattr(args, "skill_id", None):
        rest.append(args.skill_id)
    if getattr(args, "store_dir", None):
        rest.extend(["--store-dir", args.store_dir])
    if getattr(args, "jev", None) is True:
        rest.append("--jev")
    elif getattr(args, "jev", None) is False:
        rest.append("--no-jev")
    if getattr(args, "json", False) and "--json" not in rest:
        rest.append("--json")
    return healer_main(rest)


def _cmd_breakers(args: argparse.Namespace) -> int:
    try:
        from . import breakers as breakers_mod
    except ImportError as exc:
        _emit_error(f"breakers unavailable: {exc}", as_json=args.json)
        return 1

    forward_argv: list[str] = []
    if getattr(args, "check", None):
        forward_argv.extend(["--check", *args.check])
    if getattr(args, "self_probe", False):
        forward_argv.append("--self-probe")
    if getattr(args, "json", False):
        forward_argv.append("--json")
    if getattr(args, "repo_root", None) is not None:
        forward_argv.extend(["--repo-root", str(args.repo_root)])
    if getattr(args, "base_ref", None) is not None:
        forward_argv.extend(["--base-ref", str(args.base_ref)])
    if getattr(args, "head_ref", None) is not None:
        forward_argv.extend(["--head-ref", str(args.head_ref)])
    if getattr(args, "lock_path", None) is not None:
        forward_argv.extend(["--lock-path", str(args.lock_path)])
    return int(breakers_mod.main(forward_argv))


def _cmd_fleet_list(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    from .fleet_ops import FLEET_SKILL_IDS

    skills = [
        skill
        for skill in SmartScriptStore(store_dir).list_skills()
        if skill.get("skill_id") in FLEET_SKILL_IDS
    ]

    if not skills:
        summary = "no fleet smartscripts found"
    else:
        lines = []
        for skill in skills:
            sid = skill.get("skill_id", "?")
            ver = skill.get("active_version", "?")
            wf = skill.get("workflow_name", "")
            lines.append(f"{sid} (v{ver}) {wf}".strip())
        summary = "\n".join(lines)
    _emit_output(skills, as_json=args.json, summary=summary)
    return 0


def _cmd_fleet_materialize(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    try:
        from .fleet_ops import materialize_fleet_scripts  # type: ignore[import-not-found]
    except ImportError as exc:
        _emit_error(f"fleet_ops unavailable: {exc}", as_json=args.json)
        return 1

    result = materialize_fleet_scripts(
        store_dir=store_dir,
        skill_id=args.skill_id,
        overwrite=args.overwrite,
    )
    summary = f"materialized fleet smartscripts into {store_dir}"
    _emit_output(result, as_json=args.json, summary=summary)
    return 0


def build_parser() -> argparse.ArgumentParser:
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )

    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.smartscripts",
        description="Fractalpus SmartScripts Engine CLI.",
        parents=[json_parent],
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # record
    p_record = subparsers.add_parser(
        "record",
        help="Record a single shell command execution into the WAL.",
        parents=[json_parent],
    )
    p_record.add_argument("--workflow", required=True, help="Workflow name.")
    p_record.add_argument("--wal", default=DEFAULT_WAL_PATH, help="WAL JSONL path.")
    p_record.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="K=V",
        help="Workflow input key=value pair (repeatable).",
    )
    p_record.add_argument("cmd", nargs=argparse.REMAINDER, help="Command after --.")
    p_record.set_defaults(func=_cmd_record)

    # record-start
    p_start = subparsers.add_parser(
        "record-start",
        help="Start a multi-step recording session.",
        parents=[json_parent],
    )
    p_start.add_argument("--workflow", required=True, help="Workflow name.")
    p_start.add_argument("--wal", default=DEFAULT_WAL_PATH, help="WAL JSONL path.")
    p_start.add_argument(
        "--session-dir",
        default=DEFAULT_SESSION_DIR,
        help="Session state directory.",
    )
    p_start.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="K=V",
        help="Workflow input key=value pair (repeatable).",
    )
    p_start.set_defaults(func=_cmd_record_start)

    # record-step
    p_step = subparsers.add_parser(
        "record-step",
        help="Append and execute a shell step in an active session.",
        parents=[json_parent],
    )
    p_step.add_argument("--session", required=True, help="Session identifier.")
    p_step.add_argument(
        "--session-dir",
        default=DEFAULT_SESSION_DIR,
        help="Session state directory.",
    )
    p_step.add_argument("cmd", nargs=argparse.REMAINDER, help="Command after --.")
    p_step.set_defaults(func=_cmd_record_step)

    # record-finish
    p_finish = subparsers.add_parser(
        "record-finish",
        help="Finish a recording session and commit to the WAL.",
        parents=[json_parent],
    )
    p_finish.add_argument("--session", required=True, help="Session identifier.")
    p_finish.add_argument(
        "--session-dir",
        default=DEFAULT_SESSION_DIR,
        help="Session state directory.",
    )
    p_finish.set_defaults(func=_cmd_record_finish)

    # mine
    p_mine = subparsers.add_parser(
        "mine",
        help="Mine recurring motifs from execution traces.",
        parents=[json_parent],
    )
    p_mine.add_argument("--traces", default=DEFAULT_WAL_PATH, help="Traces/WAL JSONL path.")
    p_mine.add_argument("--cursor", default=None, help="Optional cursor state path.")
    p_mine.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_mine.add_argument("--min-support", type=int, default=2, help="Minimum motif support count.")
    p_mine.add_argument("--min-success", type=float, default=0.8, help="Minimum motif success rate.")
    p_mine.add_argument("--max-freedom", type=float, default=0.35, help="Maximum behavior freedom threshold.")
    jev_group = p_mine.add_mutually_exclusive_group()
    jev_group.add_argument("--jev", action="store_true", default=False, help="Enable JEV scoring.")
    jev_group.add_argument("--no-jev", action="store_true", default=False, help="Disable JEV scoring.")
    p_mine.set_defaults(func=_cmd_mine)

    # compile
    p_compile = subparsers.add_parser(
        "compile",
        help="Compile recorded trajectories for a workflow into a SmartScript.",
        parents=[json_parent],
    )
    p_compile.add_argument("--workflow", default=None, help="Workflow name.")
    p_compile.add_argument("--motif-id", default=None, help="Mined motif ID to compile.")
    p_compile.add_argument("--wal", default=DEFAULT_WAL_PATH, help="WAL JSONL path.")
    p_compile.add_argument(
        "--out-dir",
        default=None,
        help="Output store directory (defaults to --store-dir).",
    )
    p_compile.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    prov_group = p_compile.add_mutually_exclusive_group()
    prov_group.add_argument(
        "--require-live",
        action="store_true",
        default=False,
        help="Require live execution provenance (default).",
    )
    prov_group.add_argument(
        "--allow-synthetic",
        action="store_true",
        default=False,
        help="Allow synthetic test provenance.",
    )
    p_compile.add_argument(
        "--min-runs",
        type=int,
        default=2,
        help="Minimum verified runs required to compile.",
    )
    p_compile.add_argument(
        "--precondition",
        action="append",
        default=[],
        metavar="SPEC",
        help="Precondition as JSON object or field_path=value (repeatable).",
    )
    p_compile.add_argument(
        "--postcondition",
        action="append",
        default=[],
        metavar="SPEC",
        help="Postcondition as JSON object or field_path=value (repeatable).",
    )
    p_compile.set_defaults(func=_cmd_compile)

    # shadow-verify
    p_shadow = subparsers.add_parser(
        "shadow-verify",
        help="Shadow-verify a compiled SmartScript before activation.",
        parents=[json_parent],
    )
    p_shadow.add_argument("skill_id", help="Skill ID to shadow-verify.")
    p_shadow.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_shadow.add_argument("--version", type=int, default=None, help="Specific version number.")
    p_shadow.add_argument("--fixtures", default=None, help="Optional fixtures JSON path.")
    p_shadow.add_argument("--auto-activate", action="store_true", default=False, help="Activate on pass.")
    p_shadow.add_argument("--allow-synthetic", action="store_true", default=False, help="Allow synthetic provenance.")
    p_shadow.add_argument("--skip-shadowing", action="store_true", default=False, help="Skip shadow execution.")
    p_shadow.set_defaults(func=_cmd_shadow_verify)

    # list
    p_list = subparsers.add_parser(
        "list",
        help="List compiled SmartScripts in the store.",
        parents=[json_parent],
    )
    p_list.add_argument(
        "--state",
        default=None,
        help="Optional lifecycle state filter.",
    )
    p_list.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    p_list.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    p_list.set_defaults(func=_cmd_list)

    # status
    p_status = subparsers.add_parser(
        "status",
        help="Show status for a SmartScript or the store.",
        parents=[json_parent],
    )
    p_status.add_argument("skill_id", nargs="?", default=None, help="Optional skill ID.")
    p_status.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    p_status.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    p_status.set_defaults(func=_cmd_status)

    # inspect
    p_inspect = subparsers.add_parser(
        "inspect",
        help="Inspect a SmartScript manifest and verify integrity.",
        parents=[json_parent],
    )
    p_inspect.add_argument("skill_id", help="Skill ID to inspect.")
    p_inspect.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    p_inspect.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    p_inspect.add_argument(
        "--version",
        type=int,
        default=None,
        help="Specific version number (defaults to active version).",
    )
    p_inspect.set_defaults(func=_cmd_inspect)

    # run
    p_run = subparsers.add_parser(
        "run",
        help="Execute a compiled SmartScript.",
        parents=[json_parent],
    )
    p_run.add_argument("skill_id", help="Skill ID to run.")
    p_run.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    p_run.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Run in dry-run mode.",
    )
    p_run.add_argument(
        "--flag-hint",
        action="append",
        default=[],
        metavar="OLD=NEW",
        help="Flag replacement hint OLD=NEW (repeatable).",
    )
    p_run.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="K=V",
        help="Input key=value pair (repeatable).",
    )
    p_run.add_argument(
        "--auto-heal",
        action="store_true",
        default=False,
        help="Enable SelfHealingEngine on step failure.",
    )
    p_run.add_argument(
        "--version",
        type=int,
        default=None,
        help="Specific version number (defaults to active version).",
    )
    p_run.add_argument(
        "--allow-synthetic",
        action="store_true",
        default=False,
        help="Allow synthetic_test provenance (unit tests only).",
    )
    p_run.set_defaults(func=_cmd_run)

    # rollback
    p_rollback = subparsers.add_parser(
        "rollback",
        help="Rollback a SmartScript to a previous version.",
        parents=[json_parent],
    )
    p_rollback.add_argument("skill_id", help="Skill ID to rollback.")
    p_rollback.add_argument(
        "--to-version",
        type=int,
        required=True,
        help="Target version number.",
    )
    p_rollback.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    p_rollback.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    p_rollback.add_argument(
        "--reason",
        default="operator_rollback",
        help="Rollback reason string.",
    )
    p_rollback.set_defaults(func=_cmd_rollback)

    # stats
    p_stats = subparsers.add_parser(
        "stats",
        help="Show SmartScript runtime statistics.",
        parents=[json_parent],
    )
    p_stats.add_argument(
        "--store-dir",
        default=DEFAULT_STORE_DIR,
        help="SmartScript store directory.",
    )
    p_stats.add_argument(
        "--sandbox",
        default=None,
        help="Optional sandbox repo root path.",
    )
    p_stats.set_defaults(func=_cmd_stats)

    # heal
    p_heal = subparsers.add_parser(
        "heal",
        help="Run a SmartScript with SelfHealingEngine enabled.",
        parents=[json_parent],
    )
    p_heal.add_argument("skill_id", nargs="?", default=None, help="Skill ID to heal.")
    p_heal.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    heal_jev_group = p_heal.add_mutually_exclusive_group()
    heal_jev_group.add_argument("--jev", dest="jev", action="store_true", default=None, help="Enable JEV healing.")
    heal_jev_group.add_argument("--no-jev", dest="jev", action="store_false", default=None, help="Disable JEV healing.")
    p_heal.add_argument("rest", nargs=argparse.REMAINDER)
    p_heal.set_defaults(func=_cmd_heal)

    # reverify
    p_reverify = subparsers.add_parser(
        "reverify",
        help="Re-verify one or all SmartScripts.",
        parents=[json_parent],
    )
    p_reverify.add_argument("skill_id", nargs="?", default=None, help="Optional skill ID.")
    p_reverify.add_argument("--all", action="store_true", default=False, help="Reverify all skills.")
    p_reverify.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_reverify.add_argument("--if-version-changed", action="store_true", default=False, help="Only reverify when version changed.")
    p_reverify.add_argument("--current-version", default=None, help="Current target version string.")
    p_reverify.set_defaults(func=_cmd_reverify)

    # graduate
    p_graduate = subparsers.add_parser(
        "graduate",
        help="Graduate a verified SmartScript.",
        parents=[json_parent],
    )
    p_graduate.add_argument("skill_id", help="Skill ID to graduate.")
    p_graduate.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_graduate.add_argument("--dry-run", action="store_true", default=False, help="Preview graduation without writing.")
    p_graduate.add_argument("--open-pr", action="store_true", default=False, help="Open a PR for graduated script.")
    p_graduate.set_defaults(func=_cmd_graduate)

    # retire
    p_retire = subparsers.add_parser(
        "retire",
        help="Retire a SmartScript from active use.",
        parents=[json_parent],
    )
    p_retire.add_argument("skill_id", help="Skill ID to retire.")
    p_retire.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_retire.add_argument("--reason", default="operator_retired", help="Retirement reason string.")
    p_retire.set_defaults(func=_cmd_retire)

    # breakers
    p_breakers = subparsers.add_parser(
        "breakers",
        help="Run G1-G6 deterministic circuit breakers.",
        parents=[json_parent],
    )
    p_breakers.add_argument("--check", nargs="+", default=["ALL"], help="Breakers to run: G1..G6 or ALL.")
    p_breakers.add_argument("--self-probe", action="store_true", default=False, help="Run end-to-end self-probe receipts.")
    p_breakers.add_argument("--repo-root", default=".", help="Repository/worktree root path.")
    p_breakers.add_argument("--base-ref", default=None, help="Base git ref for G5 merge-tree probe.")
    p_breakers.add_argument("--head-ref", default=None, help="Head git ref for G5 merge-tree probe.")
    p_breakers.add_argument("--lock-path", default=None, help="Lock path for G5 hygiene check.")
    p_breakers.set_defaults(func=_cmd_breakers)

    # fleet
    p_fleet = subparsers.add_parser(
        "fleet",
        help="Fleet SmartScripts operations.",
        parents=[json_parent],
    )
    fleet_subparsers = p_fleet.add_subparsers(dest="fleet_command", required=True)

    p_fleet_list = fleet_subparsers.add_parser(
        "list",
        help="List fleet SmartScripts.",
        parents=[json_parent],
    )
    p_fleet_list.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_fleet_list.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_fleet_list.set_defaults(func=_cmd_fleet_list)

    p_fleet_inspect = fleet_subparsers.add_parser(
        "inspect",
        help="Inspect a fleet SmartScript manifest.",
        parents=[json_parent],
    )
    p_fleet_inspect.add_argument("skill_id", help="Skill ID to inspect.")
    p_fleet_inspect.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_fleet_inspect.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_fleet_inspect.add_argument("--version", type=int, default=None, help="Specific version number.")
    p_fleet_inspect.set_defaults(func=_cmd_inspect)

    p_fleet_run = fleet_subparsers.add_parser(
        "run",
        help="Execute a fleet SmartScript.",
        parents=[json_parent],
    )
    p_fleet_run.add_argument("skill_id", help="Skill ID to run.")
    p_fleet_run.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_fleet_run.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_fleet_run.add_argument("--dry-run", action="store_true", default=False, help="Run in dry-run mode.")
    p_fleet_run.add_argument("--auto-heal", action="store_true", default=False, help="Enable SelfHealingEngine.")
    p_fleet_run.add_argument("--flag-hint", action="append", default=[], metavar="OLD=NEW", help="Flag replacement hint.")
    p_fleet_run.add_argument("--input", action="append", default=[], metavar="K=V", help="Input key=value pair.")
    p_fleet_run.add_argument("--version", type=int, default=None, help="Specific version number.")
    p_fleet_run.set_defaults(func=_cmd_run)

    p_fleet_mat = fleet_subparsers.add_parser(
        "materialize",
        help="Materialize fleet SmartScripts into a store.",
        parents=[json_parent],
    )
    p_fleet_mat.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_fleet_mat.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_fleet_mat.add_argument("--skill-id", default=None, help="Optional specific skill ID to materialize.")
    p_fleet_mat.add_argument("--overwrite", action="store_true", default=False, help="Overwrite existing scripts.")
    p_fleet_mat.set_defaults(func=_cmd_fleet_materialize)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    # Preserve top-level --json even when a subparser also defines --json.
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    top_level_json = False
    if "--json" in raw_argv:
        # Only peek before positional args break expectations; argparse still parses it.
        top_level_json = True

    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    if top_level_json and not getattr(args, "json", False):
        args.json = True

    try:
        return int(args.func(args))
    except ValueError as exc:
        if "Invalid --input" in str(exc):
            _emit_error(str(exc), as_json=args.json)
            return 2
        _emit_error(str(exc), as_json=args.json)
        return 1
    except Exception as exc:
        _emit_error(str(exc), as_json=args.json)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
