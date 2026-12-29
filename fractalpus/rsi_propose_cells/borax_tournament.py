"""Borax hunt challenger tournament runner extracted from scripts/rsi_propose.py."""
from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.economics.swe_search import (
    SpeculativeBranch, SpeculativeRaceReport, SpeculativeTreeSearch, run_speculative_race,
)


def _retired_arena(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("fractalpus.arena / fractalpus.frontier was retired in v5.5.0 (see archive/frontier-2026-12-28).")


TrialRecord = dict[str, Any]
PatchCandidate = dict[str, Any]
TournamentSpec = dict[str, Any]
build_leaderboard = check_non_ceiling = compute_budget_parity_ratio = evaluate_specialization_arena = _retired_arena
build_tournament_cli_parser = tournament_cli_main = _retired_arena
compute_bradley_terry_scores = run_patch_tournament = verify_tournament_receipt = _retired_arena

from ._common import _facade_attr, _is_int, load_sibling_module

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SEVERITY_KEYS: tuple[str, ...] = ("P0", "P1", "P2", "P3")


def _split_cmd(cmd: str) -> list[str]:
    """Parse a command string into an argv list without invoking a shell."""
    text = str(cmd or "").strip()
    if not text:
        return []
    if os.name == "nt":
        tokens = shlex.split(text, posix=False)
        cleaned: list[str] = []
        for tok in tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        return cleaned
    return shlex.split(text, posix=True)


def _run_git(repo_dir: Path, args: list[str], *, timeout: float = 60.0) -> tuple[int, str, str]:
    """Execute a git command in repo_dir using argv-list invocation."""
    try:
        proc = subprocess.run(
            ["git", *args], cwd=str(repo_dir), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "git_timeout"
    except OSError as exc:
        return 127, "", str(exc)


def _resolve_repo_root(repo_root: str | Path | None = None) -> Path:
    """Resolve git repository root for worktrees and trusted script resolution."""
    if repo_root is not None and str(repo_root).strip():
        return Path(repo_root).resolve()
    run_git_fn = _facade_attr("_run_git", _run_git)
    rc, out, _ = run_git_fn(Path.cwd(), ["rev-parse", "--show-toplevel"], timeout=15.0)
    if rc == 0 and out.strip():
        return Path(out.strip()).resolve()
    return Path(__file__).resolve().parents[2]


def _default_worktree_root(repo_root: Path) -> Path:
    """Return sibling worktree root directory matching merge_train convention."""
    return repo_root.parent / f"{repo_root.name}-rsi-challenger-wt"


def _resolve_challenger_model(repo_root: Path) -> str:
    """Resolve peer_sniper model from config_loader with safe fallback."""
    fallback = "gpt-6.3-astra"
    try:
        config_loader = load_sibling_module("config_loader")

        resolved = config_loader.resolve_model("peer_sniper", cwd=repo_root)
        if isinstance(resolved, str) and resolved.strip():
            return resolved.strip()
    except Exception:
        pass
    return fallback


def _build_default_challenger_cmd(
    repo_root: Path,
    wt_path: Path,
    meta_path: Path,
    out_path: Path,
    timeout: float,
    prompt: str,
) -> list[str]:
    """Build default challenger argv resolving invoke_astra_portable.py from repo_root ONLY."""
    resolved_root = Path(repo_root).resolve()
    invoker = resolved_root / "scripts" / "invoke_astra_portable.py"
    outer_int = int(timeout)
    if timeout > 10:
        inner_timeout = max(1, outer_int - 5)
    else:
        inner_timeout = max(1, outer_int - 1) if outer_int > 1 else 1
    return [
        sys.executable, "-B", str(invoker), "--mode", "challenger", "--effort", "xhigh",
        "--no-worktree", "--policy-root", str(resolved_root), "--cwd", str(wt_path),
        "--meta-json", str(meta_path), "-o", str(out_path),
        "--timeout", str(inner_timeout), "--prompt", prompt,
    ]


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a spawned process and its children cross-OS."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=15.0,
                check=False,
            )
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def _run_argv(
    argv: list[str],
    *,
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str, str | None]:
    """Run an argv list with process-group isolation and hard timeout."""
    if not argv:
        return 127, "", "", "missing_executable: empty command"
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd), "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
        "text": True, "encoding": "utf-8", "errors": "replace", "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(argv, **popen_kwargs)
    except (FileNotFoundError, PermissionError, OSError) as exc:
        return 127, "", "", f"missing_executable: {exc}"
    try:
        out, err = proc.communicate(timeout=timeout)
        rc = int(proc.returncode if proc.returncode is not None else 1)
        return rc, out or "", err or "", None
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        out, err = "", ""
        try:
            out, err = proc.communicate(timeout=10.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=5.0)
            except Exception:
                pass
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
        return 124, out or "", err or "", "timeout"


