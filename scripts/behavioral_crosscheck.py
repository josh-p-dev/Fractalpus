#!/usr/bin/env python3
"""4-variant behavioral crosscheck runner. Python 3.10+, standard library only.

Materializes Base, Base+A, Base+B, and Base+A+B in isolated detached git
worktrees, runs each contract probe with a credential-scrubbed environment,
and emits a structured JSON verdict separating merge conflicts, environment
errors, already-broken branches, and reproducible interaction-only failures.
"""

from __future__ import annotations

import argparse
import datetime as dt
import inspect
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        import importlib.util as _importlib_util

        loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        spec = _importlib_util.spec_from_file_location("_sibling_loader", str(loader_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        module = _importlib_util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return module


try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _load_sibling_loader().try_load_sibling_module(
            "summary_emitter",
            base_dir=Path(__file__).resolve().parent,
        )
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: Any, stream: Any = None) -> None:
                (stream or sys.stdout).write(json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n")

SCHEMA_VERSION = "1.0"
CrosscheckVerdict = Literal[
    "interaction_found",
    "no_interaction_in_probes",
    "inconclusive_merge_conflict",
    "inconclusive_env_error",
    "branch_already_broken",
]
MergeOrder = Literal["a_then_b", "b_then_a"]
RankingSource = Literal["fixture", "jev_live", "jev_file"]

_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_ENV_ALLOWLIST = ("PATH", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP", "TMPDIR")
_GIT_ID_ARGS = (
    "-c",
    "user.name=fractalpus-crosscheck",
    "-c",
    "user.email=crosscheck@local.invalid",
)
_VARIANTS = ("base", "a", "b", "ab")
_EXIT_ENV_OR_TOOL = frozenset({2, 124, 126, 127})  # usage/arg, timeout, not executable, not found


def _is_timeout_run(raw_run: dict[str, Any]) -> bool:
    return bool(raw_run.get("timed_out")) or raw_run.get("rc") == 124


def _is_env_or_tool_error(raw_run: dict[str, Any]) -> bool:
    return _is_timeout_run(raw_run) or raw_run.get("rc") in _EXIT_ENV_OR_TOOL


@dataclass(frozen=True)
class ProbeSpec:
    probe_id: str
    contract: str
    cmd: str
    timeout_s: int = 120
    required: bool = True


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        out[key] = value
    return out


def _reject_constant(token: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _parse_score_value(label: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Score for {label!r} must be a finite number in [0, 1]")
    fval = float(value)
    if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
        raise ValueError(f"Score for {label!r} must be finite and in [0, 1]")
    return fval


def _parse_jev_scores(raw: str | dict[str, Any], probe_ids: Sequence[str]) -> dict[str, float]:
    if isinstance(raw, str):
        data = json.loads(
            raw,
            object_pairs_hook=_unique_keys,
            parse_constant=_reject_constant,
        )
    elif isinstance(raw, dict):
        data = raw
    else:
        raise ValueError("Jev response must be a JSON string or dict")

    if not isinstance(data, dict):
        raise ValueError("Jev scores JSON must be an object")

    answers = data.get("answers")
    raw_scores = data.get("scores")
    source: dict[str, Any]
    if isinstance(answers, dict):
        source = answers
    elif isinstance(raw_scores, dict):
        source = raw_scores
    else:
        source = data

    allowed = set(probe_ids)
    scores: dict[str, float] = {}
    for pid, item in source.items():
        if pid not in allowed:
            continue
        if isinstance(item, dict):
            if item.get("type", "noul") != "noul":
                raise ValueError(f"{pid!r} has the wrong answer type")
            if "noul" not in item:
                raise ValueError(f"{pid!r} missing 'noul' score")
            scores[pid] = _parse_score_value(pid, item["noul"])
        else:
            scores[pid] = _parse_score_value(pid, item)
    return scores


_CALLER_SCOPE = "merge_train.crosscheck"
try:
    from fractalpus.budget.ledger import TYPESAFE_STD_2027_INPUT_USD_PER_1M
except ImportError:
    _ledger_mod = sys.modules.get("fractalpus.budget.ledger")
    if _ledger_mod is None or not hasattr(_ledger_mod, "TYPESAFE_STD_2027_INPUT_USD_PER_1M"):
        import importlib.util as _importlib_util

        _ledger_path = Path(__file__).resolve().parent.parent / "fractalpus" / "budget" / "ledger.py"
        _ledger_spec = _importlib_util.spec_from_file_location("fractalpus.budget.ledger", _ledger_path)
        if _ledger_spec is None or _ledger_spec.loader is None:
            raise ImportError(f"Unable to load fractalpus.budget.ledger from {_ledger_path}")
        _prev_ledger_mod = sys.modules.get("fractalpus.budget.ledger")
        _ledger_mod = _importlib_util.module_from_spec(_ledger_spec)
        sys.modules["fractalpus.budget.ledger"] = _ledger_mod
        try:
            _ledger_spec.loader.exec_module(_ledger_mod)
        except Exception:
            if _prev_ledger_mod is None:
                sys.modules.pop("fractalpus.budget.ledger", None)
            else:
                sys.modules["fractalpus.budget.ledger"] = _prev_ledger_mod
            raise
    TYPESAFE_STD_2027_INPUT_USD_PER_1M = _ledger_mod.TYPESAFE_STD_2027_INPUT_USD_PER_1M

_DEFAULT_INPUT_USD_PER_MTOK = TYPESAFE_STD_2027_INPUT_USD_PER_1M


def _load_jev_adapter() -> Any | None:
    """Load `jev_adapter` cleanly whether imported as `behavioral_crosscheck` or `scripts.behavioral_crosscheck`."""
    try:
        from scripts import jev_adapter  # type: ignore[import-not-found]
        return jev_adapter
    except ImportError:
        pass
    try:
        import jev_adapter  # type: ignore[import-not-found,no-redef]
        return jev_adapter
    except ImportError:
        pass
    return _load_sibling_loader().try_load_sibling_module(
        "jev_adapter",
        base_dir=Path(__file__).resolve().parent,
    )


def _is_jev_configured(jev_adapter_mod: Any, repo_root: Path | None = None) -> bool:
    """Check whether Jev is configured, resolving repo-local config relative to `repo_root` when available."""
    is_cfg = getattr(jev_adapter_mod, "is_configured", None)
    if callable(is_cfg):
        try:
            sig = inspect.signature(is_cfg)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if repo_root is not None and (has_var_kw or "local_config_path" in params):
                local_cfg = Path(repo_root) / ".ops" / "fractalpus.local.json"
                return bool(is_cfg(local_config_path=local_cfg))
        except (TypeError, ValueError):
            pass
        if is_cfg():
            return True
    if repo_root is not None:
        local_cfg = Path(repo_root) / ".ops" / "fractalpus.local.json"
        resolve_fn = getattr(jev_adapter_mod, "resolve_api_key", None)
        if local_cfg.is_file() and callable(resolve_fn):
            try:
                key, _source = resolve_fn(local_config_path=local_cfg)
                return key is not None
            except (TypeError, ValueError, OSError):
                return False
    return False


def _build_jev_transport(
    jev_adapter_mod: Any,
    *,
    base_sha: str,
    a_sha: str,
    b_sha: str,
    merge_order: MergeOrder,
    timeout_s: float = 5.0,
) -> Callable[[Sequence[ProbeSpec]], Any]:
    def _transport(probes: Sequence[ProbeSpec]) -> Any:
        state = {
            "base_sha": base_sha,
            "a_sha": a_sha,
            "b_sha": b_sha,
            "merge_order": merge_order,
            "probes": [
                {"probe_id": p.probe_id, "contract": p.contract, "required": p.required}
                for p in probes
            ],
        }
        questions = [
            {
                "id": p.probe_id,
                "type": "noul",
                "instructions": (
                    f"Rate likelihood (0..1) that probe {p.probe_id!r} ({p.contract}) "
                    "detects a behavioral interaction between branch A and branch B."
                ),
            }
            for p in probes
        ]
        call_kwargs: dict[str, Any] = {"timeout_s": timeout_s}
        try:
            sig = inspect.signature(jev_adapter_mod.ask_pack)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if has_var_kw or "caller_scope" in params:
                call_kwargs["caller_scope"] = _CALLER_SCOPE
        except (TypeError, ValueError):
            call_kwargs["caller_scope"] = _CALLER_SCOPE
        return jev_adapter_mod.ask_pack(state, questions, **call_kwargs)

    return _transport


def _extract_estimated_cost_usd(raw_decision: Any) -> float | None:
    answer = getattr(raw_decision, "answer", None)
    usage: dict[str, Any] | None = None
    if isinstance(answer, dict):
        raw_usage = answer.get("usage")
        if isinstance(raw_usage, dict):
            usage = raw_usage
            for key in ("estimated_usd_cost", "usd_cost", "cost_usd"):
                val = usage.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                    return float(val)
    input_tokens = getattr(raw_decision, "input_tokens", None)
    if input_tokens is None and usage is not None:
        for key in ("input_tokens", "prompt_tokens"):
            candidate = usage.get(key)
            if candidate is not None:
                input_tokens = candidate
                break
    if (
        isinstance(input_tokens, (int, float))
        and not isinstance(input_tokens, bool)
        and math.isfinite(input_tokens)
        and input_tokens >= 0
    ):
        return round((float(input_tokens) / 1_000_000.0) * _DEFAULT_INPUT_USD_PER_MTOK, 8)
    return None


def _append_routing_ledger(ledger_path: Path, entry: dict[str, Any]) -> None:
    try:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, allow_nan=False) + "\n")
    except OSError:
        return


def _order_probes(
    probes: Sequence[ProbeSpec],
    *,
    jev_rank: bool = False,
    jev_answers_path: Path | None = None,
    transport: Callable[..., Any] | None = None,
    fallback_reason_hint: str | None = None,
) -> tuple[
    list[ProbeSpec],
    dict[str, float | None],
    RankingSource,
    str | None,
    dict[str, Any],
]:
    probe_ids = [p.probe_id for p in probes]
    meta: dict[str, Any] = {
        "latency_ms": None,
        "input_tokens": None,
        "estimated_usd_cost": None,
        "model": None,
    }
    if jev_answers_path is not None:
        raw = Path(jev_answers_path).read_text(encoding="utf-8-sig")
        parsed = _parse_jev_scores(raw, probe_ids)
        mode: RankingSource = "jev_file"
        fallback_reason: str | None = None
    elif jev_rank and len(probes) <= 1:
        reason = fallback_reason_hint or ("single_probe_skipped" if len(probes) == 1 else "no_probes")
        return list(probes), {pid: None for pid in probe_ids}, "fixture", reason, meta
    elif jev_rank and transport is not None:
        t0 = time.monotonic()
        try:
            raw_res = transport(probes)
        except Exception as exc:  # noqa: BLE001
            meta["latency_ms"] = int((time.monotonic() - t0) * 1000)
            return (
                list(probes),
                {pid: None for pid in probe_ids},
                "fixture",
                f"transport_error: {type(exc).__name__}: {str(exc)[:160]}",
                meta,
            )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if hasattr(raw_res, "status") and hasattr(raw_res, "answer"):
            meta["latency_ms"] = getattr(raw_res, "latency_ms", elapsed_ms)
            meta["input_tokens"] = getattr(raw_res, "input_tokens", None)
            meta["estimated_usd_cost"] = _extract_estimated_cost_usd(raw_res)
            meta["model"] = (
                getattr(raw_res, "answered_model", None)
                or getattr(raw_res, "requested_model", None)
            )
            if raw_res.status != "ok" or raw_res.answer is None:
                reason = (
                    getattr(raw_res, "fallback_reason", None)
                    or f"transport_status_{raw_res.status}"
                )
                return (
                    list(probes),
                    {pid: None for pid in probe_ids},
                    "fixture",
                    str(reason),
                    meta,
                )
            try:
                parsed = _parse_jev_scores(raw_res.answer, probe_ids)
            except ValueError as exc:
                return (
                    list(probes),
                    {pid: None for pid in probe_ids},
                    "fixture",
                    f"transport_error: {exc}",
                    meta,
                )
        else:
            meta["latency_ms"] = elapsed_ms
            try:
                parsed = _parse_jev_scores(raw_res, probe_ids)
            except ValueError as exc:
                return (
                    list(probes),
                    {pid: None for pid in probe_ids},
                    "fixture",
                    f"transport_error: {exc}",
                    meta,
                )
        if not parsed:
            return (
                list(probes),
                {pid: None for pid in probe_ids},
                "fixture",
                "empty_live_scores",
                meta,
            )
        mode = "jev_live"
        fallback_reason = None
    else:
        reason = fallback_reason_hint or ("transport_unavailable" if jev_rank else None)
        return list(probes), {pid: None for pid in probe_ids}, "fixture", reason, meta

    score_map: dict[str, float | None] = {pid: parsed.get(pid) for pid in probe_ids}
    ordered = [
        p
        for _, p in sorted(
            enumerate(probes),
            key=lambda item: (
                score_map[item[1].probe_id] is None,
                -(score_map[item[1].probe_id] or 0.0),
                item[0],
            ),
        )
    ]
    return ordered, score_map, mode, fallback_reason, meta


def _resolve_commit_sha(repo_root: Path, ref: str) -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not _SHA40_RE.fullmatch(sha):
        raise ValueError(f"Unresolvable commit ref {ref!r}: {proc.stderr.strip()}")
    return sha


def _build_scrubbed_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _ENV_ALLOWLIST:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "NUL" if os.name == "nt" else "/dev/null"
    return env


def _terminate_process_tree(pid: int) -> None:
    if pid <= 0:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True,
                check=False,
            )
        else:
            os.killpg(pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        return


def _run_probe_cmd(
    cmd: str,
    cwd: Path,
    timeout_s: int,
    env: dict[str, str],
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "cwd": cwd,
        "env": env,
        "shell": True,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except (FileNotFoundError, OSError) as exc:
        return {"rc": 127, "pass": False, "stderr": str(exc)[:400], "timed_out": False}
    try:
        _, stderr = proc.communicate(timeout=timeout_s)
        rc = int(proc.returncode)
        return {
            "rc": rc,
            "pass": rc == 0,
            "stderr": (stderr or "")[:400],
            "timed_out": False,
        }
    except subprocess.TimeoutExpired:
        _terminate_process_tree(proc.pid)
        proc.communicate()
        return {"rc": 124, "pass": False, "stderr": "timed out", "timed_out": True}


def _materialize_variants(
    repo_root: Path,
    base_sha: str,
    a_sha: str,
    b_sha: str,
    *,
    merge_order: MergeOrder = "a_then_b",
    worktree_root: Path | None = None,
) -> tuple[Path, bool, dict[str, dict[str, Any]]]:
    if merge_order not in ("a_then_b", "b_then_a"):
        raise ValueError(f"Unsupported merge_order: {merge_order!r}")
    created_root = worktree_root is None
    root = (
        Path(tempfile.mkdtemp(prefix="fp-xcheck-"))
        if worktree_root is None
        else Path(worktree_root)
    )
    root.mkdir(parents=True, exist_ok=True)
    ab_order = (a_sha, b_sha) if merge_order == "a_then_b" else (b_sha, a_sha)
    specs: dict[str, tuple[str, tuple[str, ...]]] = {
        "base": (base_sha, ()),
        "a": (base_sha, (a_sha,)),
        "b": (base_sha, (b_sha,)),
        "ab": (base_sha, ab_order),
    }
    variants: dict[str, dict[str, Any]] = {}
    for name, (start_sha, merges) in specs.items():
        wt_path = root / name
        add = subprocess.run(
            ["git", "worktree", "add", "--detach", str(wt_path), start_sha],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if add.returncode != 0:
            variants[name] = {
                "path": wt_path,
                "tree": None,
                "conflict": False,
                "error": (add.stderr or add.stdout).strip(),
                "created": False,
            }
            continue

        conflict = False
        error = ""
        for sha in merges:
            merged = subprocess.run(
                ["git", *_GIT_ID_ARGS, "merge", "--no-edit", sha],
                cwd=wt_path,
                capture_output=True,
                text=True,
                check=False,
            )
            if merged.returncode != 0:
                conflict = True
                error = (merged.stderr or merged.stdout).strip()
                subprocess.run(
                    ["git", "merge", "--abort"],
                    cwd=wt_path,
                    capture_output=True,
                    check=False,
                )
                break

        tree: str | None = None
        if not conflict:
            tree_proc = subprocess.run(
                ["git", "rev-parse", "HEAD^{tree}"],
                cwd=wt_path,
                capture_output=True,
                text=True,
                check=False,
            )
            if tree_proc.returncode == 0:
                tree = tree_proc.stdout.strip()
        variants[name] = {
            "path": wt_path,
            "tree": tree,
            "conflict": conflict,
            "error": error,
            "created": True,
        }
    return root, created_root, variants


def _cleanup_worktrees(
    repo_root: Path,
    worktree_paths: list[Path],
    root_dir: Path | None,
    created_root: bool,
    temp_refs: list[str] | None = None,
) -> None:
    for wt in worktree_paths:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt)],
            cwd=repo_root,
            capture_output=True,
            check=False,
        )
    subprocess.run(
        ["git", "worktree", "prune"],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )
    for ref in temp_refs or []:
        subprocess.run(
            ["git", "update-ref", "-d", ref],
            cwd=repo_root,
            capture_output=True,
            check=False,
        )
    if created_root and root_dir is not None and root_dir.exists():
        try:
            root_dir.rmdir()
        except OSError:
            return


def _count_leaks(
    repo_root: Path,
    worktree_paths: list[Path],
    temp_refs: list[str] | None = None,
) -> tuple[int, int]:
    wt_leaks = 0
    registered: set[str] = set()
    wt_list = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if wt_list.returncode == 0:
        for line in wt_list.stdout.splitlines():
            if line.startswith("worktree "):
                registered.add(os.path.normcase(line.removeprefix("worktree ").strip()))
    for wt in worktree_paths:
        if wt.exists() or os.path.normcase(str(wt)) in registered:
            wt_leaks += 1

    ref_leaks = 0
    for ref in temp_refs or []:
        check = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", ref],
            cwd=repo_root,
            capture_output=True,
            check=False,
        )
        if check.returncode == 0:
            ref_leaks += 1
    return wt_leaks, ref_leaks


def _base_result(
    *,
    verdict: CrosscheckVerdict,
    base_sha: str,
    a_sha: str,
    b_sha: str,
    merge_order: MergeOrder,
    variant_trees: dict[str, str | None],
    ranking_source: RankingSource,
    ranking_fallback_reason: str | None = None,
    total_probes: int,
    executed_probes: int,
    witnesses: list[dict[str, Any]],
    probe_rows: list[dict[str, Any]],
    inconclusive_reason: str | None,
    env_errors: list[str],
    leaked_worktrees: int,
    leaked_refs: int,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "verdict": verdict,
        "revisions": {
            "base_sha": base_sha,
            "a_sha": a_sha,
            "b_sha": b_sha,
        },
        "merge_order": merge_order,
        "variant_trees": variant_trees,
        "ranking_source": ranking_source,
        "ranking_fallback_reason": ranking_fallback_reason,
        "probes_coverage": {
            "total": total_probes,
            "executed": executed_probes,
            "skipped": max(0, total_probes - executed_probes),
        },
        "witnesses": witnesses,
        "probes": probe_rows,
        "inconclusive_reason": inconclusive_reason,
        "env_errors": env_errors,
        "leaked_worktrees": leaked_worktrees,
        "leaked_refs": leaked_refs,
        "timestamp_utc": _utc_now_iso(),
    }


def run_crosscheck(
    *,
    base: str,
    branch_a: str,
    branch_b: str,
    probes: Sequence[ProbeSpec],
    repo_root: Path | None = None,
    worktree_root: Path | None = None,
    merge_order: MergeOrder = "a_then_b",
    jev_rank: bool = False,
    jev_answers_path: Path | None = None,
    transport: Callable[..., Any] | None = None,
    require_live_ranking: bool = False,
    ledger_path: Path | None = None,
    timeout_s: int = 120,
    fast_fail: bool = False,
) -> dict[str, Any]:
    repo = Path(repo_root) if repo_root is not None else Path.cwd()
    effective_ledger = (
        Path(ledger_path) if ledger_path is not None else repo / ".ops" / "routing_ledger.jsonl"
    )
    empty_trees: dict[str, str | None] = {v: None for v in _VARIANTS}
    env_errors: list[str] = []

    try:
        base_sha = _resolve_commit_sha(repo, base)
        a_sha = _resolve_commit_sha(repo, branch_a)
        b_sha = _resolve_commit_sha(repo, branch_b)
    except (ValueError, OSError) as exc:
        env_errors.append(str(exc))
        return _base_result(
            verdict="inconclusive_env_error",
            base_sha="",
            a_sha="",
            b_sha="",
            merge_order=merge_order,
            variant_trees=empty_trees,
            ranking_source="fixture",
            ranking_fallback_reason="ref_resolution_failed" if jev_rank else None,
            total_probes=len(probes),
            executed_probes=0,
            witnesses=[],
            probe_rows=[],
            inconclusive_reason="ref_resolution_failed",
            env_errors=env_errors,
            leaked_worktrees=0,
            leaked_refs=0,
        )

    effective_transport = transport
    fallback_reason_hint: str | None = None
    if jev_rank and jev_answers_path is None and len(probes) <= 1:
        fallback_reason_hint = "single_probe_skipped" if len(probes) == 1 else "no_probes"
    elif jev_rank and jev_answers_path is None and effective_transport is None:
        jev_adapter_mod = _load_jev_adapter()
        if jev_adapter_mod is None:
            fallback_reason_hint = "transport_unavailable"
        elif not _is_jev_configured(jev_adapter_mod, repo):
            fallback_reason_hint = "jev_api_key_missing"
        else:
            effective_transport = _build_jev_transport(
                jev_adapter_mod,
                base_sha=base_sha,
                a_sha=a_sha,
                b_sha=b_sha,
                merge_order=merge_order,
            )

    try:
        ordered_probes, score_map, ranking_source, ranking_fallback_reason, rank_meta = _order_probes(
            probes,
            jev_rank=jev_rank,
            jev_answers_path=jev_answers_path,
            transport=effective_transport,
            fallback_reason_hint=fallback_reason_hint,
        )
    except OSError as exc:
        env_errors.append(str(exc))
        return _base_result(
            verdict="inconclusive_env_error",
            base_sha=base_sha,
            a_sha=a_sha,
            b_sha=b_sha,
            merge_order=merge_order,
            variant_trees=empty_trees,
            ranking_source="jev_file" if jev_answers_path is not None else "fixture",
            ranking_fallback_reason=f"transport_error: {exc}" if jev_rank else None,
            total_probes=len(probes),
            executed_probes=0,
            witnesses=[],
            probe_rows=[],
            inconclusive_reason="ranking_error",
            env_errors=env_errors,
            leaked_worktrees=0,
            leaked_refs=0,
        )

    if jev_rank or jev_answers_path is not None:
        _append_routing_ledger(
            effective_ledger,
            {
                "timestamp_utc": _utc_now_iso(),
                "event": "jev_crosscheck_rank",
                "ranking_source": ranking_source,
                "ranking_fallback_reason": ranking_fallback_reason,
                "latency_ms": rank_meta.get("latency_ms"),
                "input_tokens": rank_meta.get("input_tokens"),
                "estimated_usd_cost": rank_meta.get("estimated_usd_cost"),
                "model": rank_meta.get("model"),
            },
        )

    if require_live_ranking and ranking_source != "jev_live":
        reason = ranking_fallback_reason or "transport_unavailable"
        env_errors.append(f"live Jev ranking required but unavailable: {reason}")
        return _base_result(
            verdict="inconclusive_env_error",
            base_sha=base_sha,
            a_sha=a_sha,
            b_sha=b_sha,
            merge_order=merge_order,
            variant_trees=empty_trees,
            ranking_source=ranking_source,
            ranking_fallback_reason=reason,
            total_probes=len(probes),
            executed_probes=0,
            witnesses=[],
            probe_rows=[],
            inconclusive_reason="live_ranking_required",
            env_errors=env_errors,
            leaked_worktrees=0,
            leaked_refs=0,
        )

    root_dir: Path | None = None
    created_root = False
    worktree_paths: list[Path] = []
    temp_refs: list[str] = []
    variant_trees: dict[str, str | None] = dict(empty_trees)
    probe_rows: list[dict[str, Any]] = []
    witnesses: list[dict[str, Any]] = []
    verdict: CrosscheckVerdict = "no_interaction_in_probes"
    inconclusive_reason: str | None = None
    executed = 0

    try:
        root_dir, created_root, variants = _materialize_variants(
            repo,
            base_sha,
            a_sha,
            b_sha,
            merge_order=merge_order,
            worktree_root=worktree_root,
        )
        for name in _VARIANTS:
            info = variants[name]
            if info["created"]:
                worktree_paths.append(info["path"])
            variant_trees[name] = info["tree"]

        for name in _VARIANTS:
            info = variants[name]
            if info["conflict"]:
                verdict = "inconclusive_merge_conflict"
                inconclusive_reason = f"merge_conflict_in_{name}"
                if info["error"]:
                    env_errors.append(info["error"][:400])
                break
            if not info["created"] or info["tree"] is None:
                verdict = "inconclusive_env_error"
                inconclusive_reason = f"worktree_failed_in_{name}"
                if info["error"]:
                    env_errors.append(info["error"][:400])
                break

        if inconclusive_reason is None:
            scrubbed_env = _build_scrubbed_env()
            saw_env_error = False
            saw_timeout = False
            saw_flaky = False
            saw_already_broken = False

            for spec in ordered_probes:
                eff_timeout = spec.timeout_s if spec.timeout_s > 0 else timeout_s
                runs: dict[str, dict[str, Any]] = {}
                probe_env_error = False
                for name in _VARIANTS:
                    raw_run = _run_probe_cmd(
                        spec.cmd,
                        variants[name]["path"],
                        eff_timeout,
                        scrubbed_env,
                    )
                    runs[name] = {"rc": raw_run["rc"], "pass": bool(raw_run["pass"])}
                    if _is_env_or_tool_error(raw_run):
                        probe_env_error = True
                        saw_env_error = True
                        if _is_timeout_run(raw_run):
                            saw_timeout = True
                        detail = raw_run["stderr"] or f"rc={raw_run['rc']}"
                        env_errors.append(f"{spec.probe_id}/{name}: {detail}")

                executed += 1
                base_pass = runs["base"]["pass"]
                a_pass = runs["a"]["pass"]
                b_pass = runs["b"]["pass"]
                ab_pass = runs["ab"]["pass"]
                interaction_only = (
                    base_pass
                    and a_pass
                    and b_pass
                    and (not ab_pass)
                    and (not probe_env_error)
                )

                if interaction_only:
                    recheck_base = _run_probe_cmd(
                        spec.cmd, variants["base"]["path"], eff_timeout, scrubbed_env
                    )
                    recheck_ab = _run_probe_cmd(
                        spec.cmd, variants["ab"]["path"], eff_timeout, scrubbed_env
                    )
                    recheck_env_error = False
                    for name, recheck in (("base", recheck_base), ("ab", recheck_ab)):
                        if _is_env_or_tool_error(recheck):
                            recheck_env_error = True
                            if _is_timeout_run(recheck):
                                saw_timeout = True
                            detail = recheck.get("stderr") or f"rc={recheck['rc']}"
                            env_errors.append(f"{spec.probe_id}/{name}(recheck): {detail}")
                    if recheck_env_error:
                        interaction_only = False
                        saw_env_error = True
                    elif not recheck_base["pass"] or recheck_ab["pass"]:
                        interaction_only = False
                        saw_flaky = True
                        env_errors.append(
                            f"{spec.probe_id}: non-reproducible candidate "
                            f"(base_rc={recheck_base['rc']}, ab_rc={recheck_ab['rc']})"
                        )

                if not (base_pass and a_pass and b_pass):
                    saw_already_broken = True

                if interaction_only:
                    witnesses.append(
                        {
                            "probe_id": spec.probe_id,
                            "contract": spec.contract,
                            "owning_revisions": [a_sha, b_sha],
                            "runs": runs,
                        }
                    )

                probe_rows.append(
                    {
                        "probe_id": spec.probe_id,
                        "contract": spec.contract,
                        "required": spec.required,
                        "ranking_score": score_map.get(spec.probe_id),
                        "interaction_only": interaction_only,
                        "runs": runs,
                    }
                )

                if fast_fail and interaction_only:
                    break

            if saw_env_error:
                verdict = "inconclusive_env_error"
                inconclusive_reason = (
                    "inconclusive_timeout" if saw_timeout else "probe_env_error"
                )
            elif saw_flaky:
                verdict = "inconclusive_env_error"
                inconclusive_reason = "flaky_probe"
            elif saw_already_broken:
                verdict = "branch_already_broken"
            elif witnesses:
                verdict = "interaction_found"
            else:
                verdict = "no_interaction_in_probes"
    finally:
        _cleanup_worktrees(repo, worktree_paths, root_dir, created_root, temp_refs)
        leaked_worktrees, leaked_refs = _count_leaks(repo, worktree_paths, temp_refs)

    return _base_result(
        verdict=verdict,
        base_sha=base_sha,
        a_sha=a_sha,
        b_sha=b_sha,
        merge_order=merge_order,
        variant_trees=variant_trees,
        ranking_source=ranking_source,
        ranking_fallback_reason=ranking_fallback_reason,
        total_probes=len(probes),
        executed_probes=executed,
        witnesses=witnesses,
        probe_rows=probe_rows,
        inconclusive_reason=inconclusive_reason,
        env_errors=env_errors,
        leaked_worktrees=leaked_worktrees,
        leaked_refs=leaked_refs,
    )


def _load_probes_from_args(args: argparse.Namespace) -> list[ProbeSpec]:
    if args.probes_file is not None:
        raw_probes = json.loads(
            args.probes_file.read_text(encoding="utf-8-sig"),
            object_pairs_hook=_unique_keys,
            parse_constant=_reject_constant,
        )
        if not isinstance(raw_probes, list) or not raw_probes:
            raise ValueError("--probes-file must contain a non-empty JSON array")
        probes: list[ProbeSpec] = []
        for idx, item in enumerate(raw_probes):
            if not isinstance(item, dict):
                raise ValueError(f"Probe entry {idx} must be a JSON object")
            probe_id = item.get("probe_id")
            contract = item.get("contract", "")
            cmd = item.get("cmd")
            timeout_s = item.get("timeout_s", args.timeout_s)
            required = item.get("required", True)
            if not isinstance(probe_id, str) or not probe_id.strip():
                raise ValueError(f"Probe entry {idx} missing valid 'probe_id'")
            if not isinstance(cmd, str) or not cmd.strip():
                raise ValueError(f"Probe entry {idx} missing valid 'cmd'")
            if isinstance(timeout_s, bool) or not isinstance(timeout_s, int) or timeout_s <= 0:
                raise ValueError(f"Probe entry {idx} has invalid 'timeout_s'")
            if not isinstance(required, bool):
                raise ValueError(f"Probe entry {idx} has invalid 'required'")
            probes.append(
                ProbeSpec(
                    probe_id=probe_id,
                    contract=str(contract),
                    cmd=cmd,
                    timeout_s=timeout_s,
                    required=required,
                )
            )
        return probes

    if not args.probe_cmd:
        raise ValueError("Provide --probes-file or at least one --probe-cmd")

    probes = []
    for idx, cmd in enumerate(args.probe_cmd):
        pid = args.probe_id[idx] if idx < len(args.probe_id) else f"probe_{idx}"
        contract = args.contract[idx] if idx < len(args.contract) else ""
        probes.append(
            ProbeSpec(
                probe_id=pid,
                contract=contract,
                cmd=cmd,
                timeout_s=args.timeout_s,
                required=True,
            )
        )
    return probes


def _build_summary(result: dict[str, Any]) -> dict[str, Any]:
    cov = result.get("probes_coverage") or {}
    summary: dict[str, Any] = {
        "verdict": result.get("verdict"),
        "merge_order": result.get("merge_order"),
        "ranking_source": result.get("ranking_source"),
        "probes_executed": cov.get("executed", 0),
        "probes_total": cov.get("total", 0),
        "probes_skipped": cov.get("skipped", 0),
        "witnesses": len(result.get("witnesses") or []),
        "env_errors": len(result.get("env_errors") or []),
        "leaked_worktrees": result.get("leaked_worktrees", 0),
        "leaked_refs": result.get("leaked_refs", 0),
    }
    if result.get("inconclusive_reason"):
        summary["inconclusive_reason"] = result["inconclusive_reason"]
    if result.get("ranking_fallback_reason"):
        summary["ranking_fallback_reason"] = result["ranking_fallback_reason"]
    return summary


def _render_summary(result: dict[str, Any]) -> str:
    s = _build_summary(result)
    parts = [
        f"[behavioral_crosscheck] verdict={s['verdict']}",
        f"order={s['merge_order']}",
        f"ranking={s['ranking_source']}",
        f"probes={s['probes_executed']}/{s['probes_total']}",
        f"witnesses={s['witnesses']}",
        f"env_errors={s['env_errors']}",
    ]
    if "inconclusive_reason" in s:
        parts.append(f"inconclusive={s['inconclusive_reason']}")
    if "ranking_fallback_reason" in s:
        parts.append(f"fallback={s['ranking_fallback_reason']}")
    if s["leaked_worktrees"]:
        parts.append(f"leaked_worktrees={s['leaked_worktrees']}")
    if s["leaked_refs"]:
        parts.append(f"leaked_refs={s['leaked_refs']}")
    return " ".join(parts)


def _render_text(result: dict[str, Any]) -> str:
    lines = [
        f"Behavioral crosscheck | verdict={result['verdict']} | order={result['merge_order']}",
        f"Revisions: base={result['revisions']['base_sha'][:12]} "
        f"a={result['revisions']['a_sha'][:12]} b={result['revisions']['b_sha'][:12]}",
        f"Ranking: {result['ranking_source']} | "
        f"Probes: {result['probes_coverage']['executed']}/{result['probes_coverage']['total']} executed",
    ]
    for row in result["probes"]:
        cells = " ".join(f"{v}={'PASS' if row['runs'][v]['pass'] else 'FAIL'}" for v in _VARIANTS)
        marker = "  <-- interaction" if row["interaction_only"] else ""
        lines.append(f"  {row['probe_id']}: {cells}{marker}")
    if result.get("ranking_fallback_reason"):
        lines.append(f"Ranking fallback: {result['ranking_fallback_reason']}")
    if result["inconclusive_reason"]:
        lines.append(f"Inconclusive reason: {result['inconclusive_reason']}")
    for err in result["env_errors"]:
        lines.append(f"Env error: {err}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="4-variant behavioral crosscheck runner")
    parser.add_argument("--base", required=True, help="Base commit ref")
    parser.add_argument("--a", required=True, help="Branch A commit ref")
    parser.add_argument("--b", required=True, help="Branch B commit ref")
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root path")
    parser.add_argument("--worktree-root", type=Path, default=None, help="Parent dir for temp worktrees")
    parser.add_argument(
        "--merge-order",
        choices=("a_then_b", "b_then_a"),
        default="a_then_b",
        help="Order in which A and B are merged into Base",
    )
    parser.add_argument("--probe-cmd", action="append", default=[], help="Repeatable probe shell command")
    parser.add_argument("--probe-id", action="append", default=[], help="Repeatable probe identifier")
    parser.add_argument("--contract", action="append", default=[], help="Repeatable contract label")
    parser.add_argument("--probes-file", type=Path, default=None, help="JSON array of ProbeSpec objects")
    parser.add_argument("--timeout-s", type=int, default=120, help="Per-probe timeout in seconds")
    parser.add_argument("--jev-rank", action="store_true", help="Enable Jev ranking (reordering only)")
    parser.add_argument("--jev-answers", type=Path, default=None, help="Path to saved Jev response JSON")
    parser.add_argument(
        "--require-live-ranking",
        action="store_true",
        help="Fail closed (exit 3) if live Jev ranking is unavailable or fails",
    )
    parser.add_argument(
        "--ledger-path",
        type=Path,
        default=None,
        help="Optional override path for routing_ledger.jsonl receipts",
    )
    parser.add_argument("--advisory", action="store_true", help="Return exit 0 on completed runs")
    parser.add_argument(
        "--fast-fail",
        action="store_true",
        help="Stop executing remaining probes after the first confirmed interaction",
    )
    parser.add_argument("--json", action="store_true", help="Print structured JSON verdict")
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.timeout_s <= 0:
        print("Error: --timeout-s must be positive", file=sys.stderr)
        return 2

    try:
        probes = _load_probes_from_args(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    try:
        result = run_crosscheck(
            base=args.base,
            branch_a=args.a,
            branch_b=args.b,
            probes=probes,
            repo_root=args.repo_root,
            worktree_root=args.worktree_root,
            merge_order=args.merge_order,
            jev_rank=args.jev_rank,
            jev_answers_path=args.jev_answers,
            require_live_ranking=args.require_live_ranking,
            ledger_path=args.ledger_path,
            timeout_s=args.timeout_s,
            fast_fail=args.fast_fail,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.summary:
        if args.json:
            emit_summary(_build_summary(result))
        else:
            print(_render_summary(result))
    elif args.json:
        print(json.dumps(result, indent=2, allow_nan=False))
    else:
        print(_render_text(result))

    verdict = result["verdict"]
    if args.require_live_ranking and result.get("inconclusive_reason") == "live_ranking_required":
        print(
            f"Error: live Jev ranking required but fell back ({result.get('ranking_fallback_reason')})",
            file=sys.stderr,
        )
        return 3
    if args.advisory or verdict == "no_interaction_in_probes":
        return 0
    if verdict in ("interaction_found", "branch_already_broken"):
        return 1
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
