"""Behavioral tests for R47-5B disk-aware worktree pool, cones, card hints, retire cleanup, and close-wave consolidation wiring."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from fractalpus.bus import worktree_pool  # noqa: E402
import org_bus  # noqa: E402
from fractalpus.bus import launch as launch_mod  # noqa: E402
from fractalpus.bus import retire as retire_mod  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FRACTALPUS_CARD_HINTS_PATH", str(tmp_path / "hints.json"))
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no_user_cfg.json"))
    monkeypatch.delenv("FRACTALPUS_DISABLE_WORKTREE_POOL", raising=False)
    monkeypatch.delenv("FRACTALPUS_SKIP_AUTO_REAP", raising=False)
    monkeypatch.setenv("FRACTALPUS_SKIP_AUTO_REAP", "1")
    for key in (
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "FRACTALPUS_GITHUB_REPO",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_MODEL_L1",
        "FRACTALPUS_MODEL_L2",
        "FRACTALPUS_MODEL_WORKER",
        "FRACTALPUS_BANNED_MODELS",
        "PLUGIN_ROOT",
        "FRACTALPUS_WORKTREE_POOL_ROOT",
        "FRACTALPUS_BLOOD_DB",
        "BLOOD_CACHE_DIR",
        "CARGO_TARGET_DIR",
    ):
        monkeypatch.delenv(key, raising=False)


def _write_repo_config(repo: Path, data: dict[str, Any] | None = None) -> Path:
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    cfg = data or {
        "antigravity_project_id": "proj-r47-5b",
        "github": {"repo": "acme/demo-app", "enforce_issue_binding": False},
    }
    cfg_path = ops / "fractalpus.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg_path


def _capture_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cleanup_raises: BaseException | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {"cleanup_calls": []}

    def cleanup_retired_lanes(
        repo_root: str | Path,
        *,
        retired_cids: list[str] | tuple[str, ...] = (),
        slots: list[str] | tuple[str, ...] = (),
        cards: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        ops_dir: Path | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        state["cleanup_calls"].append(
            {
                "repo_root": str(repo_root),
                "retired_cids": list(retired_cids),
                "slots": list(slots),
                "cards": list(cards),
                "ops_dir": str(ops_dir) if ops_dir else None,
                "dry_run": dry_run,
            }
        )
        if cleanup_raises is not None:
            raise cleanup_raises
        return {"ok": True, "removed": len(retired_cids)}

    monkeypatch.setattr(worktree_pool, "cleanup_retired_lanes", cleanup_retired_lanes)
    return state


def _install_fake_card_hints(
    monkeypatch: pytest.MonkeyPatch,
    *,
    prune_raises: BaseException | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {"register_calls": [], "prune_calls": []}

    mod = types.ModuleType("fractalpus.infra.card_hints")

    def register_card_hint(**kwargs: Any) -> None:
        state["register_calls"].append(kwargs)

    def prune_card_hints(conversation_ids: list[str] | tuple[str, ...]) -> int:
        state["prune_calls"].append(list(conversation_ids))
        if prune_raises is not None:
            raise prune_raises
        return len(conversation_ids)

    def lookup_card_hint(conversation_id: str, **kwargs: Any) -> dict[str, Any] | None:
        _ = (conversation_id, kwargs)
        return None

    def resolve_card_hints_path(**kwargs: Any) -> Path:
        _ = kwargs
        return Path("card_hints.json")

    mod.CARD_HINTS_PATH_ENV = "FRACTALPUS_CARD_HINTS_PATH"  # type: ignore[attr-defined]
    mod.register_card_hint = register_card_hint  # type: ignore[attr-defined]
    mod.prune_card_hints = prune_card_hints  # type: ignore[attr-defined]
    mod.lookup_card_hint = lookup_card_hint  # type: ignore[attr-defined]
    mod.resolve_card_hints_path = resolve_card_hints_path  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.infra.card_hints", mod)
    return state


def _install_fake_disk_guard(
    monkeypatch: pytest.MonkeyPatch,
    status_by_prefix: dict[str, str],
    default_status: str = "ok",
) -> list[str]:
    checked: list[str] = []

    class _FakeDG:
        @staticmethod
        def check_disk_space(path: Path | str, warn_gb: float | None = None, block_gb: float | None = None) -> dict[str, Any]:
            s = str(path)
            checked.append(s)
            status = default_status
            for prefix, st in status_by_prefix.items():
                if s.lower().startswith(prefix.lower()):
                    status = st
                    break
            return {
                "status": status,
                "checked_path": s,
                "free_gb": 1.0 if status == "block" else 100.0,
                "warn_gb": warn_gb or 20.0,
                "block_gb": block_gb or 5.0,
                "recommended_cargo_target_dir": "E:\\cargo_target",
            }

    real_dg = org_bus._disk_guard
    if real_dg is not None:
        monkeypatch.setattr(real_dg, "check_disk_space", _FakeDG.check_disk_space)
    else:
        raise AssertionError("org_bus._disk_guard is None; cannot install fake check_disk_space")
    return checked


def _make_fake_call_cs(counter: dict[str, int] | None = None, captured_prompts: list[str] | None = None):
    state = counter if counter is not None else {"n": 0}

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        assert method == "CreateConversation"
        state["n"] += 1
        cid = f"cid-r47-{state['n']}"
        if captured_prompts is not None:
            prompt_blocks = payload.get("prompt") or []
            if prompt_blocks and isinstance(prompt_blocks[0], dict):
                captured_prompts.append(str(prompt_blocks[0].get("text") or ""))
        return {
            "conversation": {
                "id": cid,
                "model": payload.get("model", ""),
                "state": {"runState": "RUN_STATE_RUNNING"},
            }
        }

    return fake_call_cs


def _read_capability_ledger(repo: Path) -> list[dict[str, Any]]:
    ledger = repo / ".ops" / "capability_ledger.jsonl"
    if not ledger.is_file():
        return []
    rows = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


# ---------------------------------------------------------------------------
# 1. worktree_pool spillover wiring in cmd_launch and cmd_launch_one
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
    ).stdout


@pytest.fixture
def pool_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Pool Test")
    _git(repo, "config", "user.email", "pool@example.invalid")
    (repo / "probe.py").write_text(
        """import json, os