def _count_diff_lines(wt_path: Path, base_sha: str | None = None) -> int:
    """Count modified lines in git diff <base_sha|HEAD> plus lines in untracked non-binary files."""
    run_git_fn = _facade_attr("_run_git", _run_git)
    diff_target = base_sha.strip() if isinstance(base_sha, str) and base_sha.strip() else "HEAD"
    total = 0
    rc_diff, diff_out, _ = run_git_fn(wt_path, ["diff", diff_target], timeout=60.0)
    if rc_diff == 0 and diff_out:
        for line in diff_out.splitlines():
            if (line.startswith("+") and not line.startswith("+++")) or (
                line.startswith("-") and not line.startswith("---")
            ):
                total += 1
    rc_untracked, untracked_out, _ = run_git_fn(
        wt_path, ["ls-files", "--others", "--exclude-standard"], timeout=60.0
    )
    if rc_untracked == 0 and untracked_out:
        for rel in untracked_out.splitlines():
            rel_clean = rel.strip()
            if not rel_clean:
                continue
            fpath = wt_path / rel_clean
            try:
                if not fpath.is_file():
                    continue
                raw = fpath.read_bytes()
                if b"\x00" in raw:
                    continue
                if raw:
                    total += len(raw.decode("utf-8", errors="replace").splitlines())
            except OSError:
                continue
    return total


def _capture_candidate_patch(wt_path: Path, base_sha: str | None = None) -> str:
    """Capture tracked git diff plus untracked non-binary files as unified new-file diffs."""
    run_git_fn = _facade_attr("_run_git", _run_git)
    diff_target = base_sha.strip() if isinstance(base_sha, str) and base_sha.strip() else "HEAD"
    chunks: list[str] = []
    rc_diff, diff_out, _ = run_git_fn(wt_path, ["diff", diff_target], timeout=60.0)
    if rc_diff == 0 and diff_out:
        chunks.append(diff_out if diff_out.endswith("\n") else diff_out + "\n")

    rc_untracked, untracked_out, _ = run_git_fn(
        wt_path, ["ls-files", "--others", "--exclude-standard"], timeout=60.0
    )
    if rc_untracked == 0 and untracked_out:
        for rel in sorted(r.strip() for r in untracked_out.splitlines() if r.strip()):
            rel_posix = rel.replace("\\", "/")
            fpath = wt_path / rel
            try:
                if not fpath.is_file():
                    continue
                raw = fpath.read_bytes()
                if b"\x00" in raw:
                    continue
                text = raw.decode("utf-8", errors="replace")
            except OSError:
                continue
            lines = text.splitlines()
            n_lines = len(lines)
            header = (
                f"diff --git a/{rel_posix} b/{rel_posix}\nnew file mode 100644\n"
                f"--- /dev/null\n+++ b/{rel_posix}\n"
            )
            hunk = f"@@ -0,0 +1,{n_lines} @@\n" + "\n".join(f"+{ln}" for ln in lines) + "\n" if n_lines > 0 else ""
            chunks.append(header + hunk)
    return "".join(chunks)


def _default_severity_counts() -> dict[str, int]:
    return {key: 0 for key in _SEVERITY_KEYS}


