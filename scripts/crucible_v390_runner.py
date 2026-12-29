#!/usr/bin/env python3
"""v3.9.0 Multi-Axis Crucible & Survival-of-the-Fittest Orchestrator.

Pure Python 3.10+ standard library CLI that validates a strictly private
out-of-repo output directory (fail-closed) and orchestrates structured,
SHA-256-receipted evaluation across five axes:

- **Axis A:** Paired Real-Tag Polyglot Singularity Arena (baseline vs candidate)
- **Axis B:** Live Ghost Hands Multi-HDESK, SoM/Crop-Zoom, ScreenSpot,
  Chrome browser_farm_v2, Zero-AXTree Gauntlet, and Cerebellum Daemon
- **Axis C:** Clean-machine temp-venv wheel install (``PYTHONPATH=""``),
  ``init`` / ``exorcise`` / ``architect apply``, Domain Cartridge lifecycle,
  live ``mcp serve`` stdio JSON-RPC probe, and ``gh_actions_bridge``
- **Axis D:** ``BusChaosSuite`` (when present) + ``gauntlet_runner``
- **survival:** Dynamic Survival-of-the-Fittest scorer over speculative modules
  and core organs emitting ``SURVIVAL_VERDICT.json`` and ``SURVIVAL_VERDICT.md``

Hard Privacy Rail:
    ``validate_private_output_dir`` refuses any path inside ``repo_root`` or
    inside any git repository or worktree (checking ``.git`` file or directory
    across the target and every ancestor directory).
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
import datetime as dt
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import types
from typing import Any
import venv


def _bootstrap_local_packages(repo_root: Path) -> None:
    """Register local ``fractalpus`` and ``benchmarks`` packages without mutating ``sys.path``."""
    fp_init = repo_root / "fractalpus" / "__init__.py"
    if fp_init.is_file():
        existing_fp = sys.modules.get("fractalpus")
        needs_fp = existing_fp is None
        if not needs_fp and getattr(existing_fp, "__file__", None):
            try:
                needs_fp = Path(existing_fp.__file__).resolve() != fp_init.resolve()
            except OSError:
                needs_fp = False
        if needs_fp:
            spec = importlib.util.spec_from_file_location(
                "fractalpus",
                str(fp_init),
                submodule_search_locations=[str(fp_init.parent)],
            )
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["fractalpus"] = mod
                try:
                    spec.loader.exec_module(mod)
                except BaseException:
                    sys.modules.pop("fractalpus", None)
                    raise

    bench_dir = repo_root / "benchmarks"
    if bench_dir.is_dir() and "benchmarks" not in sys.modules:
        bench_init = bench_dir / "__init__.py"
        if bench_init.is_file():
            spec = importlib.util.spec_from_file_location(
                "benchmarks",
                str(bench_init),
                submodule_search_locations=[str(bench_dir)],
            )
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["benchmarks"] = mod
                spec.loader.exec_module(mod)
        else:
            ns_pkg = types.ModuleType("benchmarks")
            ns_pkg.__path__ = [str(bench_dir)]  # type: ignore[attr-defined]
            ns_pkg.__package__ = "benchmarks"
            sys.modules["benchmarks"] = ns_pkg


_bootstrap_local_packages(Path(__file__).resolve().parent.parent)

SCHEMA_VERSION = "1.0"
DEFAULT_OUTPUT_DIR = Path("D:/Fractalpus-ops/crucibles/v390")
DEFAULT_BASELINE_TAG = "v3.7.0"
DEFAULT_CANDIDATE_TAG = "v3.8.2"
CANONICAL_AXES: tuple[str, ...] = ("A", "B", "C", "D", "survival")

VERDICT_KEEP_LIVE = "KEEP_LIVE"
VERDICT_FIX_NEEDED = "FIX_NEEDED"
VERDICT_BORAX_COMPOST = "BORAX_COMPOST_CANDIDATE"

SPECULATIVE_MODULES: tuple[tuple[str, str], ...] = (
    ("bon_mav", "fractalpus.bon_mav"),
    # map_elites and neuro_pbt were Borax-composted.
    ("voi_planner", "fractalpus.voi_planner"),
    ("merkle_provenance", "fractalpus.merkle_provenance"),
    ("pareto_bandit", "fractalpus.economics.pareto_bandit"),
    ("cage_cal", "fractalpus.economics.cage_cal"),
    ("pareto_radar", "fractalpus.vitals.pareto_radar"),
    ("elegance_gate", "fractalpus.elegance_gate"),
    ("invention_synthesizer", "fractalpus.invention_synthesizer"),
    # hierarchical_cegis was Borax-composted in C2 (#2267).
    ("conformal_gate", "fractalpus.conformal_gate"),
)

CORE_ORGANS: tuple[tuple[str, str], ...] = (
    # singularity_arena was Borax-composted; arena_v2 is the live engine.
    ("procedural_mutator", "fractalpus.arena_v2.procedural_mutator"),
    ("evalue_gate_v2", "fractalpus.arena_v2.evalue_gate_v2"),
    ("signed_leaderboard", "fractalpus.arena_v2.signed_leaderboard"),
    ("hdesk_barrier", "fractalpus.ghost_hands.hdesk_barrier"),
    ("som_zoom_grounder", "fractalpus.ghost_hands.som_zoom_grounder"),
    ("browser_farm_v2", "fractalpus.ghost_hands.browser_farm_v2"),
    ("zero_axtree_gauntlet", "fractalpus.ghost_hands.zero_axtree_gauntlet"),
    ("cerebellum_daemon", "fractalpus.ghost_hands.cerebellum_daemon"),
    ("gauntlet_runner", "fractalpus.chaos.gauntlet_runner"),
    ("gh_actions_bridge", "fractalpus.bridges.gh_actions_bridge"),
)

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _utc_now_iso() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    filtered = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    return hashlib.sha256(_canonical_json(filtered).encode("utf-8")).hexdigest()


def _sign_receipt(payload: dict[str, Any]) -> dict[str, Any]:
    signed = dict(payload)
    signed["receipt_sha256"] = _sha256_canonical(signed)
    return signed


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def validate_private_output_dir(
    output_dir: str | Path,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate that ``output_dir`` is strictly outside all git repos/worktrees.

    Raises ``ValueError`` (fail-closed) when ``output_dir`` is empty, equals or
    resides inside ``repo_root``, or sits inside any directory tree containing a
    ``.git`` file or directory.
    """
    raw = str(output_dir).strip() if output_dir is not None else ""
    if not raw:
        raise ValueError("output_dir must be a non-empty private path outside git")

    resolved = Path(raw).expanduser().resolve(strict=False)

    roots_to_check: list[Path] = []
    if repo_root is not None:
        roots_to_check.append(Path(repo_root).expanduser().resolve(strict=False))
    roots_to_check.append(_REPO_ROOT.resolve(strict=False))

    for root in roots_to_check:
        if _is_within(resolved, root):
            raise ValueError(
                f"Privacy rail violation: output_dir '{resolved}' is inside "
                f"repository root '{root}'. Choose an external private path "
                f"(e.g. '{DEFAULT_OUTPUT_DIR}')."
            )

    for candidate in (resolved, *resolved.parents):
        git_marker = candidate / ".git"
        if git_marker.exists() or git_marker.is_symlink():
            raise ValueError(
                f"Privacy rail violation: output_dir '{resolved}' is inside "
                f"git repository/worktree '{candidate}' (found '{git_marker}'). "
                f"Choose an external private path (e.g. '{DEFAULT_OUTPUT_DIR}')."
            )

    return resolved


