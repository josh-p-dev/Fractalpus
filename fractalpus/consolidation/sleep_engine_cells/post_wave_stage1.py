"""Post-wave Stage 1 trajectory distillation and script validation."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
import ast
import hashlib
import json
import os
import re
import shlex
import tempfile
import time

from fractalpus.effective_work import is_live_event

from ._common import (
    _facade,
    _canonical_json,
    _iter_jsonl_safe,
    _slugify,
    _utc_now_iso,
)

_POST_WAVE_FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {"ctypes", "pickle", "marshal", "pty", "socket"}
)
_POST_WAVE_FORBIDDEN_CALLS: frozenset[str] = frozenset(
    {"eval", "exec", "compile", "__import__"}
)
_POST_WAVE_TRIVIAL_NOOPS: frozenset[str] = frozenset(
    {"echo", "true", "pass", ":", "nop"}
)
_POST_WAVE_SECRET_RE = re.compile(
    r"(?i)(?:api[_-]?key|secret|token|password|passwd|bearer\s+[A-Za-z0-9._-]{8,}|"
    r"ghp_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9]{10,}|AKIA[0-9A-Z]{16}|\.env\b)"
)
_POST_WAVE_DESTRUCTIVE_RE = re.compile(
    r"(?i)(?:rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r|git\s+push\s+.*(?:--force|-f\b)|"
    r"git\s+reset\s+--hard|\beval\s*\(|\bexec\s*\(|shell\s*=\s*True|\$\(|`|&&|\|\||;|\|)"
)
_POST_WAVE_GEARS: tuple[str, ...] = ("eco", "cruise", "high", "overdrive")


def _publish_immutable_text(path: Path, text: str) -> None:
    """Expose a complete artifact without replacing a concurrent publisher's file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with _facade("os", os).fdopen(fd, "wb") as fh:
            fh.write(normalized)
            fh.flush()
            _facade("os", os).fsync(fh.fileno())
        # A same-directory link atomically creates the name or raises FileExistsError.
        _facade("os", os).link(tmp_name, path)
    finally:
        _facade("os", os).unlink(tmp_name)


def _next_script_version(skill_dir: Path) -> int:
    """Skip orphaned artifacts from interrupted publications as well as complete versions."""
    highest = 0
    for path in skill_dir.glob("v*"):
        match = re.fullmatch(r"v(\d+)(?:\.manifest\.json|(?:_script)?\.py)", path.name)
        if match:
            highest = max(highest, int(match[1]))
    return highest + 1