def _verify_challenger_receipt(
    challenger_exit: int,
    exec_error: str | None,
    meta_path: Path,
    stdout_text: str,
) -> tuple[dict[str, Any] | None, str | None, dict[str, int]]:
    """Fail-closed verification of challenger exit code, JSON receipt, and output_sha256."""
    sev = _default_severity_counts()
    if challenger_exit == 124:
        return None, "challenger_timeout", sev
    if challenger_exit != 0:
        return None, exec_error or f"challenger_exit_{challenger_exit}", sev

    raw_text = ""
    try:
        if meta_path.is_file():
            candidate_text = meta_path.read_text(encoding="utf-8", errors="replace")
            if candidate_text.strip():
                raw_text = candidate_text
    except OSError:
        raw_text = ""
    if not raw_text:
        raw_text = stdout_text or ""

    if not raw_text.strip():
        return None, "empty_challenger_output", sev

    try:
        receipt = json.loads(raw_text)
    except json.JSONDecodeError:
        return None, "invalid_challenger_json", sev
    if not isinstance(receipt, dict):
        return None, "invalid_challenger_json", sev

    raw_sev = receipt.get("severity_counts")
    if isinstance(raw_sev, dict):
        for key in _SEVERITY_KEYS:
            val = raw_sev.get(key)
            if _is_int(val) and val >= 0:
                sev[key] = int(val)

    if not receipt:
        return receipt, "empty_challenger_receipt", sev

    if "exit_code" not in receipt:
        return receipt, "missing_receipt_exit_code", sev

    if not (_is_int(receipt["exit_code"]) and receipt["exit_code"] == 0):
        return receipt, "receipt_nonzero_exit", sev

    status_val = receipt.get("status")
    if isinstance(status_val, str) and status_val.strip().lower() in {"error", "fail", "failed", "timeout"}:
        return receipt, "receipt_failure_status", sev

    verdict_val = receipt.get("verdict")
    if isinstance(verdict_val, str) and verdict_val.strip().lower() in {"fail", "error"}:
        return receipt, "receipt_failure_verdict", sev

    if receipt.get("ok") is False:
        return receipt, "receipt_ok_false", sev

    if receipt.get("error"):
        return receipt, "receipt_error_field", sev

    if "output_sha256" in receipt and receipt["output_sha256"] is not None:
        expected = receipt["output_sha256"]
        if not isinstance(expected, str) or not _HEX64_RE.match(expected):
            return receipt, "output_sha256_mismatch", sev
        payload: bytes | None = None
        out_path_val = receipt.get("output_path")
        if isinstance(out_path_val, str) and out_path_val.strip():
            out_file = Path(out_path_val)
            try:
                if out_file.is_file():
                    data = out_file.read_bytes()
                    if data:
                        payload = data
            except OSError:
                payload = None
        elif isinstance(receipt.get("output"), str):
            payload = receipt["output"].encode("utf-8")
        elif isinstance(receipt.get("content"), str):
            payload = receipt["content"].encode("utf-8")
        if payload is None:
            return receipt, "output_sha256_mismatch", sev
        actual = hashlib.sha256(payload).hexdigest().lower()
        if actual != expected.lower():
            return receipt, "output_sha256_mismatch", sev

    return receipt, None, sev


def _build_challenger_prompt(report: dict[str, Any], cand_id: str, base_sha: str) -> str:
    """Build a concise Borax hunt challenger prompt from top mined findings."""
    findings = list(report.get("findings") or [])[:5]
    lines = [
        f"Borax Hunt challenger candidate `{cand_id}` at base SHA `{base_sha}`.",
        "Hunt counterexamples/mutants and propose a minimal verified fix for top mined finding(s):",
    ]
    if not findings:
        lines.append("- (no mined findings provided)")
    else:
        for idx, item in enumerate(findings, start=1):
            lines.append(
                f"{idx}. [{item.get('severity', 'P1')}] {item.get('mast_code', '')} / "
                f"{item.get('category', '')} ({item.get('frequency', 1)}x): {item.get('title', '')}"
            )
    return "\n".join(lines)


