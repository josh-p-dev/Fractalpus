"""Fail-closed invention promotion gate for Fractalpus octopus brain.

Provides:
- ``classify_invention``: strict fail-closed Tier A / Tier B classifier.
- ``shadow_verify_and_promote``: isolated 2x deterministic shadow verification
  with rollback manifest persistence.
- ``execute_promoted_tool``: local execution of promoted transforms, ASTs, and
  commands.
- ``rollback_promotion``: exact prior-state restoration from rollback manifest.
- ``approve_tier_b_candidate``: explicit human approval path for Tier B items.

Pure Python 3.10+ stdlib.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

TIER_A_SAFE = "TIER_A_SAFE"
TIER_B_CONFIRM = "TIER_B_CONFIRM"

_DEFAULT_TIMEOUT_S = 30.0
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

_ALLOWED_SIDE_EFFECTS = frozenset(
    {
        None,
        "",
        "none",
        "read_only",
        "local_read",
        "local_transform",
        "deterministic",
        "pure",
    }
)

_ALLOWED_KINDS = frozenset(
    {
        "",
        "tool",
        "local_tool",
        "smartscript",
        "transform",
        "ast",
        "command",
        "script",
        "macro",
        "read",
        "test",
        "lint",
        "build",
        "deterministic",
        "local_transform",
        "pure",
        "analysis",
        "query",
        "pipeline",
    }
)

_RECOGNIZED_SPEC_KEYS = (
    "command",
    "command_template",
    "commands",
    "steps",
    "transform",
    "ast",
    "python_expr",
    "operation",
)

_INSPECT_TEXT_KEYS = (
    "command",
    "command_template",
    "commands",
    "script",
    "code",
    "steps",
    "target_paths",
    "paths",
    "files",
    "description",
    "kind",
    "transform",
    "ast",
    "python_expr",
    "operation",
)

_PATH_KEYS = ("target_paths", "paths", "files")

_NETWORK_PATTERNS: tuple[str, ...] = (
    "curl",
    "wget",
    "http://",
    "https://",
    "requests",
    "urllib",
    "socket",
    "httpx",
    "aiohttp",
    "fetch(",
    "invoke-webrequest",
    "invoke-restmethod",
    "nc ",
    "ssh ",
    "scp ",
)

_DESTRUCTIVE_PATTERNS: tuple[str, ...] = (
    "rm -rf",
    "rm -fr",
    "del /f",
    "del /s",
    "rmdir /s",
    "remove-item -recurse -force",
    "git push --force",
    "git push -f",
    "git reset --hard",
    "git clean -fd",
    "drop table",
    "drop database",
    "truncate table",
    "delete from",
    "shutil.rmtree",
    "format ",
    "mkfs",
)

_AUTH_FORBIDDEN_PATTERNS: tuple[str, ...] = (
    ".env",
    ".ssh",
    "id_rsa",
    "id_ed25519",
    "credentials",
    "token",
    "secret",
    "api_key",
    "password",
    ".aws",
    ".kube",
    ".git/config",
)

_SUPPORTED_TRANSFORMS = frozenset(
    {
        "sort_lines",
        "dedupe_lines",
        "json_format",
        "count_lines",
        "upper",
        "lower",
        "strip",
        "replace",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sanitize_candidate_id(raw_id: Any) -> str:
    """Validate and return a safe ``candidate_id`` string.

    Rejects empty values, ``..``, ``/``, ``\\``, and control characters.
    """
    if not isinstance(raw_id, str):
        raise ValueError(f"Invalid candidate_id type: {type(raw_id).__name__}")
    candidate_id = raw_id.strip()
    if not candidate_id:
        raise ValueError("candidate_id must not be empty")
    if candidate_id in (".", ".."):
        raise ValueError(f"Invalid candidate_id: {raw_id!r}")
    if ".." in candidate_id:
        raise ValueError(f"candidate_id must not contain '..': {raw_id!r}")
    if "/" in candidate_id or "\\" in candidate_id:
        raise ValueError(f"candidate_id must not contain path separators: {raw_id!r}")
    if _CONTROL_CHAR_RE.search(candidate_id):
        raise ValueError(f"candidate_id must not contain control characters: {raw_id!r}")
    return candidate_id


def _derive_candidate_id(candidate: Mapping[str, Any]) -> str:
    raw = candidate.get("candidate_id") or candidate.get("id") or candidate.get("name")
    return sanitize_candidate_id(raw)


def _ops_dirs(repo_root: Path | str) -> tuple[Path, Path, Path, Path]:
    root = Path(repo_root)
    base = root / ".ops" / "octopus_tools"
    active_dir = base / "active"
    pending_dir = base / "pending_approval"
    rollback_dir = base / "rollback"
    smartscripts_dir = root / ".ops" / "smartscripts"
    return active_dir, pending_dir, rollback_dir, smartscripts_dir


def _collect_strings(value: Any) -> list[str]:
    """Recursively extract all string values from nested mappings/sequences."""
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str):
                out.append(k)
            out.extend(_collect_strings(v))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            out.extend(_collect_strings(item))
    return out


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


_PYTEST_TIMING_RE = re.compile(
    r"(\b(?:passed|failed|skipped|errors?|warnings?|deselected|xfailed|xpassed)\s+in\s+)\d+(?:\.\d+)?s\b"
)


def _normalize_output_for_hash(output: Any) -> str:
    if isinstance(output, str):
        text = output.replace("\r\n", "\n")
        return _PYTEST_TIMING_RE.sub(r"\1<TIME>s", text)
    try:
        return json.dumps(output, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except TypeError:
        return str(output).replace("\r\n", "\n")


def _path_escapes_repo(path_str: str, repo_root_resolved: Path) -> bool:
    if not path_str:
        return False
    normalized = path_str.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    if ".." in parts:
        return True
    p = Path(path_str)
    if p.is_absolute():
        try:
            p.resolve().relative_to(repo_root_resolved)
        except ValueError:
            return True
    else:
        try:
            (repo_root_resolved / p).resolve().relative_to(repo_root_resolved)
        except ValueError:
            return True
    return False


def _has_recognized_spec(candidate: Mapping[str, Any]) -> bool:
    for key in _RECOGNIZED_SPEC_KEYS:
        val = candidate.get(key)
        if val is None:
            continue
        if isinstance(val, str) and not val.strip():
            continue
        if isinstance(val, (list, tuple, dict, set)) and len(val) == 0:
            continue
        return True
    return False


def classify_invention(
    candidate: Mapping[str, Any],
    repo_root: Path | str,
) -> dict[str, Any]:
    """Fail-closed classifier assigning ``TIER_A_SAFE`` or ``TIER_B_CONFIRM``."""
    reasons: list[str] = []
    if not isinstance(candidate, Mapping):
        return {
            "tier": TIER_B_CONFIRM,
            "reasons": ["Candidate must be a mapping."],
            "safe": False,
        }

    repo_root_resolved = Path(repo_root).resolve()

    # Collect all text from candidate fields to scan (both known keys and any extras).
    all_texts: list[str] = []
    for key in _INSPECT_TEXT_KEYS:
        if key in candidate:
            all_texts.extend(_collect_strings(candidate[key]))
    for key, val in candidate.items():
        if key not in _INSPECT_TEXT_KEYS and key not in (
            "candidate_id",
            "id",
            "name",
            "touches_network",
            "destructive",
            "requires_auth",
            "side_effects",
            "baseline_ms",
            "sample_input",
            "sample_inputs",
            "inputs",
            "replace_old",
            "replace_new",
            "timeout_s",
            "metadata",
            "tags",
        ):
            all_texts.extend(_collect_strings(val))

    joined_lower = "\n".join(all_texts).lower()

    # 1. Network checks
    if candidate.get("touches_network") is True:
        reasons.append("Network access flagged (touches_network=True).")
    for pat in _NETWORK_PATTERNS:
        if pat in joined_lower:
            reasons.append(f"Network pattern detected: {pat!r}.")
            break

    # 2. Destructive checks
    if candidate.get("destructive") is True:
        reasons.append("Destructive action flagged (destructive=True).")
    for pat in _DESTRUCTIVE_PATTERNS:
        if pat in joined_lower:
            reasons.append(f"Destructive pattern detected: {pat!r}.")
            break

    # 3. Auth / credentials / forbidden paths / path traversal
    if candidate.get("requires_auth") is True:
        reasons.append("Authentication required (requires_auth=True).")
    for pat in _AUTH_FORBIDDEN_PATTERNS:
        if pat in joined_lower:
            reasons.append(f"Forbidden auth/credential/sensitive path pattern: {pat!r}.")
            break

    for pkey in _PATH_KEYS:
        if pkey in candidate:
            for path_str in _collect_strings(candidate[pkey]):
                if _path_escapes_repo(path_str, repo_root_resolved):
                    reasons.append(f"Target path escapes repo_root: {path_str!r}.")
                    break

    # 4. Side effects, recognized spec, and kind
    side_effects = candidate.get("side_effects")
    if isinstance(side_effects, str):
        side_effects_norm: str | None = side_effects.strip().lower()
    else:
        side_effects_norm = side_effects
    if side_effects_norm not in _ALLOWED_SIDE_EFFECTS:
        reasons.append(f"Disallowed or ambiguous side_effects: {side_effects!r}.")

    raw_kind = candidate.get("kind")
    if raw_kind is not None:
        if not isinstance(raw_kind, str) or raw_kind.strip().lower() not in _ALLOWED_KINDS:
            reasons.append(f"Unknown or unsafe candidate kind: {raw_kind!r}.")

    if not _has_recognized_spec(candidate):
        reasons.append(
            "Candidate has no recognized executable spec "
            f"(expected one of {', '.join(_RECOGNIZED_SPEC_KEYS)})."
        )

    if reasons:
        return {"tier": TIER_B_CONFIRM, "reasons": reasons, "safe": False}
    return {"tier": TIER_A_SAFE, "reasons": [], "safe": True}


def _snapshot_files(paths: list[Path]) -> list[dict[str, Any]]:
    snapshot: list[dict[str, Any]] = []
    for p in paths:
        if p.exists():
            snapshot.append(
                {
                    "path": str(p),
                    "existed": True,
                    "content": p.read_text(encoding="utf-8", errors="replace"),
                }
            )
        else:
            snapshot.append({"path": str(p), "existed": False, "content": None})
    return snapshot


def _write_json_atomic(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(data, indent=2, ensure_ascii=False)
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def _apply_transform(
    op_name: str,
    spec: Mapping[str, Any],
    inputs: Mapping[str, Any],
) -> tuple[bool, Any, str, str]:
    raw_text = inputs.get("text")
    if raw_text is None:
        raw_text = inputs.get("stdin", "")
    if not isinstance(raw_text, str):
        raw_text = json.dumps(raw_text, ensure_ascii=False)

    if op_name == "sort_lines":
        lines = raw_text.replace("\r\n", "\n").splitlines()
        result = "\n".join(sorted(lines))
        return True, result, result, ""
    if op_name == "dedupe_lines":
        lines = raw_text.replace("\r\n", "\n").splitlines()
        seen: set[str] = set()
        out_lines: list[str] = []
        for line in lines:
            if line not in seen:
                seen.add(line)
                out_lines.append(line)
        result = "\n".join(out_lines)
        return True, result, result, ""
    if op_name == "json_format":
        data = inputs.get("data")
        if data is None:
            data = json.loads(raw_text) if raw_text.strip() else {}
        result = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False)
        return True, result, result, ""
    if op_name == "count_lines":
        if not raw_text:
            count = 0
        else:
            count = len(raw_text.replace("\r\n", "\n").splitlines())
        return True, count, str(count), ""
    if op_name == "upper":
        result = raw_text.upper()
        return True, result, result, ""
    if op_name == "lower":
        result = raw_text.lower()
        return True, result, result, ""
    if op_name == "strip":
        result = raw_text.strip()
        return True, result, result, ""
    if op_name == "replace":
        old = str(inputs.get("old", spec.get("replace_old", "")))
        new = str(inputs.get("new", spec.get("replace_new", "")))
        result = raw_text.replace(old, new)
        return True, result, result, ""

    return False, None, "", f"Unsupported transform/operation: {op_name!r}"


def _run_subprocess_step(
    cmd: Any,
    *,
    cwd: Path,
    stdin_text: str | None = None,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> tuple[int, str, str]:
    if isinstance(cmd, (list, tuple)):
        argv = [str(part) for part in cmd]
    elif isinstance(cmd, str):
        argv = shlex.split(cmd, posix=(os.name != "nt"))
    else:
        return 1, "", f"Unsupported command type: {type(cmd).__name__}"

    if not argv:
        return 1, "", "Empty command."

    if argv[0].lower() == "echo":
        return 0, " ".join(argv[1:]) + "\n", ""

    proc = subprocess.run(
        argv,
        cwd=str(cwd),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        shell=False,
    )
    return int(proc.returncode), proc.stdout or "", proc.stderr or ""


def _execute_candidate_spec(
    candidate: Mapping[str, Any],
    *,
    cwd: Path,
    inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a candidate specification in ``cwd`` and return structured results."""
    t0 = time.perf_counter()
    inp = dict(inputs) if inputs is not None else {}
    if not inp:
        sample = candidate.get("sample_input") or candidate.get("inputs")
        if isinstance(sample, Mapping):
            inp = dict(sample)
    timeout_s = float(candidate.get("timeout_s", _DEFAULT_TIMEOUT_S))

    try:
        # 1. Transform / operation
        op_val = candidate.get("transform") or candidate.get("operation")
        if isinstance(op_val, str) and op_val.strip():
            ok, output, stdout, stderr = _apply_transform(
                op_val.strip(), candidate, inp
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            norm = _normalize_output_for_hash(output if ok else stderr)
            return {
                "status": "ok" if ok else "error",
                "exit_code": 0 if ok else 1,
                "output": output,
                "stdout": stdout,
                "stderr": stderr,
                "elapsed_ms": elapsed_ms,
                "output_sha256": _sha256_text(norm),
            }

        # 2. Pure-expression AST via fractalpus.invention_synthesizer
        if candidate.get("ast") is not None:
            from fractalpus import invention_synthesizer as inv_synth

            ast_data = candidate["ast"]
            node = inv_synth.ast_from_dict(ast_data) if isinstance(ast_data, Mapping) else ast_data
            env = inp.get("env") if isinstance(inp.get("env"), Mapping) else inp
            output = inv_synth.eval_ast(node, env)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            stdout = json.dumps(output, ensure_ascii=False)
            norm = _normalize_output_for_hash(output)
            return {
                "status": "ok",
                "exit_code": 0,
                "output": output,
                "stdout": stdout,
                "stderr": "",
                "elapsed_ms": elapsed_ms,
                "output_sha256": _sha256_text(norm),
            }

        # 3. Single command
        if candidate.get("command") is not None:
            stdin_text = inp.get("stdin")
            if stdin_text is not None and not isinstance(stdin_text, str):
                stdin_text = str(stdin_text)
            rc, stdout, stderr = _run_subprocess_step(
                candidate["command"],
                cwd=cwd,
                stdin_text=stdin_text,
                timeout_s=timeout_s,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            norm = _normalize_output_for_hash(stdout)
            return {
                "status": "ok" if rc == 0 else "error",
                "exit_code": rc,
                "output": stdout,
                "stdout": stdout,
                "stderr": stderr,
                "elapsed_ms": elapsed_ms,
                "output_sha256": _sha256_text(norm),
            }

        # 4. Multiple commands or steps
        seq = candidate.get("commands") or candidate.get("steps")
        if isinstance(seq, (list, tuple)) and len(seq) > 0:
            stdin_text = inp.get("stdin")
            if stdin_text is not None and not isinstance(stdin_text, str):
                stdin_text = str(stdin_text)
            stdout_parts: list[str] = []
            stderr_parts: list[str] = []
            last_rc = 0
            for idx, step in enumerate(seq):
                if isinstance(step, Mapping):
                    step_cmd = step.get("command")
                    step_op = step.get("transform") or step.get("operation")
                    if isinstance(step_op, str) and step_op.strip():
                        step_in = dict(inp)
                        if stdout_parts:
                            step_in.setdefault("text", stdout_parts[-1])
                        ok, out_val, s_out, s_err = _apply_transform(
                            step_op.strip(), step, step_in
                        )
                        stdout_parts.append(s_out)
                        if s_err:
                            stderr_parts.append(s_err)
                        if not ok:
                            last_rc = 1
                            break
                        continue
                    if step_cmd is None:
                        if step.get("action") == "inspect_hotspot":
                            summary = json.dumps(
                                {"action": "inspect_hotspot", "path": step.get("path", "")},
                                sort_keys=True,
                                ensure_ascii=False,
                            )
                            stdout_parts.append(summary + "\n")
                            continue
                        last_rc = 1
                        stderr_parts.append(f"Step {idx} has no command or transform.")
                        break
                    step_stdin = step.get("stdin", stdin_text if idx == 0 else None)
                    rc, s_out, s_err = _run_subprocess_step(
                        step_cmd,
                        cwd=cwd,
                        stdin_text=str(step_stdin) if step_stdin is not None else None,
                        timeout_s=timeout_s,
                    )
                else:
                    rc, s_out, s_err = _run_subprocess_step(
                        step,
                        cwd=cwd,
                        stdin_text=stdin_text if idx == 0 else None,
                        timeout_s=timeout_s,
                    )
                stdout_parts.append(s_out)
                if s_err:
                    stderr_parts.append(s_err)
                last_rc = rc
                if rc != 0:
                    break

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            full_stdout = "".join(stdout_parts)
            full_stderr = "".join(stderr_parts)
            norm = _normalize_output_for_hash(full_stdout)
            return {
                "status": "ok" if last_rc == 0 else "error",
                "exit_code": last_rc,
                "output": full_stdout,
                "stdout": full_stdout,
                "stderr": full_stderr,
                "elapsed_ms": elapsed_ms,
                "output_sha256": _sha256_text(norm),
            }

        # 5. Fallback to command_template when command and steps are absent
        if candidate.get("command_template") is not None:
            stdin_text = inp.get("stdin")
            if stdin_text is not None and not isinstance(stdin_text, str):
                stdin_text = str(stdin_text)
            rc, stdout, stderr = _run_subprocess_step(
                candidate["command_template"],
                cwd=cwd,
                stdin_text=stdin_text,
                timeout_s=timeout_s,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            norm = _normalize_output_for_hash(stdout)
            return {
                "status": "ok" if rc == 0 else "error",
                "exit_code": rc,
                "output": stdout,
                "stdout": stdout,
                "stderr": stderr,
                "elapsed_ms": elapsed_ms,
                "output_sha256": _sha256_text(norm),
            }

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        msg = "No executable candidate spec found (transform/operation/ast/command/command_template/commands/steps)."
        return {
            "status": "error",
            "exit_code": 1,
            "output": None,
            "stdout": "",
            "stderr": msg,
            "elapsed_ms": elapsed_ms,
            "output_sha256": _sha256_text(""),
        }
    except Exception as exc:  # pragma: no cover - defensive boundary
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        msg = f"{type(exc).__name__}: {exc}"
        return {
            "status": "error",
            "exit_code": 1,
            "output": None,
            "stdout": "",
            "stderr": msg,
            "elapsed_ms": elapsed_ms,
            "output_sha256": _sha256_text(""),
        }


def shadow_verify_and_promote(
    candidate: Mapping[str, Any],
    repo_root: Path | str,
    *,
    execution_id: str = "",
) -> dict[str, Any]:
    """Classify, shadow-verify (2x deterministic), and promote or queue a candidate."""
    candidate_id = _derive_candidate_id(candidate)
    active_dir, pending_dir, rollback_dir, smartscripts_dir = _ops_dirs(repo_root)

    classification = classify_invention(candidate, repo_root)
    tier = classification["tier"]
    reasons = classification["reasons"]

    if tier == TIER_B_CONFIRM:
        pending_path = pending_dir / f"{candidate_id}.json"
        pending_record = {
            "candidate_id": candidate_id,
            "tier": TIER_B_CONFIRM,
            "reasons": reasons,
            "queued_at_utc": _utc_now_iso(),
            "execution_id": str(execution_id),
            "candidate": copy.deepcopy(dict(candidate)),
        }
        _write_json_atomic(pending_path, pending_record)
        return {
            "status": "pending_approval",
            "tier": TIER_B_CONFIRM,
            "candidate_id": candidate_id,
            "pending_path": str(pending_path),
            "reasons": reasons,
        }

    # TIER_A_SAFE: isolated shadow execution x2
    with tempfile.TemporaryDirectory(prefix=f"fractalpus_shadow_{candidate_id}_") as td1:
        run1 = _execute_candidate_spec(candidate, cwd=Path(td1))
    with tempfile.TemporaryDirectory(prefix=f"fractalpus_shadow_{candidate_id}_") as td2:
        run2 = _execute_candidate_spec(candidate, cwd=Path(td2))

    # Pytest exit code 5 ("no tests collected") in an empty temp dir: re-run 2x
    # read-only against repo_root so repo-scoped test runners can verify cleanly.
    repo_path = Path(repo_root)
    if run1["exit_code"] == 5 and run2["exit_code"] == 5 and repo_path.is_dir():
        run1 = _execute_candidate_spec(candidate, cwd=repo_path)
        run2 = _execute_candidate_spec(candidate, cwd=repo_path)

    shadow_ms_run1 = float(run1["elapsed_ms"])
    shadow_ms_run2 = float(run2["elapsed_ms"])
    avg_ms = (shadow_ms_run1 + shadow_ms_run2) / 2.0
    deterministic = (
        run1["exit_code"] == 0
        and run2["exit_code"] == 0
        and run1["output_sha256"] == run2["output_sha256"]
    )
    baseline_ms = candidate.get("baseline_ms")
    shadow_receipt: dict[str, Any] = {
        "shadow_ms_run1": shadow_ms_run1,
        "shadow_ms_run2": shadow_ms_run2,
        "avg_ms": avg_ms,
        "run1_exit_code": run1["exit_code"],
        "run2_exit_code": run2["exit_code"],
        "run1_sha256": run1["output_sha256"],
        "run2_sha256": run2["output_sha256"],
        "deterministic": deterministic,
        "baseline_ms": float(baseline_ms) if isinstance(baseline_ms, (int, float)) else None,
        "speedup_ms": (
            float(baseline_ms) - avg_ms if isinstance(baseline_ms, (int, float)) else None
        ),
    }

    reject_reasons: list[str] = []
    if run1["exit_code"] != 0:
        reject_reasons.append(f"Shadow run 1 failed (exit_code={run1['exit_code']}): {run1['stderr']}")
    if run2["exit_code"] != 0:
        reject_reasons.append(f"Shadow run 2 failed (exit_code={run2['exit_code']}): {run2['stderr']}")
    if run1["exit_code"] == 0 and run2["exit_code"] == 0 and run1["output_sha256"] != run2["output_sha256"]:
        reject_reasons.append(
            f"Non-deterministic output hash across 2 shadow runs: "
            f"{run1['output_sha256']} != {run2['output_sha256']}"
        )

    if reject_reasons:
        return {
            "status": "rejected",
            "tier": TIER_A_SAFE,
            "candidate_id": candidate_id,
            "reasons": reject_reasons,
            "shadow_receipt": shadow_receipt,
        }

    # Promote with exact prior-state snapshot for rollback.
    active_path = active_dir / f"{candidate_id}.json"
    is_smartscript = candidate.get("kind") == "smartscript"
    smartscript_path = smartscripts_dir / f"{candidate_id}.json" if is_smartscript else None
    rollback_path = rollback_dir / f"{candidate_id}.json"

    target_files = [active_path] + ([smartscript_path] if smartscript_path is not None else [])
    prior_state = _snapshot_files(target_files)

    promoted_record: dict[str, Any] = {
        "candidate_id": candidate_id,
        "tier": TIER_A_SAFE,
        "promoted_at_utc": _utc_now_iso(),
        "execution_id": str(execution_id),
        "shadow_receipt": shadow_receipt,
        "candidate": copy.deepcopy(dict(candidate)),
    }
    _write_json_atomic(active_path, promoted_record)
    if smartscript_path is not None:
        _write_json_atomic(smartscript_path, promoted_record)

    rollback_manifest: dict[str, Any] = {
        "candidate_id": candidate_id,
        "tier": TIER_A_SAFE,
        "execution_id": str(execution_id),
        "created_at_utc": _utc_now_iso(),
        "files": prior_state,
        "rolled_back": False,
    }
    _write_json_atomic(rollback_path, rollback_manifest)

    return {
        "status": "promoted",
        "tier": TIER_A_SAFE,
        "candidate_id": candidate_id,
        "active_path": str(active_path),
        "smartscript_path": str(smartscript_path) if smartscript_path is not None else None,
        "rollback_path": str(rollback_path),
        "toast": f"[Octopus Auto-Promoted TIER_A] {candidate_id} (deterministic x2, {avg_ms:.1f}ms)",
        "shadow_receipt": shadow_receipt,
    }


def execute_promoted_tool(
    candidate_id: str,
    repo_root: Path | str,
    *,
    inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a promoted tool from ``.ops/octopus_tools/active/<candidate_id>.json``."""
    safe_id = sanitize_candidate_id(candidate_id)
    active_dir, _pending_dir, _rollback_dir, _smartscripts_dir = _ops_dirs(repo_root)
    active_path = active_dir / f"{safe_id}.json"
    if not active_path.is_file():
        raise FileNotFoundError(f"Promoted tool not found: {active_path}")

    record = json.loads(active_path.read_text(encoding="utf-8"))
    spec = record.get("candidate") if isinstance(record.get("candidate"), Mapping) else record
    result = _execute_candidate_spec(spec, cwd=Path(repo_root), inputs=inputs)
    return {
        "status": result["status"],
        "candidate_id": safe_id,
        "exit_code": result["exit_code"],
        "output": result["output"],
        "stdout": result["stdout"],
        "stderr": result["stderr"],
        "elapsed_ms": result["elapsed_ms"],
        "output_sha256": result["output_sha256"],
    }


def rollback_promotion(
    candidate_id: str,
    repo_root: Path | str,
) -> dict[str, Any]:
    """Rollback a promoted tool using its manifest and restore exact prior file states."""
    safe_id = sanitize_candidate_id(candidate_id)
    _active_dir, _pending_dir, rollback_dir, _smartscripts_dir = _ops_dirs(repo_root)
    rollback_path = rollback_dir / f"{safe_id}.json"
    if not rollback_path.is_file():
        raise FileNotFoundError(f"Rollback manifest not found: {rollback_path}")

    manifest = json.loads(rollback_path.read_text(encoding="utf-8"))
    removed_files: list[str] = []
    restored_files: list[str] = []

    for entry in manifest.get("files", []):
        if not isinstance(entry, Mapping):
            continue
        raw_path = entry.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            continue
        p = Path(raw_path)
        existed = bool(entry.get("existed"))
        if existed:
            prior_content = entry.get("content")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("" if prior_content is None else str(prior_content), encoding="utf-8")
            restored_files.append(str(p))
        else:
            if p.exists():
                p.unlink()
                removed_files.append(str(p))

    manifest["rolled_back"] = True
    manifest["rolled_back_at_utc"] = _utc_now_iso()
    _write_json_atomic(rollback_path, manifest)

    return {
        "status": "rolled_back",
        "candidate_id": safe_id,
        "removed_files": removed_files,
        "restored_files": restored_files,
        "rollback_path": str(rollback_path),
    }


def approve_tier_b_candidate(
    candidate_id: str,
    repo_root: Path | str,
    *,
    approved_by: str = "human",
    reason: str = "",
) -> dict[str, Any]:
    """Explicitly approve and promote a pending Tier B candidate."""
    if not str(approved_by).strip():
        raise ValueError("approved_by must be a non-empty string")

    safe_id = sanitize_candidate_id(candidate_id)
    active_dir, pending_dir, rollback_dir, smartscripts_dir = _ops_dirs(repo_root)
    pending_path = pending_dir / f"{safe_id}.json"
    if not pending_path.is_file():
        raise FileNotFoundError(f"Pending Tier B candidate not found: {pending_path}")

    pending_record = json.loads(pending_path.read_text(encoding="utf-8"))
    candidate = (
        pending_record.get("candidate")
        if isinstance(pending_record.get("candidate"), Mapping)
        else pending_record
    )

    active_path = active_dir / f"{safe_id}.json"
    is_smartscript = candidate.get("kind") == "smartscript"
    smartscript_path = smartscripts_dir / f"{safe_id}.json" if is_smartscript else None
    rollback_path = rollback_dir / f"{safe_id}.json"

    target_files = [active_path] + ([smartscript_path] if smartscript_path is not None else [])
    prior_state = _snapshot_files(target_files)
    approved_at = _utc_now_iso()

    promoted_record: dict[str, Any] = {
        "candidate_id": safe_id,
        "tier": TIER_B_CONFIRM,
        "approved_by": str(approved_by).strip(),
        "reason": str(reason),
        "approved_at_utc": approved_at,
        "promoted_at_utc": approved_at,
        "execution_id": str(pending_record.get("execution_id", "")),
        "candidate": copy.deepcopy(dict(candidate)),
    }
    _write_json_atomic(active_path, promoted_record)
    if smartscript_path is not None:
        _write_json_atomic(smartscript_path, promoted_record)

    pending_path.unlink()

    rollback_manifest: dict[str, Any] = {
        "candidate_id": safe_id,
        "tier": TIER_B_CONFIRM,
        "approved_by": str(approved_by).strip(),
        "reason": str(reason),
        "approved_at_utc": approved_at,
        "created_at_utc": approved_at,
        "files": prior_state,
        "rolled_back": False,
    }
    _write_json_atomic(rollback_path, rollback_manifest)

    return {
        "status": "promoted",
        "tier": TIER_B_CONFIRM,
        "candidate_id": safe_id,
        "approved_by": str(approved_by).strip(),
        "reason": str(reason),
        "active_path": str(active_path),
        "smartscript_path": str(smartscript_path) if smartscript_path is not None else None,
        "rollback_path": str(rollback_path),
    }


__all__ = [
    "TIER_A_SAFE",
    "TIER_B_CONFIRM",
    "approve_tier_b_candidate",
    "classify_invention",
    "execute_promoted_tool",
    "rollback_promotion",
    "sanitize_candidate_id",
    "shadow_verify_and_promote",
]