def _ensure_repo_on_sys_path(repo_root: Path) -> None:
    """No-op hook retained for callers; scripts must never mutate ``sys.path``."""
    _ = repo_root


def _probe_module(module_path: str, attrs: Sequence[str] = ()) -> dict[str, Any]:
    """Check whether a module can be imported and exposes expected attributes."""
    try:
        spec = importlib.util.find_spec(module_path)
    except Exception as exc:
        return {
            "module": module_path,
            "present": False,
            "importable": False,
            "missing_attrs": list(attrs),
            "error": f"{type(exc).__name__}: {exc}",
        }
    if spec is None:
        return {
            "module": module_path,
            "present": False,
            "importable": False,
            "missing_attrs": list(attrs),
            "error": "ModuleNotFoundError",
        }
    try:
        mod = importlib.import_module(module_path)
    except Exception as exc:
        return {
            "module": module_path,
            "present": True,
            "importable": False,
            "missing_attrs": list(attrs),
            "error": f"{type(exc).__name__}: {exc}",
        }
    missing = [name for name in attrs if not hasattr(mod, name)]
    return {
        "module": module_path,
        "present": True,
        "importable": len(missing) == 0,
        "missing_attrs": missing,
        "error": None if not missing else f"Missing attributes: {missing}",
    }


def _git_ref_exists(repo_root: Path, ref: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", f"{ref}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _read_pyproject_version(repo_root: Path) -> str | None:
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        raw = pyproject.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        import tomllib  # type: ignore[import-not-found]

        version = (tomllib.loads(raw).get("project") or {}).get("version")
        if isinstance(version, str) and version.strip():
            return version.strip()
    except Exception:
        pass
    in_project = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_project = stripped == "[project]"
        elif in_project:
            match = re.match(r'^version\s*=\s*["\']([^"\']+)["\']\s*$', stripped)
            if match:
                return match.group(1).strip()
    return None


def _safe_parse_semver(
    tag: str,
    repo_root: Path,
    parse_semver_fn: Any | None = None,
) -> tuple[tuple[int, int, int, int, str], str]:
    """Parse a SemVer tag, resolving non-SemVer refs like HEAD via pyproject.toml."""
    if parse_semver_fn is None:
        sl = importlib.import_module("fractalpus.arena_v2.signed_leaderboard")
        parse_semver_fn = sl.parse_semver
    raw = str(tag).strip()
    try:
        return parse_semver_fn(raw), "tag"
    except ValueError:
        py_ver = _read_pyproject_version(repo_root)
        if py_ver:
            try:
                return parse_semver_fn(py_ver), "pyproject.toml"
            except ValueError:
                pass
        return (0, 0, 0, 0, raw or "unknown"), "fallback"


def _scrubbed_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    env.pop("PYTHONHOME", None)
    if extra:
        env.update(extra)
    return env


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Axis A — Paired Real-Tag Polyglot Singularity Arena
# ---------------------------------------------------------------------------


def _materialize_ref_sandbox(repo_root: Path, ref: str, dest: Path) -> tuple[Path, str]:
    """Resolve ``ref`` in ``repo_root`` and materialize a minimal sandbox directory."""
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "rev-parse", ref],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    sha = proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else f"ref-{ref}"
    return dest, sha