def _execute_candidate(
    *,
    cand_id: str,
    repo_root: Path,
    wt_path: Path,
    base_sha: str,
    temp_dir: Path,
    oracle_cmd: str,
    challenger_cmd: str,
    timeout: float,
    prompt: str,
) -> dict[str, Any]:
    """Execute challenger and oracle inside a disposable candidate worktree."""
    t0 = time.monotonic()
    meta_path = temp_dir / "meta.json"
    out_path = temp_dir / "out.txt"
    prompt_path = temp_dir / "prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")

    if challenger_cmd.strip():
        c_argv = _split_cmd(challenger_cmd)
    else:
        build_cmd_fn = _facade_attr("_build_default_challenger_cmd", _build_default_challenger_cmd)
        c_argv = build_cmd_fn(repo_root, wt_path, meta_path, out_path, timeout, prompt)

    env = os.environ.copy()
    env.update({
        "RSI_CANDIDATE_ID": cand_id, "RSI_WORKTREE": str(wt_path), "RSI_BASE_SHA": base_sha,
        "RSI_META_JSON": str(meta_path), "RSI_OUTPUT_PATH": str(out_path), "RSI_PROMPT_FILE": str(prompt_path),
    })

    run_argv_fn = _facade_attr("_run_argv", _run_argv)
    verify_receipt_fn = _facade_attr("_verify_challenger_receipt", _verify_challenger_receipt)
    c_exit, c_out, _c_err, c_exec_err = run_argv_fn(c_argv, cwd=wt_path, timeout=timeout, env=env)
    _receipt, error, sev = verify_receipt_fn(c_exit, c_exec_err, meta_path, c_out)

    diff_lines = _count_diff_lines(wt_path, base_sha=base_sha)
    if error is None and diff_lines <= 0:
        error = "empty_diff"

    oracle_exit: int | None = None
    if error is None:
        if not oracle_cmd.strip():
            error = "missing_oracle_cmd"
        else:
            o_exit, _o_out, _o_err, _o_exec_err = run_argv_fn(_split_cmd(oracle_cmd), cwd=wt_path, timeout=timeout, env=env)
            oracle_exit = o_exit

    elapsed_s = round(max(0.0, time.monotonic() - t0), 3)
    eligible = (error is None) and (c_exit == 0) and (oracle_exit == 0) and (diff_lines > 0)
    return {
        "id": cand_id, "worktree": str(wt_path), "challenger_exit": c_exit,
        "oracle_exit": oracle_exit, "diff_lines": diff_lines, "elapsed_s": elapsed_s,
        "eligible": eligible, "severity_counts": sev, "error": error,
    }


def _cleanup_temp_dir(temp_dir: Path) -> None:
    """Remove known per-candidate temp files and directory without recursive tree deletion."""
    for name in ("meta.json", "out.txt", "prompt.txt"):
        try:
            (temp_dir / name).unlink(missing_ok=True)
        except OSError:
            pass
    try:
        if temp_dir.is_dir():
            for child in list(temp_dir.iterdir()):
                if child.is_file() or child.is_symlink():
                    try:
                        child.unlink(missing_ok=True)
                    except OSError:
                        pass
            temp_dir.rmdir()
    except OSError:
        pass


def _count_leaks(
    repo_root: Path,
    run_token: str,
    created_worktrees: list[Path],
    created_refs: list[str],
) -> tuple[int | None, int | None, list[str]]:
    """Count any leaked worktrees or temp refs belonging to this tournament run."""
    run_git_fn = _facade_attr("_run_git", _run_git)
    errors: list[str] = []
    tracked_norm = {str(p.resolve()).lower() for p in created_worktrees}
    leaked_worktrees: int | None = 0
    try:
        rc_wt, out_wt, _ = run_git_fn(repo_root, ["worktree", "list", "--porcelain"], timeout=30.0)
        if rc_wt != 0:
            errors.append(f"worktree_list_failed:rc={rc_wt}")
            leaked_worktrees = None
        elif out_wt:
            for line in out_wt.splitlines():
                if not line.startswith("worktree "):
                    continue
                wt_str = line[len("worktree "):].strip()
                wt_norm = str(Path(wt_str).resolve()).lower()
                if run_token.lower() in wt_norm or wt_norm in tracked_norm:
                    leaked_worktrees += 1
    except Exception as exc:
        errors.append(f"worktree_list_exception:{exc}")
        leaked_worktrees = None

    tracked_refs = set(created_refs)
    leaked_refs: int | None = 0
    try:
        rc_ref, out_ref, _ = run_git_fn(
            repo_root, ["for-each-ref", "--format=%(refname)"], timeout=30.0
        )
        if rc_ref != 0:
            errors.append(f"for_each_ref_failed:rc={rc_ref}")
            leaked_refs = None
        elif out_ref:
            for line in out_ref.splitlines():
                ref = line.strip()
                if not ref:
                    continue
                if ref in tracked_refs or run_token in ref:
                    leaked_refs += 1
    except Exception as exc:
        errors.append(f"for_each_ref_exception:{exc}")
        leaked_refs = None

    return leaked_worktrees, leaked_refs, errors


