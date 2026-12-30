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

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from .ledger import _emit_decision_effect_safe
except ImportError:  # standalone spec_from_file_location under python -B -S
    def _emit_decision_effect_safe(*args: Any, **kwargs: Any) -> Any:
        return None

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:
    def windows_silent_subprocess_kwargs() -> dict[str, Any]:
        return {}

TIER_A_SAFE = "TIER_A_SAFE"
TIER_B_CONFIRM = "TIER_B_CONFIRM"
PROMOTION_RECEIPT_SCHEMA_VERSION = "octopus_promotion_receipt.v1"
DEFAULT_MIN_HOLDOUT_SAMPLES = 5
DEFAULT_SIGNIFICANCE_ALPHA = 0.05

_DEFAULT_TIMEOUT_S = 30.0
_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_RESERVED_DEVICE = re.compile(r"(?:CON|NUL|PRN|AUX|COM[1-9¹²³]|LPT[1-9¹²³])", re.I)
_APPROVAL_KEY = "FRACTALPUS_OCTOPUS_APPROVAL_KEY_HEX"
_CONFIRMATION_REQUIRED = "Operator confirmation required for this Tier-B candidate."

_ALLOWED_SIDE_EFFECTS = frozenset({
    "none", "read_only", "local_read", "local_transform", "deterministic", "pure",
})
_ALLOWED_KINDS = frozenset({
    "tool", "local_tool", "smartscript", "transform", "ast", "local_transform", "pure",
})
_PURE_FIELDS = frozenset({
    "candidate_id", "id", "name", "kind", "description", "side_effects",
    "transform", "operation", "ast", "replace_old", "replace_new",
    "sample_input", "inputs", "baseline_ms", "estimated_ms_saved", "estimated_tokens_saved",
    "source_primitive_id", "touches_network", "destructive", "requires_auth",
    "target_paths", "paths", "files", "holdout_evidence", "safety_invariants",
})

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
    """Reject unsafe names on every host, including Windows devices and streams."""
    if not isinstance(raw_id, str):
        raise ValueError(f"Invalid candidate_id type: {type(raw_id).__name__}")
    candidate_id = raw_id.strip()
    if (
        not candidate_id
        or raw_id != candidate_id
        or candidate_id.endswith(".")
        or ".." in candidate_id
        or _UNSAFE_FILENAME.search(candidate_id)
        or _RESERVED_DEVICE.fullmatch(candidate_id.partition(".")[0].rstrip())
    ):
        raise ValueError(f"Invalid candidate_id: {raw_id!r}")
    return candidate_id


def _derive_candidate_id(candidate: Mapping[str, Any]) -> str:
    raw = candidate.get("candidate_id") or candidate.get("id") or candidate.get("name")
    return sanitize_candidate_id(raw)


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


def _is_pure_spec(candidate: Mapping[str, Any]) -> bool:
    # Exactly one recognized operation. Never infer safety from command text.
    if set(candidate) - _PURE_FIELDS:
        return False
    if any(candidate.get(key, False) is not False for key in (
        "touches_network", "destructive", "requires_auth",
    )):
        return False
    operations = candidate.keys() & {"transform", "operation", "ast"}
    if len(operations) != 1:
        return False
    key = operations.pop()
    value = candidate[key]
    if key != "ast":
        return isinstance(value, str) and value in _SUPPORTED_TRANSFORMS

    from fractalpus.invention_synthesizer import ast_from_dict, ast_to_dict

    try:
        # Round-trip also rejects extra, unvalidated keys on nested nodes.
        return ast_to_dict(ast_from_dict(value)) == value
    except (TypeError, ValueError):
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

    inspected = (
        "description", "kind", "transform", "ast", "operation", *_PATH_KEYS,
        "command", "commands", "command_template", "steps", "script", "shell", "code",
    )
    joined_lower = "\n".join(
        text for key in inspected for text in _collect_strings(candidate.get(key))
    ).lower()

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

    effects = candidate.get("side_effects")
    if not isinstance(effects, str) or effects.strip().lower() not in _ALLOWED_SIDE_EFFECTS:
        reasons.append("Missing or unsafe side_effects declaration.")
    kind = candidate.get("kind", "tool")
    if not isinstance(kind, str) or kind not in _ALLOWED_KINDS:
        reasons.append("Unknown or unsafe candidate kind.")
    if not _is_pure_spec(candidate):
        reasons.append("Only a single built-in transform or validated pure AST can auto-promote.")

    if reasons:
        return {"tier": TIER_B_CONFIRM, "reasons": reasons, "safe": False}
    return {"tier": TIER_A_SAFE, "reasons": [], "safe": True}


@dataclass(frozen=True)
class _Files:
    active: Path
    pending: Path
    rollback: Path
    smartscript: Path

    @property
    def destinations(self) -> tuple[Path, ...]:
        return self.active, self.smartscript, self.pending, self.rollback

    @property
    def journal(self) -> Path:
        return self.rollback.with_suffix(".journal")