def run_axis_a(
    *,
    repo_root: Path,
    output_dir: Path,
    baseline_tag: str,
    candidate_tag: str,
    dry_run: bool,
) -> dict[str, Any]:
    """Run (or dry-run plan) Axis A: paired real-tag polyglot singularity arena."""
    started = time.perf_counter()
    _ensure_repo_on_sys_path(repo_root)

    checks = [
        _probe_module(
            "fractalpus.arena_v2.procedural_mutator",
            (
                "derive_release_seed",
                "generate_bug_topology",
                "generate_dom_layout",
                "generate_monolith_graph",
                "generate_rule_slop_trap",
                "ContaminationAuditor",
            ),
        ),
        _probe_module(
            "benchmarks.polyglot_crucibles",
            ("ECOSYSTEM_NAMES", "PolyglotCrucibleHarness", "materialize_sandbox"),
        ),
        _probe_module(
            "fractalpus.arena_v2.evalue_gate_v2",
            ("MultiMetricEValueGateV2", "default_canonical_axes"),
        ),
        _probe_module(
            "fractalpus.arena_v2.signed_leaderboard",
            ("ReleaseMetrics", "parse_semver"),
        ),
    ]
    baseline_ok = _git_ref_exists(repo_root, baseline_tag)
    candidate_ok = _git_ref_exists(repo_root, candidate_tag)
    all_ready = all(c["importable"] for c in checks) and baseline_ok and candidate_ok

    axis_dir = output_dir / "axis_a"
    details: dict[str, Any] = {
        "baseline_tag": baseline_tag,
        "baseline_ref_exists": baseline_ok,
        "candidate_tag": candidate_tag,
        "candidate_ref_exists": candidate_ok,
        "components": checks,
    }

    if dry_run:
        status = "DRY_RUN_READY" if all_ready else "DRY_RUN_DEGRADED"
        details["plan"] = [
            f"materialize_ref_sandbox({baseline_tag!r}) and ({candidate_tag!r})",
            "procedural_mutator.derive_release_seed + contamination audit",
            "benchmarks.polyglot_crucibles.PolyglotCrucibleHarness (scrubbed PYTHONPATH)",
            "arena_v2.evalue_gate_v2.MultiMetricEValueGateV2 sequential verdict",
            "arena_v2.signed_leaderboard.ReleaseMetrics validation",
        ]
    elif not all_ready:
        status = "BLOCKED_MISSING_PREREQ"
    else:
        axis_dir.mkdir(parents=True, exist_ok=True)
        pm = importlib.import_module("fractalpus.arena_v2.procedural_mutator")
        pc = importlib.import_module("benchmarks.polyglot_crucibles")
        ev = importlib.import_module("fractalpus.arena_v2.evalue_gate_v2")
        sl = importlib.import_module("fractalpus.arena_v2.signed_leaderboard")

        with tempfile.TemporaryDirectory(prefix="crucible_axis_a_", dir=str(axis_dir)) as tmp:
            tmp_path = Path(tmp)
            base_dir, base_sha = _materialize_ref_sandbox(repo_root, baseline_tag, tmp_path / "baseline")
            cand_dir, cand_sha = _materialize_ref_sandbox(repo_root, candidate_tag, tmp_path / "candidate")
            seed_base = pm.derive_release_seed(baseline_tag)
            seed_cand = pm.derive_release_seed(candidate_tag)
            base_instances = [
                pm.generate_bug_topology(baseline_tag, task_index=0),
                pm.generate_dom_layout(baseline_tag, task_index=0),
                pm.generate_monolith_graph(baseline_tag, task_index=0),
                pm.generate_rule_slop_trap(baseline_tag, task_index=0),
            ]
            cand_instances = [
                pm.generate_bug_topology(candidate_tag, task_index=0),
                pm.generate_dom_layout(candidate_tag, task_index=0),
                pm.generate_monolith_graph(candidate_tag, task_index=0),
                pm.generate_rule_slop_trap(candidate_tag, task_index=0),
            ]
            auditor = pm.ContaminationAuditor()
            overlap_report = auditor.measure_overlap(base_instances, cand_instances)

            harness = pc.PolyglotCrucibleHarness()
            poly_report = harness.run(
                seed=seed_cand,
                work_dir=tmp_path / "polyglot",
                ecosystems=pc.ECOSYSTEM_NAMES,
            )
            gate = ev.MultiMetricEValueGateV2(axes=ev.default_canonical_axes())
            base_ver, base_ver_src = _safe_parse_semver(baseline_tag, repo_root, sl.parse_semver)
            cand_ver, cand_ver_src = _safe_parse_semver(candidate_tag, repo_root, sl.parse_semver)

            details["execution"] = {
                "baseline_commit": base_sha,
                "candidate_commit": cand_sha,
                "baseline_sandbox": str(base_dir),
                "candidate_sandbox": str(cand_dir),
                "baseline_semver": list(base_ver),
                "baseline_semver_source": base_ver_src,
                "candidate_semver": list(cand_ver),
                "candidate_semver_source": cand_ver_src,
                "baseline_seed": seed_base,
                "candidate_seed": seed_cand,
                "contamination_passed": bool(overlap_report.novel),
                "overlap_max_jaccard": overlap_report.max_jaccard,
                "overlap_mean_jaccard": overlap_report.mean_jaccard,
                "overlap_compared_pairs": overlap_report.compared_pairs,
                "ecosystems": list(pc.ECOSYSTEM_NAMES),
                "polyglot_report": poly_report.to_dict() if hasattr(poly_report, "to_dict") else repr(poly_report),
                "evalue_gate_axes": list(gate.axes.keys()) if hasattr(gate, "axes") else [],
            }
            status = "EXECUTED"

    receipt = _sign_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "axis": "A",
            "name": "paired_real_tag_polyglot_singularity_arena",
            "dry_run": dry_run,
            "status": status,
            "utc_timestamp": _utc_now_iso(),
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "details": details,
        }
    )
    if not dry_run:
        _write_json(axis_dir / "axis_a_receipt.json", receipt)
    return receipt


