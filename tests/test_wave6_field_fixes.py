"""Comprehensive real subprocess & filesystem E2E tests for Wave 6E-2 field fixes (#97)."""
from __future__ import annotations

import http.server
import json
import os
import pathlib
import subprocess
import sys
import threading
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
ORG_BUS_SCRIPT = SCRIPTS_DIR / "org_bus.py"
CLI_SCRIPT = SCRIPTS_DIR / "fractalpus_cli.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus_cli  # noqa: E402
import org_bus  # noqa: E402


def _make_fake_cs_server(initial_convs: dict[str, dict[str, Any]]):
    """Spin up a minimal loopback ConversationService HTTP server for real subprocess E2E tests."""
    state: dict[str, Any] = {
        "convs": {k: json.loads(json.dumps(v)) for k, v in initial_convs.items()},
        "calls": [],
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(raw) if raw else {}
            method = self.path.rsplit("/", 1)[-1]
            state["calls"].append({"method": method, "payload": payload})
            cid = str(payload.get("conversationId") or "")

            if method == "GetConversation":
                conv = state["convs"].get(cid)
                if conv is None:
                    self._send_json(404, {"error": f"unknown conversation {cid}"})
                    return
                self._send_json(200, {"conversation": conv})
                return

            if method == "UpdateConversation":
                conv = state["convs"].setdefault(cid, {"id": cid, "annotations": {}, "state": {"runState": "RUN_STATE_IDLE"}})
                ann = payload.get("annotations") or {}
                conv.setdefault("annotations", {}).update(ann)
                self._send_json(200, {"conversation": conv})
                return

            if method == "SendMessage":
                self._send_json(200, {"ok": True})
                return

            self._send_json(404, {"error": f"unsupported method {method}"})

        def _send_json(self, code: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"127.0.0.1:{port}", state


def _run_py(script: pathlib.Path, args: list[str], *, env_extra: dict[str, str] | None = None, cwd: pathlib.Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("ANTIGRAVITY_LS_ADDRESS", None)
    env.pop("ANTIGRAVITY_CSRF_TOKEN", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-B", str(script), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _write_json(path: pathlib.Path, data: dict[str, Any]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _setup_repo_with_shifts(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    repo = tmp_path / "repo"
    ops = tmp_path / "ops"
    shifts = ops / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)
    _write_json(
        repo / ".ops" / "fractalpus.json",
        {
            "schema_version": "1.0",
            "paths": {
                "ops_runtime_dir": str(ops),
                "shifts_dir": str(shifts),
            },
            "shift_budgets": {
                "yellow_steps": 100,
                "red_steps": 200,
            },
            "models": {
                "l0": "gemini-4-neon-high",
                "l1": "gemini-4-neon-medium",
                "l2": "gemini-helium-high",
                "l3": "gemini-helium-medium",
                "worker": "gemini-helium-medium",
                "role_overrides": {
                    "chief_of_staff": "worker",
                    "reviewer": "l2",
                    "custom_role": "gemini-4-neon-low",
                },
            },
        },
    )
    return repo, ops, shifts


def test_e2e_retire_stamps_shift_and_pcp_cards_and_hides_from_status(tmp_path: pathlib.Path) -> None:
    repo, ops, shifts = _setup_repo_with_shifts(tmp_path)
    out_dir = ops / "l2_worker_a"
    pcp_card = out_dir / "pcp_card.json"
    central_card = shifts / "cid-retire-1.json"

    base_card = {
        "schema_version": "1.0",
        "conversation_id": "cid-retire-1",
        "level": "L2",
        "role": "builder",
        "slot": "l2_retire_target",
        "title": "L2 Retire Target",
        "parent_conversation_id": "cid-parent-1",
        "deliverable_path": str(out_dir / "deliverable.md"),
        "done_sentinel": str(out_dir / "DONE.json"),
        "requested_model": "gemini-helium-high",
        "effective_model_arg": "gemini-helium-high",
        "custom_metric_field": "preserve-me",
        "epic_issue": "95",
        "ticket_issue": "97",
    }
    _write_json(pcp_card, base_card)
    _write_json(central_card, {**base_card, "pcp_card_path": str(pcp_card)})

    active_card = {
        "schema_version": "1.0",
        "conversation_id": "cid-active-1",
        "level": "L2",
        "role": "builder",
        "slot": "l2_active_peer",
        "title": "L2 Active Peer",
        "parent_conversation_id": "cid-parent-1",
        "requested_model": "gemini-helium-high",
        "steps": 42,
    }
    _write_json(shifts / "cid-active-1.json", active_card)

    server, addr, state = _make_fake_cs_server(
        {
            "cid-retire-1": {
                "id": "cid-retire-1",
                "annotations": {"title": "L2 Retire Target", "tags": ["l2"]},
                "state": {"runState": "RUN_STATE_IDLE"},
            },
            "cid-active-1": {
                "id": "cid-active-1",
                "annotations": {"title": "L2 Active Peer", "tags": ["l2"]},
                "state": {"runState": "RUN_STATE_RUNNING"},
            },
        }
    )
    try:
        env = {"ANTIGRAVITY_LS_ADDRESS": addr, "ANTIGRAVITY_CSRF_TOKEN": "test-csrf"}
        proc = _run_py(
            ORG_BUS_SCRIPT,
            [
                "retire",
                "--conversation-id",
                "cid-retire-1",
                "--archive",
                "--repo-root",
                str(repo),
            ],
            env_extra=env,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        receipt = json.loads(proc.stdout)
        assert receipt["retired"] == "cid-retire-1"
        assert receipt["archived"] is True
        assert receipt["retired_utc"].endswith("Z")
        updated_norm = {os.path.normcase(str(pathlib.Path(p).resolve())) for p in receipt["cards_updated"]}
        assert os.path.normcase(str(central_card.resolve())) in updated_norm
        assert os.path.normcase(str(pcp_card.resolve())) in updated_norm

        for cp in (central_card, pcp_card):
            stamped = json.loads(cp.read_text(encoding="utf-8"))
            assert stamped["status"] == "retired"
            assert stamped["retired_utc"] == receipt["retired_utc"]
            assert stamped["archived"] is True
            assert stamped["custom_metric_field"] == "preserve-me"
            assert stamped["epic_issue"] == "95"
            assert stamped["ticket_issue"] == "97"
            assert stamped["requested_model"] == "gemini-helium-high"

        # Default bare status excludes retired card
        st_active = _run_py(ORG_BUS_SCRIPT, ["status", "--repo-root", str(repo)], env_extra=env)
        assert st_active.returncode == 0, st_active.stderr
        rows = json.loads(st_active.stdout)
        cids = [r["conversation_id"] for r in rows]
        assert "cid-active-1" in cids
        assert "cid-retire-1" not in cids

        # --include-retired reveals it
        st_all = _run_py(ORG_BUS_SCRIPT, ["status", "--repo-root", str(repo), "--include-retired"], env_extra=env)
        assert st_all.returncode == 0, st_all.stderr
        rows_all = {r["conversation_id"]: r for r in json.loads(st_all.stdout)}
        assert "cid-retire-1" in rows_all
        assert rows_all["cid-retire-1"]["retired"] is True
        assert rows_all["cid-retire-1"]["status"] == "retired"

        # Bare status --tree also excludes retired unless --include-retired
        tree_active = _run_py(ORG_BUS_SCRIPT, ["status", "--tree", "--json", "--repo-root", str(repo)], env_extra=env)
        assert tree_active.returncode == 0, tree_active.stderr
        tree_data = json.loads(tree_active.stdout)
        assert tree_data["total_nodes"] == 1
        assert tree_data["roots"][0]["conversation_id"] == "cid-active-1"

        tree_all = _run_py(ORG_BUS_SCRIPT, ["status", "--tree", "--json", "--repo-root", str(repo), "--include-retired"], env_extra=env)
        assert tree_all.returncode == 0, tree_all.stderr
        assert json.loads(tree_all.stdout)["total_nodes"] == 2
        assert state["convs"]["cid-retire-1"]["annotations"]["archived"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_e2e_rebind_from_parent_updates_live_children_and_emits_manifest(tmp_path: pathlib.Path) -> None:
    repo, ops, shifts = _setup_repo_with_shifts(tmp_path)
    out_live = ops / "l2_live"
    live_pcp = out_live / "pcp_card.json"
    live_central = shifts / "cid-live.json"
    live_card = {
        "schema_version": "1.0",
        "conversation_id": "cid-live",
        "level": "L2",
        "role": "builder",
        "slot": "l2_live_child",
        "title": "Live Child",
        "parent_conversation_id": "cid-old-l1",
        "output_dir": str(out_live),
        "deliverable_path": str(out_live / "deliverable.md"),
        "done_sentinel": str(out_live / "DONE.json"),
        "effective_model_arg": "gemini-helium-high",
        "pcp_card_path": str(live_pcp),
    }
    _write_json(live_pcp, live_card)
    _write_json(live_central, live_card)

    # Retired child must be skipped
    retired_card = {
        "schema_version": "1.0",
        "conversation_id": "cid-retired-child",
        "level": "L2",
        "role": "builder",
        "slot": "l2_retired_child",
        "parent_conversation_id": "cid-old-l1",
        "status": "retired",
        "retired_utc": "2026-12-19T00:00:00Z",
    }
    _write_json(shifts / "cid-retired-child.json", retired_card)

    # Child with valid matching DONE.json (including deliverable.md on disk) must be skipped
    done_out = ops / "l2_done"
    done_out.mkdir(parents=True, exist_ok=True)
    done_deliv = done_out / "deliverable.md"
    done_deliv.write_text("# Done\n", encoding="utf-8")
    done_sentinel = done_out / "DONE.json"
    _write_json(
        done_sentinel,
        {
            "slot": "l2_done_child",
            "status": "completed",
            "conversation_id": "cid-done-child",
            "deliverable_path": str(done_deliv),
            "completed_utc": "2026-12-19T01:00:00Z",
        },
    )
    _write_json(
        shifts / "cid-done-child.json",
        {
            "schema_version": "1.0",
            "conversation_id": "cid-done-child",
            "level": "L2",
            "role": "builder",
            "slot": "l2_done_child",
            "parent_conversation_id": "cid-old-l1",
            "done_sentinel": str(done_sentinel),
        },
    )

    # Unrelated parent child must remain untouched
    _write_json(
        shifts / "cid-other.json",
        {
            "schema_version": "1.0",
            "conversation_id": "cid-other",
            "level": "L2",
            "role": "researcher",
            "slot": "l2_other",
            "parent_conversation_id": "cid-unrelated-l1",
        },
    )

    out_manifest = ops / "rebound_manifest.json"
    proc = _run_py(
        ORG_BUS_SCRIPT,
        [
            "rebind",
            "--from-parent",
            "cid-old-l1",
            "--to-parent",
            "cid-new-l1",
            "--out-manifest",
            str(out_manifest),
            "--repo-root",
            str(repo),
            "--no-notify",
        ],
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    res = json.loads(proc.stdout)
    assert res["new_parent_cid"] == "cid-new-l1"
    assert res["out_manifest_written"] is True
    assert [r["conversation_id"] for r in res["rebound"]] == ["cid-live"]
    skipped_cids = {s["conversation_id"] for s in res["skipped"]}
    assert "cid-retired-child" in skipped_cids
    assert "cid-done-child" in skipped_cids

    # Both central card and linked pcp_card.json updated
    for cp in (live_central, live_pcp):
        updated = json.loads(cp.read_text(encoding="utf-8"))
        assert updated["parent_conversation_id"] == "cid-new-l1"
        assert updated["previous_parent_conversation_id"] == "cid-old-l1"
        assert updated["rebind_utc"].endswith("Z")

    # Retired and unrelated cards untouched
    assert json.loads((shifts / "cid-retired-child.json").read_text(encoding="utf-8"))["parent_conversation_id"] == "cid-old-l1"
    assert json.loads((shifts / "cid-other.json").read_text(encoding="utf-8"))["parent_conversation_id"] == "cid-unrelated-l1"

    # Emitted manifest contains ONLY the surviving live child
    manifest = json.loads(out_manifest.read_text(encoding="utf-8"))
    assert manifest["parent_conversation_id"] == "cid-new-l1"
    assert [c["conversation_id"] for c in manifest["conversations"]] == ["cid-live"]
    assert manifest["conversations"][0]["slot"] == "l2_live_child"
    assert manifest["conversations"][0]["parent_conversation_id"] == "cid-new-l1"


def test_e2e_bare_status_and_tree_include_model_parent_level_role_steps_watchdog(tmp_path: pathlib.Path) -> None:
    repo, _, shifts = _setup_repo_with_shifts(tmp_path)
    # shift_budgets in fixture: yellow_steps=100, red_steps=200
    cards = [
        {
            "conversation_id": "cid-l1-green",
            "slot": "l1_root",
            "level": "L1",
            "role": "coordinator",
            "parent_conversation_id": "",
            "effective_model_arg": "gemini-4-neon-medium",
            "steps": 25,
        },
        {
            "conversation_id": "cid-l2-yellow",
            "slot": "l2_mid",
            "level": "L2",
            "role": "builder",
            "parent_conversation_id": "cid-l1-green",
            "requested_model": "gemini-helium-high",
            "steps": 150,
        },
        {
            "conversation_id": "cid-l3-red",
            "slot": "l3_leaf",
            "level": "L3",
            "role": "verifier",
            "parent_conversation_id": "cid-l2-yellow",
            "effective_model_arg": "gemini-helium-medium",
            "steps": 225,
        },
        {
            "conversation_id": "cid-l2-unknown",
            "slot": "l2_no_steps",
            "level": "L2",
            "role": "researcher",
            "parent_conversation_id": "cid-l1-green",
            "requested_model": "gemini-helium-medium",
        },
    ]
    for c in cards:
        _write_json(shifts / f"{c['conversation_id']}.json", c)

    # Bare status with zero --manifest (running from repo cwd!)
    proc = _run_py(ORG_BUS_SCRIPT, ["status"], cwd=repo)
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    rows = {r["conversation_id"]: r for r in json.loads(proc.stdout)}
    assert set(rows.keys()) == {c["conversation_id"] for c in cards}

    assert rows["cid-l1-green"]["model"] == "gemini-4-neon-medium"
    assert rows["cid-l1-green"]["level"] == "L1"
    assert rows["cid-l1-green"]["role"] == "coordinator"
    assert rows["cid-l1-green"]["parent_cid"] == ""
    assert rows["cid-l1-green"]["steps"] == 25
    assert rows["cid-l1-green"]["watchdog_zone"] == "GREEN"

    assert rows["cid-l2-yellow"]["model"] == "gemini-helium-high"
    assert rows["cid-l2-yellow"]["parent_cid"] == "cid-l1-green"
    assert rows["cid-l2-yellow"]["steps"] == 150
    assert rows["cid-l2-yellow"]["watchdog_zone"] == "YELLOW"

    assert rows["cid-l3-red"]["level"] == "L3"
    assert rows["cid-l3-red"]["role"] == "verifier"
    assert rows["cid-l3-red"]["steps"] == 225
    assert rows["cid-l3-red"]["watchdog_zone"] == "RED"

    assert rows["cid-l2-unknown"]["steps"] is None
    assert rows["cid-l2-unknown"]["watchdog_zone"] == "UNKNOWN"

    # Bare status --tree builds full L1 -> L2 -> L3 hierarchy without --manifest
    proc_tree = _run_py(ORG_BUS_SCRIPT, ["status", "--tree", "--json"], cwd=repo)
    assert proc_tree.returncode == 0, f"stderr={proc_tree.stderr}\nstdout={proc_tree.stdout}"
    tree = json.loads(proc_tree.stdout)
    assert tree["total_nodes"] == 4
    assert tree["max_depth"] == 2
    root = tree["roots"][0]
    assert root["conversation_id"] == "cid-l1-green"
    assert root["watchdog_zone"] == "GREEN"
    kids = {k["conversation_id"]: k for k in root["children"]}
    assert kids["cid-l2-yellow"]["watchdog_zone"] == "YELLOW"
    assert kids["cid-l2-yellow"]["children"][0]["conversation_id"] == "cid-l3-red"
    assert kids["cid-l2-yellow"]["children"][0]["watchdog_zone"] == "RED"
    assert kids["cid-l2-unknown"]["watchdog_zone"] == "UNKNOWN"


def test_e2e_cli_status_and_models_show_display_role_overrides(tmp_path: pathlib.Path) -> None:
    repo, _, _ = _setup_repo_with_shifts(tmp_path)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    m_human = _run_py(CLI_SCRIPT, ["models", "show", "--repo", str(repo)])
    assert m_human.returncode == 0, m_human.stderr
    assert "Role overrides:" in m_human.stdout
    assert "chief_of_staff" in m_human.stdout and "gemini-helium-medium" in m_human.stdout
    assert "reviewer" in m_human.stdout and "gemini-helium-high" in m_human.stdout
    assert "custom_role" in m_human.stdout and "gemini-4-neon-low" in m_human.stdout

    m_json = _run_py(CLI_SCRIPT, ["models", "show", "--repo", str(repo), "--json"])
    assert m_json.returncode == 0, m_json.stderr
    m_data = json.loads(m_json.stdout)
    expected_overrides = {
        "chief_of_staff": "gemini-helium-medium",
        "reviewer": "gemini-helium-high",
        "custom_role": "gemini-4-neon-low",
    }
    assert expected_overrides.items() <= m_data["role_overrides"].items()

    s_human = _run_py(CLI_SCRIPT, ["status", "--repo", str(repo), "--plugins-dir", str(plugins_dir)])
    assert s_human.returncode == 0, s_human.stderr
    assert "Role overrides:" in s_human.stdout
    assert "chief_of_staff" in s_human.stdout and "gemini-helium-medium" in s_human.stdout

    s_json = _run_py(CLI_SCRIPT, ["status", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json"])
    assert s_json.returncode == 0, s_json.stderr
    s_data = json.loads(s_json.stdout)
    assert expected_overrides.items() <= s_data["role_overrides"].items()


def test_e2e_cli_upgrade_migration_note_sha_force_reinstall_and_copy_refresh(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _, _ = _setup_repo_with_shifts(tmp_path)
    plugins_dir = tmp_path / "plugins"
    installed_copy = plugins_dir / "fractalpus"
    installed_copy.mkdir(parents=True)
    # Seed stale marker in copy-mode plugin directory (same SemVer as repo!)
    (installed_copy / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": fractalpus_cli.get_plugin_version(REPO_ROOT)}),
        encoding="utf-8",
    )
    (installed_copy / "stale_marker.txt").write_text("old-copy-content", encoding="utf-8")

    # 1. Local upgrade subprocess emits v1.1 -> v1.2+ migration note & refreshes copy dir (NOT live junction!)
    up_local = _run_py(
        CLI_SCRIPT,
        ["upgrade", "--repo", str(repo), "--plugins-dir", str(plugins_dir)],
    )
    assert up_local.returncode == 0, f"stderr={up_local.stderr}\nstdout={up_local.stdout}"
    assert "v1.1 -> v1.2+" in up_local.stdout
    assert "fractalpus bus" in up_local.stdout
    assert "fractalpus board" in up_local.stdout
    assert "live junction" not in up_local.stdout.lower()
    assert not (installed_copy / "stale_marker.txt").exists()

    # Seed stale marker again and lockfile with OLD commit SHA (same SemVer)
    (installed_copy / "stale_marker.txt").write_text("stale-again", encoding="utf-8")
    old_sha = "1" * 40
    new_sha = "2" * 40
    _write_json(
        repo / ".ops" / "fractalpus.lock.json",
        {
            "schema_version": "1.0",
            "repo": "josh-p-dev/Fractalpus",
            "ref": "main",
            "commit_sha": old_sha,
            "installed_version": fractalpus_cli.get_plugin_version(REPO_ROOT),
        },
    )

    pip_calls: list[list[str]] = []

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        pip_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="Successfully installed fractalpus", stderr="")

    monkeypatch.setattr(
        fractalpus_cli,
        "_resolve_github_ref",
        lambda slug, ref: {"ok": True, "repo": slug, "ref": ref, "commit_sha": new_sha, "source": "mock"},
    )
    monkeypatch.setattr(fractalpus_cli.subprocess, "run", fake_run)
    monkeypatch.setattr(
        fractalpus_cli,
        "_run_doctor_subprocess",
        lambda repo_dir, plugins_dir: {"ok": True, "checks": []},
    )

    # 2. Same-SemVer SHA mismatch passes --force-reinstall --no-deps, refreshes copy dir, prints migration note
    rc = fractalpus_cli.main(
        [
            "upgrade",
            "--from-github",
            "--ref",
            "main",
            "--repo",
            str(repo),
            "--plugins-dir",
            str(plugins_dir),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert "v1.1 -> v1.2+" in captured.out
    assert "fractalpus bus" in captured.out
    assert "live junction" not in captured.out.lower()
    assert pip_calls, "expected pip subprocess call"
    pip_cmd = pip_calls[0]
    assert "--force-reinstall" in pip_cmd
    assert "--no-deps" in pip_cmd
    assert not (installed_copy / "stale_marker.txt").exists()
    assert fractalpus_cli._detect_install_mode(installed_copy) == "copy"

    # 3. Same SHA + --force also triggers --force-reinstall --no-deps
    pip_calls.clear()
    rc_force = fractalpus_cli.main(
        [
            "upgrade",
            "--from-github",
            "--ref",
            "main",
            "--force",
            "--repo",
            str(repo),
            "--plugins-dir",
            str(plugins_dir),
            "--json",
        ]
    )
    captured_force = capsys.readouterr()
    assert rc_force == 0, captured_force.err
    payload = json.loads(captured_force.out)
    assert payload["pip"]["force_reinstall"] is True
    assert "v1.1 -> v1.2+" in payload["migration_note"]
    assert "--force-reinstall" in pip_calls[0]
    assert "--no-deps" in pip_calls[0]