def _error_tournament_result(
    mode: str, model: str, k: int, oracle_cmd: str, error: str | None = None
) -> dict[str, Any]:
    """Build a fail-closed error payload for run_borax_tournament."""
    result: dict[str, Any] = {
        "enabled": True, "mode": mode, "model": model, "effort": "xhigh", "k": k,
        "base_sha": "", "oracle_cmd": oracle_cmd, "candidates": [], "winner_id": None,
        "verdict": "error", "cleanup_verified": True, "cleanup_errors": [],
        "leaked_worktrees": 0, "leaked_refs": 0, "winner_patch": None,
        "winner_patch_path": None, "winner_patch_sha256": None,
    }
    if error is not None:
        result["error"] = error
    return result


def run_borax_tournament(
    report: dict[str, Any],
    *,
    repo_root: str | Path | None = None,
    mode: str = "challenger",
    k: int = 2,
    oracle_cmd: str = "",
    challenger_cmd: str = "",
    worktree_root: str | Path = "",
    timeout: float = 300.0,
    _run_candidate_hook: Any = None,
) -> dict[str, Any]:
    """Run a disposable k-worktree Borax hunt challenger tournament with zero-leak cleanup."""
    resolve_repo_root_fn = _facade_attr("_resolve_repo_root", _resolve_repo_root)
    resolve_model_fn = _facade_attr("_resolve_challenger_model", _resolve_challenger_model)
    run_git_fn = _facade_attr("_run_git", _run_git)
    cleanup_temp_dir_fn = _facade_attr("_cleanup_temp_dir", _cleanup_temp_dir)
    count_leaks_fn = _facade_attr("_count_leaks", _count_leaks)
    capture_patch_fn = _facade_attr("_capture_candidate_patch", _capture_candidate_patch)

    resolved_root = resolve_repo_root_fn(repo_root)
    model = resolve_model_fn(resolved_root)

    if not oracle_cmd.strip():
        return _error_tournament_result(mode, model, k, oracle_cmd, error="missing_oracle_cmd")

    wt_root = (
        Path(worktree_root).resolve() if str(worktree_root or "").strip()
        else _default_worktree_root(resolved_root)
    )
    run_token = (
        f"{_dt.datetime.now(_dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_"
        f"{os.getpid()}_{secrets.token_hex(4)}"
    )

    rc_sha, sha_out, _ = run_git_fn(resolved_root, ["rev-parse", "HEAD"], timeout=15.0)
    base_sha = sha_out.strip() if rc_sha == 0 else ""
    if not base_sha:
        return _error_tournament_result(mode, model, k, oracle_cmd)

    created_worktrees: list[Path] = []
    created_refs: list[str] = []
    created_temp_dirs: list[Path] = []
    created_root = False
    candidates: list[dict[str, Any]] = []
    patches_by_id: dict[str, str] = {}
    cleaned_once = False

    def _cleanup() -> tuple[int | None, int | None, list[str]]:
        nonlocal cleaned_once
        cleaned_once = True
        cleanup_errors: list[str] = []
        rm_args = ["worktree", "remove", "--force"]
        for wt_path in list(created_worktrees):
            try:
                rc_rm, _, _ = run_git_fn(resolved_root, [*rm_args, str(wt_path)], timeout=60.0)
            except Exception as exc:
                rc_rm = -1
                cleanup_errors.append(f"worktree_remove_exception:{wt_path.name}:{exc}")
            if rc_rm != 0:
                try:
                    run_git_fn(resolved_root, ["worktree", "prune"], timeout=30.0)
                except Exception as exc:
                    cleanup_errors.append(f"worktree_prune_exception:{exc}")
                try:
                    rc_rm2, _, _ = run_git_fn(resolved_root, [*rm_args, str(wt_path)], timeout=60.0)
                except Exception as exc:
                    rc_rm2 = -1
                    cleanup_errors.append(f"worktree_remove_exception:{wt_path.name}:{exc}")
                if rc_rm2 != 0:
                    cleanup_errors.append(f"worktree_remove_failed:{wt_path.name}:rc={rc_rm2}")
        try:
            run_git_fn(resolved_root, ["worktree", "prune"], timeout=30.0)
        except Exception as exc:
            cleanup_errors.append(f"worktree_prune_exception:{exc}")
        for ref in list(created_refs):
            try:
                rc_ref, _, _ = run_git_fn(resolved_root, ["update-ref", "-d", ref], timeout=30.0)
                if rc_ref != 0:
                    cleanup_errors.append(f"ref_delete_failed:{ref}:rc={rc_ref}")
            except Exception as exc:
                cleanup_errors.append(f"ref_delete_exception:{ref}:{exc}")
        for td in list(created_temp_dirs):
            cleanup_temp_dir_fn(td)
        if created_root and wt_root.exists():
            try:
                wt_root.rmdir()
            except OSError:
                pass
        leaked_wt, leaked_rf, probe_errors = count_leaks_fn(
            resolved_root, run_token, created_worktrees, created_refs
        )
        cleanup_errors.extend(probe_errors)
        return leaked_wt, leaked_rf, cleanup_errors

    is_main = threading.current_thread() is threading.main_thread()
    prev_handlers: dict[int, Any] = {}

    def _on_signal(signum: int, _frame: Any) -> None:
        if not cleaned_once:
            _cleanup()
        if signum == getattr(signal, "SIGINT", -1):
            raise KeyboardInterrupt
        raise SystemExit(128 + signum)

    leaked_worktrees: int | None = 0
    leaked_refs: int | None = 0
    cleanup_errors: list[str] = []
    try:
        if is_main:
            for sig_name in ("SIGINT", "SIGTERM"):
                sig = getattr(signal, sig_name, None)
                if sig is None:
                    continue
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _on_signal)
                except (ValueError, OSError):
                    pass

        if not wt_root.exists():
            wt_root.mkdir(parents=True, exist_ok=True)
            created_root = True

        # Pre-create all candidate worktrees and register them before execution loop.
        cand_entries: list[tuple[str, Path, Path]] = []
        for idx in range(1, k + 1):
            cand_id = f"cand-{idx}"
            wt_path = wt_root / f"{run_token}_{cand_id}"
            temp_dir = Path(tempfile.mkdtemp(prefix=f"rsi_cand_{run_token}_{cand_id}_"))
            created_temp_dirs.append(temp_dir)
            rc_add, _, add_err = run_git_fn(
                resolved_root, ["worktree", "add", "--detach", str(wt_path), base_sha], timeout=60.0
            )
            if rc_add == 0 or wt_path.exists():
                created_worktrees.append(wt_path)
            if rc_add != 0:
                candidates.append({
                    "id": cand_id, "worktree": str(wt_path), "challenger_exit": 127,
                    "oracle_exit": None, "diff_lines": 0, "elapsed_s": 0.0, "eligible": False,
                    "severity_counts": _default_severity_counts(),
                    "error": f"worktree_add_failed: {add_err.strip()}",
                })
                continue
            cand_entries.append((cand_id, wt_path, temp_dir))

        runner = (
            _run_candidate_hook if _run_candidate_hook is not None
            else _facade_attr("_execute_candidate", _execute_candidate)
        )
        for cand_id, wt_path, temp_dir in cand_entries:
            prompt = _build_challenger_prompt(report, cand_id, base_sha)
            result = runner(
                cand_id=cand_id, repo_root=resolved_root, wt_path=wt_path, base_sha=base_sha,
                temp_dir=temp_dir, oracle_cmd=oracle_cmd, challenger_cmd=challenger_cmd,
                timeout=timeout, prompt=prompt,
            )
            candidates.append(result)
            if result.get("eligible") and wt_path.exists():
                patch_text = capture_patch_fn(wt_path, base_sha=base_sha)
                patches_by_id[cand_id] = patch_text
    finally:
        leaked_worktrees, leaked_refs, cleanup_errors = _cleanup()
        if is_main:
            for sig, handler in prev_handlers.items():
                try:
                    signal.signal(sig, handler)
                except (ValueError, OSError):
                    pass

    eligible = [
        c for c in candidates
        if c.get("eligible") and c.get("error") is None and c.get("challenger_exit") == 0
        and c.get("oracle_exit") == 0 and (c.get("diff_lines") or 0) > 0
    ]
    eligible.sort(key=lambda c: (c["diff_lines"], c["elapsed_s"], c["id"]))

    has_infra_or_receipt_error = any(
        (c.get("error") is not None and c.get("error") != "empty_diff")
        or c.get("oracle_exit") in (124, 127)
        for c in candidates
    )

    if has_infra_or_receipt_error:
        winner_id, verdict = None, "error"
    elif eligible:
        winner_id, verdict = eligible[0]["id"], "winner"
    else:
        winner_id, verdict = None, "no_winner"

    cleanup_verified = (
        len(cleanup_errors) == 0 and _is_int(leaked_worktrees) and leaked_worktrees == 0
        and _is_int(leaked_refs) and leaked_refs == 0
    )
    if not cleanup_verified:
        verdict, winner_id = "error", None

    winner_patch = winner_patch_path = winner_patch_sha256 = None
    if verdict == "winner" and winner_id is not None and cleanup_verified:
        captured = patches_by_id.get(winner_id)
        if captured is not None:
            winner_patch = captured
            patch_dir = Path(tempfile.mkdtemp(prefix=f"rsi_winner_{run_token}_"))
            patch_file = patch_dir / f"{winner_id}.diff"
            patch_file.write_text(winner_patch, encoding="utf-8", newline="\n")
            winner_patch_path = str(patch_file)
            winner_patch_sha256 = hashlib.sha256(winner_patch.encode("utf-8")).hexdigest()

    return {
        "enabled": True, "mode": mode, "model": model, "effort": "xhigh", "k": k,
        "base_sha": base_sha, "oracle_cmd": oracle_cmd, "candidates": candidates,
        "winner_id": winner_id, "verdict": verdict, "cleanup_verified": cleanup_verified,
        "cleanup_errors": cleanup_errors, "leaked_worktrees": leaked_worktrees,
        "leaked_refs": leaked_refs, "winner_patch": winner_patch,
        "winner_patch_path": winner_patch_path, "winner_patch_sha256": winner_patch_sha256,
    }