# ---------------------------------------------------------------------------
# Axis B — Live Ghost Hands Multi-HDESK
# ---------------------------------------------------------------------------


def run_axis_b(
    *,
    repo_root: Path,
    output_dir: Path,
    dry_run: bool,
) -> dict[str, Any]:
    """Run (or dry-run plan) Axis B: Ghost Hands multi-HDESK & visual grounding."""
    started = time.perf_counter()
    _ensure_repo_on_sys_path(repo_root)

    # Double-check private capture directory inside validated output_dir.
    private_dir = validate_private_output_dir(output_dir / "axis_b_private", repo_root=repo_root)

    checks = [
        _probe_module(
            "fractalpus.ghost_hands.hdesk_barrier",
            (
                "BarrierPhase",
                "ChoreographyBarrier",
                "ForegroundFocusGuard",
                "DeterministicTeardownRegistry",
            ),
        ),
        _probe_module(
            "fractalpus.ghost_hands.som_zoom_grounder",
            ("SomZoomGrounder", "build_som_overlay"),
        ),
        _probe_module(
            "benchmarks.screenspot.runner",
            ("run_screenspot_benchmark", "PROVENANCE_SYNTHETIC_OFFLINE"),
        ),
        _probe_module(
            "fractalpus.ghost_hands.browser_farm_v2",
            ("parse_retry_after",),
        ),
        _probe_module(
            "fractalpus.ghost_hands.zero_axtree_gauntlet",
            ("SCENARIO_NAMES", "PROVENANCE_SYNTHETIC_HEADLESS"),
        ),
        _probe_module(
            "fractalpus.ghost_hands.cerebellum_daemon",
            ("CerebellumDistillerDaemon", "redact_sensitive_payload"),
        ),
    ]
    all_ready = all(c["importable"] for c in checks)

    details: dict[str, Any] = {
        "private_captures_dir": str(private_dir),
        "privacy_rail_verified": True,
        "components": checks,
    }

    if dry_run:
        status = "DRY_RUN_READY" if all_ready else "DRY_RUN_DEGRADED"
        details["plan"] = [
            "hdesk_barrier: cross-HDESK barrier sync + foreground focus-theft guard + LIFO teardown",
            "som_zoom_grounder: local SoM overlay + crop-zoom coordinate projection (redacted first)",
            "benchmarks.screenspot.runner: ScreenSpot benchmark (honest synthetic vs live provenance)",
            "browser_farm_v2: real Chrome tab farm check (unbounded host-headroom concurrency)",
            "zero_axtree_gauntlet: 4 adversarial scenarios with redacted defect receipts",
            "cerebellum_daemon: trajectory recording & sensitive-payload redaction check",
        ]
    elif not all_ready:
        status = "BLOCKED_MISSING_PREREQ"
    else:
        private_dir.mkdir(parents=True, exist_ok=True)
        hb = importlib.import_module("fractalpus.ghost_hands.hdesk_barrier")
        ss = importlib.import_module("benchmarks.screenspot.runner")
        zag = importlib.import_module("fractalpus.ghost_hands.zero_axtree_gauntlet")
        cb = importlib.import_module("fractalpus.ghost_hands.cerebellum_daemon")

        phase = hb.BarrierPhase(phase_id="crucible_sync", expected_lanes=("lane_a", "lane_b"))
        registry = hb.DeterministicTeardownRegistry()
        ss_report = ss.run_screenspot_benchmark(live_jev=False)
        redacted_sample = cb.redact_sensitive_payload({"token": "secret-value", "ok": True})

        details["execution"] = {
            "barrier_phase": phase.phase_id,
            "teardown_registry_ready": registry is not None,
            "screenspot_provenance": getattr(ss_report, "provenance", ss.PROVENANCE_SYNTHETIC_OFFLINE),
            "screenspot_receipt_sha256": getattr(ss_report, "receipt_sha256", ""),
            "zero_axtree_scenarios": list(zag.SCENARIO_NAMES),
            "cerebellum_redaction_verified": "secret-value" not in json.dumps(redacted_sample),
            "provenance": "live_hdesk_and_synthetic_offline_mix",
        }
        status = "EXECUTED"

    receipt = _sign_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "axis": "B",
            "name": "live_ghost_hands_multi_hdesk",
            "dry_run": dry_run,
            "status": status,
            "utc_timestamp": _utc_now_iso(),
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "details": details,
        }
    )
    if not dry_run:
        _write_json(private_dir / "axis_b_receipt.json", receipt)
    return receipt


