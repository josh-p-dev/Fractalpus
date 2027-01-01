"""Command-line interface for Fractalpus SmartScripts Engine."""

from __future__ import annotations

import argparse
import base64
import contextlib
import inspect
import io
import json
import shlex
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from fractalpus.cli_json_arg import parse_ps51_json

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
DEFAULT_CEREBELLUM_STORE_DIR = ".ops/smartscripts/cerebellum"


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


def _parse_value_for_schema_type(raw: str, schema_type: str | None) -> Any:
    if schema_type is None or not schema_type.strip():
        return _parse_typed_value(raw)
    norm = schema_type.strip().lower()
    if norm in ("str", "string"):
        return raw
    if norm == "int":
        try:
            return int(raw)
        except ValueError:
            return raw
    if norm == "float":
        try:
            return float(raw)
        except ValueError:
            return raw
    if norm == "bool":
        lowered = raw.lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
        return raw
    if norm in ("list", "dict"):
        try:
            parsed = parse_ps51_json(raw)
        except ValueError:
            return raw
        if norm == "list" and isinstance(parsed, list):
            return parsed
        if norm == "dict" and isinstance(parsed, dict):
            return parsed
        return raw
    return _parse_typed_value(raw)


def _parse_inputs(
    pairs: Sequence[str] | None,
    *,
    schema_types: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    inputs: dict[str, Any] = {}
    if not pairs:
        return inputs
    for item in pairs:
        stripped = item.strip()
        if stripped.startswith("{") and "=" not in stripped.split(":", 1)[0]:
            parsed_obj = parse_ps51_json(stripped)
            if not isinstance(parsed_obj, dict):
                raise ValueError(f"Invalid --input {item!r}: expected JSON object")
            inputs.update(parsed_obj)
            continue
        if "=" not in item:
            raise ValueError(f"Invalid --input {item!r}: expected key=value")
        key, value = item.split("=", 1)
        if not key:
            raise ValueError(f"Invalid --input {item!r}: key cannot be empty")
        if schema_types is not None:
            inputs[key] = _parse_value_for_schema_type(value, schema_types.get(key))
        else:
            inputs[key] = _parse_typed_value(value)
    return inputs


def _strip_leading_dashdash(argv: Sequence[str] | None) -> list[str]:
    items = list(argv or [])
    if items and items[0] == "--":
        items = items[1:]
    return items


def _emit_output(
    payload: Any,
    *,
    as_json: bool,
    summary: str | None = None,
    verb: str | None = None,
    ok: bool = True,
    envelope: bool = True,
) -> None:
    if as_json:
        if not envelope:
            print(json.dumps(payload, indent=2, sort_keys=True, default=str))
            return
        env: dict[str, Any] = {
            "schema": "fractalpus.ss.v1",
            "verb": verb or "unknown",
            "ok": bool(ok),
            "data": payload,
        }
        if isinstance(payload, dict):
            # Preserve legacy top-level keys without clobbering envelope fields.
            out = {k: v for k, v in payload.items() if k not in env}
            out.update(env)
        else:
            out = env
        print(json.dumps(out, indent=2, sort_keys=True, default=str))
    elif summary is not None:
        print(summary)
    else:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _emit_error(
    message: str,
    *,
    as_json: bool,
    verb: str | None = None,
) -> None:
    if as_json:
        envelope = {
            "schema": "fractalpus.ss.v1",
            "verb": verb or "unknown",
            "ok": False,
            "error": message,
        }
        print(json.dumps(envelope, sort_keys=True))
    else:
        print(f"error: {message}", file=sys.stderr)


def _split_cmd_string_windows(cmd_opt: str) -> list[str]:
    """Pure-Python Windows CommandLineToArgvW splitter preserving backslashes."""
    args: list[str] = []
    i = 0
    n = len(cmd_opt)
    while i < n:
        while i < n and cmd_opt[i] in (" ", "\t"):
            i += 1
        if i >= n:
            break
        buf: list[str] = []
        in_quotes = False
        while i < n:
            ch = cmd_opt[i]
            if ch == "\\":
                num_bs = 0
                while i < n and cmd_opt[i] == "\\":
                    num_bs += 1
                    i += 1
                if i < n and cmd_opt[i] == '"':
                    buf.append("\\" * (num_bs // 2))
                    if num_bs % 2 == 1:
                        buf.append('"')
                        i += 1
                    else:
                        if in_quotes and i + 1 < n and cmd_opt[i + 1] == '"':
                            buf.append('"')
                            i += 2
                        else:
                            in_quotes = not in_quotes
                            i += 1
                else:
                    buf.append("\\" * num_bs)
            elif ch == '"':
                if in_quotes and i + 1 < n and cmd_opt[i + 1] == '"':
                    buf.append('"')
                    i += 2
                else:
                    in_quotes = not in_quotes
                    i += 1
            elif ch in (" ", "\t") and not in_quotes:
                break
            else:
                buf.append(ch)
                i += 1
        args.append("".join(buf))
    return args


def _split_cmd_string(cmd_opt: str, *, is_windows: bool | None = None) -> list[str]:
    """Split a command string into argv using platform-appropriate rules."""
    if not cmd_opt or not cmd_opt.strip():
        return []
    use_windows = (sys.platform == "win32") if is_windows is None else bool(is_windows)
    if use_windows:
        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes

                shell32 = ctypes.windll.shell32
                kernel32 = ctypes.windll.kernel32
                shell32.CommandLineToArgvW.argtypes = [
                    wintypes.LPCWSTR,
                    ctypes.POINTER(ctypes.c_int),
                ]
                shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
                kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
                kernel32.LocalFree.restype = wintypes.HLOCAL

                argc = ctypes.c_int(0)
                argv_ptr = shell32.CommandLineToArgvW(cmd_opt, ctypes.byref(argc))
                if argv_ptr:
                    try:
                        return [argv_ptr[idx] for idx in range(argc.value)]
                    finally:
                        kernel32.LocalFree(argv_ptr)
            except (OSError, AttributeError, ValueError):
                pass
        return _split_cmd_string_windows(cmd_opt)
    try:
        return shlex.split(cmd_opt, posix=True)
    except ValueError:
        return cmd_opt.split()


def _resolve_record_cmd(args: argparse.Namespace) -> list[str]:
    """Resolve command argv from --argv-base64, --argv-json, positional REMAINDER, or --cmd."""
    argv_base64 = getattr(args, "argv_base64", None)
    if argv_base64 is not None:
        try:
            raw_bytes = base64.b64decode(argv_base64, validate=True)
            decoded_text = raw_bytes.decode("utf-8")
            parsed = json.loads(decoded_text)
        except Exception as exc:
            raise ValueError(f"invalid --argv-base64: {exc}") from exc
        if not isinstance(parsed, list) or not parsed or not all(
            isinstance(item, str) for item in parsed
        ):
            raise ValueError("--argv-base64 must decode to a non-empty JSON array of strings")
        return list(parsed)

    argv_json = getattr(args, "argv_json", None)
    if argv_json is not None:
        try:
            parsed = json.loads(argv_json)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"invalid --argv-json: {exc} "
                "(tip: on PowerShell 5.1, use --argv-base64 to avoid quote stripping)"
            ) from exc
        if not isinstance(parsed, list) or not parsed or not all(
            isinstance(item, str) for item in parsed
        ):
            raise ValueError("--argv-json must be a non-empty JSON array of strings")
        return list(parsed)

    cmd = _strip_leading_dashdash(getattr(args, "cmd", None))
    if cmd:
        return cmd
    cmd_opt = getattr(args, "cmd_opt", None)
    if isinstance(cmd_opt, str) and cmd_opt.strip():
        return _split_cmd_string(cmd_opt)
    return []


def _cmd_record(args: argparse.Namespace) -> int:
    try:
        cmd = _resolve_record_cmd(args)
    except ValueError as exc:
        _emit_error(str(exc), as_json=args.json, verb="record")
        return 2
    if not cmd:
        _emit_error(
            "record requires a command after -- (or via --cmd '<command>' / --argv-json '[...]' / --argv-base64 '<b64>')",
            as_json=args.json,
            verb="record",
        )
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
    _emit_output(payload, as_json=args.json, summary=summary, verb="record", ok=step.succeeded)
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
    _emit_output(result, as_json=args.json, summary=summary, verb="record-start", ok=True)
    return 0


def _cmd_record_step(args: argparse.Namespace) -> int:
    try:
        cmd = _resolve_record_cmd(args)
    except ValueError as exc:
        _emit_error(str(exc), as_json=args.json, verb="record-step")
        return 2
    if not cmd:
        _emit_error(
            "record-step requires a command after -- (or via --cmd '<command>' / --argv-json '[...]' / --argv-base64 '<b64>')",
            as_json=args.json,
            verb="record-step",
        )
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
    _emit_output(payload, as_json=args.json, summary=summary, verb="record-step", ok=step.succeeded)
    return 0 if step.succeeded else 1


def _cmd_record_finish(args: argparse.Namespace) -> int:
    trajectory = finish_session(args.session, session_dir=args.session_dir)
    payload = trajectory.to_dict()
    summary = (
        f"finished session={args.session} "
        f"trajectory_id={trajectory.trajectory_id} "
        f"steps={len(trajectory.steps)}"
    )
    _emit_output(payload, as_json=args.json, summary=summary, verb="record-finish", ok=True)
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
        _emit_error("compile requires --workflow or --motif-id", as_json=args.json, verb="compile")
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
        _emit_output(payload, as_json=args.json, summary=summary, verb="compile", ok=True)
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
    _emit_output(payload, as_json=args.json, summary=summary, verb="compile", ok=True)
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
        _emit_error(f"miner unavailable: {exc}", as_json=args.json, verb="mine")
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
    _emit_output(result, as_json=args.json, summary=summary, verb="mine", ok=True)
    return 0


def _cmd_shadow_verify(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    try:
        from . import runtime as runtime_mod
    except ImportError as exc:
        _emit_error(f"runtime unavailable: {exc}", as_json=args.json, verb="shadow-verify")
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
    _emit_output(result, as_json=args.json, summary=summary, verb="shadow-verify", ok=ok)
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
    _emit_output(skills, as_json=args.json, summary=summary, verb="list", ok=True)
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
        _emit_output(payload, as_json=args.json, summary=summary, verb="status", ok=integrity_ok)
        return 0 if integrity_ok else 1

    skills = store.list_skills()
    payload = {"store_dir": store_dir, "count": len(skills), "skills": skills}
    summary = f"store={store_dir} skills={len(skills)}"
    _emit_output(payload, as_json=args.json, summary=summary, verb="status", ok=True)
    return 0


def _cmd_reverify(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    try:
        from . import runtime as runtime_mod
    except ImportError as exc:
        _emit_error(f"runtime unavailable: {exc}", as_json=args.json, verb="reverify")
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
        _emit_output(result, as_json=args.json, summary=summary, verb="reverify", ok=True)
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
    _emit_output(payload, as_json=args.json, summary=summary, verb="reverify", ok=all_ok)
    return 0 if all_ok else 1


def _cmd_graduate(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    try:
        from . import graduation as grad_mod
    except ImportError as exc:
        _emit_error(f"graduation unavailable: {exc}", as_json=args.json, verb="graduate")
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
    _emit_output(result, as_json=args.json, summary=summary, verb="graduate", ok=eligible)
    return 0 if eligible else 1


def _cmd_retire(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    from . import runtime as runtime_mod

    result = runtime_mod.retire_skill(
        args.skill_id,
        store_dir=store_dir,
        reason=args.reason,
    )
    retired = bool(result.get("retired")) if isinstance(result, dict) else False
    reason = result.get("reason", args.reason) if isinstance(result, dict) else args.reason
    summary = f"retire skill_id={args.skill_id} retired={retired} reason={reason}"
    _emit_output(result, as_json=args.json, summary=summary, verb="retire", ok=retired)
    return 0 if retired else 1


def _extract_input_schema_summary(manifest: Any) -> list[dict[str, Any]]:
    schema_items: list[dict[str, Any]] = []
    for spec in getattr(manifest, "input_schema", None) or ():
        if isinstance(spec, Mapping):
            name = str(spec.get("name", ""))
            param_type = str(spec.get("param_type", spec.get("type", "any")))
            required = bool(spec.get("required", False))
            default = spec.get("default")
            description = str(spec.get("description", ""))
        else:
            name = str(getattr(spec, "name", ""))
            param_type = str(getattr(spec, "param_type", "any"))
            required = bool(getattr(spec, "required", False))
            default = getattr(spec, "default", None)
            description = str(getattr(spec, "description", ""))
        entry: dict[str, Any] = {
            "name": name,
            "param_type": param_type,
            "required": required,
            "default": default,
        }
        if description:
            entry["description"] = description
        schema_items.append(entry)
    return schema_items


def _compute_gear_breakdown(manifest: Any) -> dict[str, int]:
    counts = {"S0": 0, "S1": 0, "S2": 0}
    s1_markers = ("jev", "triage", "classify", "classifier", "browser", "vision", "ocr", "http", "api", "probe")
    s2_markers = ("llm", "agent", "model", "prompt", "reason", "synthesize", "system2", "heal")
    for step in getattr(manifest, "steps", None) or ():
        if isinstance(step, Mapping):
            raw_gear = step.get("gear") or step.get("tier")
            step_kind = str(step.get("step_kind", "")).strip().lower()
            modality = str(step.get("modality", "")).strip().lower()
        else:
            raw_gear = getattr(step, "gear", None) or getattr(step, "tier", None)
            step_kind = str(getattr(step, "step_kind", "")).strip().lower()
            modality = str(getattr(step, "modality", "")).strip().lower()
        if raw_gear is not None:
            g = str(raw_gear).strip().upper()
            if g in ("S0", "0"):
                counts["S0"] += 1
                continue
            if g in ("S1", "1"):
                counts["S1"] += 1
                continue
            if g in ("S2", "2"):
                counts["S2"] += 1
                continue
        combined = f"{step_kind} {modality}"
        if any(m in combined for m in s2_markers):
            counts["S2"] += 1
        elif any(m in combined for m in s1_markers):
            counts["S1"] += 1
        else:
            counts["S0"] += 1
    return counts


def _cmd_inspect(args: argparse.Namespace) -> int:
    store = SmartScriptStore(_resolve_store_dir(args.store_dir, getattr(args, "sandbox", None)))
    manifest, manifest_path, script_path = store.load_manifest(
        args.skill_id,
        version=args.version,
    )
    integrity_ok, integrity_msg = manifest.verify_integrity(script_path)
    input_schema = _extract_input_schema_summary(manifest)
    gear_breakdown = _compute_gear_breakdown(manifest)
    payload = {
        "manifest": manifest.to_dict(),
        "manifest_path": str(manifest_path),
        "script_path": str(script_path),
        "integrity_ok": integrity_ok,
        "integrity_message": integrity_msg,
        "input_schema": input_schema,
        "gear_breakdown": gear_breakdown,
    }
    if input_schema:
        input_lines = []
        for spec in input_schema:
            req_tag = "required" if spec["required"] else f"default={spec['default']!r}"
            input_lines.append(f"  --input {spec['name']}=<{spec['param_type']}> ({req_tag})")
        inputs_block = "inputs:\n" + "\n".join(input_lines)
    else:
        inputs_block = "inputs: none"
    gears_line = f"gears: S0={gear_breakdown['S0']} S1={gear_breakdown['S1']} S2={gear_breakdown['S2']}"
    summary = (
        f"skill_id={manifest.skill_id} version={manifest.version} "
        f"workflow={manifest.workflow_name} steps={len(manifest.steps)} "
        f"integrity_ok={integrity_ok} ({integrity_msg})\n"
        f"{gears_line}\n"
        f"{inputs_block}"
    )
    _emit_output(payload, as_json=args.json, summary=summary, verb="inspect", ok=integrity_ok)
    return 0 if integrity_ok else 1


def _cmd_run(args: argparse.Namespace) -> int:
    sandbox = getattr(args, "sandbox", None)
    store_dir = _resolve_store_dir(args.store_dir, sandbox)

    schema_types: dict[str, str] = {}
    try:
        manifest, _, _ = SmartScriptStore(store_dir).load_manifest(
            args.skill_id,
            version=args.version,
        )
        schema_types = {
            spec.name: str(spec.param_type).strip().lower()
            for spec in (manifest.input_schema or ())
        }
    except Exception:
        schema_types = {}

    inputs = _parse_inputs(args.input, schema_types=schema_types)
    if sandbox is not None:
        inputs["repo_root"] = str(Path(sandbox).resolve())
    dry_run = bool(getattr(args, "dry_run", False)) or (inputs.get("dry_run") is True)
    if dry_run:
        inputs["dry_run"] = True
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
        failed_step_index = payload.get("failed_step_index")
        if failed_step_index is None:
            failed_step_index = deopt_obj.get("failed_step_index")
        diagnostic_reason = (
            deopt_obj.get("diagnostic_reason")
            or payload.get("fallback_reason")
            or deopt_obj.get("failed_assertion")
            or str(payload.get("error", ""))
            or "unknown"
        )
        missing_input_key = deopt_obj.get("missing_input_key")
        if missing_input_key is None:
            err_details = payload.get("error_details")
            if isinstance(err_details, dict) and err_details.get("missing_input_key"):
                missing_input_key = err_details.get("missing_input_key")
        deopt_payload = {
            "event": bailout_kind,
            "skill_id": receipt.skill_id,
            "version": receipt.version,
            "failed_step_index": failed_step_index,
            "diagnostic_reason": diagnostic_reason,
            "missing_input_key": missing_input_key,
            "receipt": payload,
        }
        summary_parts = [
            f"{bailout_kind} skill_id={receipt.skill_id} version={receipt.version}",
            f"step={failed_step_index}" if failed_step_index is not None else "step=unknown",
            f"reason={diagnostic_reason}",
        ]
        if missing_input_key:
            summary_parts.append(f"missing_input={missing_input_key}")
        _emit_output(
            deopt_payload,
            as_json=args.json,
            summary=" ".join(summary_parts),
            verb="run",
            ok=False,
        )
        return 1
    summary = (
        f"run skill_id={receipt.skill_id} version={receipt.version} "
        f"success={receipt.success} healed={receipt.healed} "
        f"latency_ms={receipt.latency_ms:.1f} tokens_used={receipt.tokens_used}"
    )
    _emit_output(payload, as_json=args.json, summary=summary, verb="run", ok=receipt.success)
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
    _emit_output(result, as_json=args.json, summary=summary, verb="rollback", ok=True)
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    runtime = SmartScriptRuntime(store_dir=store_dir)
    skills_count = 0
    try:
        skills_count = len(SmartScriptStore(store_dir).list_skills())
    except (OSError, ValueError, TypeError, RuntimeError):
        skills_count = 0
    try:
        stats = runtime.get_stats()
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        stats = {
            "store_dir": store_dir,
            "total_runs": 0,
            "hits": 0,
            "misses": 0,
            "hit_rate": 0.0,
            "healed_count": 0,
            "fallback_count": 0,
            "tokens_saved_est": 0,
            "skills_count": skills_count,
            "warning": f"stats unavailable due to unreadable or corrupt data: {exc}",
        }
    else:
        stats.setdefault("store_dir", store_dir)
        stats.setdefault("skills_count", skills_count)
    _emit_output(stats, as_json=args.json, verb="stats", ok=True)
    return 0


def _cmd_heal(args: argparse.Namespace) -> int:
    sandbox = getattr(args, "sandbox", None)
    store_dir = _resolve_store_dir(getattr(args, "store_dir", None), sandbox)
    raw_rest = list(getattr(args, "rest", []))
    skill_id: str | None = getattr(args, "skill_id", None)

    rest_no_jev = False
    rest_jev = False
    rest_dry_run = False
    rest_json = False
    deduped_rest: list[str] = []
    idx = 0
    while idx < len(raw_rest):
        tok = raw_rest[idx]
        if tok == "--store-dir" and idx + 1 < len(raw_rest):
            idx += 2
            continue
        if tok.startswith("--store-dir="):
            idx += 1
            continue
        if tok == "--sandbox" and idx + 1 < len(raw_rest):
            if sandbox is None:
                sandbox = raw_rest[idx + 1]
                store_dir = _resolve_store_dir(getattr(args, "store_dir", None), sandbox)
            idx += 2
            continue
        if tok.startswith("--sandbox="):
            if sandbox is None:
                sandbox = tok.split("=", 1)[1]
                store_dir = _resolve_store_dir(getattr(args, "store_dir", None), sandbox)
            idx += 1
            continue
        if tok == "--jev":
            rest_jev = True
            idx += 1
            continue
        if tok == "--no-jev":
            rest_no_jev = True
            idx += 1
            continue
        if tok == "--dry-run":
            rest_dry_run = True
            idx += 1
            continue
        if tok == "--json":
            rest_json = True
            idx += 1
            continue
        deduped_rest.append(tok)
        idx += 1

    if getattr(args, "jev", None) is False or rest_no_jev:
        use_jev = False
    elif getattr(args, "jev", None) is True or rest_jev:
        use_jev = True
    else:
        use_jev = True

    dry_run = bool(getattr(args, "dry_run", False)) or rest_dry_run
    as_json = bool(getattr(args, "json", False)) or rest_json

    if skill_id and (not deduped_rest or deduped_rest[0] != skill_id):
        deduped_rest.insert(0, skill_id)

    try:
        healer_src = inspect.getsource(healer_main)
    except Exception:
        healer_src = ""
    supports_dry_run = "--dry-run" in healer_src
    supports_jev = "--jev" in healer_src
    supports_no_jev = "--no-jev" in healer_src

    if dry_run and not supports_dry_run:
        found = False
        if skill_id:
            try:
                store = SmartScriptStore(store_dir)
                found = store.skill_dir(skill_id).is_dir()
            except Exception:
                found = False
        if not skill_id or not found:
            payload = {
                "skill_id": skill_id,
                "dry_run": True,
                "healed": False,
                "jev_enabled": use_jev,
                "reason": "skill_not_found",
            }
            _emit_output(
                payload,
                as_json=as_json,
                summary=f"heal dry-run skill_id={skill_id} found=False",
                verb="heal",
                ok=False,
            )
            return 1
        payload = {
            "skill_id": skill_id,
            "dry_run": True,
            "healed": False,
            "jev_enabled": use_jev,
            "reason": "dry_run_ok",
            "store_dir": store_dir,
        }
        _emit_output(
            payload,
            as_json=as_json,
            summary=f"heal dry-run skill_id={skill_id} found=True store={store_dir}",
            verb="heal",
            ok=True,
        )
        return 0

    forwarded: list[str] = list(deduped_rest)
    forwarded.extend(["--store-dir", store_dir])
    if sandbox is not None:
        forwarded.extend(["--sandbox", sandbox])
    if use_jev and supports_jev:
        forwarded.append("--jev")
    elif not use_jev and supports_no_jev:
        forwarded.append("--no-jev")
    if dry_run and supports_dry_run:
        forwarded.append("--dry-run")
    if as_json:
        forwarded.append("--json")

    if as_json:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = int(healer_main(forwarded))
        raw = buf.getvalue().strip()
        if raw:
            try:
                parsed: Any = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {"raw_output": raw}
        else:
            parsed = {"skill_id": skill_id, "healed": rc == 0}
        if isinstance(parsed, dict):
            if skill_id is not None:
                parsed.setdefault("skill_id", skill_id)
            if dry_run:
                parsed.setdefault("dry_run", True)
            parsed.setdefault("jev_enabled", use_jev)
            if not parsed.get("reason"):
                err_details = parsed.get("error_details")
                err_msg = str(err_details.get("message", "")) if isinstance(err_details, dict) else ""
                if "FileNotFoundError" in err_msg or "not found" in err_msg.lower():
                    parsed["reason"] = "skill_not_found"
                elif parsed.get("fallback_reason"):
                    parsed["reason"] = str(parsed["fallback_reason"])
        _emit_output(parsed, as_json=True, verb="heal", ok=(rc == 0))
        return rc

    return int(healer_main(forwarded))


def _cmd_doctor(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    store_path = Path(store_dir)
    errors: list[str] = []
    warnings: list[str] = []

    store_exists = store_path.exists()
    store_readable = False
    if store_exists:
        try:
            list(store_path.iterdir())
            store_readable = True
        except OSError as exc:
            errors.append(f"store_dir unreadable: {exc}")
    else:
        warnings.append(f"store_dir does not exist: {store_dir}")

    migration_receipt: dict[str, Any] | None = None
    if getattr(args, "fix", False) and store_readable:
        try:
            migration_receipt = SmartScriptStore(store_dir).auto_migrate_legacy_manifests(
                dry_run=bool(getattr(args, "dry_run", False))
            )
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            errors.append(f"legacy manifest migration failed: {exc}")

    skills: list[dict[str, Any]] = []
    if store_readable:
        try:
            store = SmartScriptStore(store_dir)
            skills = store.list_skills()
        except Exception as exc:
            errors.append(f"failed to list skills: {exc}")

    health_counts: dict[str, int] = {}
    integrity_results: list[dict[str, Any]] = []
    if store_readable:
        store = SmartScriptStore(store_dir)
        for skill in skills:
            sid = str(skill.get("skill_id") or "")
            hstate = str(skill.get("health_state") or skill.get("state") or "unknown").lower()
            health_counts[hstate] = health_counts.get(hstate, 0) + 1
            if not sid:
                continue
            try:
                manifest, _, script_path = store.load_manifest(sid)
                ok_int, msg = manifest.verify_integrity(script_path)
                integrity_results.append({"skill_id": sid, "ok": bool(ok_int), "message": msg})
                if not ok_int:
                    errors.append(f"integrity failed for {sid}: {msg}")
            except Exception as exc:
                integrity_results.append({"skill_id": sid, "ok": False, "message": str(exc)})
                errors.append(f"integrity check error for {sid}: {exc}")

    index_path = store_path / "capability_index.json"
    index_info: dict[str, Any] = {
        "path": str(index_path),
        "exists": index_path.is_file(),
        "valid_json": False,
        "schema": None,
        "skill_count": None,
        "stale": None,
    }
    if index_path.is_file():
        try:
            idx_data = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(idx_data, dict):
                index_info["valid_json"] = True
                index_info["schema"] = idx_data.get("schema") or idx_data.get("schema_version")
                idx_skills = idx_data.get("skills")
                if not isinstance(idx_skills, (list, dict)):
                    idx_skills = idx_data.get("entries")
                if not isinstance(idx_skills, (list, dict)):
                    idx_skills = idx_data.get("scripts")
                if isinstance(idx_skills, (list, dict)):
                    index_info["skill_count"] = len(idx_skills)
                    index_info["stale"] = len(idx_skills) != len(skills)
            else:
                errors.append("capability_index.json is not a JSON object")
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"capability_index.json invalid: {exc}")
    else:
        if skills:
            warnings.append("capability_index.json missing while store has skills")
        else:
            warnings.append("capability_index.json missing (empty store)")

    needs_index_refresh = store_readable and not getattr(args, "dry_run", False) and (
        index_info.get("stale") is True
        or (not index_info.get("exists") and bool(skills))
        or (index_info.get("exists") and not index_info.get("valid_json"))
    )
    if needs_index_refresh:
        try:
            from fractalpus.smartscripts.compiler import refresh_capability_index

            refreshed_path = refresh_capability_index(store_path)
            idx_data = json.loads(refreshed_path.read_text(encoding="utf-8"))
            if isinstance(idx_data, dict):
                index_info["exists"] = refreshed_path.is_file()
                index_info["valid_json"] = True
                index_info["schema"] = idx_data.get("schema") or idx_data.get("schema_version")
                idx_skills = idx_data.get("skills")
                if not isinstance(idx_skills, (list, dict)):
                    idx_skills = idx_data.get("entries")
                if not isinstance(idx_skills, (list, dict)):
                    idx_skills = idx_data.get("scripts")
                if isinstance(idx_skills, (list, dict)):
                    index_info["skill_count"] = len(idx_skills)
                    index_info["stale"] = bool(idx_data.get("stale", False))
                index_info["refreshed"] = True
        except (ImportError, OSError, json.JSONDecodeError, ValueError, RuntimeError) as exc:
            errors.append(f"capability_index.json refresh failed: {exc}")

    wal_path = store_path / "trajectories.wal.jsonl"
    ledger_files: list[str] = []
    known_ledger_names = {
        "exec_receipts.jsonl",
        "receipts.jsonl",
        "trajectories.wal.jsonl",
    }
    if store_readable:
        try:
            ledger_files = sorted(
                {
                    p.name
                    for p in store_path.iterdir()
                    if p.is_file()
                    and (
                        "ledger" in p.name.lower()
                        or p.name.lower() in known_ledger_names
                    )
                }
            )
        except OSError:
            ledger_files = []

    deferred_write_failures: Any = None
    try:
        from . import recorder as recorder_mod

        fn = getattr(recorder_mod, "get_deferred_write_failures", None)
        if callable(fn):
            deferred_write_failures = fn()
        elif hasattr(recorder_mod, "deferredWriteFailures"):
            deferred_write_failures = getattr(recorder_mod, "deferredWriteFailures")
    except Exception:
        deferred_write_failures = None

    ok = len(errors) == 0
    payload: dict[str, Any] = {
        "store_dir": store_dir,
        "store_exists": store_exists,
        "store_readable": store_readable,
        "skill_count": len(skills),
        "health_counts": health_counts,
        "capability_index": index_info,
        "integrity": integrity_results,
        "wal_exists": wal_path.is_file(),
        "ledger_files": ledger_files,
        "deferred_write_failures": deferred_write_failures,
        "warnings": warnings,
        "errors": errors,
    }
    if migration_receipt is not None:
        payload["migration"] = migration_receipt
    summary = (
        f"doctor store={store_dir} skills={len(skills)} "
        f"errors={len(errors)} warnings={len(warnings)} ok={ok}"
    )
    _emit_output(payload, as_json=args.json, summary=summary, verb="doctor", ok=ok)
    return 0 if ok else 1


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
    _emit_output(
        skills,
        as_json=args.json,
        summary=summary,
        verb="fleet list",
        ok=True,
        envelope=False,
    )
    return 0


def _cmd_fleet_materialize(args: argparse.Namespace) -> int:
    store_dir = _resolve_store_dir(args.store_dir, getattr(args, "sandbox", None))
    try:
        from .fleet_ops import materialize_fleet_scripts  # type: ignore[import-not-found]
    except ImportError as exc:
        _emit_error(f"fleet_ops unavailable: {exc}", as_json=args.json, verb="fleet materialize")
        return 1

    result = materialize_fleet_scripts(
        store_dir=store_dir,
        skill_id=args.skill_id,
        overwrite=args.overwrite,
    )
    summary = f"materialized fleet smartscripts into {store_dir}"
    _emit_output(result, as_json=args.json, summary=summary, verb="fleet materialize", ok=True)
    return 0


def _load_cerebellum_dag(cc_mod: Any, target: str, store_dir: str) -> Any:
    target_path = Path(target)
    if target_path.is_file():
        return cc_mod.CompiledCerebellumDag.load(target_path)
    return cc_mod.CerebellumAutoCompiler.load_from_store(target, store_dir=store_dir)


def _serialize_cerebellum_item(item: Any) -> Any:
    if hasattr(item, "to_dict") and callable(item.to_dict):
        return item.to_dict()
    return item


def _cmd_cerebellum_compile(args: argparse.Namespace) -> int:
    from . import cerebellum_compiler as cc

    store_dir = args.store_dir or getattr(cc, "DEFAULT_CEREBELLUM_STORE_DIR", DEFAULT_CEREBELLUM_STORE_DIR)
    labels = cc.load_outcome_labels(args.outcomes) if args.outcomes else None

    try:
        compiler = cc.CerebellumAutoCompiler(
            store_dir=store_dir,
            min_support=args.min_support,
            require_live_provenance=not bool(args.allow_synthetic),
            factor_motifs=not bool(args.no_factor_motifs),
        )
        report = compiler.compile(
            ghost_traces=tuple(args.ghost_trace),
            cognitive_traces=tuple(args.cognitive_traces),
            outcome_labels=labels,
            persist=True,
        )
    except (cc.TierBCompilationBlockedError, cc.PlaybookIntegrityError) as exc:
        _emit_error(str(exc), as_json=args.json, verb="cerebellum compile")
        return 1

    if hasattr(report, "to_dict") and callable(report.to_dict):
        payload: dict[str, Any] = dict(report.to_dict())
    elif isinstance(report, dict):
        payload = dict(report)
    else:
        payload = {
            "compiled_dags": [
                _serialize_cerebellum_item(d) for d in (getattr(report, "compiled_dags", None) or [])
            ],
            "blocked_tier_b": list(getattr(report, "blocked_tier_b", None) or []),
            "rejected_unverified": list(getattr(report, "rejected_unverified", None) or []),
            "store_dir": str(getattr(report, "store_dir", store_dir)),
        }

    compiled_dags = payload.get("compiled_dags") or []
    blocked_tier_b = payload.get("blocked_tier_b") or []
    rejected_unverified = payload.get("rejected_unverified") or []
    ok = not (bool(blocked_tier_b) and not bool(compiled_dags))
    summary = (
        f"cerebellum compile store={store_dir} "
        f"compiled={len(compiled_dags)} "
        f"blocked_tier_b={len(blocked_tier_b)} "
        f"rejected_unverified={len(rejected_unverified)}"
    )
    _emit_output(payload, as_json=args.json, summary=summary, verb="cerebellum compile", ok=ok)
    return 0 if ok else 1


def _cmd_cerebellum_replay(args: argparse.Namespace) -> int:
    from . import cerebellum_compiler as cc

    store_dir = args.store_dir or getattr(cc, "DEFAULT_CEREBELLUM_STORE_DIR", DEFAULT_CEREBELLUM_STORE_DIR)
    inputs = _parse_inputs(args.input)

    drift_payload: dict[str, Any] | None = None
    if args.inject_drift is not None:
        parsed_drift = json.loads(args.inject_drift)
        if not isinstance(parsed_drift, dict):
            _emit_error(
                f"Invalid --inject-drift: expected JSON object, got {type(parsed_drift).__name__}",
                as_json=args.json,
                verb="cerebellum replay",
            )
            return 2
        drift_payload = parsed_drift

    try:
        dag = _load_cerebellum_dag(cc, args.target, store_dir)
        receipt = cc.CerebellumDagRunner().replay(
            dag,
            inputs,
            auto_heal=not bool(args.no_auto_heal),
            inject_drift=drift_payload,
        )
    except (cc.PlaybookIntegrityError, cc.TierBCompilationBlockedError) as exc:
        _emit_error(str(exc), as_json=args.json, verb="cerebellum replay")
        return 1

    payload = _serialize_cerebellum_item(receipt)
    status = (
        str(payload.get("status", ""))
        if isinstance(payload, dict)
        else str(getattr(receipt, "status", ""))
    ).lower()
    ok = status in ("ok", "succeeded", "healed")
    tier = payload.get("execution_tier", "") if isinstance(payload, dict) else getattr(receipt, "execution_tier", "")
    summary = f"cerebellum replay target={args.target} status={status} tier={tier}"
    _emit_output(payload, as_json=args.json, summary=summary, verb="cerebellum replay", ok=ok)
    return 0 if ok else 1


def _cmd_cerebellum_inspect(args: argparse.Namespace) -> int:
    from . import cerebellum_compiler as cc

    store_dir = args.store_dir or getattr(cc, "DEFAULT_CEREBELLUM_STORE_DIR", DEFAULT_CEREBELLUM_STORE_DIR)
    try:
        dag = _load_cerebellum_dag(cc, args.target, store_dir)
    except cc.PlaybookIntegrityError as exc:
        payload = {
            "target": args.target,
            "seal_ok": False,
            "seal_reason": str(exc),
        }
        summary = f"cerebellum inspect target={args.target} seal_ok=False ({exc})"
        _emit_output(payload, as_json=args.json, summary=summary, verb="cerebellum inspect", ok=False)
        return 1

    seal_ok_raw, seal_reason = dag.verify_seal()
    seal_ok = bool(seal_ok_raw)
    dag_plan = getattr(dag, "dag_plan", None) or {}
    node_count = len(dag_plan.get("nodes", [])) if isinstance(dag_plan, dict) else 0

    raw_subs = getattr(dag, "subplaybooks", None) or {}
    subplaybooks_summary: dict[str, Any] = {}
    if isinstance(raw_subs, dict):
        for sub_id, sub in raw_subs.items():
            sub_is_dict = isinstance(sub, dict)
            sub_plan = (sub.get("dag_plan") if sub_is_dict else getattr(sub, "dag_plan", None)) or {}
            subplaybooks_summary[str(sub_id)] = {
                "playbook_id": sub.get("playbook_id", sub_id) if sub_is_dict else getattr(sub, "playbook_id", sub_id),
                "version": sub.get("version") if sub_is_dict else getattr(sub, "version", None),
                "dag_sha256": sub.get("dag_sha256") if sub_is_dict else getattr(sub, "dag_sha256", None),
                "node_count": len(sub_plan.get("nodes", [])) if isinstance(sub_plan, dict) else 0,
                "support_count": sub.get("support_count") if sub_is_dict else getattr(sub, "support_count", None),
            }

    raw_schema = getattr(dag, "input_schema", None) or []
    input_schema = [_serialize_cerebellum_item(item) for item in raw_schema]

    payload = {
        "dag_id": getattr(dag, "dag_id", None),
        "workflow_name": getattr(dag, "workflow_name", None),
        "version": getattr(dag, "version", None),
        "schema_version": getattr(dag, "schema_version", None),
        "bundle_format": getattr(dag, "bundle_format", None),
        "seal_ok": seal_ok,
        "seal_reason": seal_reason,
        "dag_sha256": getattr(dag, "dag_sha256", None),
        "node_count": node_count,
        "subplaybooks": subplaybooks_summary,
        "input_schema": input_schema,
    }
    summary = (
        f"cerebellum inspect dag_id={payload['dag_id']} "
        f"nodes={node_count} subplaybooks={len(subplaybooks_summary)} "
        f"seal_ok={seal_ok} ({seal_reason})"
    )
    _emit_output(payload, as_json=args.json, summary=summary, verb="cerebellum inspect", ok=seal_ok)
    return 0 if seal_ok else 1


def build_parser() -> argparse.ArgumentParser:
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )

    parser = argparse.ArgumentParser(
        prog="fractalpus smartscripts",
        description=(
            "Fractalpus SmartScripts Engine CLI (alias: ss).\n\n"
            "Core verbs: list (catalog), run, heal, doctor, retire, forge"
        ),
        epilog=(
            "Examples:\n"
            "  ss list --json\n"
            "  ss run <skill_id>\n"
            "  ss heal <skill_id> --dry-run\n"
            "  ss doctor --json\n"
            "  ss retire <skill_id> --reason deprecated\n"
            "  ss forge mine|compile|shadow-verify|graduate|inspect"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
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
    p_record.add_argument(
        "--argv-base64",
        dest="argv_base64",
        default=None,
        help="Base64-encoded UTF-8 JSON array of argv strings (100%% immune to PowerShell 5.1 quote stripping).",
    )
    p_record.add_argument(
        "--argv-json",
        dest="argv_json",
        default=None,
        help="JSON array of argv strings (PowerShell 5.1 quote-safe alternative to -- <cmd>).",
    )
    p_record.add_argument(
        "--cmd",
        dest="cmd_opt",
        default=None,
        help="Command string (PowerShell 5.1 friendly alternative to -- <cmd>).",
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
    p_step.add_argument(
        "--argv-base64",
        dest="argv_base64",
        default=None,
        help="Base64-encoded UTF-8 JSON array of argv strings (100%% immune to PowerShell 5.1 quote stripping).",
    )
    p_step.add_argument(
        "--argv-json",
        dest="argv_json",
        default=None,
        help="JSON array of argv strings (PowerShell 5.1 quote-safe alternative to -- <cmd>).",
    )
    p_step.add_argument(
        "--cmd",
        dest="cmd_opt",
        default=None,
        help="Command string (PowerShell 5.1 friendly alternative to -- <cmd>).",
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
        aliases=["catalog"],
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

    # inspect (alias: info)
    p_inspect = subparsers.add_parser(
        "inspect",
        aliases=["info"],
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
        description=(
            "Execute a compiled SmartScript with typed --input values.\n"
            "Values are coerced according to the manifest's input_schema "
            "(str, int, float, bool, list, dict)."
        ),
        epilog=(
            "Examples:\n"
            "  fractalpus smartscripts run my_skill --input count=3 --input dry_run=true\n"
            "  fractalpus smartscripts run my_skill --input 'sub_issues=[1,2,3]'\n"
            "  fractalpus smartscripts run my_skill --input 'tags=[\"a\",\"b\"]'\n"
            "  fractalpus smartscripts run my_skill --input 'opts={\"fast\":true}'\n"
            "Note (PowerShell 5.1): wrap JSON arrays/objects in single quotes."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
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
        help=(
            "Input key=value pair (repeatable). Accepts scalars or JSON arrays/objects "
            "matching input_schema (e.g. --input 'sub_issues=[1,2,3]')."
        ),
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
    p_heal.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_heal.add_argument("--dry-run", action="store_true", default=False, help="Preview heal without mutating.")
    heal_jev_group = p_heal.add_mutually_exclusive_group()
    heal_jev_group.add_argument("--jev", dest="jev", action="store_true", default=None, help="Enable JEV healing.")
    heal_jev_group.add_argument("--no-jev", dest="jev", action="store_false", default=None, help="Disable JEV healing.")
    p_heal.add_argument("rest", nargs=argparse.REMAINDER)
    p_heal.set_defaults(func=_cmd_heal)

    # doctor
    p_doctor = subparsers.add_parser(
        "doctor",
        help="Run health and integrity diagnostics on the SmartScript store.",
        parents=[json_parent],
    )
    p_doctor.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_doctor.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_doctor.add_argument(
        "--fix",
        action="store_true",
        default=False,
        help="Auto-migrate proven legacy schema-drift manifests (never re-signs tampered manifests).",
    )
    p_doctor.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview --fix migrations without modifying manifests on disk.",
    )
    p_doctor.set_defaults(func=_cmd_doctor)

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
    p_retire.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_retire.add_argument("--reason", default="operator_retired", help="Retirement reason string.")
    p_retire.set_defaults(func=_cmd_retire)

    # forge
    p_forge = subparsers.add_parser(
        "forge",
        help="Forge SmartScripts (mine, compile, shadow-verify, graduate, inspect).",
        parents=[json_parent],
    )
    forge_subparsers = p_forge.add_subparsers(dest="forge_command", required=True)

    p_f_mine = forge_subparsers.add_parser(
        "mine",
        help="Mine recurring motifs from execution traces.",
        parents=[json_parent],
    )
    p_f_mine.add_argument("--traces", default=DEFAULT_WAL_PATH, help="Traces/WAL JSONL path.")
    p_f_mine.add_argument("--cursor", default=None, help="Optional cursor state path.")
    p_f_mine.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_f_mine.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_f_mine.add_argument("--min-support", type=int, default=2, help="Minimum motif support count.")
    p_f_mine.add_argument("--min-success", type=float, default=0.8, help="Minimum motif success rate.")
    p_f_mine.add_argument("--max-freedom", type=float, default=0.35, help="Maximum behavior freedom threshold.")
    f_jev_group = p_f_mine.add_mutually_exclusive_group()
    f_jev_group.add_argument("--jev", action="store_true", default=False, help="Enable JEV scoring.")
    f_jev_group.add_argument("--no-jev", action="store_true", default=False, help="Disable JEV scoring.")
    p_f_mine.set_defaults(func=_cmd_mine)

    p_f_compile = forge_subparsers.add_parser(
        "compile",
        aliases=["compose"],
        help="Compile recorded trajectories or a motif into a SmartScript.",
        parents=[json_parent],
    )
    p_f_compile.add_argument("--workflow", default=None, help="Workflow name.")
    p_f_compile.add_argument("--motif-id", default=None, help="Mined motif ID to compile.")
    p_f_compile.add_argument("--wal", default=DEFAULT_WAL_PATH, help="WAL JSONL path.")
    p_f_compile.add_argument("--out-dir", default=None, help="Output store directory.")
    p_f_compile.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_f_compile.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    f_prov_group = p_f_compile.add_mutually_exclusive_group()
    f_prov_group.add_argument("--require-live", action="store_true", default=False, help="Require live provenance.")
    f_prov_group.add_argument("--allow-synthetic", action="store_true", default=False, help="Allow synthetic provenance.")
    p_f_compile.add_argument("--min-runs", type=int, default=2, help="Minimum verified runs required.")
    p_f_compile.add_argument("--precondition", action="append", default=[], metavar="SPEC", help="Precondition spec.")
    p_f_compile.add_argument("--postcondition", action="append", default=[], metavar="SPEC", help="Postcondition spec.")
    p_f_compile.set_defaults(func=_cmd_compile)

    p_f_shadow = forge_subparsers.add_parser(
        "shadow-verify",
        aliases=["qualify"],
        help="Shadow-verify a compiled SmartScript before activation.",
        parents=[json_parent],
    )
    p_f_shadow.add_argument("skill_id", help="Skill ID to shadow-verify.")
    p_f_shadow.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_f_shadow.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_f_shadow.add_argument("--version", type=int, default=None, help="Specific version number.")
    p_f_shadow.add_argument("--fixtures", default=None, help="Optional fixtures JSON path.")
    p_f_shadow.add_argument("--auto-activate", action="store_true", default=False, help="Activate on pass.")
    p_f_shadow.add_argument("--allow-synthetic", action="store_true", default=False, help="Allow synthetic provenance.")
    p_f_shadow.add_argument("--skip-shadowing", action="store_true", default=False, help="Skip shadow execution.")
    p_f_shadow.set_defaults(func=_cmd_shadow_verify)

    p_f_grad = forge_subparsers.add_parser(
        "graduate",
        aliases=["promote"],
        help="Graduate a verified SmartScript.",
        parents=[json_parent],
    )
    p_f_grad.add_argument("skill_id", help="Skill ID to graduate.")
    p_f_grad.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_f_grad.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_f_grad.add_argument("--dry-run", action="store_true", default=False, help="Preview graduation without writing.")
    p_f_grad.add_argument("--open-pr", action="store_true", default=False, help="Open a PR for graduated script.")
    p_f_grad.set_defaults(func=_cmd_graduate)

    p_f_inspect = forge_subparsers.add_parser(
        "inspect",
        help="Inspect a SmartScript manifest and verify integrity.",
        parents=[json_parent],
    )
    p_f_inspect.add_argument("skill_id", help="Skill ID to inspect.")
    p_f_inspect.add_argument("--store-dir", default=DEFAULT_STORE_DIR, help="SmartScript store directory.")
    p_f_inspect.add_argument("--sandbox", default=None, help="Optional sandbox repo root path.")
    p_f_inspect.add_argument("--version", type=int, default=None, help="Specific version number.")
    p_f_inspect.set_defaults(func=_cmd_inspect)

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

    # cerebellum
    p_cerebellum = subparsers.add_parser(
        "cerebellum",
        help="Procedural Cerebellum auto-compiler (compile, replay, inspect).",
        parents=[json_parent],
    )
    cerebellum_subparsers = p_cerebellum.add_subparsers(dest="cerebellum_command", required=True)

    p_cb_compile = cerebellum_subparsers.add_parser(
        "compile",
        help="Compile verified traces into sealed smartscript.v2 Cerebellum DAGs.",
        parents=[json_parent],
    )
    p_cb_compile.add_argument(
        "--ghost-trace",
        action="append",
        default=[],
        metavar="PATH",
        help="GhostTraceV2 JSON/JSONL path (repeatable).",
    )
    p_cb_compile.add_argument(
        "--cognitive-traces",
        action="append",
        default=[],
        metavar="PATH",
        help="Cognitive traces JSONL path (repeatable).",
    )
    p_cb_compile.add_argument(
        "--outcomes",
        action="append",
        default=[],
        metavar="PATH",
        help="Outcome labels JSON/JSONL path (repeatable).",
    )
    p_cb_compile.add_argument(
        "--store-dir",
        default=DEFAULT_CEREBELLUM_STORE_DIR,
        help="Cerebellum DAG store directory.",
    )
    p_cb_compile.add_argument(
        "--min-support",
        type=int,
        default=2,
        help="Minimum trajectory support count for clustering.",
    )
    p_cb_compile.add_argument(
        "--allow-synthetic",
        action="store_true",
        default=False,
        help="Allow synthetic test provenance.",
    )
    p_cb_compile.add_argument(
        "--no-factor-motifs",
        action="store_true",
        default=False,
        help="Disable factoring repeated motifs into sub-playbooks.",
    )
    p_cb_compile.set_defaults(func=_cmd_cerebellum_compile)

    p_cb_replay = cerebellum_subparsers.add_parser(
        "replay",
        help="Replay a compiled Cerebellum DAG bundle.",
        parents=[json_parent],
    )
    p_cb_replay.add_argument("target", help="DAG ID or JSON bundle path.")
    p_cb_replay.add_argument(
        "--store-dir",
        default=DEFAULT_CEREBELLUM_STORE_DIR,
        help="Cerebellum DAG store directory.",
    )
    p_cb_replay.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="K=V",
        help="Input key=value pair (repeatable).",
    )
    p_cb_replay.add_argument(
        "--inject-drift",
        default=None,
        metavar="JSON",
        help="Optional JSON drift payload for controlled recovery testing.",
    )
    p_cb_replay.add_argument(
        "--no-auto-heal",
        action="store_true",
        default=False,
        help="Disable Tier-2 auto-healing on drift.",
    )
    p_cb_replay.set_defaults(func=_cmd_cerebellum_replay)

    p_cb_inspect = cerebellum_subparsers.add_parser(
        "inspect",
        help="Inspect a compiled Cerebellum DAG bundle and verify its seal.",
        parents=[json_parent],
    )
    p_cb_inspect.add_argument("target", help="DAG ID or JSON bundle path.")
    p_cb_inspect.add_argument(
        "--store-dir",
        default=DEFAULT_CEREBELLUM_STORE_DIR,
        help="Cerebellum DAG store directory.",
    )
    p_cb_inspect.set_defaults(func=_cmd_cerebellum_inspect)

    p_wal_dedup = subparsers.add_parser(
        "wal-dedup",
        help="Deduplicate and digest-verify WAL events via wal_dedup_s0.",
        parents=[json_parent],
    )
    p_wal_dedup.add_argument(
        "--input",
        default=DEFAULT_WAL_PATH,
        help="Path to JSON/JSONL WAL file.",
    )
    p_wal_dedup.add_argument(
        "--no-native",
        action="store_true",
        default=False,
        help="Force pure-Python fallback instead of native Blood S0 binary.",
    )
    p_wal_dedup.set_defaults(func=_cmd_wal_dedup)

    return parser


def _cmd_wal_dedup(args: argparse.Namespace) -> int:
    from .native_wal_dedup_bridge import dedup_and_verify_wal_file

    result = dedup_and_verify_wal_file(args.input, prefer_native=not args.no_native)
    ok = bool(result.get("ok") and result.get("valid"))
    summary = (
        f"wal-dedup unique={result.get('unique_count', 0)} "
        f"dups={result.get('duplicates_removed', 0)} valid={result.get('valid')}"
    )
    _emit_output(result, as_json=args.json, summary=summary, verb="wal-dedup", ok=ok)
    return 0 if ok else 1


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
            _emit_error(str(exc), as_json=args.json, verb=getattr(args, "command", None))
            return 2
        _emit_error(str(exc), as_json=args.json, verb=getattr(args, "command", None))
        return 1
    except Exception as exc:
        _emit_error(str(exc), as_json=args.json, verb=getattr(args, "command", None))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