def _check_path(path: Path) -> None:
    # All paths are constructed from a resolved repo root and fixed components.
    # Redirects (including parent symlinks and Windows junctions) are forbidden.
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Unconfined Octopus path: {path}")


def _write_atomic(path: Path, data: bytes) -> None:
    _check_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _write_json_atomic(path: Path, data: Mapping[str, Any]) -> None:
    _write_atomic(path, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))


def _snapshot_files(paths: tuple[Path, ...]) -> list[dict[str, Any]]:
    snapshot = []
    for path in paths:
        _check_path(path)
        content = base64.b64encode(path.read_bytes()).decode("ascii") if path.exists() else None
        snapshot.append({"path": str(path), "existed": content is not None, "base64": content})
    return snapshot


def _validate_snapshot(entries: Any, allowed: tuple[Path, ...]) -> dict[Path, bytes | None]:
    """Preflight every entry before touching any file. Never use paths from disk for I/O."""
    targets = {str(path): path for path in allowed}
    if not isinstance(entries, list) or not entries:
        raise ValueError("Missing rollback files")
    restored: dict[Path, bytes | None] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError("Malformed rollback entry")
        path = targets.get(entry["path"])
        if path is None or path in restored:
            raise ValueError("Invalid rollback destination")
        _check_path(path)
        if entry.get("existed") is False:
            restored[path] = None
        elif entry.get("existed") is True and isinstance(entry.get("base64"), str):
            restored[path] = base64.b64decode(entry["base64"], validate=True)
        elif entry.get("existed") is True and isinstance(entry.get("content"), str):
            # Earlier manifests stored prior UTF-8 text directly.
            restored[path] = entry["content"].encode("utf-8")
        else:
            raise ValueError("Malformed rollback snapshot")
    return restored


def _restore_files(snapshot: Mapping[Path, bytes | None]) -> None:
    for path, data in snapshot.items():
        _check_path(path)
        if data is None:
            path.unlink(missing_ok=True)
        elif not path.exists() or path.read_bytes() != data:
            _write_atomic(path, data)


def _recover(files: _Files) -> None:
    if files.journal.exists():
        journal = json.loads(files.journal.read_bytes())
        _restore_files(_validate_snapshot(journal["files"], files.destinations))
        files.journal.unlink()


@contextmanager
def _locked_files(root: Path, candidate_id: str) -> Iterator[_Files]:
    """Serialize readers and writers across processes. Closing releases the OS lock."""
    ops = root / ".ops"
    tools = ops / "octopus_tools"
    filename = f"{sanitize_candidate_id(candidate_id)}.json"
    files = _Files(
        tools / "active" / filename,
        tools / "pending_approval" / filename,
        tools / "rollback" / filename,
        ops / "smartscripts" / filename,
    )
    lock = files.rollback.with_suffix(".lock")
    _check_path(lock)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        for path in (*files.destinations, files.journal):
            _check_path(path)
        _recover(files)
        yield files


@contextmanager
def _transaction(files: _Files, targets: tuple[Path, ...]) -> Iterator[list[dict[str, Any]]]:
    # The transient journal protects the previous rollback manifest too. If
    # interrupted during compensation, the next lock holder retries recovery.
    before = _snapshot_files(targets)
    _write_json_atomic(files.journal, {"files": before})
    try:
        yield before
        files.journal.unlink()
    except BaseException:
        _recover(files)
        raise


def _activate(files: _Files, record: dict[str, Any]) -> dict[str, Any]:
    live = (files.active,)
    if record["candidate"].get("kind") == "smartscript":
        live += (files.smartscript,)
    approving = record["tier"] == TIER_B_CONFIRM
    targets = (*live, files.rollback)
    if approving:
        targets += (files.pending,)
    manifest = {key: record[key] for key in (
        "candidate_id", "tier", "execution_id", "approved_by", "approved_at_utc", "reason"
    ) if key in record}
    with _transaction(files, targets) as before:
        manifest.update(created_at_utc=_utc_now_iso(), files=before[:len(live)], rolled_back=False)
        _write_json_atomic(files.rollback, manifest)
        for path in live:
            _write_json_atomic(path, record)
        if approving:
            files.pending.unlink()
    return {
        "status": "promoted",
        "tier": record["tier"],
        "candidate_id": record["candidate_id"],
        "active_path": str(files.active),
        "smartscript_path": str(files.smartscript) if files.smartscript in live else None,
        "rollback_path": str(files.rollback),
    }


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


def _validate_argv(cmd: Any) -> None:
    if (
        not isinstance(cmd, (list, tuple))
        or not cmd
        or not all(isinstance(part, str) and "\x00" not in part for part in cmd)
        or not cmd[0].strip()
    ):
        raise ValueError("Command requires a structured argv list of strings.")