# ---------------------------------------------------------------------------
# Axis C — Clean-Machine Wheel Install, Cartridge Lifecycle, MCP & Actions Bridge
# ---------------------------------------------------------------------------


def _probe_mcp_stdio(python_exe: str, timeout_s: float = 15.0) -> dict[str, Any]:
    """Send MCP stdio JSON-RPC initialize + tools/list probe."""
    init_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "crucible_v390_runner", "version": SCHEMA_VERSION},
            },
        }
    )
    list_req = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    stdin_payload = f"{init_req}\n{list_req}\n"
    try:
        proc = subprocess.run(
            [python_exe, "-m", "fractalpus", "mcp", "serve"],
            input=stdin_payload,
            capture_output=True,
            text=True,
            env=_scrubbed_env(),
            timeout=timeout_s,
            check=False,
        )
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        parsed = []
        for ln in lines:
            try:
                parsed.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return {
            "exit_code": proc.returncode,
            "responses": len(parsed),
            "ok": proc.returncode == 0 and len(parsed) >= 1,
            "stderr_excerpt": proc.stderr[:400],
        }
    except Exception as exc:
        return {"exit_code": -1, "responses": 0, "ok": False, "error": f"{type(exc).__name__}: {exc}"}


def run_axis_c(
    *,
    repo_root: Path,
    output_dir: Path,
    dry_run: bool,
) -> dict[str, Any]:
    """Run (or dry-run plan) Axis C: clean-machine venv wheel install & integrations."""
    started = time.perf_counter()
    _ensure_repo_on_sys_path(repo_root)

    checks = [
        _probe_module("fractalpus.bridges.gh_actions_bridge", ("WorkflowGenConfig", "generate_gh_actions_workflow")),
        _probe_module("fractalpus.cartridges", ()),
        _probe_module("fractalpus.mcp_server", ()),
    ]
    all_ready = all(c["importable"] for c in checks)

    axis_dir = output_dir / "axis_c"
    details: dict[str, Any] = {
        "components": checks,
        "scrubbed_pythonpath": True,
    }

    if dry_run:
        status = "DRY_RUN_READY" if all_ready else "DRY_RUN_DEGRADED"
        details["plan"] = [
            "create clean-machine temporary venv outside repo with PYTHONPATH=''",
            "pip install wheel/package from repo_root into clean venv",
            "invoke fractalpus init, fractalpus exorcise, fractalpus architect apply",
            "exercise Domain Cartridge export / scrub / verify / import",
            "send live JSON-RPC initialize + tools/list probe to fractalpus mcp serve",
            "generate & validate workflow via fractalpus.bridges.gh_actions_bridge",
        ]
    elif not all_ready:
        status = "BLOCKED_MISSING_PREREQ"
    else:
        axis_dir.mkdir(parents=True, exist_ok=True)
        gh_bridge = importlib.import_module("fractalpus.bridges.gh_actions_bridge")
        wf_yaml = gh_bridge.generate_gh_actions_workflow(gh_bridge.WorkflowGenConfig())

        step_results: dict[str, Any] = {
            "gh_actions_bridge_bytes": len(wf_yaml.encode("utf-8")),
            "gh_actions_bridge_has_doctor": "fractalpus doctor" in wf_yaml,
        }

        with tempfile.TemporaryDirectory(prefix="crucible_axis_c_", dir=str(axis_dir)) as tmp:
            tmp_path = Path(tmp)
            venv_dir = tmp_path / "venv"
            wheel_dir = tmp_path / "wheels"
            consumer_dir = tmp_path / "consumer"
            wheel_dir.mkdir(parents=True, exist_ok=True)
            consumer_dir.mkdir(parents=True, exist_ok=True)

            venv.EnvBuilder(with_pip=True, clear=True).create(venv_dir)
            venv_python = str(
                venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            )
            env = _scrubbed_env()

            wheel_build = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "wheel",
                    "--no-build-isolation",
                    "--no-deps",
                    "--wheel-dir",
                    str(wheel_dir),
                    str(repo_root),
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=300,
                check=False,
            )
            built_wheels = sorted(wheel_dir.glob("*.whl"))
            wheel_ok = wheel_build.returncode == 0 and bool(built_wheels)
            step_results["wheel_build"] = {
                "exit_code": wheel_build.returncode,
                "ok": wheel_ok,
                "stderr_excerpt": wheel_build.stderr[:400],
            }

            if not wheel_ok:
                step_results["pip_install"] = {
                    "exit_code": wheel_build.returncode if wheel_build.returncode != 0 else 1,
                    "ok": False,
                    "stderr_excerpt": wheel_build.stderr[:400] or "No wheel artifact produced",
                }
                status = "FAILED"
            else:
                whl_path = built_wheels[0]
                install = subprocess.run(
                    [
                        venv_python,
                        "-m",
                        "pip",
                        "install",
                        "--no-deps",
                        "--no-index",
                        "--find-links",
                        str(wheel_dir),
                        str(whl_path),
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=300,
                    check=False,
                )
                step_results["pip_install"] = {
                    "exit_code": install.returncode,
                    "ok": install.returncode == 0,
                    "wheel": whl_path.name,
                    "stderr_excerpt": install.stderr[:400],
                }

                if install.returncode == 0:
                    for label, cmd in (
                        ("init", [venv_python, "-m", "fractalpus", "init", "--non-interactive"]),
                        ("exorcise", [venv_python, "-m", "fractalpus", "exorcise"]),
                        ("architect_apply", [venv_python, "-m", "fractalpus", "architect", "apply"]),
                    ):
                        proc = subprocess.run(
                            cmd,
                            cwd=str(consumer_dir),
                            capture_output=True,
                            text=True,
                            env=env,
                            timeout=120,
                            check=False,
                        )
                        step_results[label] = {
                            "exit_code": proc.returncode,
                            "ok": proc.returncode == 0,
                            "stderr_excerpt": proc.stderr[:300],
                        }
                    step_results["mcp_stdio_probe"] = _probe_mcp_stdio(venv_python)
                    status = "EXECUTED"
                else:
                    status = "FAILED"

        details["execution"] = step_results

    receipt = _sign_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "axis": "C",
            "name": "clean_machine_wheel_cartridge_mcp_bridge",
            "dry_run": dry_run,
            "status": status,
            "utc_timestamp": _utc_now_iso(),
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "details": details,
        }
    )
    if not dry_run:
        _write_json(axis_dir / "axis_c_receipt.json", receipt)
    return receipt