from pathlib import Path

cargo = Path(os.environ["CARGO_TARGET_DIR"])
db = Path(os.environ["FRACTALPUS_BLOOD_DB"])
assert Path(os.environ["FRACTALPUS_BLOOD_DB_ROOT"]) == db.parent
cache = Path(os.environ["BLOOD_CACHE_DIR"])
cargo.mkdir(parents=True, exist_ok=True)
db.parent.mkdir(parents=True, exist_ok=True)
(cargo / "artifact").write_bytes(b"build")
db.write_bytes(b"worker")
print(json.dumps([str(Path.cwd()), str(cargo), str(cache), str(db)]))
""",
        encoding="utf-8",
    )
    _git(repo, "add", "probe.py")
    _git(repo, "commit", "-m", "seed worker probe")
    pool = tmp_path / "worker's pool"
    pool.mkdir()
    monkeypatch.setenv("FRACTALPUS_WORKTREE_POOL_ROOT", str(pool))
    return repo


@pytest.mark.parametrize("command", ["launch-one", "launch"])
def test_real_git_launch_worker_and_retire(
    pool_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str,
) -> None:
    repo = pool_repo
    cid = "00000000-0000-4000-8000-000000000235"
    ambient = tmp_path / "coordinator"
    for key in ("CARGO_TARGET_DIR", "BLOOD_CACHE_DIR", "FRACTALPUS_BLOOD_DB"):
        monkeypatch.setenv(key, str(ambient))
    shifts = repo / ".ops" / "shifts"
    brief = tmp_path / "brief.md"
    brief.write_text("Run the tracked worker probe.", encoding="utf-8")
    out = tmp_path / "out"
    registry = tmp_path / "manifest.json"
    shared = ["--repo-root", str(repo), "--shifts-dir", str(shifts), "--no-jev"]
    argv = ["org_bus.py", command, *shared, "--no-gh-issue", "--no-auto-overlay"]
    lane = dict(slot="worker", title="Pool probe", level="L3", role="builder",
                brief_file=str(brief), output_dir=str(out))
    if command == "launch-one":
        argv.extend(["--registry-json", str(registry)])
        for key, value in lane.items():
            argv.extend(["--" + key.replace("_", "-"), value])
    else:
        registry.write_text(json.dumps({"project_id": "proj-r47-5b", "conversations": [lane]}),
                            encoding="utf-8")
        argv.extend(["--manifest", str(registry)])

    # Stub only the remote transport. Execute the dispatched bootstrap in a fresh
    # shell before returning a CID, so late provisioning or stale cwd fails here.
    observed: list[Path] = []

    def transport(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        if method == "GetConversation":
            return {"conversation": {"id": cid}}
        assert method == "CreateConversation"
        prompt = payload["prompt"][0]["text"]
        shell = "powershell" if os.name == "nt" else "bash"
        bootstrap = next(
            block for block in prompt.split("```" + shell + "\n")[1:]
            if "CARGO_TARGET_DIR" in block.split("```")[0]
        ).split("```")[0]
        if os.name == "nt":
            run = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                   "$ErrorActionPreference='Stop'\n" + bootstrap + '\n& $env:PROBE_PYTHON -I -S -B probe.py']
        else:
            run = ["bash", "-ec", bootstrap + '\n"$PROBE_PYTHON" -I -S -B probe.py']
        result = subprocess.run(run, cwd=repo, env={**os.environ, "PROBE_PYTHON": sys.executable},
                                check=True, capture_output=True, text=True)
        observed.extend(map(Path, json.loads(result.stdout)))
        return {"conversation": {"id": cid, "model": payload["model"]}}

    monkeypatch.setattr(org_bus, "call_cs", transport)
    monkeypatch.setattr(sys, "argv", argv)
    assert org_bus.main() == 0
    worktree, cargo, cache, db = observed
    pool = tmp_path / "worker's pool"
    assert not ambient.exists()
    assert os.environ["CARGO_TARGET_DIR"] == os.environ["BLOOD_CACHE_DIR"] == str(ambient)
    assert worktree.parent == pool / "repo-worktrees"
    assert _git(worktree, "rev-parse", "HEAD") == _git(repo, "rev-parse", "HEAD")
    assert cargo.is_relative_to(pool) and (cargo / "artifact").read_bytes() == b"build"
    assert cache.is_relative_to(pool) and db.is_relative_to(cache / "workers")
    assert db.read_bytes() == b"worker"
    card = json.loads((out / "pcp_card.json").read_text(encoding="utf-8"))
    assert Path(card["workspace_root"]) == worktree
    lane_record = json.loads(registry.read_text(encoding="utf-8"))["conversations"][0]
    assert card["worktree_pool"] == lane_record["worktree_pool"]
    env = card["worktree_pool"]["env_vars"]
    assert [Path(env[k]) for k in ("CARGO_TARGET_DIR", "BLOOD_CACHE_DIR", "FRACTALPUS_BLOOD_DB")] == [
        cargo, cache, db,
    ]
    sibling = cache / "workers" / "other" / "blood.db"
    sibling.parent.mkdir()
    sibling.write_bytes(b"other")
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "retire", *shared, "--cid", cid])
    assert org_bus.main() == 0
    assert not worktree.exists()
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not db.exists()
    assert sibling.read_bytes() == b"other"
    assert (cargo / "artifact").read_bytes() == b"build"


@pytest.mark.parametrize("attack", ["slot", "unregistered", "worktree_link", "cache_link"])
def test_cleanup_refuses_unowned_or_redirected_targets(pool_repo: Path, tmp_path: Path, attack: str) -> None:
    repo = pool_repo
    provision = worktree_pool.provision_ephemeral_worktree(
        repo, slot="reused", branch="test/live", conversation_id="live",
    )
    wt = Path(provision["worktree_path"])
    db = Path(provision["plan"]["blood_db_path"])
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"live")
    foreign = tmp_path / "foreign"
    _git(repo, "worktree", "add", "-b", "test/foreign", str(foreign))
    cid = "retired"
    cards = []
    slots = []
    if attack == "slot":
        slots = ["reused"]
    elif attack == "unregistered":
        cards = [{
            "conversation_id": cid,
            "worktree_path": str(foreign), "blood_cache_dir": str(db.parents[2]), "blood_db_path": str(db),
        }]
    else:
        cid = "live"
        link = wt if attack == "worktree_link" else db.parent
        link.rename(tmp_path / "saved")
        if attack == "cache_link":
            (foreign / db.name).write_bytes(b"external")
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(foreign)], check=True)
        else:
            link.symlink_to(foreign, target_is_directory=True)
        assert link.resolve() == foreign.resolve()
    before = _git(repo, "worktree", "list", "--porcelain")
    result = worktree_pool.cleanup_retired_lanes(repo, retired_cids=[cid], slots=slots, cards=cards)
    assert result["removed_worktrees"] == []
    assert _git(repo, "worktree", "list", "--porcelain") == before
    assert (foreign / "probe.py").is_file()
    assert (wt / "probe.py").is_file()
    assert db.read_bytes() == (b"external" if attack == "cache_link" else b"live")


@pytest.mark.parametrize("disable_mode", ["flag", "env"])
def test_launch_one_respects_no_worktree_pool_flag_and_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    disable_mode: str,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    monkeypatch.setenv("FRACTALPUS_WORKTREE_POOL_ROOT", str(tmp_path / "pool"))
    _install_fake_disk_guard(monkeypatch, {}, default_status="ok")
    prompts: list[str] = []
    monkeypatch.setattr(org_bus, "call_cs", _make_fake_call_cs(captured_prompts=prompts))

    brief = tmp_path / "brief.md"
    brief.write_text("# Task\nNo pool.\n", encoding="utf-8")
    out_dir = tmp_path / f"out_{disable_mode}"
    shifts_dir = tmp_path / f"shifts_{disable_mode}"
    registry = tmp_path / f"reg_{disable_mode}.json"

    argv = [
        "org_bus.py",
        "launch-one",
        "--slot",
        f"l2_nopool_{disable_mode}",
        "--title",
        "No Pool Test",
        "--level",
        "L2",
        "--role",
        "builder",
        "--brief-file",
        str(brief),
        "--output-dir",
        str(out_dir),
        "--registry-json",
        str(registry),
        "--repo-root",
        str(repo),
        "--shifts-dir",
        str(shifts_dir),
        "--no-gh-issue",
        "--no-jev",
        "--no-auto-overlay",
    ]
    if disable_mode == "flag":
        argv.append("--no-worktree-pool")
    else:
        monkeypatch.setenv("FRACTALPUS_DISABLE_WORKTREE_POOL", "1")

    monkeypatch.setattr(sys, "argv", argv)
    rc = org_bus.main()
    captured = capsys.readouterr()
    assert rc == 0
    assert not (repo / ".ops" / "worktree_pool_registry.json").exists()
    assert "[worktree-pool]" not in captured.err
    assert "CARGO_TARGET_DIR" not in prompts[0]
    reg_data = json.loads(registry.read_text(encoding="utf-8"))
    assert "worktree_pool" not in reg_data["conversations"][0]


def test_cmd_launch_respects_disable_flag(
    pool_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = pool_repo
    shifts_dir = repo / ".ops" / "shifts"
    brief = tmp_path / "brief.md"
    brief.write_text("No pool", encoding="utf-8")
    monkeypatch.setattr(org_bus, "call_cs", _make_fake_call_cs())
    manifest_disabled = tmp_path / "manifest_disabled.json"
    out_dir_2 = tmp_path / "lane_out_2"
    manifest_disabled.write_text(
        json.dumps(
            {
                "project_id": "proj-r47-5b",
                "conversations": [
                    {
                        "slot": "lane_b",
                        "title": "Lane B",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief),
                        "output_dir": str(out_dir_2),
                        "no_gh_issue": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch",
            "--manifest",
            str(manifest_disabled),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-gh-issue",
            "--no-jev",
            "--no-auto-overlay",
            "--no-worktree-pool",
        ],
    )
    rc2 = org_bus.main()
    captured2 = capsys.readouterr()
    assert rc2 == 0
    assert not (repo / ".ops" / "worktree_pool_registry.json").exists()
    assert "[worktree-pool]" not in captured2.err
    lane_b = json.loads(manifest_disabled.read_text(encoding="utf-8"))["conversations"][0]
    assert "worktree_pool" not in lane_b


# ---------------------------------------------------------------------------
# 2. _enforce_prelaunch_disk_guard multi-drive spillover vs fail-closed
# ---------------------------------------------------------------------------


def test_disk_guard_does_not_trust_an_unprovisioned_plan_on_distinct_ok_volume(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_fake_disk_guard(monkeypatch, {"D:": "block", "E:": "ok"})
    plan = {
        "repo_volume": "D:\\",
        "selected_volume": "E:\\",
        "spilled_over": True,
        "shared_cargo_target_dir": "E:\\wt_pool\\cargo_target",
        "blood_cache_dir": "E:\\wt_pool\\blood",
    }
    ok, report = launch_mod._enforce_prelaunch_disk_guard(
        ["D:\\repo"],
        worktree_pool_plan=plan,
        org_bus_mod=org_bus,
    )
    captured = capsys.readouterr()
    assert ok is False
    assert report is not None and report["status"] == "block"
    assert "disk_space_below_block_threshold" in captured.err


@pytest.mark.parametrize("destination", ["worktree_path", "shared_cargo_target_dir", "blood_db_path"])
def test_disk_guard_checks_actual_destinations_even_when_source_is_healthy(
    monkeypatch: pytest.MonkeyPatch, destination: str,
) -> None:
    source, target = ("D:/repo", "E:/pool/worker") if os.name == "nt" else ("/repo", "/dev/pool/worker")
    if os.name != "nt" and os.stat("/").st_dev == os.stat("/dev").st_dev:
        pytest.skip("Requires two distinct filesystems for the disk guard")
    _install_fake_disk_guard(monkeypatch, {str(Path(target)): "block"})
    ok, report = launch_mod._enforce_prelaunch_disk_guard(
        [source], worktree_pool_plan={destination: target}, org_bus_mod=org_bus,
    )
    assert not ok and report["checked_path"] == str(Path(target))


def test_disk_guard_fails_closed_when_all_volumes_blocked(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_fake_disk_guard(monkeypatch, {"D:": "block", "E:": "block"})
    plan = {
        "repo_volume": "D:\\",
        "selected_volume": "E:\\",
        "spilled_over": True,
    }
    ok, report = launch_mod._enforce_prelaunch_disk_guard(
        ["D:\\repo"],
        worktree_pool_plan=plan,
        org_bus_mod=org_bus,
    )
    captured = capsys.readouterr()
    assert ok is False
    assert report is not None
    assert report["status"] == "block"
    assert "disk_space_below_block_threshold" in captured.err


def test_disk_guard_fails_closed_when_spillover_volume_not_distinct(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_fake_disk_guard(monkeypatch, {"D:": "block"})
    plan = {
        "repo_volume": "D:\\",
        "selected_volume": "D:\\same_drive_pool",
        "spilled_over": False,
    }
    ok, report = launch_mod._enforce_prelaunch_disk_guard(
        ["D:\\repo"],
        worktree_pool_plan=plan,
        org_bus_mod=org_bus,
    )
    captured = capsys.readouterr()
    assert ok is False
    assert report is not None
    assert "disk_space_below_block_threshold" in captured.err


def test_launch_one_exits_2_when_disk_guard_blocks_all_volumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    _install_fake_disk_guard(monkeypatch, {}, default_status="block")
    brief = tmp_path / "brief.md"
    brief.write_text("# Blocked\n", encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch-one",
            "--slot",
            "l2_blocked",
            "--title",
            "Blocked",
            "--brief-file",
            str(brief),
            "--repo-root",
            str(repo),
            "--no-gh-issue",
        ],
    )
    assert org_bus.main() == 2


# ---------------------------------------------------------------------------
# 3. Pre-flight architect_cones + capability_ledger.jsonl events
# ---------------------------------------------------------------------------


def test_cmd_launch_runs_architect_cones_and_records_capability_ledger(
    pool_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = pool_repo
    _install_fake_card_hints(monkeypatch)
    _install_fake_disk_guard(monkeypatch, {}, default_status="ok")
    monkeypatch.setattr(org_bus, "call_cs", _make_fake_call_cs())

    cones_calls: list[dict[str, Any]] = []
    fake_cones_mod = types.ModuleType("fractalpus.architect.ast_conflict_cones")

    def analyze_conflict_cones(
        repo_root: Path,
        lanes_spec: list[dict[str, Any]],
        *,
        exclude_tests: bool = True,
        max_depth: int = 3,
    ) -> dict[str, Any]:
        cones_calls.append({"repo_root": str(repo_root), "lanes": lanes_spec, "max_depth": max_depth})
        return {
            "lanes_analyzed": len(lanes_spec),
            "safe_for_parallel_dispatch": True,
            "max_risk_score": 0.12,
            "overall_risk_band": "low",
            "direct_glob_overlaps": [],
            "cross_lane_symbol_edges": [{"from": "a", "to": "b"}],
            "summary": "2 lanes analyzed; low risk",
        }

    fake_cones_mod.analyze_conflict_cones = analyze_conflict_cones  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.architect.ast_conflict_cones", fake_cones_mod)

    # Keep conflict_cone_warnings intact alongside architect_cones (no private helper mock)
    brief = tmp_path / "brief.md"
    brief.write_text("# Cones Brief\n", encoding="utf-8")
    shifts_dir = tmp_path / "shifts"
    manifest_path = tmp_path / "manifest_cones.json"
    manifest_path.write_text(
        json.dumps(
            {
                "project_id": "proj-r47-5b",
                "conversations": [
                    {
                        "slot": "lane_one",
                        "title": "Lane One",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief),
                        "output_dir": str(tmp_path / "out_one"),
                        "owned_globs": ["src/alpha.py"],
                        "no_gh_issue": True,
                    },
                    {
                        "slot": "lane_two",
                        "title": "Lane Two",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief),
                        "output_dir": str(tmp_path / "out_two"),
                        "owned_globs": ["src/beta.py"],
                        "no_gh_issue": True,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    from datetime import datetime, timedelta, timezone
    from fractalpus.planner_council.contract import default_contract_path, seal_plan_contract

    _contract = seal_plan_contract(
        work_id="manifest_cones",
        repo="josh-p-dev/Fractalpus",
        base_sha="e5814998",
        owned_globs=["src/alpha.py", "src/beta.py"],
        intent="test multi-lane architect cones",
        alternatives_rejected=["skip"],
        invariants=["disjoint globs"],
        verification=["pytest"],
        consumer_wiring_proof={"producer_paths": ["src/alpha.py"], "runtime_callers": ["cmd_launch"], "autonomic_trigger": "bus launch"},
        council_seats=["a1_proposer", "a2_skeptic"],
        independent_verifier="codex",
        a2_skeptic_verdict="SEALED",
        expiry=(datetime.now(timezone.utc) + timedelta(days=7)).isoformat().replace("+00:00", "Z"),
    )
    _cpath = default_contract_path(repo, "manifest_cones")
    _cpath.parent.mkdir(parents=True, exist_ok=True)
    _cpath.write_text(json.dumps(_contract.to_dict()), encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch",
            "--manifest",
            str(manifest_path),
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-gh-issue",
            "--no-jev",
            "--no-auto-overlay",
        ],
    )
    rc = org_bus.main()
    captured = capsys.readouterr()
    assert rc == 0
    preflight_calls = [c for c in cones_calls if c.get("max_depth") == 3]
    assert len(preflight_calls) == 1
    assert len(preflight_calls[0]["lanes"]) == 2

    # Last JSON line on stdout is summary_payload
    json_lines = [ln for ln in captured.out.splitlines() if ln.strip().startswith("{")]
    assert json_lines
    summary = json.loads(json_lines[-1])
    assert isinstance(summary.get("conflict_cone_warnings", []), list)
    assert summary["architect_cones"]["lanes_analyzed"] == 2
    assert summary["architect_cones"]["safe_for_parallel_dispatch"] is True
    assert summary["architect_cones"]["cross_lane_symbol_edges_count"] == 1
    assert summary["architect_cones"]["overall_risk_band"] == "low"

    # Under Rev-57 honest accounting, no-op architect_cones (zero mitigations) and
    # cold worktree_pool (zero reused pool lanes) emit invoked without fabricating effective.
    events = _read_capability_ledger(repo)
    stages_by_cap: dict[str, set[str]] = {}
    for ev in events:
        cap_id = str(ev.get("capability_id") or "")
        stage = str(ev.get("stage") or "")
        stages_by_cap.setdefault(cap_id, set()).add(stage)
    assert "invoked" in stages_by_cap.get("architect_cones", set())
    assert "effective" not in stages_by_cap.get("architect_cones", set())
    assert "invoked" in stages_by_cap.get("worktree_pool", set())
    assert "effective" not in stages_by_cap.get("worktree_pool", set())


# ---------------------------------------------------------------------------
# 4. --no-central-index registers card hint without writing central shifts dir
# ---------------------------------------------------------------------------


def test_launch_one_no_central_index_registers_hint_without_primary_shift_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    hints_state = _install_fake_card_hints(monkeypatch)
    _install_fake_disk_guard(monkeypatch, {}, default_status="ok")
    monkeypatch.setattr(org_bus, "call_cs", _make_fake_call_cs())

    brief = tmp_path / "brief.md"
    brief.write_text("# Hint Brief\n", encoding="utf-8")
    custom_out = tmp_path / "custom_out"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch-one",
            "--slot",
            "l2_hint",
            "--title",
            "Hint Test",
            "--level",
            "L2",
            "--role",
            "builder",
            "--brief-file",
            str(brief),
            "--output-dir",
            str(custom_out),
            "--repo-root",
            str(repo),
            "--no-central-index",
            "--no-gh-issue",
            "--no-jev",
            "--no-auto-overlay",
        ],
    )
    rc = org_bus.main()
    assert rc == 0
    assert (custom_out / "pcp_card.json").is_file()
    primary_shifts = repo / ".ops" / "shifts"
    assert not list(primary_shifts.glob("cid-r47-*.json")) if primary_shifts.exists() else True

    assert len(hints_state["register_calls"]) == 1
    call = hints_state["register_calls"][0]
    assert call["conversation_id"] == "cid-r47-1"
    assert call["no_central_index"] is True
    assert call["output_dir"] == str(custom_out)
    assert Path(call["card_path"]) == custom_out / "pcp_card.json"


def test_launch_no_central_index_registers_hint_without_primary_shift_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    hints_state = _install_fake_card_hints(monkeypatch)
    _install_fake_disk_guard(monkeypatch, {}, default_status="ok")
    monkeypatch.setattr(org_bus, "call_cs", _make_fake_call_cs())

    brief = tmp_path / "brief.md"
    brief.write_text("# Hint Batch Brief\n", encoding="utf-8")
    custom_out = tmp_path / "batch_custom_out"
    manifest_path = tmp_path / "manifest_hint.json"
    manifest_path.write_text(
        json.dumps(
            {
                "project_id": "proj-r47-5b",
                "conversations": [
                    {
                        "slot": "lane_hint",
                        "title": "Lane Hint",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief),
                        "output_dir": str(custom_out),
                        "no_gh_issue": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "launch",
            "--manifest",
            str(manifest_path),
            "--repo-root",
            str(repo),
            "--no-central-index",
            "--no-gh-issue",
            "--no-jev",
            "--no-auto-overlay",
        ],
    )
    rc = org_bus.main()
    assert rc == 0
    assert (custom_out / "pcp_card.json").is_file()
    primary_shifts = repo / ".ops" / "shifts"
    assert not list(primary_shifts.glob("cid-r47-*.json")) if primary_shifts.exists() else True

    assert len(hints_state["register_calls"]) == 1
    assert hints_state["register_calls"][0]["no_central_index"] is True
    assert hints_state["register_calls"][0]["output_dir"] == str(custom_out)


def test_launch_sniper_parser_accepts_no_central_index_and_no_worktree_pool() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    launch_mod.register_launch_commands(sub, org_bus_mod=org_bus)
    ns = parser.parse_args(
        [
            "launch-sniper",
            "--slot",
            "sniper_1",
            "--title",
            "Quick Fix",
            "--brief-file",
            "brief.md",
            "--sniper-file",
            "src/a.py",
            "--no-central-index",
            "--no-worktree-pool",
        ]
    )
    assert ns.no_central_index is True
    assert ns.no_worktree_pool is True
    assert ns.sniper is True


# ---------------------------------------------------------------------------
# 5. cmd_retire cleanup_retired_lanes + prune_card_hints across all modes
# ---------------------------------------------------------------------------


def _seed_shift_card(
    shifts_dir: Path,
    cid: str,
    slot: str,
    *,
    completed: bool = True,
) -> Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    run_dir = shifts_dir.parent / "runs" / slot
    run_dir.mkdir(parents=True, exist_ok=True)
    done_path = run_dir / "DONE.json"
    deliverable_path = run_dir / "deliverable.md"
    deliverable_path.write_text("# Done\n", encoding="utf-8")
    if completed:
        done_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "slot": slot,
                    "level": "L2",
                    "role": "builder",
                    "status": "completed",
                    "conversation_id": cid,
                    "deliverable_path": str(deliverable_path),
                    "completed_utc": "2026-12-26T00:00:00Z",
                    "gh_issue_updated": True,
                }
            ),
            encoding="utf-8",
        )
    card = {
        "conversation_id": cid,
        "slot": slot,
        "title": f"Task {slot}",
        "level": "L2",
        "role": "builder",
        "retired": False,
        "active": True,
        "done_sentinel": str(done_path),
    }
    card_path = shifts_dir / f"{cid}.json"
    card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    return card_path


@pytest.mark.parametrize("mode", ["cid", "slot", "manifest", "all_completed"])
def test_cmd_retire_invokes_worktree_cleanup_and_hint_prune_all_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    shifts_dir = repo / ".ops" / "shifts"
    cid = "11111111-1111-4111-8111-111111111111"
    _seed_shift_card(shifts_dir, cid, "slot_retire", completed=True)

    pool_state = _capture_cleanup(monkeypatch)
    hints_state = _install_fake_card_hints(monkeypatch)

    monkeypatch.setattr(
        org_bus,
        "retire_conversation_tree",
        lambda target_cid, **_kw: {"conversation_id": target_cid, "ok": True},
    )

    manifest_path = tmp_path / "retire_manifest.json"
    manifest_path.write_text(
        json.dumps({"conversations": [{"slot": "slot_retire", "conversation_id": cid}]}),
        encoding="utf-8",
    )

    argv = [
        "org_bus.py",
        "retire",
        "--repo-root",
        str(repo),
        "--shifts-dir",
        str(shifts_dir),
        "--no-jev",
    ]
    if mode == "cid":
        argv += ["--cid", cid]
    elif mode == "slot":
        argv += ["--slot", "slot_retire"]
    elif mode == "manifest":
        argv += ["--manifest", str(manifest_path)]
    elif mode == "all_completed":
        argv += ["--all-completed"]

    monkeypatch.setattr(sys, "argv", argv)
    rc = org_bus.main()
    assert rc == 0

    assert len(pool_state["cleanup_calls"]) == 1
    assert cid in pool_state["cleanup_calls"][0]["retired_cids"]
    assert pool_state["cleanup_calls"][0]["slots"] == []
    assert pool_state["cleanup_calls"][0]["cards"] == []
    assert len(hints_state["prune_calls"]) == 1
    assert hints_state["prune_calls"][0] == [cid]


@pytest.mark.parametrize("skip_flag", ["--dry-run", "--no-worktree-cleanup"])
def test_cmd_retire_skips_cleanup_on_dry_run_and_no_worktree_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skip_flag: str,
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    shifts_dir = repo / ".ops" / "shifts"
    cid = "22222222-2222-4222-8222-222222222222"
    _seed_shift_card(shifts_dir, cid, "slot_skip", completed=True)

    pool_state = _capture_cleanup(monkeypatch)
    hints_state = _install_fake_card_hints(monkeypatch)

    monkeypatch.setattr(
        org_bus,
        "retire_conversation_tree",
        lambda target_cid, **_kw: {"conversation_id": target_cid, "ok": True},
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "retire",
            "--cid",
            cid,
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-jev",
            skip_flag,
        ],
    )
    rc = org_bus.main()
    assert rc == 0
    assert pool_state["cleanup_calls"] == []
    if skip_flag == "--dry-run":
        assert hints_state["prune_calls"] == []
    else:
        assert hints_state["prune_calls"] == [[cid]]


def test_cmd_retire_fail_open_when_cleanup_and_hint_prune_raise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _write_repo_config(repo)
    shifts_dir = repo / ".ops" / "shifts"
    cid = "33333333-3333-4333-8333-333333333333"
    _seed_shift_card(shifts_dir, cid, "slot_failopen", completed=True)

    _capture_cleanup(monkeypatch, cleanup_raises=RuntimeError("boom cleanup"))
    _install_fake_card_hints(monkeypatch, prune_raises=RuntimeError("boom prune"))

    from fractalpus.bus_cells import _deps as bus_deps

    degraded_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        bus_deps,
        "record_degraded_organ",
        lambda organ, error="", *, ops_dir=None, **_kw: degraded_calls.append({"organ": organ, "error": str(error)}),
    )
    monkeypatch.setattr(
        org_bus,
        "retire_conversation_tree",
        lambda target_cid, **_kw: {"conversation_id": target_cid, "ok": True},
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "retire",
            "--cid",
            cid,
            "--repo-root",
            str(repo),
            "--shifts-dir",
            str(shifts_dir),
            "--no-jev",
        ],
    )
    rc = org_bus.main()
    captured = capsys.readouterr()
    assert rc == 0
    out_obj = json.loads(captured.out)
    assert out_obj["ok"] is True
    organs = {c["organ"] for c in degraded_calls}
    assert "worktree_pool_cleanup" in organs
    assert "card_hints_prune" in organs


# ---------------------------------------------------------------------------
# 6. cmd_close_wave post-wave consolidation idempotency, gating, ImportError
# ---------------------------------------------------------------------------


def test_cmd_close_wave_runs_consolidation_once_idempotently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[argparse.Namespace] = []
    fake_cw = types.ModuleType("fractalpus.bus.close_wave")
    fake_cw.run_post_wave_consolidation = lambda a: calls.append(a)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus.close_wave", fake_cw)

    monkeypatch.setattr(org_bus.org_bus_supervisor, "cmd_close_wave", lambda *_a, **_kw: 0)
    fake_reap = types.ModuleType("fractalpus.bus.reap_orphans")
    fake_reap.sweep_orphans = lambda **_kw: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus.reap_orphans", fake_reap)

    args = argparse.Namespace(dry_run=False, shifts_dir="", repo_root="")
    assert retire_mod.cmd_close_wave(args) == 0
    assert args._consolidation_ran is True
    assert len(calls) == 1

    # Second call with same args is idempotent
    assert retire_mod.cmd_close_wave(args) == 0
    assert len(calls) == 1


@pytest.mark.parametrize("dry_run,ret_code", [(True, 0), (False, 1)])
def test_cmd_close_wave_skips_consolidation_on_dry_run_or_nonzero(
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
    ret_code: int,
) -> None:
    calls: list[argparse.Namespace] = []
    fake_cw = types.ModuleType("fractalpus.bus.close_wave")
    fake_cw.run_post_wave_consolidation = lambda a: calls.append(a)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus.close_wave", fake_cw)

    monkeypatch.setattr(org_bus.org_bus_supervisor, "cmd_close_wave", lambda *_a, **_kw: ret_code)
    fake_reap = types.ModuleType("fractalpus.bus.reap_orphans")
    fake_reap.sweep_orphans = lambda **_kw: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus.reap_orphans", fake_reap)

    args = argparse.Namespace(dry_run=dry_run, shifts_dir="", repo_root="")
    assert retire_mod.cmd_close_wave(args) == ret_code
    assert calls == []
    assert not getattr(args, "_consolidation_ran", False)


def test_cmd_close_wave_degrades_cleanly_on_import_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "fractalpus.bus.close_wave":
            raise ImportError("missing close_wave")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "fractalpus.bus.close_wave", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(org_bus.org_bus_supervisor, "cmd_close_wave", lambda *_a, **_kw: 0)
    fake_reap = types.ModuleType("fractalpus.bus.reap_orphans")
    fake_reap.sweep_orphans = lambda **_kw: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.bus.reap_orphans", fake_reap)

    args = argparse.Namespace(dry_run=False, shifts_dir="", repo_root="")
    assert retire_mod.cmd_close_wave(args) == 0


# ---------------------------------------------------------------------------
# 7. EXPIRED ReservationStateError RSI fix in _run_post_retire_hooks
# ---------------------------------------------------------------------------


def test_retire_expired_reservation_settles_cleanly_without_degraded_noise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    shifts_dir = ops / "shifts"
    cid = "44444444-4444-4444-8444-444444444444"
    _seed_shift_card(shifts_dir, cid, "slot_expired", completed=True)
    # Add budget_reservation_id to the seeded card
    card_path = shifts_dir / f"{cid}.json"
    card = json.loads(card_path.read_text(encoding="utf-8"))
    card["budget_reservation_id"] = "res-expired-001"
    card_path.write_text(json.dumps(card), encoding="utf-8")

    class ReservationStateError(Exception):
        pass

    class _FakeLedger:
        def reap_expired(self) -> int:
            return 0

        def close(self) -> None:
            pass

    from fractalpus.bus_cells import _deps as bus_deps

    degraded_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        bus_deps,
        "record_degraded_organ",
        lambda organ, error="", *, ops_dir=None, **_kw: degraded_calls.append({"organ": organ, "error": str(error)}),
    )
    monkeypatch.setattr(org_bus, "get_budget_ledger", lambda _ops: _FakeLedger())
    monkeypatch.setattr(
        org_bus,
        "budget_finalize_launch",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            ReservationStateError("Cannot commit reservation 'res-expired-001' in state 'EXPIRED'")
        ),
    )

    res = retire_mod._run_post_retire_hooks(
        repo_root=repo,
        ops_dir=ops,
        retired_cids=[cid],
        context={"shifts_dir": str(shifts_dir), "skip_worktree_cleanup": True},
    )
    captured = capsys.readouterr()
    assert res["ok"] is True
    assert "res-expired-001" in res["budget_settled"]
    assert degraded_calls == []
    assert "[degraded-organ]" not in captured.err


def test_retire_non_expired_reservation_error_still_logs_degraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    shifts_dir = ops / "shifts"
    cid = "55555555-5555-4555-8555-555555555555"
    _seed_shift_card(shifts_dir, cid, "slot_bad_res", completed=True)
    card_path = shifts_dir / f"{cid}.json"
    card = json.loads(card_path.read_text(encoding="utf-8"))
    card["budget_reservation_id"] = "res-broken-001"
    card_path.write_text(json.dumps(card), encoding="utf-8")

    class _FakeLedger:
        def reap_expired(self) -> int:
            return 0

        def close(self) -> None:
            pass

    from fractalpus.bus_cells import _deps as bus_deps

    degraded_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        bus_deps,
        "record_degraded_organ",
        lambda organ, error="", *, ops_dir=None, **_kw: degraded_calls.append({"organ": organ, "error": str(error)}),
    )
    monkeypatch.setattr(org_bus, "get_budget_ledger", lambda _ops: _FakeLedger())
    monkeypatch.setattr(
        org_bus,
        "budget_finalize_launch",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("sqlite disk I/O error")),
    )

    res = retire_mod._run_post_retire_hooks(
        repo_root=repo,
        ops_dir=ops,
        retired_cids=[cid],
        context={"shifts_dir": str(shifts_dir), "skip_worktree_cleanup": True},
    )
    assert res["ok"] is True
    assert "res-broken-001" not in res["budget_settled"]
    assert any(c["organ"] == "budget_finalize_launch" for c in degraded_calls)


def test_retire_real_budget_ledger_expired_reservation_skips_degraded_organ(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.budget.ledger import BudgetLedger

    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    shifts_dir = ops / "shifts"
    cid = "66666666-6666-4666-8666-666666666666"
    _seed_shift_card(shifts_dir, cid, "slot_real_expired", completed=True)

    ledger = BudgetLedger(ops / "budget.sqlite")
    ledger.set_cap("org_bus", 100.0)
    handle = ledger.reserve("agent-1", "org_bus", 1.0, lease_ttl_s=1.0, now=1.0)
    # Expire the reservation
    assert ledger.reap_expired(now=100.0) == 1

    card_path = shifts_dir / f"{cid}.json"
    card = json.loads(card_path.read_text(encoding="utf-8"))
    card["budget_reservation_id"] = handle.reservation_id
    card_path.write_text(json.dumps(card), encoding="utf-8")

    monkeypatch.setattr(org_bus, "get_budget_ledger", lambda _ops: ledger)

    res = retire_mod._run_post_retire_hooks(
        repo_root=repo,
        ops_dir=ops,
        retired_cids=[cid],
        context={"shifts_dir": str(shifts_dir), "skip_worktree_cleanup": True},
    )
    captured = capsys.readouterr()
    assert res["ok"] is True
    assert handle.reservation_id in res["budget_settled"]
    assert "[degraded-organ]" not in captured.err