def _validate_commands(candidate: Mapping[str, Any]) -> None:
    for key in ("command", "command_template"):
        if key in candidate:
            _validate_argv(candidate[key])
    for key in ("commands", "steps"):
        if key not in candidate:
            continue
        if not isinstance(candidate[key], list):
            raise ValueError("Expected a list of steps or commands.")
        for step in candidate[key]:
            if isinstance(step, dict):
                if "command" in step:
                    _validate_argv(step["command"])
            else:
                _validate_argv(step)


def _run_subprocess_step(
    cmd: Any,
    *,
    cwd: Path,
    stdin_text: str | None = None,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> tuple[int, str, str]:
    _validate_argv(cmd)
    proc = subprocess.run(
        list(cmd),
        env={k: v for k, v in os.environ.items() if k.upper() != _APPROVAL_KEY},
        cwd=str(cwd),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        shell=False,
        check=False,
        **windows_silent_subprocess_kwargs(),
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
        elif isinstance(sample, str):
            inp = {"text": sample}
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
    emit_telemetry: bool = True,
) -> dict[str, Any]:
    """Classify, shadow-verify (2x deterministic), and promote or queue a candidate."""
    # Freeze one JSON representation for classification, shadowing and activation.
    candidate = json.loads(json.dumps(dict(candidate), allow_nan=False))
    candidate_id = _derive_candidate_id(candidate)
    root = Path(repo_root).resolve()
    classification = classify_invention(candidate, root)
    if classification["tier"] == TIER_B_CONFIRM:
        digest = _candidate_digest(candidate)
        nonce = secrets.token_hex(16)
        pending_record = {
            "candidate_id": candidate_id,
            "tier": TIER_B_CONFIRM,
            "reasons": classification["reasons"],
            "queued_at_utc": _utc_now_iso(),
            "execution_id": str(execution_id),
            "candidate": candidate,
            "candidate_sha256": digest,
            "approval_nonce": nonce,
        }
        with _locked_files(root, candidate_id) as files:
            _write_json_atomic(files.pending, pending_record)
        result = {
            "status": "pending_approval",
            "tier": TIER_B_CONFIRM,
            "candidate_id": candidate_id,
            "pending_path": str(files.pending),
            "candidate_sha256": digest,
            "approval_nonce": nonce,
            "reasons": classification["reasons"],
        }
        if emit_telemetry:
            _emit_decision_effect_safe(
                "fractalpus.octopus_brain.promote_gate",
                consumer_id="octopus_brain.cycle_promotion_consumer",
                activation_mechanism="session_start:self_tooling_cycle_completed",
                phase="session_start",
                before=f"candidate:{candidate_id}",
                after=f"status:{result['status']}",
                receipt_id=execution_id or candidate_id,
                effective=(result["status"] == "promoted"),
                repo_root=root,
                execution_id=execution_id or None,
            )
        return result

    # TIER_A_SAFE: isolated shadow execution x2
    with tempfile.TemporaryDirectory(prefix=f"fractalpus_shadow_{candidate_id}_") as td1:
        run1 = _execute_candidate_spec(candidate, cwd=Path(td1))
    with tempfile.TemporaryDirectory(prefix=f"fractalpus_shadow_{candidate_id}_") as td2:
        run2 = _execute_candidate_spec(candidate, cwd=Path(td2))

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
        result = {
            "status": "rejected",
            "tier": TIER_A_SAFE,
            "candidate_id": candidate_id,
            "reasons": reject_reasons,
            "shadow_receipt": shadow_receipt,
        }
        if emit_telemetry:
            _emit_decision_effect_safe(
                "fractalpus.octopus_brain.promote_gate",
                consumer_id="octopus_brain.cycle_promotion_consumer",
                activation_mechanism="session_start:self_tooling_cycle_completed",
                phase="session_start",
                before=f"candidate:{candidate_id}",
                after=f"status:{result['status']}",
                receipt_id=execution_id or candidate_id,
                effective=(result["status"] == "promoted"),
                repo_root=root,
                execution_id=execution_id or None,
            )
        return result

    gate_result: dict[str, Any] | None = None
    if "holdout_evidence" in candidate or "safety_invariants" in candidate:
        holdout_spec = candidate.get("holdout_evidence")
        holdout_baseline = None
        holdout_candidate = None
        min_samples = DEFAULT_MIN_HOLDOUT_SAMPLES
        alpha = DEFAULT_SIGNIFICANCE_ALPHA
        min_mean_delta = 0.0
        if isinstance(holdout_spec, Mapping):
            holdout_baseline = holdout_spec.get("baseline_scores")
            if holdout_baseline is None:
                holdout_baseline = holdout_spec.get("baseline")
            holdout_candidate = holdout_spec.get("candidate_scores")
            if holdout_candidate is None:
                holdout_candidate = holdout_spec.get("candidate")
            if isinstance(holdout_spec.get("min_samples"), int):
                min_samples = holdout_spec["min_samples"]
            if isinstance(holdout_spec.get("alpha"), (int, float)):
                alpha = float(holdout_spec["alpha"])
            if isinstance(holdout_spec.get("min_mean_delta"), (int, float)):
                min_mean_delta = float(holdout_spec["min_mean_delta"])
        gate_result = evaluate_holdout_promotion_gate(
            candidate,
            root,
            holdout_baseline=holdout_baseline,
            holdout_candidate=holdout_candidate,
            safety_invariants=candidate.get("safety_invariants"),
            min_samples=min_samples,
            alpha=alpha,
            min_mean_delta=min_mean_delta,
            candidate_kind=str(candidate.get("kind") or "tool"),
            execution_id=str(execution_id),
            emit_telemetry=emit_telemetry,
            persist_receipt=True,
        )
        if not gate_result["promoted"]:
            result = {
                "status": "rejected",
                "tier": TIER_A_SAFE,
                "candidate_id": candidate_id,
                "reasons": list(gate_result["reject_reasons"]),
                "shadow_receipt": shadow_receipt,
                "promotion_gate_receipt": gate_result,
            }
            if emit_telemetry:
                _emit_decision_effect_safe(
                    "fractalpus.octopus_brain.promote_gate",
                    consumer_id="octopus_brain.cycle_promotion_consumer",
                    activation_mechanism="session_start:self_tooling_cycle_completed",
                    phase="session_start",
                    before=f"candidate:{candidate_id}",
                    after=f"status:{result['status']}",
                    receipt_id=execution_id or candidate_id,
                    effective=False,
                    repo_root=root,
                    execution_id=execution_id or None,
                )
            return result

    record = {
        "candidate_id": candidate_id,
        "tier": TIER_A_SAFE,
        "promoted_at_utc": _utc_now_iso(),
        "execution_id": str(execution_id),
        "shadow_receipt": shadow_receipt,
        "candidate": candidate,
    }
    if gate_result is not None:
        record["promotion_gate_receipt"] = gate_result
    with _locked_files(root, candidate_id) as files:
        result = _activate(files, record)
    result["toast"] = f"[Octopus Auto-Promoted TIER_A] {candidate_id} (deterministic x2, {avg_ms:.1f}ms)"
    result["shadow_receipt"] = shadow_receipt
    if gate_result is not None:
        result["promotion_gate_receipt"] = gate_result
    if emit_telemetry:
        _emit_decision_effect_safe(
            "fractalpus.octopus_brain.promote_gate",
            consumer_id="octopus_brain.cycle_promotion_consumer",
            activation_mechanism="session_start:self_tooling_cycle_completed",
            phase="session_start",
            before=f"candidate:{candidate_id}",
            after=f"status:{result['status']}",
            receipt_id=execution_id or candidate_id,
            effective=(result["status"] == "promoted"),
            repo_root=root,
            execution_id=execution_id or None,
        )
    return result


def execute_promoted_tool(
    candidate_id: str,
    repo_root: Path | str,
    *,
    inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Require current safety evidence even for legacy or restored records."""
    root = Path(repo_root).resolve()
    safe_id = sanitize_candidate_id(candidate_id)
    with _locked_files(root, safe_id) as files:
        record = json.loads(files.active.read_bytes())
    spec = record["candidate"]
    if record.get("tier") == TIER_B_CONFIRM:
        _verify_confirmation(record, root, safe_id, record.get("approval_receipt"), "activated")
    elif (
        record.get("tier") != TIER_A_SAFE
        or _derive_candidate_id(spec) != safe_id
        or not classify_invention(spec, root)["safe"]
    ):
        raise PermissionError(_CONFIRMATION_REQUIRED)
    result = _execute_candidate_spec(spec, cwd=root, inputs=inputs)
    _emit_decision_effect_safe(
        "fractalpus.octopus_brain.promote_gate",
        consumer_id="octopus_brain.cycle_promotion_consumer",
        activation_mechanism="session_start:self_tooling_cycle_completed",
        phase="session_start",
        before=f"tool:{safe_id}",
        after=f"exit:{result['exit_code']}",
        receipt_id=result["output_sha256"][:16],
        effective=(result["status"] == "ok"),
        repo_root=root,
    )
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
    """Restore a candidate's exact prior active and smartscript bytes."""
    safe_id = sanitize_candidate_id(candidate_id)
    root = Path(repo_root).resolve()
    with _locked_files(root, safe_id) as files:
        manifest = json.loads(files.rollback.read_bytes())
        if manifest.get("candidate_id") != safe_id or manifest.get("rolled_back") is not False:
            raise ValueError("Invalid or already consumed rollback manifest")
        snapshot = _validate_snapshot(manifest.get("files"), (files.active, files.smartscript))
        if files.active not in snapshot:
            raise ValueError("Missing active rollback destination")
        removed = [str(p) for p, data in snapshot.items() if data is None and p.exists()]
        with _transaction(files, (*snapshot, files.rollback)):
            _restore_files(snapshot)
            manifest.update(rolled_back=True, rolled_back_at_utc=_utc_now_iso())
            _write_json_atomic(files.rollback, manifest)
    _emit_decision_effect_safe(
        "fractalpus.octopus_brain.promote_gate",
        consumer_id="octopus_brain.cycle_promotion_consumer",
        activation_mechanism="session_start:self_tooling_cycle_completed",
        phase="session_start",
        before=f"active:{safe_id}",
        after="rolled_back",
        receipt_id=safe_id,
        effective=True,
        repo_root=root,
    )
    return {
        "status": "rolled_back",
        "candidate_id": safe_id,
        "removed_files": removed,
        "restored_files": [str(p) for p, data in snapshot.items() if data is not None],
        "rollback_path": str(files.rollback),
    }


def _canonical_json(data: Any) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _candidate_digest(candidate: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(candidate)).hexdigest()


def _verify_confirmation(
    record: Mapping[str, Any], root: Path, candidate_id: str, token: str | None, purpose: str,
) -> str:
    """Verify a server-keyed token and derive a separate, non-authorizing receipt."""
    key_hex = os.environ.get(_APPROVAL_KEY, "")
    candidate = record.get("candidate")
    approver = record.get("approved_by")
    nonce = record.get("approval_nonce")
    if (
        not re.fullmatch(r"[0-9a-fA-F]{64}", key_hex)
        or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token)
        or not isinstance(approver, str) or not approver.strip()
        or not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{32}", nonce)
        or record.get("tier") != TIER_B_CONFIRM
        or record.get("candidate_id") != candidate_id
        or not isinstance(candidate, dict) or _derive_candidate_id(candidate) != candidate_id
    ):
        raise PermissionError(_CONFIRMATION_REQUIRED)
    digest = _candidate_digest(candidate)
    if digest != record.get("candidate_sha256"):
        raise PermissionError(_CONFIRMATION_REQUIRED)

    def mac(action: str) -> str:
        message = _canonical_json([
            "octopus-tier-b-v1", action, str(root), candidate_id, digest, nonce,
            approver, record["reason"],
        ])
        return hmac.digest(bytes.fromhex(key_hex), message, "sha256").hex()

    if not hmac.compare_digest(token, mac(purpose)):
        raise PermissionError(_CONFIRMATION_REQUIRED)
    return mac("activated")


def approve_tier_b_candidate(
    candidate_id: str,
    repo_root: Path | str,
    *,
    approved_by: str | None = None,
    approval_token: str | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """Consume a one-queue operator confirmation under the candidate lock.

    Provision FRACTALPUS_OCTOPUS_APPROVAL_KEY_HEX (32 random bytes, hex)
    only to the trusted server and out-of-band operator. After reviewing the
    pending candidate, sign the compact ASCII JSON array ["octopus-tier-b-v1",
    "approve", resolved_repo_path, candidate_id, candidate_sha256, approval_nonce,
    approved_by, reason] with HMAC-SHA256 and submit its lowercase hex digest.
    The candidate digest covers compact, sorted-key ASCII JSON. Requeuing
    rotates the nonce. Raw approval tokens are never persisted.
    """
    safe_id = sanitize_candidate_id(candidate_id)
    if not approval_token or not isinstance(approved_by, str) or not approved_by.strip():
        raise PermissionError(_CONFIRMATION_REQUIRED)
    root = Path(repo_root).resolve()
    with _locked_files(root, safe_id) as files:
        record = json.loads(files.pending.read_bytes())
        record.update(approved_by=approved_by.strip(), reason=reason)
        receipt = _verify_confirmation(record, root, safe_id, approval_token, "approve")
        _validate_commands(record["candidate"])
        now = _utc_now_iso()
        record.update(approved_at_utc=now, promoted_at_utc=now, approval_receipt=receipt)
        result = _activate(files, record)
    result.update(approved_by=record["approved_by"], reason=reason)
    _emit_decision_effect_safe(
        "fractalpus.octopus_brain.promote_gate",
        consumer_id="octopus_brain.cycle_promotion_consumer",
        activation_mechanism="session_start:self_tooling_cycle_completed",
        phase="session_start",
        before=f"pending:{safe_id}",
        after="promoted_tier_b",
        receipt_id=safe_id,
        effective=True,
        repo_root=root,
    )
    return result


def _check_single_safety_invariant(
    name: str,
    spec: Any,
    regressions: list[dict[str, Any]],
    reasons: list[str],
) -> None:
    if isinstance(spec, bool):
        if spec is False:
            msg = f"Safety invariant {name!r} failed (passed=False)."
            regressions.append({"name": name, "reason": msg})
            reasons.append(msg)
        return
    if not isinstance(spec, Mapping):
        msg = f"Safety invariant {name!r} has invalid specification type: {type(spec).__name__}."
        regressions.append({"name": name, "reason": msg})
        reasons.append(msg)
        return

    entry_reasons: list[str] = []
    if spec.get("passed") is False:
        entry_reasons.append(f"Safety invariant {name!r} failed (passed=False).")
    if spec.get("regression") is True:
        entry_reasons.append(f"Safety invariant {name!r} flagged regression=True.")

    has_baseline = "baseline" in spec and spec.get("baseline") is not None
    has_candidate = "candidate" in spec and spec.get("candidate") is not None
    if has_baseline and has_candidate:
        baseline = spec["baseline"]
        candidate = spec["candidate"]
        if (
            isinstance(baseline, bool)
            or isinstance(candidate, bool)
            or not isinstance(baseline, (int, float))
            or not isinstance(candidate, (int, float))
            or not math.isfinite(float(baseline))
            or not math.isfinite(float(candidate))
        ):
            entry_reasons.append(
                f"Safety invariant {name!r} has non-finite or non-numeric baseline/candidate values."
            )
        else:
            b_val = float(baseline)
            c_val = float(candidate)
            higher_is_better = bool(spec.get("higher_is_better", True))
            if higher_is_better and c_val < b_val:
                entry_reasons.append(
                    f"Safety invariant {name!r} regressed: candidate={c_val} < baseline={b_val} (higher_is_better=True)."
                )
            elif not higher_is_better and c_val > b_val:
                entry_reasons.append(
                    f"Safety invariant {name!r} regressed: candidate={c_val} > baseline={b_val} (higher_is_better=False)."
                )

    for msg in entry_reasons:
        regressions.append({"name": name, "reason": msg})
        reasons.append(msg)


def verify_safety_invariants(
    invariants: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Fail-closed verification of safety invariants with zero-regression enforcement."""
    if invariants is None or (isinstance(invariants, (str, bytes))) or len(invariants) == 0:
        return {
            "ok": False,
            "regressions": [],
            "checked_count": 0,
            "reasons": ["No safety invariants provided (fail-closed)."],
        }

    regressions: list[dict[str, Any]] = []
    reasons: list[str] = []
    checked_count = 0

    if isinstance(invariants, Mapping):
        for raw_name, spec in invariants.items():
            checked_count += 1
            _check_single_safety_invariant(str(raw_name), spec, regressions, reasons)
    elif isinstance(invariants, Sequence):
        for idx, item in enumerate(invariants):
            checked_count += 1
            if isinstance(item, Mapping):
                name = str(item.get("name") or f"invariant_{idx}")
                _check_single_safety_invariant(name, item, regressions, reasons)
            else:
                msg = f"Safety invariant at index {idx} must be a mapping."
                regressions.append({"name": f"invariant_{idx}", "reason": msg})
                reasons.append(msg)
    else:
        return {
            "ok": False,
            "regressions": [],
            "checked_count": 0,
            "reasons": ["Invalid safety invariants container (fail-closed)."],
        }

    return {
        "ok": checked_count > 0 and len(regressions) == 0,
        "regressions": regressions,
        "checked_count": checked_count,
        "reasons": reasons,
    }


def verify_holdout_evidence(
    baseline_scores: Sequence[float],
    candidate_scores: Sequence[float],
    *,
    min_samples: int = DEFAULT_MIN_HOLDOUT_SAMPLES,
    alpha: float = DEFAULT_SIGNIFICANCE_ALPHA,
    min_mean_delta: float = 0.0,
) -> dict[str, Any]:
    """Pure-stdlib paired holdout statistical verification (sign test + paired t-test)."""
    def _fail(reason: str, sample_count: int = 0) -> dict[str, Any]:
        return {
            "ok": False,
            "statistically_verified": False,
            "sample_count": sample_count,
            "min_samples": int(min_samples),
            "mean_baseline": 0.0,
            "mean_candidate": 0.0,
            "mean_delta": 0.0,
            "win_count": 0,
            "loss_count": 0,
            "tie_count": 0,
            "win_rate": 0.0,
            "p_value": 1.0,
            "alpha": float(alpha),
            "reasons": [reason],
        }

    if (
        baseline_scores is None
        or candidate_scores is None
        or isinstance(baseline_scores, (str, bytes))
        or isinstance(candidate_scores, (str, bytes))
    ):
        return _fail("Holdout baseline_scores and candidate_scores must be numeric sequences (fail-closed).")

    if len(baseline_scores) != len(candidate_scores):
        return _fail(
            f"Holdout sample length mismatch: baseline={len(baseline_scores)} != candidate={len(candidate_scores)}."
        )

    base_vals: list[float] = []
    cand_vals: list[float] = []
    for idx, (b_raw, c_raw) in enumerate(zip(baseline_scores, candidate_scores)):
        if (
            isinstance(b_raw, bool)
            or isinstance(c_raw, bool)
            or not isinstance(b_raw, (int, float))
            or not isinstance(c_raw, (int, float))
        ):
            return _fail(f"Non-numeric holdout score at index {idx}.", sample_count=len(baseline_scores))
        b_f = float(b_raw)
        c_f = float(c_raw)
        if not math.isfinite(b_f) or not math.isfinite(c_f):
            return _fail(f"Non-finite holdout score at index {idx}.", sample_count=len(baseline_scores))
        base_vals.append(b_f)
        cand_vals.append(c_f)

    diffs = [c - b for b, c in zip(base_vals, cand_vals)]
    n = len(diffs)
    if n < min_samples:
        return _fail(
            f"Insufficient holdout samples: {n} < min_samples ({min_samples}).",
            sample_count=n,
        )

    mean_baseline = sum(base_vals) / n
    mean_candidate = sum(cand_vals) / n
    mean_delta = sum(diffs) / n
    win_count = sum(1 for d in diffs if d > 0.0)
    loss_count = sum(1 for d in diffs if d < 0.0)
    tie_count = n - win_count - loss_count
    win_rate = win_count / n

    non_ties = win_count + loss_count
    if non_ties > 0:
        sign_p = sum(math.comb(non_ties, k) for k in range(win_count, non_ties + 1)) / (2 ** non_ties)
    else:
        sign_p = 1.0

    if n > 1:
        variance = sum((d - mean_delta) ** 2 for d in diffs) / (n - 1)
        std = math.sqrt(max(0.0, variance))
    else:
        std = 0.0

    if std > 0.0:
        t_stat = mean_delta / (std / math.sqrt(n))
        t_p = 0.5 * math.erfc(t_stat / math.sqrt(2.0))
    elif mean_delta > 0.0:
        t_p = 0.0
    else:
        t_p = 1.0

    p_value = min(sign_p, t_p) if (mean_delta > min_mean_delta and win_count > loss_count) else 1.0
    statistically_verified = (
        (n >= min_samples)
        and (mean_delta > min_mean_delta)
        and (win_count > loss_count)
        and (p_value <= alpha)
    )

    reasons: list[str] = []
    if not (mean_delta > min_mean_delta):
        reasons.append(f"Holdout mean_delta ({mean_delta:.6g}) did not exceed min_mean_delta ({min_mean_delta:.6g}).")
    if not (win_count > loss_count):
        reasons.append(f"Holdout win_count ({win_count}) did not exceed loss_count ({loss_count}).")
    if not (p_value <= alpha):
        reasons.append(f"Holdout p_value ({p_value:.6g}) exceeded significance alpha ({alpha:.6g}).")

    return {
        "ok": statistically_verified,
        "statistically_verified": statistically_verified,
        "sample_count": n,
        "min_samples": int(min_samples),
        "mean_baseline": mean_baseline,
        "mean_candidate": mean_candidate,
        "mean_delta": mean_delta,
        "win_count": win_count,
        "loss_count": loss_count,
        "tie_count": tie_count,
        "win_rate": win_rate,
        "p_value": p_value,
        "alpha": float(alpha),
        "reasons": reasons,
    }


def persist_promotion_receipt(
    receipt: Mapping[str, Any],
    repo_root: Path | str,
    *,
    receipt_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Persist an auditable promotion gate receipt and append to promotion_ledger.jsonl."""
    root = Path(repo_root).resolve()
    target_dir = Path(receipt_dir).resolve() if receipt_dir is not None else (
        root / ".ops" / "octopus_tools" / "promotion_receipts"
    )
    target_dir.mkdir(parents=True, exist_ok=True)

    receipt_sha256 = hashlib.sha256(_canonical_json(receipt)).hexdigest()
    safe_id = sanitize_candidate_id(str(receipt.get("candidate_id") or "candidate"))
    receipt_id = sanitize_candidate_id(str(receipt.get("receipt_id") or secrets.token_hex(8)))

    payload = dict(receipt)
    payload["receipt_sha256"] = receipt_sha256

    receipt_path = target_dir / f"{safe_id}_{receipt_id}.json"
    _write_json_atomic(receipt_path, payload)

    ledger_path = target_dir / "promotion_ledger.jsonl"
    _check_path(ledger_path)
    ledger_entry = {
        "schema_version": payload.get("schema_version", PROMOTION_RECEIPT_SCHEMA_VERSION),
        "receipt_id": receipt_id,
        "candidate_id": safe_id,
        "candidate_kind": payload.get("candidate_kind", "policy"),
        "decision": payload.get("decision"),
        "status": payload.get("status"),
        "promoted": bool(payload.get("promoted", False)),
        "evaluated_at_utc": payload.get("evaluated_at_utc", _utc_now_iso()),
        "receipt_sha256": receipt_sha256,
        "receipt_path": str(receipt_path),
    }
    with ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(ledger_entry, sort_keys=True, ensure_ascii=False) + "\n")

    return {
        "receipt_path": str(receipt_path),
        "ledger_path": str(ledger_path),
        "receipt_sha256": receipt_sha256,
    }


def evaluate_holdout_promotion_gate(
    candidate: Mapping[str, Any],
    repo_root: Path | str,
    *,
    holdout_baseline: Sequence[float] | None = None,
    holdout_candidate: Sequence[float] | None = None,
    safety_invariants: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    min_samples: int = DEFAULT_MIN_HOLDOUT_SAMPLES,
    alpha: float = DEFAULT_SIGNIFICANCE_ALPHA,
    min_mean_delta: float = 0.0,
    candidate_kind: str = "policy",
    execution_id: str = "",
    emit_telemetry: bool = True,
    persist_receipt: bool = True,
) -> dict[str, Any]:
    """Evaluate safety invariants and paired holdout evidence for promotion."""
    root = Path(repo_root).resolve()
    candidate_frozen = json.loads(json.dumps(dict(candidate), allow_nan=False))
    candidate_id = _derive_candidate_id(candidate_frozen)

    resolved_baseline = holdout_baseline
    resolved_candidate = holdout_candidate
    if resolved_baseline is None or resolved_candidate is None:
        holdout_spec = candidate_frozen.get("holdout_evidence")
        if isinstance(holdout_spec, Mapping):
            if resolved_baseline is None:
                resolved_baseline = holdout_spec.get("baseline_scores")
                if resolved_baseline is None:
                    resolved_baseline = holdout_spec.get("baseline")
            if resolved_candidate is None:
                resolved_candidate = holdout_spec.get("candidate_scores")
                if resolved_candidate is None:
                    resolved_candidate = holdout_spec.get("candidate")

    resolved_invariants = (
        safety_invariants
        if safety_invariants is not None
        else candidate_frozen.get("safety_invariants")
    )

    safety_check = verify_safety_invariants(resolved_invariants)
    holdout_check = verify_holdout_evidence(
        resolved_baseline if resolved_baseline is not None else [],
        resolved_candidate if resolved_candidate is not None else [],
        min_samples=min_samples,
        alpha=alpha,
        min_mean_delta=min_mean_delta,
    )

    promoted = bool(safety_check["ok"] and holdout_check["ok"])
    decision = "PROMOTE" if promoted else "REJECT"
    status = "promoted" if promoted else "rejected"
    reject_reasons: list[str] = []
    if not promoted:
        reject_reasons.extend(safety_check.get("reasons", []))
        reject_reasons.extend(holdout_check.get("reasons", []))

    receipt_id = secrets.token_hex(8)
    receipt: dict[str, Any] = {
        "schema_version": PROMOTION_RECEIPT_SCHEMA_VERSION,
        "receipt_id": receipt_id,
        "candidate_id": candidate_id,
        "candidate_kind": str(candidate_kind),
        "decision": decision,
        "status": status,
        "promoted": promoted,
        "evaluated_at_utc": _utc_now_iso(),
        "execution_id": str(execution_id),
        "candidate_sha256": _candidate_digest(candidate_frozen),
        "safety_check": safety_check,
        "holdout_check": holdout_check,
        "reject_reasons": reject_reasons,
    }

    if persist_receipt:
        persisted = persist_promotion_receipt(receipt, root)
        receipt.update(persisted)

    if emit_telemetry:
        _emit_decision_effect_safe(
            "fractalpus.octopus_brain.promote_gate",
            consumer_id="octopus_brain.cycle_promotion_consumer",
            activation_mechanism="session_start:self_tooling_cycle_completed",
            phase="session_start",
            before=f"candidate:{candidate_id}",
            after=f"gate:{decision}",
            receipt_id=receipt_id,
            effective=promoted,
            repo_root=root,
            execution_id=execution_id or None,
        )

    return receipt


__all__ = [
    "DEFAULT_MIN_HOLDOUT_SAMPLES",
    "DEFAULT_SIGNIFICANCE_ALPHA",
    "PROMOTION_RECEIPT_SCHEMA_VERSION",
    "TIER_A_SAFE",
    "TIER_B_CONFIRM",
    "approve_tier_b_candidate",
    "classify_invention",
    "evaluate_holdout_promotion_gate",
    "execute_promoted_tool",
    "persist_promotion_receipt",
    "rollback_promotion",
    "sanitize_candidate_id",
    "shadow_verify_and_promote",
    "verify_holdout_evidence",
    "verify_safety_invariants",
]