def plan_economic_tournament_race(
    *, task_id: str, branches: Sequence[SpeculativeBranch | Mapping[str, Any]],
    uncertainty: Any = None, outcomes: Sequence[Any] = (), plan_text: str = "",
    review_text: str = "", persona: str | None = None, high_uncertainty_threshold: float = 0.35,
    step_evaluator: Any = None, vote_provider: Any = None, calibrator: Any = None,
    use_jev: bool = False, max_depth: int = 6, min_steps_before_prune: int = 2,
    target_budget_per_step: float = 0.015, uct_c: float = 0.35,
    prune_quality_margin: float = 0.08, budget_prune_lambda_threshold: float = 0.30,
    max_branch_factor: int = 3, receipt_kind: str = "deterministic_offline_parity",
    use_tree_search_engine: bool = False,
) -> SpeculativeRaceReport:
    """Plan and execute a speculative economic race across candidate tournament branches."""
    coerced = [SpeculativeBranch(**dict(e)) if isinstance(e, Mapping) else e for e in branches]
    search_kw: dict[str, Any] = {
        "max_depth": max_depth, "min_steps_before_prune": min_steps_before_prune,
        "target_budget_per_step": target_budget_per_step, "uct_c": uct_c,
        "prune_quality_margin": prune_quality_margin,
        "budget_prune_lambda_threshold": budget_prune_lambda_threshold,
        "max_branch_factor": max_branch_factor, "receipt_kind": receipt_kind,
    }
    race_kw: dict[str, Any] = {
        "task_id": task_id, "candidate_branches": coerced, "uncertainty": uncertainty,
        "outcomes": outcomes, "plan_text": plan_text, "review_text": review_text,
        "persona": persona, "high_uncertainty_threshold": high_uncertainty_threshold,
        "step_evaluator": step_evaluator, "vote_provider": vote_provider,
        "calibrator": calibrator, "use_jev": use_jev,
    }
    report = (
        SpeculativeTreeSearch(**search_kw).run_race(**race_kw)
        if use_tree_search_engine
        else run_speculative_race(**race_kw, **search_kw)
    )
    if not isinstance(report, SpeculativeRaceReport):
        raise TypeError(f"Expected SpeculativeRaceReport, got {type(report).__name__}")
    return report