def _append_jsonl_line(path: Path, record: Mapping[str, Any]) -> None:
    """Append a single compact JSONL line, creating parent directories if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), sort_keys=True, separators=(",", ":"), default=str) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()


def _is_trajectory_failed(row: Mapping[str, Any]) -> bool:
    verification = row.get("verification")
    if isinstance(verification, Mapping) and verification.get("passed") is False:
        return True
    if row.get("succeeded") is False:
        return True
    status = str(row.get("status") or "").strip().lower()
    if status in {"failed", "error"}:
        return True
    steps = row.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            if step.get("succeeded") is False:
                return True
            exit_code = step.get("exit_code")
            expected = step.get("expected_exit_code", 0)
            if (
                isinstance(exit_code, int)
                and not isinstance(exit_code, bool)
                and isinstance(expected, int)
                and not isinstance(expected, bool)
                and exit_code != expected
            ):
                return True
    return False


def _extract_steps_from_wal_row(
    row: Mapping[str, Any],
    *,
    step_cls: Any,
) -> tuple[str, str, list[Any]]:
    """Normalize a WAL record into ``(workflow_name, trajectory_id, list[SmartScriptStep])``."""
    traj_id = str(row.get("trajectory_id") or row.get("id") or row.get("session_id") or "")
    workflow_name = str(
        row.get("workflow_name")
        or row.get("workflow")
        or row.get("skill_id")
        or row.get("tool_name")
        or ""
    ).strip()

    raw_steps = row.get("steps")
    steps: list[Any] = []
    if isinstance(raw_steps, list) and raw_steps:
        for idx, raw_step in enumerate(raw_steps):
            if not isinstance(raw_step, Mapping):
                continue
            step_kind = str(raw_step.get("step_kind") or "shell")
            modality = str(raw_step.get("modality") or ("terminal" if step_kind == "shell" else "tool"))
            params = dict(raw_step.get("params") or {})
            action = str(raw_step.get("action") or "")
            if step_kind == "shell" and "argv" not in params:
                cmd = params.get("command") or action
                if isinstance(cmd, list):
                    params["argv"] = [str(x) for x in cmd if str(x)]
                elif isinstance(cmd, str) and cmd.strip():
                    try:
                        params["argv"] = shlex.split(cmd)
                    except ValueError:
                        params["argv"] = cmd.split()
            if not action and isinstance(params.get("argv"), list) and params["argv"]:
                action = " ".join(str(x) for x in params["argv"])
            expected_exit = raw_step.get("expected_exit_code", 0)
            if type(expected_exit) is not int:
                expected_exit = 0
            steps.append(
                step_cls(
                    step_index=int(raw_step.get("step_index", idx)),
                    step_kind=step_kind,
                    modality=modality,
                    action=action,
                    params=params,
                    expected_exit_code=expected_exit,
                )
            )
    elif isinstance(row.get("commands"), list) and row["commands"]:
        for idx, cmd in enumerate(row["commands"]):
            if isinstance(cmd, list):
                argv = [str(x) for x in cmd if str(x)]
            elif isinstance(cmd, str) and cmd.strip():
                try:
                    argv = shlex.split(cmd)
                except ValueError:
                    argv = cmd.split()
            else:
                continue
            if not argv:
                continue
            steps.append(
                step_cls(
                    step_index=idx,
                    step_kind="shell",
                    modality="terminal",
                    action=" ".join(argv),
                    params={"argv": argv},
                    expected_exit_code=0,
                )
            )
    else:
        single_cmd = row.get("command") or row.get("action") or row.get("tool_name")
        if isinstance(single_cmd, list) and single_cmd:
            argv = [str(x) for x in single_cmd if str(x)]
            if argv:
                steps.append(
                    step_cls(
                        step_index=0,
                        step_kind="shell",
                        modality="terminal",
                        action=" ".join(argv),
                        params={"argv": argv},
                        expected_exit_code=0,
                    )
                )
        elif isinstance(single_cmd, str) and single_cmd.strip():
            try:
                argv = shlex.split(single_cmd)
            except ValueError:
                argv = single_cmd.split()
            if argv:
                steps.append(
                    step_cls(
                        step_index=0,
                        step_kind="shell",
                        modality="terminal",
                        action=" ".join(argv),
                        params={"argv": argv},
                        expected_exit_code=0,
                    )
                )

    if not workflow_name and steps:
        first_argv = (steps[0].params or {}).get("argv")
        if isinstance(first_argv, list) and first_argv:
            workflow_name = "-".join(str(x) for x in first_argv[:2])
        else:
            workflow_name = steps[0].action[:48]
    return workflow_name, traj_id, steps


def _check_motif_steps_safety(
    steps: Sequence[Any],
    *,
    validate_step_safety_fn: Callable[[Any], tuple[bool, str]],
) -> tuple[bool, str]:
    if not steps:
        return False, "empty_steps"
    trivial_noops = _facade("_POST_WAVE_TRIVIAL_NOOPS", _POST_WAVE_TRIVIAL_NOOPS)
    secret_re = _facade("_POST_WAVE_SECRET_RE", _POST_WAVE_SECRET_RE)
    destructive_re = _facade("_POST_WAVE_DESTRUCTIVE_RE", _POST_WAVE_DESTRUCTIVE_RE)
    all_noop = True
    for step in steps:
        ok, reason = validate_step_safety_fn(step)
        if not ok:
            return False, f"compiler_safety: {reason}"
        params = step.params or {}
        if params.get("shell") is True:
            return False, "forbidden_shell_true"
        texts: list[str] = [str(step.action or "")]
        argv = params.get("argv")
        if isinstance(argv, list):
            texts.extend(str(a) for a in argv)
            if argv and str(argv[0]).strip().lower() not in trivial_noops:
                all_noop = False
        elif str(step.action or "").strip().lower().split(" ", 1)[0] not in trivial_noops:
            all_noop = False
        for k, v in params.items():
            if k == "argv":
                continue
            texts.append(f"{k}={v}")
        joined = " ".join(texts)
        if secret_re.search(joined):
            return False, "forbidden_secret_or_env"
        if destructive_re.search(joined):
            return False, "forbidden_destructive_or_injection_pattern"
    if all_noop:
        return False, "trivial_noop_only"
    return True, "ok"


def _validate_post_wave_script_ast(source: str) -> tuple[bool, str]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return False, f"ast_syntax_error: {exc}"
    forbidden_imports = _facade("_POST_WAVE_FORBIDDEN_IMPORTS", _POST_WAVE_FORBIDDEN_IMPORTS)
    forbidden_calls = _facade("_POST_WAVE_FORBIDDEN_CALLS", _POST_WAVE_FORBIDDEN_CALLS)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in forbidden_imports:
                    return False, f"forbidden_import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".", 1)[0]
            if mod in forbidden_imports:
                return False, f"forbidden_import_from: {node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden_calls:
                return False, f"forbidden_call: {node.func.id}"
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    return False, "forbidden_shell_true"
    return True, "ok"


def _shadow_verify_generated_script(
    manifest: Any,
    script_source: str,
) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="fp_shadow_verify_") as tmp_dir:
        tmp_script = Path(tmp_dir) / (manifest.script_filename or "v1.py")
        tmp_script.write_text(script_source, encoding="utf-8")
        ok, reason = manifest.verify_integrity(tmp_script)
        if not ok:
            return False, f"integrity_failed: {reason}"
        try:
            code_obj = compile(script_source, str(tmp_script), "exec")
        except SyntaxError as exc:
            return False, f"compile_failed: {exc}"
        ns: dict[str, Any] = {"__name__": f"_shadow_{manifest.skill_id}"}
        try:
            exec(code_obj, ns)  # noqa: S102 - isolated shadow verification of AST-validated generated module
        except Exception as exc:
            return False, f"exec_failed: {type(exc).__name__}: {exc}"
        if ns.get("SKILL_ID") != manifest.skill_id:
            return False, f"skill_id_mismatch: {ns.get('SKILL_ID')!r} != {manifest.skill_id!r}"
        if not (callable(ns.get("run")) or callable(ns.get("main"))):
            return False, "missing_run_or_main_entrypoint"
    return True, "ok"


def _is_live_post_wave_input(row: Mapping[str, Any]) -> bool:
    # Older outcome logs predate provenance tags. Never relabel tagged
    # fixtures or simulated inputs as live work when emitting sleep receipts.
    return _facade("is_live_event", is_live_event)({"provenance": "live_execution", **row})


def _stage1_trajectory_distillation(
    ops_path: Path,
    *,
    dry_run: bool,
    min_motif_occurrences: int,
) -> dict[str, Any]:
    t0 = _facade("time", time).perf_counter()
    from fractalpus.smartscripts.compiler import (
        SmartScriptManifest,
        SmartScriptStep,
        generate_script_source,
        validate_step_safety,
    )
    from fractalpus.smartscripts.graduation import promote_active_version_cas
    from fractalpus.smartscripts.runtime import update_capability_index

    smartscripts_dir = ops_path / "smartscripts"
    candidate_wals = [
        ops_path / "trajectories.wal.jsonl",
        smartscripts_dir / "trajectories.wal.jsonl",
    ]
    wal_files_scanned: list[str] = []
    seen_wal_resolved: set[str] = set()

    trajectories_scanned = 0
    motif_groups: dict[str, dict[str, Any]] = {}

    for wal_path in candidate_wals:
        try:
            resolved = str(wal_path.resolve())
        except OSError:
            resolved = str(wal_path)
        if resolved in seen_wal_resolved:
            continue
        seen_wal_resolved.add(resolved)
        if not wal_path.is_file():
            continue
        wal_files_scanned.append(str(wal_path))
        for row in _facade("_iter_jsonl_safe", _iter_jsonl_safe)(wal_path):
            trajectories_scanned += 1
            if not _facade("_is_live_post_wave_input", _is_live_post_wave_input)(row) or _facade("_is_trajectory_failed", _is_trajectory_failed)(row):
                continue
            workflow_name, traj_id, steps = _facade("_extract_steps_from_wal_row", _extract_steps_from_wal_row)(
                row, step_cls=SmartScriptStep
            )
            if not steps:
                continue
            canonical_sig = _facade("_canonical_json", _canonical_json)(
                {
                    "steps": [
                        {
                            "step_kind": s.step_kind,
                            "modality": s.modality,
                            "action": s.action,
                            "params": s.params,
                            "expected_exit_code": s.expected_exit_code,
                        }
                        for s in steps
                    ]
                }
            )
            sig_hash = hashlib.sha256(canonical_sig.encode("utf-8")).hexdigest()[:16]
            grp = motif_groups.get(sig_hash)
            if grp is None:
                motif_groups[sig_hash] = {
                    "sig_hash": sig_hash,
                    "workflow_name": workflow_name or f"motif-{sig_hash[:8]}",
                    "steps": steps,
                    "trajectory_ids": [traj_id] if traj_id else [],
                    "occurrences": 1,
                }
            else:
                grp["occurrences"] += 1
                if traj_id and traj_id not in grp["trajectory_ids"]:
                    grp["trajectory_ids"].append(traj_id)

    threshold = max(1, int(min_motif_occurrences))
    qualifying = [g for g in motif_groups.values() if g["occurrences"] >= threshold]
    qualifying.sort(key=lambda g: (-g["occurrences"], g["workflow_name"], g["sig_hash"]))

    compiled_skills: list[dict[str, Any]] = []
    rejected_motifs: list[dict[str, Any]] = []
    shadow_verified_count = 0
    activated_count = 0
    used_skill_ids: set[str] = set()

    for grp in qualifying:
        wf_name = str(grp["workflow_name"])
        steps = grp["steps"]
        safe_ok, safe_reason = _facade("_check_motif_steps_safety", _check_motif_steps_safety)(
            steps, validate_step_safety_fn=validate_step_safety
        )
        if not safe_ok:
            rejected_motifs.append(
                {
                    "workflow_name": wf_name,
                    "occurrences": grp["occurrences"],
                    "reason": safe_reason,
                }
            )
            continue

        base_slug = _facade("_slugify", _slugify)(wf_name, max_len=40)
        skill_id = base_slug
        if skill_id in used_skill_ids:
            skill_id = f"{base_slug}-{grp['sig_hash'][:6]}"
        used_skill_ids.add(skill_id)

        skill_dir = smartscripts_dir / skill_id
        active_path = skill_dir / "active.json"
        previous = active_path.read_bytes() if active_path.is_file() else None
        parent = int(json.loads(previous)["active_version"]) if previous is not None else None
        version = max(_facade("_next_script_version", _next_script_version)(skill_dir), (parent or 0) + 1)
        script_path = skill_dir / f"v{version}.py"
        manifest_path = skill_dir / f"v{version}.manifest.json"
        manifest = SmartScriptManifest(
            skill_id=skill_id,
            workflow_name=wf_name,
            version=version,
            parent_version=parent,
            steps=steps,
            source_trajectory_ids=list(grp["trajectory_ids"]),
            provenance="live_execution",
            verified_run_count=int(grp["occurrences"]),
            enabled=True,
            compiled_at_utc=_facade("_utc_now_iso", _utc_now_iso)(),
            script_filename=script_path.name,
        )
        script_source = generate_script_source(manifest, store_dir=smartscripts_dir)
        ast_ok, ast_reason = _facade("_validate_post_wave_script_ast", _validate_post_wave_script_ast)(script_source)
        if not ast_ok:
            rejected_motifs.append(
                {
                    "skill_id": skill_id,
                    "workflow_name": wf_name,
                    "occurrences": grp["occurrences"],
                    "reason": ast_reason,
                }
            )
            continue

        script_source_lf = script_source.replace("\r\n", "\n").replace("\r", "\n")
        manifest.script_sha256 = hashlib.sha256(script_source_lf.encode("utf-8")).hexdigest()
        manifest.manifest_sha256 = manifest.compute_sha256()

        shadow_ok, shadow_reason = _facade("_shadow_verify_generated_script", _shadow_verify_generated_script)(manifest, script_source_lf)
        if not shadow_ok:
            rejected_motifs.append(
                {
                    "skill_id": skill_id,
                    "workflow_name": wf_name,
                    "occurrences": grp["occurrences"],
                    "reason": f"shadow_verify_failed: {shadow_reason}",
                }
            )
            continue
        shadow_verified_count += 1

        activated = False

        if not dry_run:
            _facade("_publish_immutable_text", _publish_immutable_text)(script_path, script_source_lf)
            _facade("_publish_immutable_text", _publish_immutable_text)(
                manifest_path, json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n"
            )
            active_payload = {
                "schema_version": "1.0",
                "skill_id": skill_id,
                "active_version": version,
                "version": version,
                "enabled": True,
                "health_state": "healthy",
                "status": "active",
                "activated_utc": _facade("_utc_now_iso", _utc_now_iso)(),
                "manifest_sha256": manifest.manifest_sha256,
                "script_sha256": manifest.script_sha256,
            }
            promote_active_version_cas(skill_dir, previous, active_payload)
            activated = True
            activated_count += 1

        compiled_skills.append(
            {
                "skill_id": skill_id,
                "workflow_name": wf_name,
                "occurrences": int(grp["occurrences"]),
                "manifest_path": str(manifest_path),
                "script_path": str(script_path),
                "active_path": str(active_path),
                "sha256": manifest.script_sha256,
                "script_sha256": manifest.script_sha256,
                "manifest_sha256": manifest.manifest_sha256,
                "shadow_verified": True,
                "activated": activated,
            }
        )

    if not dry_run and activated_count > 0:
        update_capability_index(smartscripts_dir)

    from fractalpus.graveyard_cells.blackboard_compat import (
        read_blackboard_entries,
        resolve_blackboard_dir,
    )
    from fractalpus.graveyard_cells.github_search import (
        normalize_keywords,
        search_graveyard,
    )
    from fractalpus.graveyard_cells.wisdom_pipeline import (
        WisdomPipeline,
        evaluate_effectiveness,
    )

    bb_dir: Path | str = ops_path / "blackboard"
    bb_entries: list[dict[str, Any]] = []
    bb_kinds: dict[str, int] = {}
    try:
        bb_dir = resolve_blackboard_dir(ops_dir=str(ops_path))
        bb_entries = read_blackboard_entries(
            ops_dir=str(ops_path), for_injection=True, use_stigmergic=False
        )
        for entry in bb_entries:
            kind = str(entry.get("kind") or "unknown").strip().lower()
            bb_kinds[kind] = bb_kinds.get(kind, 0) + 1
    except (OSError, ValueError):
        bb_entries = []
        bb_kinds = {}

    motif_names = [str(g["workflow_name"]) for g in qualifying] + [
        str(r.get("workflow_name") or "") for r in rejected_motifs
    ]
    keywords = normalize_keywords(motif_names)
    matches, warnings = (
        search_graveyard(ops_path / "graveyard.jsonl", keywords, max_matches=10)
        if keywords
        else ([], [])
    )

    wisdom_summary: dict[str, Any] = {}
    effective_verified = 0
    try:
        pipeline = WisdomPipeline(
            ledger_path=ops_path / "wisdom_receipts.jsonl",
            repo_root=ops_path.parent,
        )
        wisdom_summary = pipeline.summary()
        for rec in pipeline.list_receipts():
            if evaluate_effectiveness(rec).get("effective"):
                effective_verified += 1
    except (OSError, ValueError):
        wisdom_summary = {}
        effective_verified = 0

    elapsed_ms = max(0.001, round((_facade("time", time).perf_counter() - t0) * 1000.0, 3))
    return {
        "status": "ok",
        "elapsed_ms": elapsed_ms,
        "wal_files_scanned": wal_files_scanned,
        "trajectories_scanned": trajectories_scanned,
        "motifs_found": len(qualifying),
        "compiled_skills": compiled_skills,
        "shadow_verified_count": shadow_verified_count,
        "activated_count": activated_count,
        "rejected_motifs": rejected_motifs,
        "blackboard_context": {
            "blackboard_dir": str(bb_dir),
            "entry_count": len(bb_entries),
            "kinds": dict(sorted(bb_kinds.items())),
        },
        "prior_art_summary": {
            "keywords": keywords,
            "match_count": len(matches),
            "matches": matches,
            "warnings": warnings,
        },
        "wisdom_effectiveness": {
            "total": wisdom_summary.get("total", 0),
            "effective_verified": effective_verified,
            "effect_state_counts": wisdom_summary.get("effect_state_counts", {}),
            "stage_counts": wisdom_summary.get("stage_counts", {}),
        },
    }
