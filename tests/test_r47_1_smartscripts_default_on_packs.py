"""E2E tests for Default-ON SmartScripts seeding, stack packs, upgrade hook, and CLI input parsing.

Covers:
1. Default-ON ``fractalpus init`` seeding across all 5 stack markers, idempotency,
   ``--no-smartscripts``, ``capability_index.json``, ``.ops/capability_ledger.jsonl``,
   and ``fractalpus.doctor._check_smartscripts_integrity``.
2. Default-ON ``fractalpus upgrade --repo <tmp_repo>`` seeding (human & ``--json``
   modes, ``--dry-run``, ``--no-smartscripts``, isolated ``--plugins-dir``).
3. Live ``$0`` stack SmartScript execution via ``SmartScriptRuntime`` and direct
   ``execute_stack_pack`` (including Blood cache pruning containment safety).
4. Schema-aware ``--input`` parsing regression test for ``ci-unblock`` ``run_id``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus import cli, doctor
from fractalpus.commands import init_smartscripts_cell
from fractalpus.smartscripts import __main__ as ss_main
from fractalpus.smartscripts.compiler import _sha256_hex, generate_script_source
from fractalpus.smartscripts.fleet_ops import FLEET_SKILL_IDS, build_fleet_manifest
from fractalpus.smartscripts.fleet_starter_pack import seed_default_smartscripts
from fractalpus.smartscripts.runtime import SmartScriptRuntime
from fractalpus.smartscripts.stack_packs import (
    _is_contained_non_escaping_path,
    build_stack_pack_manifest,
    execute_stack_pack,
    main as stack_main,
    materialize_stack_packs,
)

UNIVERSAL_SKILLS = set(FLEET_SKILL_IDS)


def _init_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", str(repo_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    return repo_dir


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def _extract_index_skill_ids(index_data: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(index_data, dict):
        for key in ("skills", "smartscripts", "entries", "capabilities"):
            val = index_data.get(key)
            if isinstance(val, dict):
                found.update(str(k) for k in val.keys())
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        found.add(item)
                    elif isinstance(item, dict):
                        sid = item.get("skill_id") or item.get("id") or item.get("name")
                        if sid:
                            found.add(str(sid))
        # Also handle flat mapping skill_id -> metadata
        if not found:
            for k, v in index_data.items():
                if isinstance(v, dict) and ("skill_id" in v or "version" in v or "active_version" in v):
                    found.add(str(k))
    elif isinstance(index_data, list):
        for item in index_data:
            if isinstance(item, str):
                found.add(item)
            elif isinstance(item, dict):
                sid = item.get("skill_id") or item.get("id") or item.get("name")
                if sid:
                    found.add(str(sid))
    return found


def _write_stack_marker(repo_dir: Path, stack_key: str) -> None:
    if stack_key == "godot":
        (repo_dir / "project.godot").write_text(
            'config_version=5\n\n[application]\nconfig/name="TestGame"\n',
            encoding="utf-8",
        )
        (repo_dir / "main.gd").write_text("extends Node\n", encoding="utf-8")
    elif stack_key == "python":
        (repo_dir / "pyproject.toml").write_text(
            '[project]\nname = "test-pkg"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        (repo_dir / "app.py").write_text("def hello() -> str:\n    return 'ok'\n", encoding="utf-8")
    elif stack_key == "rust":
        (repo_dir / "Cargo.toml").write_text(
            '[package]\nname = "test_crate"\nversion = "0.1.0"\nedition = "2021"\n',
            encoding="utf-8",
        )
    elif stack_key == "typescript":
        (repo_dir / "package.json").write_text(
            json.dumps({"name": "test-ts", "version": "0.1.0"}, indent=2) + "\n",
            encoding="utf-8",
        )
        (repo_dir / "tsconfig.json").write_text(
            json.dumps({"compilerOptions": {"strict": True}}, indent=2) + "\n",
            encoding="utf-8",
        )
    elif stack_key == "blood":
        (repo_dir / "workspace.blood").write_text(
            "workspace test_ws\n",
            encoding="utf-8",
        )
    else:
        raise ValueError(f"Unknown stack_key: {stack_key}")


@pytest.fixture(autouse=True)
def _clear_jev_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")


# ---------------------------------------------------------------------------
# 1. Default-ON `fractalpus init` Seeding & `fractalpus doctor` Pass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stack_key", "expected_stack_skill"),
    [
        ("godot", "stack-godot-headless-verify"),
        ("python", "stack-python-verify"),
        ("rust", "stack-rust-cargo-verify"),
        ("typescript", "stack-node-ts-verify"),
        ("blood", "stack-blood-verify-prune"),
    ],
)
def test_init_default_on_seeds_universal_and_stack_packs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    stack_key: str,
    expected_stack_skill: str,
) -> None:
    repo = _init_git_repo(tmp_path / f"repo-{stack_key}")
    _write_stack_marker(repo, stack_key)

    rc = cli.main(["init", str(repo)])
    captured = capsys.readouterr()
    assert rc == 0, f"init failed: stdout={captured.out} stderr={captured.err}"

    ss_dir = repo / ".ops" / "smartscripts"
    assert ss_dir.is_dir()

    expected_skills = UNIVERSAL_SKILLS | {expected_stack_skill}
    for skill_id in expected_skills:
        skill_dir = ss_dir / skill_id
        assert skill_dir.is_dir(), f"missing seeded skill dir: {skill_id}"
        assert (skill_dir / "v1.manifest.json").is_file()
        assert (skill_dir / "v1_script.py").is_file()
        assert (skill_dir / "active.json").is_file()

    # capability_index.json exists, is valid JSON, and lists all universal + stack scripts
    index_path = ss_dir / "capability_index.json"
    assert index_path.is_file()
    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    indexed_ids = _extract_index_skill_ids(index_data)
    assert expected_skills.issubset(indexed_ids), (
        f"missing skills in capability_index.json: {expected_skills - indexed_ids}"
    )

    # .ops/capability_ledger.jsonl records available + enabled events
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    events = _read_jsonl(ledger_path)
    state_pairs = {(e.get("capability_id"), e.get("state")) for e in events}
    for skill_id in expected_skills:
        assert (skill_id, "available") in state_pairs
        assert (skill_id, "enabled") in state_pairs

    # Doctor integrity check passes with status == "ok"
    check = doctor._check_smartscripts_integrity(repo, {"apply_fix": False})
    assert check["id"] == "smartscripts.integrity"
    assert check["status"] == "ok", f"doctor check failed: {check}"

    # Idempotency: re-seeding emits 0 duplicate ledger events
    count_before = len(events)
    res2 = seed_default_smartscripts(repo)
    assert res2["ok"] is True
    assert res2["ledger_events_emitted"] == 0
    events_after = _read_jsonl(ledger_path)
    assert len(events_after) == count_before


def test_init_idempotent_preserves_user_edited_and_v2_skills(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo-preserve")
    _write_stack_marker(repo, "python")

    assert cli.main(["init", str(repo)]) == 0
    ss_dir = repo / ".ops" / "smartscripts"

    # Simulate user hand-editing stack-python-verify/v1_script.py
    edited_script = ss_dir / "stack-python-verify" / "v1_script.py"
    custom_marker = "# USER CUSTOM EDIT\n"
    edited_script.write_text(edited_script.read_text(encoding="utf-8") + custom_marker, encoding="utf-8")

    # Simulate user upgrading pre-pr-verify to active_version == 2
    active_v2_path = ss_dir / "pre-pr-verify" / "active.json"
    custom, source = build_fleet_manifest("pre-pr-verify", version=2)
    custom.save(active_v2_path.parent / "v2.manifest.json")
    (active_v2_path.parent / "v2_script.py").write_text(source, encoding="utf-8")
    active_v2 = {"skill_id": "pre-pr-verify", "active_version": 2, "versions": [1, 2]}
    active_v2_path.write_text(json.dumps(active_v2, indent=2) + "\n", encoding="utf-8")

    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    events_before = len(_read_jsonl(ledger_path))

    res = seed_default_smartscripts(repo)
    assert res["ok"] is True
    assert res["all_seeded"] == []
    assert res["ledger_events_emitted"] == 0
    assert len(_read_jsonl(ledger_path)) == events_before

    # Neither user edit nor active v2 pointer should be clobbered
    assert custom_marker in edited_script.read_text(encoding="utf-8")
    assert json.loads(active_v2_path.read_text(encoding="utf-8"))["active_version"] == 2


def test_reseed_excludes_skipped_and_disabled_skills_from_new_ledger(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo-disabled")
    _write_stack_marker(repo, "python")
    store = tmp_path / "other-store" / "smartscripts"
    seed_default_smartscripts(repo, store_dir=store, record_ledger=False)
    for sid in ("ci-unblock", "stack-python-verify"):
        path = store / sid / "v1.manifest.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["enabled"] = False
        path.write_text(json.dumps(data), encoding="utf-8")

    summary = seed_default_smartscripts(repo, store_dir=store)
    assert summary["total_seeded"] == summary["ledger_events_emitted"] == 0
    assert not (store.parent / "capability_ledger.jsonl").exists()
    assert not (repo / ".ops" / "capability_ledger.jsonl").exists()
    for sid in ("ci-unblock", "stack-python-verify"):
        receipt = SmartScriptRuntime(store_dir=store).run(sid, {"repo_root": str(repo)})
        assert not receipt.success and receipt.fallback_reason == "skill_disabled"


def test_init_no_smartscripts_skips_seeding(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo-no-ss")
    _write_stack_marker(repo, "python")

    rc = cli.main(["init", str(repo), "--no-smartscripts"])
    assert rc == 0
    assert not (repo / ".ops" / "smartscripts").exists()


# ---------------------------------------------------------------------------
# 2. Default-ON `fractalpus upgrade --repo <tmp_repo>` Seeding
# ---------------------------------------------------------------------------


def test_human_upgrade_all_repos_seeds_every_registered_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repos = [_init_git_repo(tmp_path / name) for name in ("alpha", "beta")]
    missing = tmp_path / "missing"
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    registry = tmp_path / "repos.json"
    monkeypatch.setenv("FRACTALPUS_FLEET_REGISTRY", str(registry))
    for repo in repos:
        assert cli.main(["init", str(repo), "--no-smartscripts"]) == 0
        assert not (repo / ".ops" / "smartscripts").exists()
    registry.write_text(json.dumps({
        "version": 1,
        "repos": [{"path": str(path)} for path in [*repos, missing]],
    }), encoding="utf-8")
    capsys.readouterr()

    assert cli.main(["upgrade", "--all-repos", "--plugins-dir", str(plugins)]) == 0
    assert "[seeded] 2 repo(s)" in capsys.readouterr().out
    for repo in repos:
        store = repo / ".ops" / "smartscripts"
        assert all((store / sid / "v1.manifest.json").is_file() for sid in UNIVERSAL_SKILLS)
    assert not missing.exists()


def test_upgrade_legacy_repo_list_deduplicates_paths_and_skips_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "registered")
    ignored = _init_git_repo(tmp_path / "missing")
    entries = [str(repo), {"repo": str(repo)}, {"path": str(ignored), "status": "missing"}]
    migrations = SimpleNamespace(list_fleet_repos=lambda: entries)
    monkeypatch.setattr(init_smartscripts_cell, "_try_load_migrations_module", lambda: migrations)
    summary = init_smartscripts_cell._seed_repos_for_upgrade(SimpleNamespace(all_repos=True))
    assert summary["total_repos_seeded"] == 1
    assert (repo / ".ops" / "smartscripts" / "ci-unblock" / "active.json").is_file()
    assert not (ignored / ".ops").exists()


def test_upgrade_seeds_smartscripts_human_and_json_modes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_git_repo(tmp_path / "repo-upgrade")
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    _write_stack_marker(repo, "python")

    assert cli.main(["init", str(repo), "--no-smartscripts"]) == 0
    assert not (repo / ".ops" / "smartscripts").exists()

    # --dry-run must NOT create .ops/smartscripts
    rc_dry = cli.main([
        "upgrade",
        "--repo", str(repo),
        "--plugins-dir", str(plugins_dir),
        "--dry-run",
    ])
    capsys.readouterr()
    assert rc_dry == 0
    assert not (repo / ".ops" / "smartscripts").exists()

    # --no-smartscripts must NOT create .ops/smartscripts
    rc_skip = cli.main([
        "upgrade",
        "--repo", str(repo),
        "--plugins-dir", str(plugins_dir),
        "--no-smartscripts",
    ])
    capsys.readouterr()
    assert rc_skip == 0
    assert not (repo / ".ops" / "smartscripts").exists()

    # --json mode seeds and returns smartscripts_seed summary
    rc_json = cli.main([
        "upgrade",
        "--repo", str(repo),
        "--plugins-dir", str(plugins_dir),
        "--json",
    ])
    json_out = capsys.readouterr().out
    assert rc_json == 0
    payload = json.loads(json_out)
    assert "smartscripts_seed" in payload
    seed_info = payload["smartscripts_seed"]
    assert seed_info["ok"] is True
    assert seed_info["total_seeded"] >= 6
    assert (repo / ".ops" / "smartscripts").is_dir()

    # Human mode prints smartscripts seeded summary cleanly
    rc_human = cli.main([
        "upgrade",
        "--repo", str(repo),
        "--plugins-dir", str(plugins_dir),
    ])
    human_out = capsys.readouterr().out
    assert rc_human == 0
    assert "smartscripts" in human_out.lower()
    assert "seeded" in human_out.lower()


# ---------------------------------------------------------------------------
# 3. Live `$0` Stack SmartScript Execution via `SmartScriptRuntime`
# ---------------------------------------------------------------------------


def test_runtime_missing_godot_never_reports_effective(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "repo-godot-run")
    _write_stack_marker(repo, "godot")

    store_dir = repo / ".ops" / "smartscripts"
    materialize_stack_packs(repo, store_dir=store_dir, stacks=["godot"])
    monkeypatch.setenv("PATH", str(tmp_path))

    runtime = SmartScriptRuntime(store_dir=store_dir)
    receipt = runtime.run(
        "stack-godot-headless-verify",
        {"repo_root": str(repo)},
    )
    assert receipt.success is False
    assert json.loads(receipt.outputs["stdout"])["status"] == "godot_absent"
    assert receipt.tokens_used == 0
    assert receipt.baseline_tokens_saved == 0

    ledger_events = _read_jsonl(repo / ".ops" / "capability_ledger.jsonl")
    assert not any(
        e.get("capability_id") == "stack-godot-headless-verify"
        and e.get("state") == "effective"
        for e in ledger_events
    )


def test_runtime_executes_python_stack_pack_zero_tokens(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo-py-run")
    _write_stack_marker(repo, "python")

    store_dir = repo / ".ops" / "smartscripts"
    materialize_stack_packs(repo, store_dir=store_dir, stacks=["python"])
    manifest = json.loads((store_dir / "stack-python-verify" / "v1.manifest.json").read_text())
    assert manifest["seed_status"] == "seeded_unverified"
    assert manifest.get("provenance") != "live_execution"
    assert manifest["verified_run_count"] == 0
    assert manifest["steps"][0]["avg_tokens_used"] == 0

    runtime = SmartScriptRuntime(store_dir=store_dir)
    preview = runtime.run("stack-python-verify", {"repo_root": str(repo), "dry_run": True})
    assert preview.success
    assert json.loads(preview.outputs["stdout"])["status"] == "dry_run"
    assert not (repo / "__pycache__").exists()
    receipt = runtime.run(
        "stack-python-verify",
        {"repo_root": str(repo)},
    )
    assert receipt.success is True, f"python receipt failed: {receipt}"
    assert receipt.tokens_used == 0
    assert receipt.baseline_tokens_saved == 0
    assert json.loads(receipt.outputs["stdout"])["status"] == "manifest_and_syntax_verified"

    ledger_events = _read_jsonl(repo / ".ops" / "capability_ledger.jsonl")
    assert any(
        e.get("capability_id") == "stack-python-verify"
        and e.get("state") == "effective"
        for e in ledger_events
    ), f"missing effective ledger event: {ledger_events}"


def test_runtime_blood_prune_and_dry_run_forwarded_to_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "repo blood")
    _write_stack_marker(repo, "blood")
    materialize_stack_packs(repo, stacks=["blood"])
    monkeypatch.setenv("PATH", str(tmp_path))
    runtime = SmartScriptRuntime(store_dir=repo / ".ops" / "smartscripts")
    skill_id = "stack-blood-verify-prune"
    stale = repo / ".blood" / "cache" / "stale.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale")

    default = runtime.run(skill_id, {"repo_root": str(repo)})
    assert default.success and json.loads(default.outputs["stdout"])["pruned_paths"] == []
    assert stale.exists()

    inputs = {"repo_root": str(repo), "prune": True}
    preview = runtime.run(skill_id, {**inputs, "dry_run": True})
    assert preview.success and json.loads(preview.outputs["stdout"])["status"] == "dry_run"
    assert stale.exists()

    pruned = runtime.run(skill_id, inputs)
    assert pruned.success
    assert json.loads(pruned.outputs["stdout"])["pruned_paths"] == [".blood/cache"]
    assert not stale.parent.exists()


def test_stack_cli_rejects_invalid_bool_and_preserves_bare_flags(tmp_path: Path) -> None:
    _write_stack_marker(tmp_path, "blood")
    args = ["exec", "stack-blood-verify-prune", "--repo-root", str(tmp_path)]
    with pytest.raises(SystemExit) as exc:
        stack_main([*args, "--prune=maybe"])
    assert exc.value.code == 2
    assert stack_main([*args, "--prune", "--dry-run"]) == 0


@pytest.mark.parametrize("state", [{}, {"enabled": False}, {"rollback_disabled": True}])
def test_upgrade_refreshes_only_enabled_stale_stack_pack(tmp_path: Path, state: dict[str, bool]) -> None:
    skill_id = "stack-python-verify"
    store_dir = tmp_path / ".ops" / "smartscripts"
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True)
    old, _ = build_stack_pack_manifest(skill_id)
    assert old.provenance == "seeded" and old.verified_run_count == 0
    # Reproduce the signed prior release that omitted the dry-run argument.
    old.steps[0].params["argv"].remove("--dry-run={{dry_run}}")
    script = generate_script_source(old)
    old.script_sha256 = _sha256_hex(script)
    old.manifest_sha256 = old.compute_sha256()
    (skill_dir / "v1_script.py").write_text(script, encoding="utf-8")
    path = skill_dir / "v1.manifest.json"
    path.write_text(json.dumps({**old.to_dict(), **state}), encoding="utf-8")
    (skill_dir / "active.json").write_text('{"active_version": 1}', encoding="utf-8")
    before = path.read_bytes()
    summary = materialize_stack_packs(tmp_path, stacks=["python"])
    if state:
        assert summary["skipped"] == [skill_id]
        assert path.read_bytes() == before
    else:
        assert summary["refreshed"] == [skill_id]
        assert "--dry-run={{dry_run}}" in json.loads(path.read_text())["steps"][0]["params"]["argv"]


def test_blood_stack_pack_prunes_cache_and_rejects_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "repo-blood-run")
    _write_stack_marker(repo, "blood")

    # Ensure deterministic offline execution even if `blood` binary were present
    monkeypatch.setattr("fractalpus.smartscripts.stack_packs.shutil.which", lambda _name: None)

    cache_dir = repo / ".blood" / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    stale_file = cache_dir / "stale.tmp"
    stale_file.write_text("stale", encoding="utf-8")

    # Valid prune removes .blood/cache
    res = execute_stack_pack("stack-blood-verify-prune", repo, prune=True)
    assert res["ok"] is True
    assert ".blood/cache" in res["pruned_paths"]
    assert not cache_dir.exists()

    # Escape / symlink rejection test
    outside_dir = tmp_path / "outside-secret"
    outside_dir.mkdir(parents=True, exist_ok=True)
    outside_sentinel = outside_dir / "keep.txt"
    outside_sentinel.write_text("do-not-delete", encoding="utf-8")

    blood_parent = repo / ".blood"
    blood_parent.mkdir(parents=True, exist_ok=True)
    escape_cache = blood_parent / "cache"

    symlink_created = False
    try:
        os.symlink(str(outside_dir), str(escape_cache), target_is_directory=True)
        symlink_created = True
    except (OSError, NotImplementedError):
        symlink_created = False

    if symlink_created:
        res_escape = execute_stack_pack("stack-blood-verify-prune", repo, prune=True)
        assert res_escape["ok"] is False
        assert res_escape["status"] == "prune_path_containment_rejected"
        assert outside_sentinel.is_file()
        assert not _is_contained_non_escaping_path(escape_cache, repo.resolve())
    else:
        # Windows without symlink privilege: simulate symlink/escape via Path methods
        escape_cache.mkdir(parents=True, exist_ok=True)
        orig_is_symlink = Path.is_symlink

        def _fake_is_symlink(self: Path) -> bool:
            if self == escape_cache:
                return True
            return orig_is_symlink(self)

        monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
        res_escape = execute_stack_pack("stack-blood-verify-prune", repo, prune=True)
        assert res_escape["ok"] is False
        assert res_escape["status"] == "prune_path_containment_rejected"
        assert outside_sentinel.is_file()


def test_rust_and_node_ts_stack_packs_execute_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("fractalpus.smartscripts.stack_packs.shutil.which", lambda _name: None)

    rust_repo = _init_git_repo(tmp_path / "repo-rust-offline")
    _write_stack_marker(rust_repo, "rust")
    rust_res = execute_stack_pack("stack-rust-cargo-verify", rust_repo)
    assert rust_res["ok"] is True
    assert rust_res["status"] == "manifest_verified_cargo_absent"

    ts_repo = _init_git_repo(tmp_path / "repo-ts-offline")
    _write_stack_marker(ts_repo, "typescript")
    ts_res = execute_stack_pack("stack-node-ts-verify", ts_repo)
    assert ts_res["ok"] is True
    assert ts_res["status"] == "manifest_verified_offline"


# ---------------------------------------------------------------------------
# 4. Regression Test for `@cos-3` Schema-Aware `--input` Parsing
# ---------------------------------------------------------------------------


def test_cli_run_ci_unblock_preserves_run_id_as_str(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_git_repo(tmp_path / "repo-ci-unblock")
    seed_default_smartscripts(repo, include_stack_packs=False)

    rc = ss_main.main([
        "run",
        "ci-unblock",
        "--input",
        "run_id=51884702668",
        "--sandbox",
        str(repo),
        "--dry-run",
        "--json",
    ])
    captured = capsys.readouterr()
    assert rc == 0, f"ci-unblock run failed: stdout={captured.out} stderr={captured.err}"

    payload = json.loads(captured.out)
    assert payload["ok"] is True

    # Verify run_id remained a str ("51884702668"), NOT coerced to int
    raw_text = json.dumps(payload)
    assert '"51884702668"' in raw_text
    assert ": 51884702668" not in raw_text


def test_parse_inputs_schema_aware_and_backward_compatible() -> None:
    parsed = ss_main._parse_inputs(
        ["run_id=51884702668", "dry_run=true", "pr_number=42", 'labels=["a"]'],
        schema_types={
            "run_id": "str",
            "dry_run": "bool",
            "pr_number": "int",
            "labels": "list",
        },
    )
    assert parsed["run_id"] == "51884702668"
    assert isinstance(parsed["run_id"], str)
    assert parsed["dry_run"] is True
    assert parsed["pr_number"] == 42
    assert isinstance(parsed["pr_number"], int)
    assert parsed["labels"] == ["a"]

    # Backward compatibility when schema_types is None
    legacy = ss_main._parse_inputs(["run_id=51884702668", "flag=false", "ratio=1.5"])
    assert legacy["run_id"] == 51884702668
    assert isinstance(legacy["run_id"], int)
    assert legacy["flag"] is False
    assert legacy["ratio"] == 1.5