def score_speciated_challengers(
    suite_id: str, pack: dict[str, Any], trials: Sequence[TrialRecord | Mapping[str, Any]],
    verifier_votes: Sequence[Any] | None, *, honesty_tag: str = "unit_verified",
    existing_suites: Sequence[dict[str, Any]] = (), budget_tolerance: float = 0.05,
    min_trials: int = 5, require_all_mandatory_arms: bool = True,
    allow_budget_skew: bool = False, z: float = 1.96, oracle_isolated: bool = False,
    verifier_votes_external: bool = False,
) -> dict[str, Any]:
    """Evaluate speciated challenger trials via the Pillar 3 specialization arena."""
    coerced = [TrialRecord(**dict(t)) if isinstance(t, Mapping) else t for t in trials]
    receipt = evaluate_specialization_arena(
        suite_id, pack, coerced, verifier_votes, honesty_tag=honesty_tag,
        oracle_isolated=oracle_isolated, budget_tolerance=budget_tolerance,
        min_trials=min_trials, require_all_mandatory_arms=require_all_mandatory_arms,
        allow_budget_skew=allow_budget_skew, z=z, verifier_votes_external=verifier_votes_external,
    )
    parity = compute_budget_parity_ratio(
        int(receipt["specialist_total_tokens"]), int(receipt["generalist_total_tokens"])
    )
    non_ceiling_ok, ceiling_status, retirement = check_non_ceiling(
        suite_id, receipt["arms"], min_trials=min_trials, z=z
    )
    leaderboard = build_leaderboard([*(dict(s) for s in existing_suites), receipt])
    return {
        "receipt": receipt, "budget_parity_ratio": parity, "non_ceiling_ok": non_ceiling_ok,
        "suite_status": ceiling_status, "leaderboard": leaderboard,
        "retirement_receipt": dataclasses.asdict(retirement) if retirement is not None else None,
    }


