"""Hermetic regression tests for W6 Crucible v3.1.0 fixes (Ticket #1687 / Epic #1684).

Covers:
1. Linked-worktree torture matrix (W1-W5) using real ``git init`` + ``git worktree add``:
   - W1: Untracked primary ``.ops/`` inheritance across status_reader, doctor, graveyard_graph.
   - W2: Nested subdirectories (including a nested ``.ops/`` dir without ``.git``).
   - W3: Worktree-local override precedence for MISSION.json / fractalpus.json with fallback
     inheritance for non-overridden files like CURRENT.md.
   - W4: Detached HEAD linked worktree support across all readers/checks.
   - W5: Graveyard writes from a linked worktree route to primary ``.ops/graveyard.jsonl``
     leaving zero untracked files in ``wt/.ops/`` so ``git worktree remove`` exits 0.
2. ``status_reader.read_status(wt)`` latency check (``read_ms < 200.0``).
3. Windows CRLF SmartScripts SHA-256 integrity (#1676) in both primary repo and linked worktree,
   plus tamper detection returning ``sha256_mismatch``.
4. Live cost telemetry in ``status_reader``:
   - Empty repo -> ``total_usd is None``, ``total_cost_usd == 0.0``, Dad-mode says
     ``no spend recorded`` & ``unmeasured``, no ``$0.00``.
   - Hosted Jev API ``cost_usd_est`` summation (sub-cent ``0.0042``, ultra-small
     ``4.4e-07 + 8.64e-06``, cached ``0.0``) + ``$0`` SmartScript receipts -> truthful
     ``Jev API`` and ``$0 SmartScript(s)`` labels, never ``local Jev`` or ``$0 Jev``.
   - Populated ``budget_ledger.db`` (``window_spend`` + ``reservations``) + hosted Jev API
     spend -> sums accurately into ``total_cost_usd``, no double-counting, zero
     ``-wal``/``-shm`` files created.
   - Untouched initialized ``budget_ledger.db`` with ``('org_bus', 'global', '0')`` -> no false spend.
   - Corrupt ``budget_ledger.db``, ``jev_receipts.jsonl``, ``exec_receipts.jsonl`` -> graceful fallback.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus import doctor, status_reader as sr  # noqa: E402
from fractalpus.budget.ledger import BudgetLedger  # noqa: E402
from scripts import config_loader, graveyard_graph  # noqa: E402

OPS_DEPENDENT_DOCTOR_CHECKS = (
    "lease.ops_expired",
    "lease.heterarchy_audit",
    "parity.ops_lock_json",
    "shifts.orphaned_cards",
    "train.hygiene",
    "config.schema_valid",
    "config.banned_models",
    "config.local_gitignored",
    "ops.state_files",
    "smartscripts.integrity",
)


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test hermetic with respect to ambient Fractalpus env vars."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "isolated_user_cfg.json"))
    monkeypatch.setenv("FRACTALPUS_UPGRADE_LOCK", str(tmp_path / "no_upgrade.lock"))
    for var in (
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_MODEL_LOCK",
        "FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT",
        "FRACTALPUS_OPS_RUNTIME_DIR",
        "FRACTALPUS_CURRENT_STATE_PATH",
        "FRACTALPUS_SHIFTS_DIR",
        "FRACTALPUS_WORKTREE_ROOT",
        "FRACTALPUS_GITHUB_REPO",
        "NO_COLOR",
    ):
        monkeypatch.delenv(var, raising=False)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed (rc={proc.returncode})\n"
            f"stdout={proc.stdout}\nstderr={proc.stderr}"
        )
    return proc


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _write_smartscript(
    ops_dir: Path,
    name: str,
    lf_body: bytes,
    *,
    crlf: bool = False,
) -> tuple[Path, str]:
    ss_dir = ops_dir / "smartscripts" / name
    ss_dir.mkdir(parents=True, exist_ok=True)
    expected_sha = hashlib.sha256(lf_body).hexdigest()
    disk_bytes = lf_body.replace(b"\n", b"\r\n") if crlf else lf_body
    script_path = ss_dir / "v1_script.py"
    script_path.write_bytes(disk_bytes)
    _write_json(
        ss_dir / "v1.manifest.json",
        {
            "schema_version": "1.0",
            "name": name,
            "sha256": expected_sha,
        },
    )
    return script_path, expected_sha


def _create_git_repo_with_untracked_ops(
    base: Path,
    *,
    mission_title: str = "Primary Crucible Mission",
    smartscript_crlf: bool = False,
) -> Path:
    """Create a real git repo with committed app files and untracked .ops/ state."""
    primary = base / "primary_repo"
    primary.mkdir(parents=True, exist_ok=True)

    _git(primary, "init", "-b", "main")
    _git(primary, "config", "user.name", "Crucible Tester")
    _git(primary, "config", "user.email", "crucible@example.invalid")
    _git(primary, "config", "core.autocrlf", "false")

    (primary / ".gitignore").write_text(".ops/\n", encoding="utf-8")
    (primary / "README.md").write_text("# Crucible Test Repo\n", encoding="utf-8")
    nested = primary / "services" / "billing" / "nested"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "handler.py").write_text("VALUE = 1\n", encoding="utf-8")

    _git(primary, "add", ".gitignore", "README.md", "services/billing/nested/handler.py")
    _git(primary, "commit", "-m", "initial commit")

    # Populate untracked .ops/ in primary repo only
    ops = primary / ".ops"
    _write_json(
        ops / "MISSION.json",
        {
            "schema_version": "1.0",
            "title": mission_title,
            "state": "active",
            "status": "active",
            "mission": mission_title,
            "objective": "Verify linked-worktree inheritance",
        },
    )
    (ops / "CURRENT.md").write_text("# Current Mission State\n\nPrimary current.\n", encoding="utf-8")
    _write_json(
        ops / "fractalpus.json",
        {
            "schema_version": "1.0",
            "models": {
                "l0": "gemini-4-neon-xhigh",
                "l1": "gemini-4-neon-high",
                "l2": "gemini-4-neon-high",
                "worker": "gemini-helium-high",
            },
            "github": {"repo": "example-org/crucible-test"},
        },
    )
    _write_json(
        ops / "fractalpus.lock.json",
        {
            "schema_version": "1.0",
            "installed_version": "3.1.0",
        },
    )
    _write_smartscript(
        ops,
        "alpha_helper",
        b"def run():\n    return 'ok'\n",
        crlf=smartscript_crlf,
    )
    return primary


def _add_worktree(
    primary: Path,
    wt_path: Path,
    *,
    branch: str = "feat/wt-test",
    detach: bool = False,
) -> Path:
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    if detach:
        _git(primary, "worktree", "add", "--detach", str(wt_path), "HEAD")
    else:
        _git(primary, "worktree", "add", "-b", branch, str(wt_path), "HEAD")
    return wt_path


def _check_map(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {chk["id"]: chk for chk in report["checks"]}


def _write_jsonl(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_basic_repo(tmp_path: Path, *, with_mission: bool = True) -> Path:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    if with_mission:
        _write_json(
            ops / "MISSION.json",
            {
                "schema_version": "1.0",
                "title": "Cost Telemetry Repo",
                "state": "active",
                "objective": "Verify honest cost reporting",
            },
        )
    return tmp_path


# ---------------------------------------------------------------------------
# 1. Linked-worktree torture matrix (W1-W5)
# ---------------------------------------------------------------------------


def test_w1_linked_worktree_inherits_untracked_primary_ops_full_parity(tmp_path: Path) -> None:
    primary = _create_git_repo_with_untracked_ops(tmp_path)
    wt = _add_worktree(primary, tmp_path / "wt_w1", branch="feat/w1")
    assert not (wt / ".ops").exists()

    assert config_loader.resolve_primary_repo_root(wt) == primary.resolve()
    assert config_loader.resolve_ops_root(wt) == (primary / ".ops").resolve()

    primary_status = sr.read_status(primary)
    wt_status = sr.read_status(wt)
    assert primary_status["exit_code"] == 0
    assert wt_status["exit_code"] == 0
    assert wt_status["mission"]["title"] == primary_status["mission"]["title"]
    assert wt_status["mission"]["state"] == "active"

    wt_dad = sr.format_dad(wt_status)
    assert "[STUCK]" not in wt_dad
    assert "Mission: Primary Crucible Mission (ACTIVE)" in wt_dad
    assert wt_status["read_ms"] < 200.0, f"status_reader latency exceeded SLO: {wt_status['read_ms']}ms"

    primary_checks = _check_map(doctor.run_doctor(primary))
    wt_checks = _check_map(doctor.run_doctor(wt))
    for cid in OPS_DEPENDENT_DOCTOR_CHECKS:
        assert primary_checks[cid]["status"] == "ok", f"primary {cid}: {primary_checks[cid]}"
        assert wt_checks[cid]["status"] == "ok", f"wt {cid}: {wt_checks[cid]}"

    assert graveyard_graph.resolve_graveyard_path(wt) == (primary / ".ops" / "graveyard.jsonl").resolve()
    assert graveyard_graph.resolve_graveyard_index_path(wt) == (
        primary / ".ops" / "graveyard_scars_index.json"
    ).resolve()
    discovered = graveyard_graph.discover_graveyard_paths(wt)
    assert discovered[0].resolve() == (primary / ".ops" / "graveyard.jsonl").resolve()
    assert not (wt / ".ops").exists()


def test_w2_nested_worktree_subdir_and_nested_ops_without_git(tmp_path: Path) -> None:
    primary = _create_git_repo_with_untracked_ops(tmp_path)
    wt = _add_worktree(primary, tmp_path / "wt_w2", branch="feat/w2")

    nested = wt / "services" / "billing" / "nested"
    assert nested.is_dir()
    assert config_loader.resolve_primary_repo_root(nested) == primary.resolve()
    assert config_loader.resolve_ops_root(nested) == (primary / ".ops").resolve()
    assert config_loader.resolve_ops_root(nested, filename="MISSION.json") == (primary / ".ops").resolve()

    # Edge case: intermediate nested directory contains a .ops folder without .git
    decoy = wt / "packages" / "decoy_pkg"
    (decoy / ".ops").mkdir(parents=True)
    deep = decoy / "src" / "leaf"
    deep.mkdir(parents=True)

    assert config_loader.resolve_primary_repo_root(deep) == primary.resolve()
    assert config_loader.resolve_ops_root(deep) == (primary / ".ops").resolve()


def test_w3_worktree_local_override_precedence_with_partial_inheritance(tmp_path: Path) -> None:
    primary = _create_git_repo_with_untracked_ops(tmp_path, mission_title="Primary Mission Title")
    wt = _add_worktree(primary, tmp_path / "wt_w3", branch="feat/w3")

    _write_json(
        wt / ".ops" / "MISSION.json",
        {
            "schema_version": "1.0",
            "title": "Worktree Override Mission",
            "state": "active",
            "objective": "Local worktree override",
        },
    )
    _write_json(
        wt / ".ops" / "fractalpus.json",
        {
            "schema_version": "1.0",
            "github": {"repo": "example-org/wt-override"},
        },
    )

    assert config_loader.resolve_ops_root(wt, filename="MISSION.json") == (wt / ".ops").resolve()
    assert config_loader.resolve_ops_root(wt, filename="fractalpus.json") == (wt / ".ops").resolve()
    assert config_loader.resolve_ops_root(wt, filename="CURRENT.md") == (primary / ".ops").resolve()

    wt_view = sr.read_status(wt)
    assert wt_view["exit_code"] == 0
    assert wt_view["mission"]["title"] == "Worktree Override Mission"
    sources = {item["name"]: item for item in wt_view["source_status"]}
    assert sources["MISSION.json"]["state"] == "ok"
    assert Path(sources["MISSION.json"]["path"]).resolve() == (wt / ".ops" / "MISSION.json").resolve()
    assert sources["fractalpus.json"]["state"] == "ok"
    assert Path(sources["fractalpus.json"]["path"]).resolve() == (wt / ".ops" / "fractalpus.json").resolve()
    assert sources["CURRENT.md"]["state"] == "ok"
    assert Path(sources["CURRENT.md"]["path"]).resolve() == (primary / ".ops" / "CURRENT.md").resolve()

    # Primary repo view must remain unaffected by the worktree override
    primary_view = sr.read_status(primary)
    assert primary_view["mission"]["title"] == "Primary Mission Title"


def test_w4_detached_head_linked_worktree(tmp_path: Path) -> None:
    primary = _create_git_repo_with_untracked_ops(tmp_path, mission_title="Detached Inheritance Mission")
    wt = _add_worktree(primary, tmp_path / "wt_w4_detached", detach=True)

    head_ref = _git(wt, "symbolic-ref", "-q", "HEAD", check=False)
    assert head_ref.returncode != 0

    assert config_loader.resolve_primary_repo_root(wt) == primary.resolve()
    assert config_loader.resolve_ops_root(wt) == (primary / ".ops").resolve()

    view = sr.read_status(wt)
    assert view["exit_code"] == 0
    assert view["mission"]["title"] == "Detached Inheritance Mission"
    assert view["read_ms"] < 200.0, f"detached status_reader too slow: {view['read_ms']}ms"

    checks = _check_map(doctor.run_doctor(wt))
    for cid in OPS_DEPENDENT_DOCTOR_CHECKS:
        assert checks[cid]["status"] == "ok", f"detached {cid}: {checks[cid]}"

    assert graveyard_graph.resolve_graveyard_path(wt) == (primary / ".ops" / "graveyard.jsonl").resolve()
    assert graveyard_graph.resolve_graveyard_index_path(wt) == (
        primary / ".ops" / "graveyard_scars_index.json"
    ).resolve()


def test_w5_graveyard_write_from_worktree_targets_primary_and_allows_clean_remove(
    tmp_path: Path,
) -> None:
    primary = _create_git_repo_with_untracked_ops(tmp_path)
    wt = _add_worktree(primary, tmp_path / "wt_w5", branch="feat/w5")

    expected_primary_gy = (primary / ".ops" / "graveyard.jsonl").resolve()
    assert graveyard_graph.resolve_graveyard_path(wt) == expected_primary_gy

    scar_entry = {
        "id": "scar-wt-w5-001",
        "schema_version": "2.0",
        "event": "scar",
        "summary": "Recorded from linked worktree without polluting wt/.ops",
        "hypothesis": "worktree graveyard writes route to primary .ops",
        "do_instead": "route default .ops paths through resolve_ops_root",
    }
    inserted = graveyard_graph.seed_graveyard_entry(scar_entry, repo_root=wt)
    assert inserted is True
    assert expected_primary_gy.is_file()
    assert not (wt / ".ops").exists()

    # Duplicate seed from primary repo confirms single shared ledger
    assert graveyard_graph.seed_graveyard_entry(scar_entry, repo_root=primary) is False
    loaded, warnings = graveyard_graph.load_graveyard_entries(expected_primary_gy)
    assert warnings == []
    assert any(item.get("id") == "scar-wt-w5-001" for item in loaded)

    # Removing the linked worktree without --force succeeds cleanly
    rm = _git(primary, "worktree", "remove", str(wt), check=False)
    assert rm.returncode == 0, f"git worktree remove failed: {rm.stderr}"
    assert not wt.exists()


# ---------------------------------------------------------------------------
# 2. Windows CRLF SmartScripts integrity (#1676)
# ---------------------------------------------------------------------------


def test_smartscripts_integrity_crlf_and_tamper_in_primary_and_worktree(tmp_path: Path) -> None:
    primary = _create_git_repo_with_untracked_ops(tmp_path, smartscript_crlf=True)
    wt = _add_worktree(primary, tmp_path / "wt_crlf", branch="feat/crlf")

    script_path = primary / ".ops" / "smartscripts" / "alpha_helper" / "v1_script.py"
    raw = script_path.read_bytes()
    assert b"\r\n" in raw

    # CRLF checkout matching LF manifest hash passes in both primary and linked worktree
    p_ok = doctor.run_doctor(primary, check="smartscripts.integrity")["checks"][0]
    w_ok = doctor.run_doctor(wt, check="smartscripts.integrity")["checks"][0]
    assert p_ok["status"] == "ok", f"primary crlf check failed: {p_ok}"
    assert w_ok["status"] == "ok", f"worktree crlf check failed: {w_ok}"

    # Tampering a single non-line-ending byte fails with sha256_mismatch in both repos
    script_path.write_bytes(raw.replace(b"'ok'", b"'no'", 1))
    p_bad = doctor.run_doctor(primary, check="smartscripts.integrity")["checks"][0]
    w_bad = doctor.run_doctor(wt, check="smartscripts.integrity")["checks"][0]
    assert p_bad["status"] == "error"
    assert w_bad["status"] == "error"
    assert "alpha_helper:sha256_mismatch" in p_bad["evidence"]["drifted"]
    assert "alpha_helper:sha256_mismatch" in w_bad["evidence"]["drifted"]


# ---------------------------------------------------------------------------
# 3. Live cost telemetry in status_reader
# ---------------------------------------------------------------------------


def _assert_no_forbidden_jev_labels(view: dict[str, Any]) -> None:
    """Enforce Honesty Gate: never emit misleading local/$0 Jev labels anywhere."""
    cost = view["cost"]
    assert "local_jev_calls" not in cost
    for key in ("jev_cost_usd", "ledger_spend_usd", "total_cost_usd", "jev_calls", "smartscript_runs"):
        assert key in cost, f"missing cost key: {key}"
    rendered = "\n".join(
        [
            sr.format_dad(view),
            sr.format_tree(view),
            sr.format_swarm(view),
            sr.format_verbose(view),
            sr.format_summary(view),
        ]
    )
    lowered = rendered.lower()
    assert "local jev" not in lowered
    assert "$0 local jev" not in lowered
    assert "$0 jev" not in lowered


def test_cost_telemetry_empty_repo_is_unmeasured(tmp_path: Path) -> None:
    repo = _make_basic_repo(tmp_path)
    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    assert view["cost"]["total_usd"] is None
    assert view["cost"]["total_cost_usd"] == 0.0
    assert view["cost"]["ledger_spend_usd"] == 0.0
    assert view["cost"]["jev_cost_usd"] == 0.0
    assert view["cost"]["jev_calls"] == 0
    assert view["cost"]["smartscript_runs"] == 0
    assert view["cost"]["state"] == "unmeasured"
    _assert_no_forbidden_jev_labels(view)

    dad = sr.format_dad(view)
    assert "no spend recorded" in dad
    assert "unmeasured" in dad
    assert "$0.00" not in dad


def test_cost_telemetry_jev_subcent_and_smartscripts(tmp_path: Path) -> None:
    repo = _make_basic_repo(tmp_path)
    ops = repo / ".ops"
    # 222 hosted Jev API receipts summing to $0.0042 (210 * 2e-5 = 0.0042, 12 cached at 0.0)
    jev_lines = [
        json.dumps(
            {
                "ts_utc": "2026-12-25T00:00:00Z",
                "provider": "typesafe",
                "answered_model": "jev-1.16.0",
                "cost_usd_est": 2e-05 if i < 210 else 0.0,
                "cache_hit": i >= 210,
            }
        )
        for i in range(222)
    ]
    _write_jsonl(ops / "jev_receipts.jsonl", jev_lines)
    _write_jsonl(
        ops / "smartscripts" / "exec_receipts.jsonl",
        [
            json.dumps({"ts_utc": "2026-12-25T00:00:00Z", "script": f"s{i}"})
            for i in range(3)
        ],
    )

    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    assert view["cost"]["jev_calls"] == 222
    assert view["cost"]["smartscript_runs"] == 3
    assert view["cost"]["ledger_spend_usd"] == 0.0
    assert view["cost"]["jev_cost_usd"] == pytest.approx(0.0042)
    assert view["cost"]["total_cost_usd"] == pytest.approx(0.0042)
    _assert_no_forbidden_jev_labels(view)

    dad = sr.format_dad(view)
    assert "$0.0042 est. (222 Jev API, 3 $0 SmartScripts)" in dad


def test_cost_telemetry_jev_very_small_nonzero_never_rounds_to_zero(tmp_path: Path) -> None:
    repo = _make_basic_repo(tmp_path)
    ops = repo / ".ops"
    _write_jsonl(
        ops / "jev_receipts.jsonl",
        [
            json.dumps(
                {
                    "ts_utc": "2026-12-25T00:00:00Z",
                    "provider": "typesafe",
                    "answered_model": "jev-1.16.0",
                    "cost_usd_est": 4.4e-07,
                }
            ),
            json.dumps(
                {
                    "ts_utc": "2026-12-25T00:00:01Z",
                    "provider": "typesafe",
                    "answered_model": "jev-1.16.0",
                    "cost_usd_est": 8.64e-06,
                }
            ),
        ],
    )

    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    assert view["cost"]["jev_calls"] == 2
    assert view["cost"]["jev_cost_usd"] == pytest.approx(9.08e-06)
    assert view["cost"]["total_cost_usd"] == pytest.approx(9.08e-06)
    _assert_no_forbidden_jev_labels(view)

    dad = sr.format_dad(view)
    assert "$0.000009 est. (2 Jev API)" in dad
    assert "$0.00 " not in dad
    assert "$0.0000 " not in dad

    # Single sub-microdollar call (4.4e-07) also never rounds to $0.00/$0.0000/$0.000000
    _write_jsonl(
        ops / "jev_receipts.jsonl",
        [
            json.dumps(
                {
                    "ts_utc": "2026-12-25T00:00:02Z",
                    "provider": "typesafe",
                    "answered_model": "jev-1.16.0",
                    "cost_usd_est": 4.4e-07,
                }
            )
        ],
    )
    view_tiny = sr.read_status(repo)
    assert view_tiny["cost"]["jev_cost_usd"] == pytest.approx(4.4e-07)
    dad_tiny = sr.format_dad(view_tiny)
    assert "$0.00000044 est. (1 Jev API)" in dad_tiny
    assert "$0.00 " not in dad_tiny
    assert "$0.000000 " not in dad_tiny


@pytest.mark.parametrize(
    ("jev_count", "ss_count", "expected_label"),
    [
        (5, 0, "$0.00 est. (5 Jev API)"),
        (0, 1, "$0.00 (1 $0 SmartScript)"),
        (0, 3, "$0.00 (3 $0 SmartScripts)"),
        (3, 2, "$0.00 est. (3 Jev API, 2 $0 SmartScripts)"),
    ],
    ids=["cached-jev-only", "single-smartscript", "plural-smartscripts", "cached-jev-and-smartscripts"],
)
def test_cost_telemetry_zero_spend_receipts_without_db(
    tmp_path: Path,
    jev_count: int,
    ss_count: int,
    expected_label: str,
) -> None:
    repo = _make_basic_repo(tmp_path)
    ops = repo / ".ops"
    if jev_count > 0:
        _write_jsonl(
            ops / "jev_receipts.jsonl",
            [
                json.dumps(
                    {
                        "ts_utc": "2026-12-25T00:00:00Z",
                        "provider": "typesafe",
                        "answered_model": "jev-1.16.0",
                        "cache_hit": True,
                        "cost_usd_est": 0.0,
                        "idx": i,
                    }
                )
                for i in range(jev_count)
            ],
        )
    if ss_count > 0:
        _write_jsonl(
            ops / "smartscripts" / "exec_receipts.jsonl",
            [
                json.dumps({"ts_utc": "2026-12-25T00:00:00Z", "script": "alpha", "idx": i})
                for i in range(ss_count)
            ],
        )

    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    assert view["cost"]["jev_calls"] == jev_count
    assert view["cost"]["smartscript_runs"] == ss_count
    assert view["cost"]["jev_cost_usd"] == 0.0
    assert view["cost"]["ledger_spend_usd"] == 0.0
    assert view["cost"]["total_cost_usd"] == 0.0
    _assert_no_forbidden_jev_labels(view)
    dad = sr.format_dad(view)
    assert expected_label in dad


def test_cost_telemetry_populated_budget_ledger_plus_jev_no_double_count_and_no_wal(
    tmp_path: Path,
) -> None:
    repo = _make_basic_repo(tmp_path)
    ops = repo / ".ops"
    db_path = ops / "budget_ledger.db"

    ledger = BudgetLedger(db_path)
    try:
        ledger.set_cap("org_bus", 50.0)
        h1 = ledger.reserve("agent-a", "org_bus", 2.0)
        ledger.commit(h1.reservation_id, 1.25)
        h2 = ledger.reserve("agent-b", "org_bus", 1.0)
        ledger.commit(h2.reservation_id, 0.50)
    finally:
        ledger.close()

    # Flush WAL frames into the main DB file and remove sidecars cleanly
    flush_conn = sqlite3.connect(db_path)
    try:
        flush_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        flush_conn.execute("PRAGMA journal_mode=DELETE;")
        flush_conn.commit()
    finally:
        flush_conn.close()
    assert not (ops / "budget_ledger.db-wal").exists()
    assert not (ops / "budget_ledger.db-shm").exists()

    # First check ledger-only rendering (no Jev, no SmartScripts -> "$1.75", no "est.")
    view_ledger_only = sr.read_status(repo)
    assert view_ledger_only["cost"]["ledger_spend_usd"] == pytest.approx(1.75)
    assert view_ledger_only["cost"]["jev_cost_usd"] == 0.0
    assert view_ledger_only["cost"]["total_cost_usd"] == pytest.approx(1.75)
    dad_ledger_only = sr.format_dad(view_ledger_only)
    assert "| Cost: $1.75\n" in dad_ledger_only
    assert "est." not in dad_ledger_only

    # Add SmartScripts only alongside ledger -> "$1.75 (3 $0 SmartScripts)", no "est."
    _write_jsonl(
        ops / "smartscripts" / "exec_receipts.jsonl",
        [json.dumps({"ts_utc": "2026-12-25T01:00:00Z", "script": f"s{i}"}) for i in range(3)],
    )
    view_ledger_ss = sr.read_status(repo)
    dad_ledger_ss = sr.format_dad(view_ledger_ss)
    assert "$1.75 (3 $0 SmartScripts)" in dad_ledger_ss
    assert "est." not in dad_ledger_ss

    # Now add hosted Jev API receipts with real cost_usd_est (0.002 + 0.0022 = 0.0042)
    _write_jsonl(
        ops / "jev_receipts.jsonl",
        [
            json.dumps({"ts_utc": "2026-12-25T01:00:00Z", "cost_usd_est": 0.002}),
            json.dumps({"ts_utc": "2026-12-25T01:00:01Z", "cost_usd_est": 0.0022}),
        ],
    )
    _write_jsonl(
        ops / "smartscripts" / "exec_receipts.jsonl",
        [json.dumps({"ts_utc": "2026-12-25T01:00:00Z", "script": "s1"})],
    )

    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    # 1.25 + 0.50 = 1.75 (NOT 3.50 from double-counting window_spend + reservations)
    # + 0.0042 hosted Jev API = 1.7542
    assert view["cost"]["ledger_spend_usd"] == pytest.approx(1.75)
    assert view["cost"]["jev_cost_usd"] == pytest.approx(0.0042)
    assert view["cost"]["total_cost_usd"] == pytest.approx(1.7542)
    assert view["cost"]["total_usd"] == pytest.approx(1.7542)
    assert view["cost"]["jev_calls"] == 2
    assert view["cost"]["smartscript_runs"] == 1
    assert not (ops / "budget_ledger.db-wal").exists()
    assert not (ops / "budget_ledger.db-shm").exists()
    _assert_no_forbidden_jev_labels(view)

    dad = sr.format_dad(view)
    assert "$1.75 est. (2 Jev API, 1 $0 SmartScript)" in dad


def test_cost_telemetry_untouched_zero_window_spend_does_not_claim_spend(tmp_path: Path) -> None:
    repo = _make_basic_repo(tmp_path)
    ops = repo / ".ops"
    db_path = ops / "budget_ledger.db"

    ledger = BudgetLedger(db_path)
    try:
        ledger.set_cap("org_bus", 10.0)
    finally:
        ledger.close()

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO window_spend (scope_key, window_id, spent_usd) VALUES (?, ?, ?)",
            ("org_bus", "global", "0"),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.commit()
    finally:
        conn.close()
    assert not (ops / "budget_ledger.db-wal").exists()
    assert not (ops / "budget_ledger.db-shm").exists()

    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    assert view["cost"]["total_usd"] is None
    assert view["cost"]["ledger_spend_usd"] == 0.0
    assert view["cost"]["jev_cost_usd"] == 0.0
    assert view["cost"]["total_cost_usd"] == 0.0
    assert view["cost"]["state"] == "unmeasured"
    assert not (ops / "budget_ledger.db-wal").exists()
    assert not (ops / "budget_ledger.db-shm").exists()
    _assert_no_forbidden_jev_labels(view)

    dad = sr.format_dad(view)
    assert "no spend recorded" in dad
    assert "unmeasured" in dad
    assert "$0.00" not in dad


def test_cost_telemetry_corrupt_ledger_and_receipts_graceful_fallback(tmp_path: Path) -> None:
    repo = _make_basic_repo(tmp_path)
    ops = repo / ".ops"

    (ops / "budget_ledger.db").write_bytes(b"this is definitely not a valid sqlite database")
    _write_jsonl(
        ops / "jev_receipts.jsonl",
        [
            "{not valid json",
            json.dumps({"ts_utc": "2026-12-25T02:00:00Z", "cost_usd_est": 0.0005}),
            json.dumps({"ts_utc": "2026-12-25T02:00:01Z", "cost_usd_est": "bad"}),
            json.dumps({"ts_utc": "2026-12-25T02:00:02Z", "cost_usd_est": True}),
            json.dumps({"ts_utc": "2026-12-25T02:00:03Z", "cost_usd_est": None}),
            json.dumps({"ts_utc": "2026-12-25T02:00:04Z", "cost_usd_est": -0.25}),
            "[]",
        ],
    )
    _write_jsonl(
        ops / "smartscripts" / "exec_receipts.jsonl",
        [
            "{truncated",
            json.dumps({"ts_utc": "2026-12-25T02:00:00Z", "script": "ok_script"}),
            json.dumps({"ts_utc": "2026-12-25T02:00:01Z", "script": "ok_script_2"}),
        ],
    )

    view = sr.read_status(repo)
    assert isinstance(view, dict)
    assert view["schema_version"] == "status_view.v1"
    sources = {s["name"]: s for s in view["source_status"]}
    assert sources["budget_ledger.db"]["state"] == "corrupt"
    assert view["cost"]["ledger_spend_usd"] == 0.0
    assert view["cost"]["jev_calls"] == 5
    assert view["cost"]["jev_cost_usd"] == pytest.approx(0.0005)
    assert view["cost"]["total_cost_usd"] == pytest.approx(0.0005)
    assert view["cost"]["smartscript_runs"] == 2
    _assert_no_forbidden_jev_labels(view)

    # Dad-mode still renders cleanly without raising
    dad = sr.format_dad(view)
    assert "$0.0005 est. (5 Jev API, 2 $0 SmartScripts)" in dad
    assert "{" not in dad and "}" not in dad