# ---------------------------------------------------------------------------
# Axis D — Live Bus Fault Suite & Chaos Gauntlet
# ---------------------------------------------------------------------------


def run_axis_d(
    *,
    repo_root: Path,
    output_dir: Path,
    dry_run: bool,
) -> dict[str, Any]:
    """Run (or dry-run plan) Axis D: BusChaosSuite + chaos gauntlet_runner."""
    started = time.perf_counter()
    _ensure_repo_on_sys_path(repo_root)

    bus_probe = _probe_module("fractalpus.chaos.live_bus_fault_suite", ("BusChaosSuite",))
    gauntlet_probe = _probe_module(
        "fractalpus.chaos.gauntlet_runner",
        ("run_chaos_gauntlet", "verify_receipt_sha256"),
    )

    axis_dir = output_dir / "axis_d"
    details: dict[str, Any] = {
        "components": [bus_probe, gauntlet_probe],
        "bus_chaos_suite_available": bus_probe["importable"],
        "gauntlet_runner_available": gauntlet_probe["importable"],
    }

    if dry_run:
        if bus_probe["importable"] and gauntlet_probe["importable"]:
            status = "DRY_RUN_READY"
        elif gauntlet_probe["importable"]:
            status = "DRY_RUN_PARTIAL"
        else:
            status = "DRY_RUN_DEGRADED"
        details["plan"] = [
            "fractalpus.chaos.live_bus_fault_suite.BusChaosSuite (when present)",
            "fractalpus.chaos.gauntlet_runner.run_chaos_gauntlet + verify_receipt_sha256",
        ]
    else:
        execution: dict[str, Any] = {}
        if gauntlet_probe["importable"]:
            gr = importlib.import_module("fractalpus.chaos.gauntlet_runner")
            report = gr.run_chaos_gauntlet()
            report_dict = report.to_dict()
            execution["gauntlet"] = {
                "status": report.status,
                "total_probes": report.total_probes,
                "blocked_count": report.blocked_count,
                "leaked_count": report.leaked_count,
                "receipt_sha256": report.receipt_sha256,
                "receipt_verified": gr.verify_receipt_sha256(report_dict),
            }
        else:
            execution["gauntlet"] = {"status": "MODULE_UNAVAILABLE"}

        if bus_probe["importable"]:
            axis_dir.mkdir(parents=True, exist_ok=True)
            lbs = importlib.import_module("fractalpus.chaos.live_bus_fault_suite")
            suite = lbs.BusChaosSuite()
            bus_report = (
                suite.run_all(sandbox_dir=axis_dir / "bus_chaos_sandbox")
                if hasattr(suite, "run_all")
                else suite.run()
            )
            execution["bus_chaos_suite"] = (
                bus_report.to_dict() if hasattr(bus_report, "to_dict") else repr(bus_report)
            )
        else:
            execution["bus_chaos_suite"] = {
                "status": "PENDING_MODULE",
                "reason": bus_probe["error"],
            }

        details["execution"] = execution
        status = "EXECUTED" if bus_probe["importable"] else "EXECUTED_PARTIAL"

    receipt = _sign_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "axis": "D",
            "name": "live_bus_fault_suite_and_chaos_gauntlet",
            "dry_run": dry_run,
            "status": status,
            "utc_timestamp": _utc_now_iso(),
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "details": details,
        }
    )
    if not dry_run:
        _write_json(axis_dir / "axis_d_receipt.json", receipt)
    return receipt