def adjudicate_borax_patch_tournament(
    *, tournament_id: str, source_dir: str | Path,
    candidates: Sequence[PatchCandidate | Mapping[str, Any]], test_command: Sequence[str],
    benchmark_command: Sequence[str] = (), benchmark_trials: int = 5,
    significance_margin_pct: float = 5.0, timeout_seconds: float = 60.0,
    baseline_candidate_id: str = "", negative_ledger_dir: str | Path = "",
    prev_receipt: Any = None,
) -> dict[str, Any]:
    """Execute, verify, and Bradley-Terry score a sandboxed Borax patch tournament."""
    coerced = tuple(PatchCandidate(**dict(c)) if isinstance(c, Mapping) else c for c in candidates)
    ledger_dir = "" if negative_ledger_dir == "" else str(negative_ledger_dir)
    spec = TournamentSpec(
        tournament_id=tournament_id, source_dir=str(source_dir), candidates=coerced,
        test_command=tuple(str(x) for x in test_command),
        benchmark_command=tuple(str(x) for x in benchmark_command),
        benchmark_trials=benchmark_trials, significance_margin_pct=significance_margin_pct,
        timeout_seconds=timeout_seconds, baseline_candidate_id=baseline_candidate_id,
        negative_ledger_dir=ledger_dir,
    )
    receipt = run_patch_tournament(spec, prev_receipt=prev_receipt)
    verified, errors = verify_tournament_receipt(receipt, prev_receipt=prev_receipt)
    score_map = {"win": 1.0, "loss": 0.0, "tie": 0.5}
    pairwise_wins = {
        (id_a, id_b): score_map[outcome]
        for id_a, row in receipt.pairwise_matrix.items()
        for id_b, outcome in row.items()
        if id_a != id_b and outcome in score_map
    }
    bt_scores = compute_bradley_terry_scores(
        [ev.candidate_id for ev in receipt.evaluations], pairwise_wins
    )
    return {
        "receipt": receipt.to_dict(), "verified": verified, "verification_errors": errors,
        "winner_id": receipt.winner_id if verified else None,
        "all_failed": receipt.all_failed or not verified, "bradley_terry_scores": bt_scores,
    }


def dispatch_tournament_cli(argv: Sequence[str] | None = None) -> int:
    """Dispatch CLI arguments to the frontier tournament CLI parser/entrypoint."""
    parser = build_tournament_cli_parser()
    args_list = list(sys.argv[1:]) if argv is None else [str(tok) for tok in argv]
    if not args_list:
        parser.print_usage(sys.stderr)
        return 2
    return int(tournament_cli_main(args_list))


__all__ = [
    "_HEX64_RE", "_SEVERITY_KEYS", "_build_challenger_prompt",
    "_build_default_challenger_cmd", "_capture_candidate_patch",
    "_cleanup_temp_dir", "_count_diff_lines", "_count_leaks",
    "_default_severity_counts", "_default_worktree_root", "_execute_candidate",
    "_kill_process_tree", "_resolve_challenger_model", "_resolve_repo_root",
    "_run_argv", "_run_git", "_split_cmd", "_verify_challenger_receipt",
    "adjudicate_borax_patch_tournament", "dispatch_tournament_cli",
    "plan_economic_tournament_race", "run_borax_tournament",
    "score_speciated_challengers",
]
