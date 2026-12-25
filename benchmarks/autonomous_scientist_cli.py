#!/usr/bin/env python3
"""Autonomous Scientist CLI — deterministic hypothesis ranking & read-only probe runner.

Reuses existing Fractalpus engines without mutating ``sys.path``:
- ``fractalpus.experiment_scientist.PreRegisteredHypothesis``
- ``fractalpus.anytime_scientist.BettingEProcess``
- ``benchmarks.velocity_telemetry.summarize_records`` (via ``_sibling_loader``)
- ``scripts.astra_scar_harvester._infer_category``, ``SEVERITY_RANK`` (via ``_sibling_loader``)
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import math
import pathlib
import re
import shlex
import subprocess
import sys
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent
_SCRIPTS_DIR = _THIS_DIR.parent / "scripts"


def _import_sibling_loader():
    try:
        from scripts._sibling_loader import load_sibling_module
        return load_sibling_module
    except ImportError:  # pragma: no cover - script-mode import fallback
        _spec = importlib.util.spec_from_file_location("_sibling_loader", _SCRIPTS_DIR / "_sibling_loader.py")
        if _spec is None or _spec.loader is None:
            raise ImportError(f"Cannot load sibling loader from {_SCRIPTS_DIR}")
        _mod = importlib.util.module_from_spec(_spec)
        sys.modules.setdefault("_sibling_loader", _mod)
        _spec.loader.exec_module(_mod)
        return _mod.load_sibling_module


_load_sibling_module = _import_sibling_loader()

try:
    from fractalpus.rsi.experiment import PreRegisteredHypothesis
except ImportError:  # pragma: no cover - optional when package not on path
    PreRegisteredHypothesis = None  # type: ignore[assignment]

try:
    from fractalpus.rsi.experiment import BettingEProcess
except ImportError:  # pragma: no cover - optional when package not on path
    BettingEProcess = None  # type: ignore[assignment]

try:
    _velocity_mod = _load_sibling_module("velocity_telemetry", base_dir=_THIS_DIR)
    summarize_records = getattr(_velocity_mod, "summarize_records", None)
except Exception:  # pragma: no cover - defensive fallback
    summarize_records = None

try:
    _scar_mod = _load_sibling_module("astra_scar_harvester", base_dir=_SCRIPTS_DIR)
    _infer_category = getattr(_scar_mod, "_infer_category", None)
    SEVERITY_RANK = getattr(_scar_mod, "SEVERITY_RANK", {"P0": 0, "P1": 1, "P2": 2})
except Exception:  # pragma: no cover - defensive fallback
    _infer_category = None
    SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2}

# ---------------------------------------------------------------------------
# Read-only probe allowlist
# ---------------------------------------------------------------------------

_SHELL_METACHAR_RE = re.compile(r"(;|&&|\|\||\||>>|>|<|\$\(|`)")
_ALLOWED_GIT_SUBCOMMANDS = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files"})
_ALLOWED_SIMPLE_COMMANDS = frozenset({"rg", "grep", "ls", "cat", "head", "tail", "wc", "echo"})
_DENIED_COMMANDS = frozenset({
    "rm", "del", "mv", "cp", "curl", "wget", "pip", "pip3", "npm", "npx",
    "chmod", "chown", "dd", "mkfs", "powershell", "pwsh", "cmd", "sh", "bash",
})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fallback_hypothesis_hash(
    hypothesis_id: str,
    title: str,
    null_hypothesis: str,
    alternative_hypothesis: str,
    alpha: float,
) -> str:
    payload = {
        "hypothesis_id": hypothesis_id,
        "title": title,
        "null_hypothesis": null_hypothesis,
        "alternative_hypothesis": alternative_hypothesis,
        "alpha": alpha,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _compute_hypothesis_hash(
    hypothesis_id: str,
    title: str,
    null_hypothesis: str,
    alternative_hypothesis: str,
    alpha: float,
) -> tuple[str, bool]:
    if PreRegisteredHypothesis is not None:
        try:
            hyp = PreRegisteredHypothesis(
                hypothesis_id=hypothesis_id,
                title=title,
                null_hypothesis=null_hypothesis,
                alternative_hypothesis=alternative_hypothesis,
                alpha=alpha,
            )
            return hyp.compute_hash(), True
        except Exception:
            pass
    return _fallback_hypothesis_hash(hypothesis_id, title, null_hypothesis, alternative_hypothesis, alpha), False


def _infer_scar_category(title: str, text: str) -> str:
    if _infer_category is not None:
        try:
            return str(_infer_category(title, text))
        except Exception:
            pass
    return "general"


def is_read_only_probe(args: list[str]) -> tuple[bool, str]:
    """Validate that a probe argv list is strictly read-only and allowlisted."""
    if not args or not isinstance(args, list):
        return False, "empty probe command"

    for token in args:
        if not isinstance(token, str):
            return False, "non-string probe argument"
        if _SHELL_METACHAR_RE.search(token):
            return False, f"shell metacharacter rejected in argument: {token!r}"

    cmd = pathlib.PurePath(args[0]).name.lower()
    if cmd.endswith(".exe"):
        cmd = cmd[:-4]

    if cmd in _DENIED_COMMANDS:
        return False, f"command {cmd!r} is explicitly denied"

    if cmd == "git":
        if len(args) < 2:
            return False, "git probe requires an allowlisted subcommand"
        sub = args[1]
        if sub in _ALLOWED_GIT_SUBCOMMANDS:
            return True, f"allowlisted git {sub}"
        return False, f"git subcommand {sub!r} is not allowlisted"

    if cmd == "pytest":
        if "--cache-clear" in args[1:]:
            return False, "pytest --cache-clear is not read-only"
        return True, "allowlisted pytest"

    if cmd in {"python", "python3"}:
        if len(args) >= 3 and args[1] == "-m" and args[2] == "pytest":
            if "--cache-clear" in args[3:]:
                return False, "python -m pytest --cache-clear is not read-only"
            return True, "allowlisted python -m pytest"
        return False, f"{cmd} is only allowed with '-m pytest'"

    if cmd in _ALLOWED_SIMPLE_COMMANDS:
        return True, f"allowlisted {cmd}"

    return False, f"command {cmd!r} is not allowlisted"


def _make_hypothesis(
    *,
    hypothesis_id: str,
    title: str,
    null_hypothesis: str,
    alternative_hypothesis: str,
    category: str,
    eig: float,
    cost: float,
    probe: str,
    alpha: float,
    reused: set[str],
) -> dict[str, Any]:
    safe_cost = max(float(cost), 0.01)
    safe_eig = float(eig)
    eig_per_cost = round(safe_eig / safe_cost, 6)
    h_hash, used_engine = _compute_hypothesis_hash(
        hypothesis_id, title, null_hypothesis, alternative_hypothesis, alpha
    )
    if used_engine:
        reused.add("fractalpus.experiment_scientist.PreRegisteredHypothesis")
    return {
        "hypothesis_id": hypothesis_id,
        "hypothesis_hash": h_hash,
        "title": title,
        "null_hypothesis": null_hypothesis,
        "alternative_hypothesis": alternative_hypothesis,
        "category": category,
        "eig": round(safe_eig, 6),
        "cost": round(safe_cost, 6),
        "eig_per_cost": eig_per_cost,
        "probe": probe,
    }


def _default_probe_for_category(category: str) -> str:
    if category in {"testing", "ci", "regression"}:
        return "git status"
    return "git status"


def generate_hypotheses(observation: dict | list, *, alpha: float = 0.05) -> tuple[list[dict], list[str]]:
    """Generate and rank pre-registered hypotheses by EIG / cost."""
    reused: set[str] = set()
    items: list[dict[str, Any]] = []

    if isinstance(observation, dict):
        raw_hyps = observation.get("hypotheses")
        if isinstance(raw_hyps, list):
            for idx, entry in enumerate(raw_hyps):
                if not isinstance(entry, dict):
                    continue
                hid = str(entry.get("hypothesis_id") or f"H{idx + 1}")
                title = str(entry.get("title") or hid)
                h0 = str(entry.get("null_hypothesis") or f"No effect observed for {title}")
                h1 = str(entry.get("alternative_hypothesis") or f"Measurable effect observed for {title}")
                cat = str(entry.get("category") or _infer_scar_category(title, h1))
                if _infer_category is not None and not entry.get("category"):
                    reused.add("scripts.astra_scar_harvester._infer_category")
                eig = float(entry.get("eig", 1.0))
                cost = float(entry.get("cost", 1.0))
                probe = str(entry.get("probe") or _default_probe_for_category(cat))
                items.append(_make_hypothesis(
                    hypothesis_id=hid,
                    title=title,
                    null_hypothesis=h0,
                    alternative_hypothesis=h1,
                    category=cat,
                    eig=eig,
                    cost=cost,
                    probe=probe,
                    alpha=alpha,
                    reused=reused,
                ))

        raw_scars = observation.get("scars")
        if isinstance(raw_scars, list):
            for idx, scar in enumerate(raw_scars):
                if not isinstance(scar, dict):
                    continue
                sev = str(scar.get("severity") or "P2").upper()
                rank = SEVERITY_RANK.get(sev, 2)
                reused.add("scripts.astra_scar_harvester.SEVERITY_RANK")
                title = str(scar.get("title") or f"Scar finding {idx + 1}")
                body = str(scar.get("counterexample") or scar.get("expected_behavior") or title)
                cat = str(scar.get("category") or _infer_scar_category(title, body))
                if _infer_category is not None and not scar.get("category"):
                    reused.add("scripts.astra_scar_harvester._infer_category")
                eig = 3.0 - min(rank, 2) * 0.8
                cost = float(scar.get("cost", 1.0))
                probe = str(scar.get("probe") or "git status")
                items.append(_make_hypothesis(
                    hypothesis_id=str(scar.get("id") or f"S{idx + 1}"),
                    title=title,
                    null_hypothesis=f"Scar {title} does not reproduce on current HEAD",
                    alternative_hypothesis=f"Scar {title} reproduces and affects {cat}",
                    category=cat,
                    eig=eig,
                    cost=cost,
                    probe=probe,
                    alpha=alpha,
                    reused=reused,
                ))

        raw_records = observation.get("records")
        if isinstance(raw_records, list) and raw_records:
            dict_records = [r for r in raw_records if isinstance(r, dict)]
            if dict_records and summarize_records is not None:
                try:
                    summary = summarize_records(dict_records)
                    reused.add("benchmarks.velocity_telemetry.summarize_records")
                    fail_rate = float(summary.get("ci_fail_rate", 0.0) or 0.0) if isinstance(summary, dict) else 0.0
                    items.append(_make_hypothesis(
                        hypothesis_id="T1",
                        title="CI/merge velocity anomaly from telemetry records",
                        null_hypothesis="CI failure rate is within baseline bounds",
                        alternative_hypothesis=f"Elevated CI failure signal observed (fail_rate={fail_rate:.3f})",
                        category="telemetry",
                        eig=1.0 + max(fail_rate, 0.0),
                        cost=1.0,
                        probe="git status",
                        alpha=alpha,
                        reused=reused,
                    ))
                except Exception:
                    pass

        raw_obs = observation.get("observations")
        if isinstance(raw_obs, list) and raw_obs and not items:
            numeric = [x for x in raw_obs if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x))]
            if numeric:
                mean_val = sum(float(x) for x in numeric) / len(numeric)
                items.append(_make_hypothesis(
                    hypothesis_id="O1",
                    title="Sequential numeric observation shift",
                    null_hypothesis="Observation mean equals 0.0",
                    alternative_hypothesis=f"Observation mean differs from 0.0 (mean={mean_val:.4f})",
                    category="sequential",
                    eig=max(abs(mean_val), 0.5),
                    cost=1.0,
                    probe="git status",
                    alpha=alpha,
                    reused=reused,
                ))

    elif isinstance(observation, list):
        scars = [x for x in observation if isinstance(x, dict)]
        for idx, entry in enumerate(scars):
            sev = str(entry.get("severity") or "P2").upper()
            rank = SEVERITY_RANK.get(sev, 2)
            reused.add("scripts.astra_scar_harvester.SEVERITY_RANK")
            title = str(entry.get("title") or f"Observation {idx + 1}")
            body = str(entry.get("counterexample") or entry.get("status") or title)
            cat = str(entry.get("category") or _infer_scar_category(title, body))
            if _infer_category is not None and not entry.get("category"):
                reused.add("scripts.astra_scar_harvester._infer_category")
            eig = float(entry.get("eig", 3.0 - min(rank, 2) * 0.8))
            cost = float(entry.get("cost", 1.0))
            probe = str(entry.get("probe") or "git status")
            items.append(_make_hypothesis(
                hypothesis_id=str(entry.get("id") or f"L{idx + 1}"),
                title=title,
                null_hypothesis=f"No reproducible issue for {title}",
                alternative_hypothesis=f"Reproducible signal for {title}",
                category=cat,
                eig=eig,
                cost=cost,
                probe=probe,
                alpha=alpha,
                reused=reused,
            ))

    if not items:
        items.append(_make_hypothesis(
            hypothesis_id="H0",
            title="Baseline workspace health check",
            null_hypothesis="Workspace state is clean and unchanged",
            alternative_hypothesis="Workspace contains untracked or modified state",
            category="baseline",
            eig=0.5,
            cost=1.0,
            probe="git status",
            alpha=alpha,
            reused=reused,
        ))

    items.sort(key=lambda h: (-float(h["eig_per_cost"]), str(h["hypothesis_id"])))
    return items, sorted(reused)


def select_cheapest_probe(hypotheses: list[dict], probe_override: str | None = None) -> dict[str, Any]:
    """Select the probe command for the top-ranked hypothesis or apply override."""
    if probe_override is not None:
        command = probe_override.strip()
        cost = 1.0
    elif hypotheses:
        top = hypotheses[0]
        command = str(top.get("probe") or "git status").strip()
        cost = float(top.get("cost", 1.0))
    else:
        command = "git status"
        cost = 1.0

    try:
        args = shlex.split(command, posix=True)
    except ValueError as exc:
        return {
            "command": command,
            "args": [],
            "allowlisted": False,
            "reason": f"failed to parse probe command: {exc}",
            "cost": cost,
        }

    allowlisted, reason = is_read_only_probe(args)
    return {
        "command": command,
        "args": args,
        "allowlisted": allowlisted,
        "reason": reason,
        "cost": cost,
    }


def _step_e_process(observation: dict | list, reused: list[str]) -> float | None:
    if not isinstance(observation, dict) or BettingEProcess is None:
        return None
    raw_samples = observation.get("samples")
    if not isinstance(raw_samples, list):
        raw_samples = observation.get("observations")
    if not isinstance(raw_samples, list) or not raw_samples:
        return None

    samples: list[float] = []
    for x in raw_samples:
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            continue
        fx = float(x)
        if math.isfinite(fx):
            samples.append(fx)
    if not samples:
        return None

    low = min(-1.0, min(samples) - 0.1)
    high = max(1.0, max(samples) + 0.1)
    try:
        proc = BettingEProcess(mu0=0.0, bounds=(low, high))
        for val in samples:
            if hasattr(proc, "update"):
                proc.update(val)
            elif hasattr(proc, "step"):
                proc.step(val)
        reused.append("fractalpus.anytime_scientist.BettingEProcess")
        wealth = getattr(proc, "wealth", getattr(proc, "_wealth", 1.0))
        if callable(wealth):
            wealth = wealth()
        return round(float(wealth), 6)
    except Exception:
        return None


def run_scientist_loop(
    raw_bytes: bytes,
    *,
    execute: bool = False,
    probe_override: str | None = None,
    alpha: float = 0.05,
) -> tuple[dict[str, Any], int]:
    """Execute one deterministic autonomous scientist cycle."""
    input_sha256 = _sha256_bytes(raw_bytes)
    try:
        observation = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Malformed JSON input: {exc}") from exc

    hypotheses, reused_engines = generate_hypotheses(observation, alpha=alpha)
    e_value = _step_e_process(observation, reused_engines)
    reused_engines = sorted(set(reused_engines))

    selected_probe = select_cheapest_probe(hypotheses, probe_override=probe_override)
    probe_cmd = selected_probe["command"]
    args = selected_probe["args"]

    executed = False
    verification_level = "dry_run"
    verdict = "inconclusive"
    exit_code = 0
    summary = f"Dry-run complete: {len(hypotheses)} hypothesis(es) ranked; probe not executed."

    if execute:
        allowlisted, reason = is_read_only_probe(args)
        selected_probe["allowlisted"] = allowlisted
        selected_probe["reason"] = reason
        if not allowlisted:
            exit_code = 2
            summary = f"Rejected unsafe non-read-only probe: {reason}"
        else:
            try:
                proc = subprocess.run(
                    args,
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                executed = True
                verification_level = "probe_executed"
                exit_code = int(proc.returncode)
                verdict = "confirmed" if exit_code == 0 else "falsified"
                summary = f"Executed read-only probe {probe_cmd!r} (exit_code={exit_code}, verdict={verdict})."
            except (OSError, subprocess.SubprocessError) as exc:
                executed = True
                verification_level = "probe_executed"
                exit_code = 1
                verdict = "falsified"
                summary = f"Probe execution failed for {probe_cmd!r}: {exc}"

    receipt: dict[str, Any] = {
        "schema_version": "1.0",
        "timestamp": _utc_now_iso(),
        "input_sha256": input_sha256,
        "hypotheses": hypotheses,
        "selected_probe": selected_probe,
        "probe": probe_cmd,
        "executed": executed,
        "verification_level": verification_level,
        "verdict": verdict,
        "exit_code": exit_code,
        "summary": summary,
        "e_value": e_value,
        "reused_engines": reused_engines,
    }
    return receipt, exit_code


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autonomous_scientist_cli",
        description="Deterministic autonomous scientist CLI (dry-run by default).",
    )
    parser.add_argument(
        "--input",
        dest="input_path",
        default=None,
        help="Path to JSON observation file, or '-' for stdin.",
    )
    parser.add_argument(
        "--json",
        dest="emit_json",
        action="store_true",
        help="Emit JSON receipt to stdout.",
    )
    parser.add_argument(
        "--out",
        dest="out_path",
        default=None,
        help="Optional path to write JSON receipt.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Explicitly execute the selected read-only probe (default: dry-run).",
    )
    parser.add_argument(
        "--probe",
        dest="probe_override",
        default=None,
        help="Optional probe command string overriding candidate selection.",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=0.05,
        help="Significance level alpha in (0, 1) (default: 0.05).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.input_path == "-" or (args.input_path is None and not sys.stdin.isatty()):
        buf = getattr(sys.stdin, "buffer", None)
        raw_bytes = buf.read() if buf is not None else sys.stdin.read().encode("utf-8")
    elif args.input_path is not None:
        path = pathlib.Path(args.input_path)
        if not path.is_file():
            sys.stderr.write(f"error: input file not found: {args.input_path}\n")
            return 2
        raw_bytes = path.read_bytes()
    else:
        sys.stderr.write("error: provide --input <path|-> or pipe JSON on stdin\n")
        return 2

    try:
        receipt, exit_code = run_scientist_loop(
            raw_bytes,
            execute=args.execute,
            probe_override=args.probe_override,
            alpha=args.alpha,
        )
    except ValueError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    encoded = json.dumps(receipt, indent=2, sort_keys=False) + "\n"
    if args.out_path:
        out_path = pathlib.Path(args.out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded, encoding="utf-8")

    if args.emit_json:
        sys.stdout.write(encoded)
    else:
        sys.stdout.write(f"{receipt['summary']}\n")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