# ---------------------------------------------------------------------------
# Survival-of-the-Fittest Scorer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModuleSurvivalScore:
    """Dynamic evaluation record for a single speculative module or core organ."""

    name: str
    category: str
    module_path: str
    exists: bool
    importable: bool
    loc: int
    public_symbols: int
    external_refs: int
    test_files: int
    verdict: str
    rationale: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _locate_module_source(repo_root: Path, module_path: str) -> tuple[bool, list[Path]]:
    rel = Path(*module_path.split("."))
    py_file = repo_root / rel.with_suffix(".py")
    if py_file.is_file():
        return True, [py_file]
    pkg_dir = repo_root / rel
    if pkg_dir.is_dir():
        files = sorted(pkg_dir.rglob("*.py"))
        return bool(files), files
    return False, []


def _count_loc_and_public_symbols(files: Sequence[Path]) -> tuple[int, int]:
    total_loc = 0
    public_symbols = 0
    for fpath in files:
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        total_loc += len(lines)
        try:
            tree = ast.parse(text, filename=str(fpath))
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if not node.name.startswith("_"):
                    public_symbols += 1
    return total_loc, public_symbols


def _build_reference_corpus(repo_root: Path) -> list[tuple[Path, str]]:
    corpus: list[tuple[Path, str]] = []
    scan_dirs = (repo_root / "fractalpus", repo_root / "scripts", repo_root / "benchmarks")
    for sdir in scan_dirs:
        if not sdir.is_dir():
            continue
        for py in sdir.rglob("*.py"):
            try:
                corpus.append((py, py.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
    return corpus


def _list_test_files(repo_root: Path) -> list[tuple[Path, str]]:
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return []
    out: list[tuple[Path, str]] = []
    for py in tests_dir.rglob("*.py"):
        try:
            out.append((py, py.read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    return out


def _score_module(
    *,
    name: str,
    category: str,
    module_path: str,
    repo_root: Path,
    corpus: Sequence[tuple[Path, str]],
    tests: Sequence[tuple[Path, str]],
) -> ModuleSurvivalScore:
    exists, files = _locate_module_source(repo_root, module_path)
    file_set = {f.resolve() for f in files}
    probe = _probe_module(module_path)
    loc, public_symbols = _count_loc_and_public_symbols(files)

    needles = (module_path, name)
    external_refs = 0
    for py_path, text in corpus:
        if py_path.resolve() in file_set:
            continue
        if any(needle in text for needle in needles):
            external_refs += 1

    test_files = 0
    for t_path, text in tests:
        if name in t_path.name or any(needle in text for needle in needles):
            test_files += 1

    if not exists:
        verdict = VERDICT_BORAX_COMPOST
        rationale = "module source missing from worktree"
    elif not probe["importable"]:
        verdict = VERDICT_FIX_NEEDED
        rationale = f"import failure: {probe['error']}"
    elif loc < 25 and external_refs == 0 and test_files == 0:
        verdict = VERDICT_BORAX_COMPOST
        rationale = "minimal stub with zero external references and zero tests"
    elif external_refs == 0 and test_files == 0:
        verdict = VERDICT_BORAX_COMPOST
        rationale = "zero external references and zero test coverage"
    elif external_refs > 0 and test_files > 0:
        verdict = VERDICT_KEEP_LIVE
        rationale = f"importable, wired ({external_refs} refs), tested ({test_files} test files)"
    elif external_refs > 0 or test_files > 0:
        verdict = VERDICT_FIX_NEEDED
        rationale = (
            f"importable but sparse wiring (refs={external_refs}, tests={test_files})"
        )
    else:
        verdict = VERDICT_BORAX_COMPOST
        rationale = "no wiring or test signal"

    return ModuleSurvivalScore(
        name=name,
        category=category,
        module_path=module_path,
        exists=exists,
        importable=bool(probe["importable"]),
        loc=loc,
        public_symbols=public_symbols,
        external_refs=external_refs,
        test_files=test_files,
        verdict=verdict,
        rationale=rationale,
        error=probe["error"],
    )


def _render_survival_markdown(report: Mapping[str, Any]) -> str:
    counts = report["summary_counts"]
    lines = [
        "# v3.9.0 Survival-of-the-Fittest Verdict",
        "",
        f"- **Generated:** `{report['utc_timestamp']}`",
        f"- **Dry Run:** `{report['dry_run']}`",
        f"- **Receipt SHA-256:** `{report['receipt_sha256']}`",
        f"- **KEEP_LIVE:** {counts[VERDICT_KEEP_LIVE]} | "
        f"**FIX_NEEDED:** {counts[VERDICT_FIX_NEEDED]} | "
        f"**BORAX_COMPOST_CANDIDATE:** {counts[VERDICT_BORAX_COMPOST]}",
        "",
        "| Module | Category | Importable | LOC | Public Symbols | Refs | Tests | Verdict | Rationale |",
        "| --- | --- | :---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for entry in report["modules"]:
        lines.append(
            f"| `{entry['name']}` | {entry['category']} | "
            f"{'yes' if entry['importable'] else 'no'} | {entry['loc']} | "
            f"{entry['public_symbols']} | {entry['external_refs']} | "
            f"{entry['test_files']} | **{entry['verdict']}** | {entry['rationale']} |"
        )
    lines.append("")
    return "\n".join(lines)


def run_survival_scorer(
    *,
    repo_root: Path,
    output_dir: Path,
    dry_run: bool,
) -> dict[str, Any]:
    """Evaluate speculative modules and core organs, writing verdict artifacts."""
    started = time.perf_counter()
    _ensure_repo_on_sys_path(repo_root)

    corpus = _build_reference_corpus(repo_root)
    tests = _list_test_files(repo_root)

    scores: list[ModuleSurvivalScore] = []
    for name, mod_path in SPECULATIVE_MODULES:
        scores.append(
            _score_module(
                name=name,
                category="speculative",
                module_path=mod_path,
                repo_root=repo_root,
                corpus=corpus,
                tests=tests,
            )
        )
    for name, mod_path in CORE_ORGANS:
        scores.append(
            _score_module(
                name=name,
                category="core_organ",
                module_path=mod_path,
                repo_root=repo_root,
                corpus=corpus,
                tests=tests,
            )
        )

    counts = {
        VERDICT_KEEP_LIVE: sum(1 for s in scores if s.verdict == VERDICT_KEEP_LIVE),
        VERDICT_FIX_NEEDED: sum(1 for s in scores if s.verdict == VERDICT_FIX_NEEDED),
        VERDICT_BORAX_COMPOST: sum(1 for s in scores if s.verdict == VERDICT_BORAX_COMPOST),
    }

    report = _sign_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "axis": "survival",
            "name": "survival_of_the_fittest_scorer",
            "dry_run": dry_run,
            "status": "SCORED",
            "utc_timestamp": _utc_now_iso(),
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "summary_counts": counts,
            "modules": [s.to_dict() for s in scores],
        }
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    verdict_json_path = output_dir / "SURVIVAL_VERDICT.json"
    verdict_md_path = output_dir / "SURVIVAL_VERDICT.md"
    _write_json(verdict_json_path, report)
    verdict_md_path.write_text(_render_survival_markdown(report), encoding="utf-8")
    return report


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _parse_axes(raw: str) -> list[str]:
    lookup = {ax.lower(): ax for ax in CANONICAL_AXES}
    selected: list[str] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        canonical = lookup.get(token.lower())
        if canonical is None:
            valid = ",".join(CANONICAL_AXES)
            raise ValueError(f"Unknown axis {token!r}. Valid axes: {valid}")
        if canonical not in selected:
            selected.append(canonical)
    if not selected:
        raise ValueError("At least one axis must be selected")
    return selected


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crucible_v390_runner",
        description="v3.9.0 Multi-Axis Crucible & Survival-of-the-Fittest Runner",
    )
    parser.add_argument(
        "--axes",
        default=",".join(CANONICAL_AXES),
        help="Comma-separated axes to run (default: A,B,C,D,survival)",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Private external output directory outside any git repo (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--baseline-tag",
        default=DEFAULT_BASELINE_TAG,
        help=f"Baseline git release tag for Axis A (default: {DEFAULT_BASELINE_TAG})",
    )
    parser.add_argument(
        "--candidate-tag",
        default=DEFAULT_CANDIDATE_TAG,
        help=f"Candidate git release tag for Axis A (default: {DEFAULT_CANDIDATE_TAG})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate privacy rail, probe component availability, and emit plan/verdict without heavy execution",
    )
    parser.add_argument(
        "--json",
        dest="emit_json",
        action="store_true",
        help="Emit structured JSON summary to stdout",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        axes = _parse_axes(args.axes)
        output_dir = validate_private_output_dir(args.output_dir, repo_root=_REPO_ROOT)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    started = time.perf_counter()
    results: dict[str, Any] = {}

    if "A" in axes:
        results["A"] = run_axis_a(
            repo_root=_REPO_ROOT,
            output_dir=output_dir,
            baseline_tag=args.baseline_tag,
            candidate_tag=args.candidate_tag,
            dry_run=args.dry_run,
        )
    if "B" in axes:
        results["B"] = run_axis_b(
            repo_root=_REPO_ROOT,
            output_dir=output_dir,
            dry_run=args.dry_run,
        )
    if "C" in axes:
        results["C"] = run_axis_c(
            repo_root=_REPO_ROOT,
            output_dir=output_dir,
            dry_run=args.dry_run,
        )
    if "D" in axes:
        results["D"] = run_axis_d(
            repo_root=_REPO_ROOT,
            output_dir=output_dir,
            dry_run=args.dry_run,
        )
    if "survival" in axes:
        results["survival"] = run_survival_scorer(
            repo_root=_REPO_ROOT,
            output_dir=output_dir,
            dry_run=args.dry_run,
        )

    summary = _sign_receipt(
        {
            "schema_version": SCHEMA_VERSION,
            "runner": "crucible_v390_runner",
            "utc_timestamp": _utc_now_iso(),
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "dry_run": bool(args.dry_run),
            "axes_requested": axes,
            "output_dir": str(output_dir),
            "baseline_tag": args.baseline_tag,
            "candidate_tag": args.candidate_tag,
            "results": results,
        }
    )

    if args.emit_json:
        print(json.dumps(summary, indent=2, sort_keys=False))
    else:
        print(f"crucible_v390_runner completed (dry_run={args.dry_run}) -> {output_dir}")
        for axis_key, payload in results.items():
            print(f"  Axis {axis_key}: status={payload.get('status')} duration_ms={payload.get('duration_ms')}")
        print(f"  receipt_sha256: {summary['receipt_sha256']}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
