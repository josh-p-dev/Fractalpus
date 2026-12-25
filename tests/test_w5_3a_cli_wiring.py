from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = REPO_ROOT / "scripts" / "fractalpus_cli.py"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import fractalpus_cli  # noqa: E402


def _run_cli(
    *args: str,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-B", str(CLI_PATH), *args]
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )


def _init_git_repo(repo: Path, *, commit: bool = True) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)
    if commit:
        subprocess.run(
            ["git", "-C", str(repo), "commit", "--allow-empty", "-m", "init"],
            check=True,
            capture_output=True,
        )


def _check_status_map(checks: list[dict[str, Any]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in checks:
        if not isinstance(item, dict):
            continue
        key = str(item.get("name") or item.get("id") or "")
        if key:
            out[key] = str(item.get("status") or "")
    return out


# ---------------------------------------------------------------------------
# 1. #1602 & #1634 item 4: doctor ok/exit alignment, --fix order, remediation
# ---------------------------------------------------------------------------


def test_doctor_v3_error_sets_ok_false_and_exits_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    monkeypatch.setattr(
        fractalpus_cli,
        "_run_doctor_checks",
        lambda repo_dir, plugins_dir: {
            "ok": True,
            "checks": [{"name": "legacy_ok", "status": "PASS", "detail": "ok"}],
        },
    )

    fake_doctor = types.ModuleType("fractalpus.doctor")
    fake_doctor.run_doctor = lambda *a, **kw: {  # type: ignore[attr-defined]
        "ok": False,
        "exit_code": 2,
        "duration_ms": 1.2,
        "summary": {"ok": 0, "warn": 0, "error": 1, "confirm_required": 0, "fixed": 0},
        "checks": [
            {
                "id": "config.schema_valid",
                "status": "error",
                "symptom": "broken config",
                "remediation": "fix it",
            }
        ],
    }
    monkeypatch.setitem(sys.modules, "fractalpus.doctor", fake_doctor)

    args = fractalpus_cli.build_parser().parse_args(
        ["doctor", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json"]
    )
    rc = fractalpus_cli.cmd_doctor(args)
    captured = capsys.readouterr()
    assert rc == 2
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["v3_doctor"]["exit_code"] == 2


def test_doctor_v3_warn_only_keeps_ok_true_and_exits_0(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    monkeypatch.setattr(
        fractalpus_cli,
        "_run_doctor_checks",
        lambda repo_dir, plugins_dir: {
            "ok": True,
            "checks": [{"name": "legacy_ok", "status": "PASS", "detail": "ok"}],
        },
    )

    fake_doctor = types.ModuleType("fractalpus.doctor")
    fake_doctor.run_doctor = lambda *a, **kw: {  # type: ignore[attr-defined]
        "ok": True,
        "exit_code": 1,
        "duration_ms": 1.1,
        "summary": {"ok": 1, "warn": 1, "error": 0, "confirm_required": 0, "fixed": 0},
        "checks": [
            {
                "id": "ops.advisory",
                "status": "warn",
                "symptom": "advisory warning only",
                "remediation": "optional",
            }
        ],
    }
    monkeypatch.setitem(sys.modules, "fractalpus.doctor", fake_doctor)

    args = fractalpus_cli.build_parser().parse_args(
        ["doctor", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json"]
    )
    rc = fractalpus_cli.cmd_doctor(args)
    captured = capsys.readouterr()
    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["v3_doctor"]["exit_code"] == 1


@pytest.mark.parametrize("exit_code", [0, 1, 2, 3])
def test_v3_doctor_preserves_exit_code(
    exit_code: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_doctor = types.ModuleType("fractalpus.doctor")
    fake_doctor.run_doctor = lambda *a, **kw: {  # type: ignore[attr-defined]
        "ok": exit_code == 0,
        "exit_code": exit_code,
        "summary": {"ok": 0, "warn": 0, "error": 0, "confirm_required": 0, "fixed": 0},
        "checks": [],
    }
    monkeypatch.setitem(sys.modules, "fractalpus.doctor", fake_doctor)

    args = fractalpus_cli.build_parser().parse_args(["v3-doctor", "--json"])
    rc = fractalpus_cli.cmd_v3_doctor(args)
    captured = capsys.readouterr()
    assert rc == exit_code
    assert json.loads(captured.out)["exit_code"] == exit_code


def test_doctor_fix_missing_current_md_no_stale_warn(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, commit=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    init_proc = _run_cli("init", str(repo))
    assert init_proc.returncode == 0, f"init failed: {init_proc.stderr}\n{init_proc.stdout}"

    current_md = repo / ".ops" / "CURRENT.md"
    assert current_md.is_file()
    current_md.unlink()

    args = fractalpus_cli.build_parser().parse_args(
        ["doctor", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--fix"]
    )
    fractalpus_cli.cmd_doctor(args)
    captured = capsys.readouterr()

    assert current_md.is_file(), "doctor --fix should scaffold missing .ops/CURRENT.md"
    assert "[WARN] .ops/CURRENT.md - missing" not in captured.out
    assert "[WARN] .ops/CURRENT.md - missing" not in captured.err


def test_doctor_banned_model_l3_includes_models_set_remediation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, commit=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    init_proc = _run_cli("init", str(repo))
    assert init_proc.returncode == 0, f"init failed: {init_proc.stderr}\n{init_proc.stdout}"

    cfg_path = repo / ".ops" / "fractalpus.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg.setdefault("models", {})["l3"] = "claude-opus-4-6"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    report = fractalpus_cli._run_doctor_checks(repo, plugins_dir)
    l3_checks = [c for c in report.get("checks", []) if c.get("name") == "l3_models"]
    assert l3_checks, "expected l3_models check in _run_doctor_checks output"
    assert l3_checks[0]["status"] == "FAIL"
    combined = f"{l3_checks[0].get('detail', '')} {l3_checks[0].get('remediation', '')}"
    assert "fractalpus models set --l3" in combined


# ---------------------------------------------------------------------------
# 2. #1627 & #1634 item 5: plain `fractalpus init` Day-1 0-WARN SLO
# ---------------------------------------------------------------------------


def test_init_plain_day1_zero_warn_slo(tmp_path: Path) -> None:
    repo = tmp_path / "fresh-repo"
    _init_git_repo(repo, commit=True)

    proc = _run_cli("init", str(repo))
    assert proc.returncode == 0, f"init failed: {proc.stderr}\n{proc.stdout}"
    assert "no git remote" in proc.stdout.lower()
    assert "no git remote" not in proc.stderr.lower()

    lock_path = repo / ".ops" / "fractalpus.lock.json"
    assert lock_path.is_file(), "plain init must write .ops/fractalpus.lock.json"
    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    expected_version = fractalpus_cli.get_plugin_version(REPO_ROOT)
    assert lock_data.get("installed_version") == expected_version

    pcp_project_path = repo / ".ops" / "pcp" / "project.md"
    assert pcp_project_path.is_file(), "plain init must write .ops/pcp/project.md"

    cfg_text = (repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8")
    assert "claude-opus-4-6" not in cfg_text

    v3_proc = _run_cli("v3-doctor", "--json", cwd=repo)
    assert v3_proc.returncode == 0, f"v3-doctor failed: {v3_proc.stderr}\n{v3_proc.stdout}"
    v3_payload = json.loads(v3_proc.stdout)
    assert int(v3_payload["summary"].get("warn", 0)) == 0, f"unexpected v3-doctor warns: {v3_payload['checks']}"
    assert int(v3_payload["summary"].get("error", 0)) == 0, f"unexpected v3-doctor errors: {v3_payload['checks']}"
    assert not [
        c for c in v3_payload.get("checks", [])
        if str(c.get("status", "")).lower() in ("warn", "error", "fail")
    ]

    doc_proc = _run_cli("doctor", "--repo", str(repo), "--json")
    assert doc_proc.returncode == 0, f"doctor failed: {doc_proc.stderr}\n{doc_proc.stdout}"
    doc_payload = json.loads(doc_proc.stdout)
    assert doc_payload["ok"] is True
    status_by_id = _check_status_map(doc_payload.get("checks", []))
    for cid in (
        "config_lock_sync",
        "parity.ops_lock_json",
        "config.banned_models",
        "config.local_gitignored",
        "ops.state_files",
        "config_contradictions",
    ):
        assert status_by_id.get(cid) == "PASS", f"expected {cid}==PASS, got {status_by_id.get(cid)!r}"


def test_init_worktree_root_writes_local_json_and_gitignores(tmp_path: Path) -> None:
    repo = tmp_path / "wt-repo"
    _init_git_repo(repo, commit=True)

    proc = _run_cli("init", str(repo), "--worktree-root", "/tmp/wt")
    assert proc.returncode == 0, f"init --worktree-root failed: {proc.stderr}\n{proc.stdout}"

    local_cfg_path = repo / ".ops" / "fractalpus.local.json"
    assert local_cfg_path.is_file()
    local_cfg = json.loads(local_cfg_path.read_text(encoding="utf-8"))
    assert local_cfg.get("paths", {}).get("worktree_root") == "/tmp/wt"

    gitignore_path = repo / ".gitignore"
    assert gitignore_path.is_file()
    gitignore_lines = [line.strip() for line in gitignore_path.read_text(encoding="utf-8").splitlines()]
    assert any(line in (".ops/fractalpus.local.json", "/.ops/fractalpus.local.json", ".ops/") for line in gitignore_lines)

    v3_proc = _run_cli("v3-doctor", "--json", cwd=repo)
    assert v3_proc.returncode == 0, f"v3-doctor failed: {v3_proc.stderr}\n{v3_proc.stdout}"
    v3_payload = json.loads(v3_proc.stdout)
    status_by_id = _check_status_map(v3_payload.get("checks", []))
    assert status_by_id.get("config.local_gitignored") == "ok"


# ---------------------------------------------------------------------------
# 3. #1632: v3-status JSON & Dad-Mode human formatting
# ---------------------------------------------------------------------------


def test_v3_status_json_and_human_dad_mode(tmp_path: Path) -> None:
    repo = tmp_path / "status-repo"
    _init_git_repo(repo, commit=True)
    init_proc = _run_cli("init", str(repo))
    assert init_proc.returncode == 0, f"init failed: {init_proc.stderr}\n{init_proc.stdout}"

    json_proc = _run_cli("v3-status", "--json", cwd=repo)
    assert json_proc.returncode == 0, f"v3-status --json failed: {json_proc.stderr}\n{json_proc.stdout}"
    payload = json.loads(json_proc.stdout)
    assert isinstance(payload, dict)

    human_proc = _run_cli("v3-status", cwd=repo)
    assert human_proc.returncode == 0, f"v3-status failed: {human_proc.stderr}\n{human_proc.stdout}"
    out = human_proc.stdout.strip()
    assert out
    assert "{'schema_version':" not in out
    assert not out.startswith("{'")
    assert any(tag in out for tag in ("[OK]", "[WARN]", "[STOP]", "[WAIT]", "[FAIL]")) or "Status" in out


def test_cmd_v3_status_uses_status_reader_formatter(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_sr = types.ModuleType("fractalpus.status_reader")
    fake_sr.read_status = lambda root: {  # type: ignore[attr-defined]
        "schema_version": "status_view.v1",
        "mission": {"title": "Demo Mission", "state": "active"},
        "progress": {"total": 2, "done": 1, "working": 1, "stuck": 0},
    }
    calls: list[dict[str, Any]] = []

    def _fake_format_dad(view: dict[str, Any]) -> str:
        calls.append(view)
        return "[OK] Demo Mission: 1/2 done"

    fake_sr.format_dad = _fake_format_dad  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.status_reader", fake_sr)
    monkeypatch.setattr(fractalpus_cli, "_import_fractalpus_module", lambda name, **kw: fake_sr if name == "status_reader" else None)

    args = fractalpus_cli.build_parser().parse_args(["v3-status"])
    rc = fractalpus_cli.cmd_v3_status(args)
    captured = capsys.readouterr()
    assert rc == 0
    assert calls, "expected format_dad to be invoked"
    assert "[OK] Demo Mission: 1/2 done" in captured.out
    assert "{'schema_version':" not in captured.out


# ---------------------------------------------------------------------------
# 4. #1633: live-probes command label & --live-network flag forwarding
# ---------------------------------------------------------------------------


def test_live_probes_json_command_label() -> None:
    proc = _run_cli("live-probes", "--json")
    assert proc.returncode == 0, f"live-probes --json failed: {proc.stderr}\n{proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload.get("command") == "fractalpus live-probes"


def test_live_probes_and_capabilities_live_network_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, commit=True)

    calls: list[dict[str, Any]] = []

    def _spy_run_live_probes(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        return {
            "ok": True,
            "command": kwargs.get("command_name", "fractalpus capabilities --verify-live"),
            "summary": {"PASSED": 0, "FAILED": 0, "TIMED_OUT": 0},
            "probes": [],
        }

    fake_lp = types.ModuleType("fractalpus.live_probes")
    fake_lp.run_live_probes = _spy_run_live_probes  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.live_probes", fake_lp)

    # live-probes --live-network --json
    rc_lp = fractalpus_cli.main(["live-probes", "--live-network", "--json"])
    out_lp = json.loads(capsys.readouterr().out)
    assert rc_lp == 0
    assert calls[-1].get("include_network") is True
    assert out_lp.get("command") == "fractalpus live-probes"

    # live-probes default (offline)
    rc_lp_off = fractalpus_cli.main(["live-probes", "--json"])
    capsys.readouterr()
    assert rc_lp_off == 0
    assert calls[-1].get("include_network") is False

    # capabilities --verify-live --live-network --json (via main fast-path)
    rc_cap = fractalpus_cli.main(
        ["capabilities", "--repo", str(repo), "--verify-live", "--live-network", "--json"]
    )
    capsys.readouterr()
    assert rc_cap == 0
    assert calls[-1].get("include_network") is True

    # capabilities parser also accepts --live-network
    parsed_cap = fractalpus_cli.build_parser().parse_args(
        ["capabilities", "--repo", str(repo), "--verify-live", "--live-network", "--json"]
    )
    assert parsed_cap.live_network is True


# ---------------------------------------------------------------------------
# 5. #1634 item 3: CLI surface & consistent usage: lines
# ---------------------------------------------------------------------------


def test_script_help_mentions_smartscripts_and_usage() -> None:
    proc = _run_cli("script", "--help")
    assert proc.returncode == 0, f"script --help failed: {proc.stderr}\n{proc.stdout}"
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert "usage: fractalpus script" in combined
    assert "smartscripts" in combined.lower()


@pytest.mark.parametrize("subcmd", ["graveyard", "smartscripts", "rsi"])
def test_forwarded_cli_help_usage_lines(subcmd: str) -> None:
    proc = _run_cli(subcmd, "--help")
    assert proc.returncode == 0, f"{subcmd} --help failed: {proc.stderr}\n{proc.stdout}"
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert f"usage: fractalpus {subcmd}" in combined


def test_graveyard_record_help_usage_line() -> None:
    proc = _run_cli("graveyard", "record", "--help")
    assert proc.returncode == 0, f"graveyard record --help failed: {proc.stderr}\n{proc.stdout}"
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert "usage: fractalpus graveyard record" in combined


# ---------------------------------------------------------------------------
# 6. Thin CLI delegation hooks (#1629, #1626, #1635, #1631)
# ---------------------------------------------------------------------------


def test_cul_resolve_binary_delegates_to_native_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = tmp_path / "fake_cul_cli.exe"
    recorded: list[dict[str, Any]] = []

    def _fake_resolve(**kwargs: Any) -> Path:
        recorded.append(dict(kwargs))
        return sentinel

    fake_np = types.ModuleType("fractalpus.cul.native_probe")
    fake_np.resolve_cul_cli_binary = _fake_resolve  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.cul.native_probe", fake_np)

    result = fractalpus_cli._cul_resolve_binary(tmp_path)
    assert result == sentinel
    assert recorded == [{"repo_root": tmp_path}]


def test_cmd_cul_visual_qa_delegates_and_checks_kill_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ks_path = tmp_path / "kill.switch"
    trace_path = tmp_path / "trace.jsonl"
    out_path = tmp_path / "qa.json"
    db_path = tmp_path / "store.db"
    cul_bin = tmp_path / "cul_cli"
    calls: list[dict[str, Any]] = []
    next_ok = {"value": True}

    def _fake_run_cli_visual_qa(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        return {
            "ok": next_ok["value"],
            "target": kwargs["target"],
            "vision_mode": kwargs["vision_mode"],
            "defects_count": 0 if next_ok["value"] else 2,
            "screenshot_path": str(tmp_path / "shot.png"),
            "out_path": kwargs["out_path"],
        }

    fake_gate = types.ModuleType("fractalpus.cul.visual_pr_gate")
    fake_gate.run_cli_visual_qa = _fake_run_cli_visual_qa  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.cul.visual_pr_gate", fake_gate)

    # JSON mode, ok=True -> rc 0
    args_json = fractalpus_cli.build_parser().parse_args(
        [
            "cul",
            "visual-qa",
            "--repo-root",
            str(repo),
            "--kill-switch-path",
            str(ks_path),
            "--target",
            "http://127.0.0.1:8000",
            "--out",
            str(out_path),
            "--db",
            str(db_path),
            "--trace-out",
            str(trace_path),
            "--cul-bin",
            str(cul_bin),
            "--vision-mode",
            "dom-only",
            "--json",
        ]
    )
    rc_ok = fractalpus_cli.cmd_cul_visual_qa(args_json)
    payload_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert payload_ok["ok"] is True
    assert len(calls) == 1
    kw = calls[0]
    assert kw["target"] == "http://127.0.0.1:8000"
    assert kw["out_path"] == str(out_path)
    assert kw["db_path"] == str(db_path)
    assert kw["trace_path"] == str(trace_path)
    assert kw["cul_bin"] == str(cul_bin)
    assert kw["vision_mode"] == "dom-only"
    assert Path(kw["kill_switch_path"]) == ks_path.resolve()
    assert Path(kw["repo_root"]) == repo.resolve()

    # Human mode, ok=False -> rc 1
    next_ok["value"] = False
    args_human = fractalpus_cli.build_parser().parse_args(
        [
            "cul",
            "visual-qa",
            "--repo-root",
            str(repo),
            "--kill-switch-path",
            str(ks_path),
            "--target",
            "http://127.0.0.1:8000",
            "--vision-mode",
            "jev-pyramid",
        ]
    )
    rc_fail = fractalpus_cli.cmd_cul_visual_qa(args_human)
    human_out = capsys.readouterr().out
    assert rc_fail == 1
    assert "http://127.0.0.1:8000" in human_out
    assert "ok=False" in human_out
    assert "jev-pyramid" in human_out

    # Active kill-switch blocks execution before calling run_cli_visual_qa
    ks_path.write_text("STOP\n", encoding="utf-8")
    calls_before = len(calls)
    rc_ks = fractalpus_cli.cmd_cul_visual_qa(args_json)
    ks_out = capsys.readouterr()
    assert rc_ks == 1
    assert len(calls) == calls_before
    assert "kill" in (ks_out.out + ks_out.err).lower()


def test_cmd_jev_calibrate_delegates(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, Any]] = []
    next_ok = {"value": True}

    def _fake_calibrate(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        return {
            "ok": next_ok["value"],
            "count": 12,
            "threshold": 0.42,
        }

    fake_jev = types.ModuleType("fractalpus.jev_adapter")
    fake_jev.run_cli_jev_calibrate = _fake_calibrate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.jev_adapter", fake_jev)

    parser = fractalpus_cli.build_parser()
    args_json = parser.parse_args(
        ["jev", "calibrate", "--receipts", "foo.jsonl", "--alpha", "0.05", "--json"]
    )
    rc_ok = fractalpus_cli.cmd_jev_calibrate(args_json)
    payload = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert payload["ok"] is True
    assert calls[-1]["receipts_path"] == "foo.jsonl"
    assert calls[-1]["alpha"] == pytest.approx(0.05)
    assert calls[-1]["repo_root"] == Path.cwd()

    next_ok["value"] = False
    args_human = parser.parse_args(["jev", "calibrate", "--receipts", "foo.jsonl", "--alpha", "0.05"])
    rc_fail = fractalpus_cli.cmd_jev_calibrate(args_human)
    human_out = capsys.readouterr().out
    assert rc_fail == 1
    assert "jev calibrate" in human_out
    assert "ok=False" in human_out


def test_cmd_jev_probe_delegates(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, Any]] = []
    next_ok = {"value": True}

    def _fake_probe(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        return {
            "ok": next_ok["value"],
            "mode": kwargs["mode"],
            "model": kwargs["model"],
        }

    fake_jev = types.ModuleType("fractalpus.jev_adapter")
    fake_jev.run_cli_jev_probe = _fake_probe  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.jev_adapter", fake_jev)

    parser = fractalpus_cli.build_parser()
    args_json = parser.parse_args(
        [
            "jev",
            "probe",
            "--mode",
            "vision",
            "--prompt",
            "hi",
            "--image",
            "img.png",
            "--model",
            "m",
            "--receipts",
            "r.jsonl",
            "--json",
        ]
    )
    rc_ok = fractalpus_cli.cmd_jev_probe(args_json)
    payload = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert payload["ok"] is True
    assert calls[-1] == {
        "repo_root": Path.cwd(),
        "mode": "vision",
        "prompt": "hi",
        "image": "img.png",
        "model": "m",
        "receipts_path": "r.jsonl",
    }

    next_ok["value"] = False
    args_human = parser.parse_args(
        [
            "jev",
            "probe",
            "--mode",
            "vision",
            "--prompt",
            "hi",
            "--image",
            "img.png",
            "--model",
            "m",
            "--receipts",
            "r.jsonl",
        ]
    )
    rc_fail = fractalpus_cli.cmd_jev_probe(args_human)
    human_out = capsys.readouterr().out
    assert rc_fail == 1
    assert "ok=False" in human_out
