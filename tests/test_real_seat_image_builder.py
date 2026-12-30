"""Unit and CLI tests for fractalpus.ghost_hands.real_seat_image_builder."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fractalpus import cli, commands
from fractalpus.ghost_hands.real_seat_image_builder import (
    SEAT_IMAGE_SPECS,
    audit_dockerfiles,
    build_seat_images,
    check_wm_class_anti_tkinter,
    detect_gpu_passthrough,
    health_gate_all,
)

REPO_SEATS_DIR = Path(__file__).resolve().parents[1] / "docker" / "ghost_seats"


def test_real_dockerfiles_pass_audit() -> None:
    report = audit_dockerfiles(seats_dir=REPO_SEATS_DIR, seat="all")
    assert report["ok"] is True
    assert report["verification_level"] == "unit_verified"
    assert report["violations"] == []
    assert len(report["results"]) == len(SEAT_IMAGE_SPECS)


def test_audit_fails_closed_on_tkinter_standin(tmp_path: Path) -> None:
    bad_df = tmp_path / "browser.Dockerfile"
    bad_df.write_text(
        "FROM debian:bookworm-slim\n"
        "RUN apt-get install -y python3-tk chromium xvfb xdotool x11-utils\n"
        'CMD ["python3", "-c", "import tkinter; tkinter.Tk(); tkinter.Toplevel()"]\n',
        encoding="utf-8",
    )
    report = audit_dockerfiles(seats_dir=tmp_path, seat="browser")
    assert report["ok"] is False
    assert any("python3-tk" in v for v in report["violations"])
    assert any("tkinter" in v for v in report["violations"])
    assert any("Tk()" in v for v in report["violations"])
    assert any("Toplevel" in v for v in report["violations"])


def test_check_wm_class_anti_tkinter_blocks_standins() -> None:
    for bad_cls in ("Tk", "tkinter", "Toplevel"):
        res = check_wm_class_anti_tkinter([bad_cls], seat_type="browser")
        assert res["ok"] is False
        assert res["violations"]


def test_check_wm_class_anti_tkinter_accepts_real_apps() -> None:
    assert check_wm_class_anti_tkinter(["Chromium"], seat_type="browser")["ok"] is True
    assert check_wm_class_anti_tkinter(["Blender"], seat_type="blender")["ok"] is True
    assert check_wm_class_anti_tkinter(["LMMS"], seat_type="audio")["ok"] is True


def test_detect_gpu_passthrough_available() -> None:
    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "nvidia-smi":
            return subprocess.CompletedProcess(cmd, 0, stdout="NVIDIA RTX 4090\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"nvidia":{}}\n', stderr="")

    status = detect_gpu_passthrough(prefer_gpu=True, runner=fake_runner)
    assert status.prefer_gpu is True
    assert status.nvidia_smi_available is True
    assert status.docker_gpu_available is True
    assert status.cuda_status == "available"
    assert status.gpu_name == "NVIDIA RTX 4090"


def test_detect_gpu_passthrough_unavailable() -> None:
    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not found")

    status = detect_gpu_passthrough(prefer_gpu=True, runner=fake_runner)
    assert status.prefer_gpu is True
    assert status.nvidia_smi_available is False
    assert status.docker_gpu_available is False
    assert status.cuda_status == "unavailable"


def test_detect_gpu_passthrough_disabled() -> None:
    status = detect_gpu_passthrough(prefer_gpu=False)
    assert status.prefer_gpu is False
    assert status.cuda_status == "disabled_by_caller"


def test_build_seat_images_success_with_mock_runner() -> None:
    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="built", stderr="")

    report = build_seat_images(seat="browser", seats_dir=REPO_SEATS_DIR, runner=fake_runner)
    assert report["ok"] is True
    assert report["verification_level"] == "live_verified"
    assert len(report["receipts"]) == 1
    assert report["receipts"][0]["image_tag"] == SEAT_IMAGE_SPECS["browser"].image_tag


def test_build_seat_images_refuses_on_audit_failure(tmp_path: Path) -> None:
    (tmp_path / "blender.Dockerfile").write_text(
        "FROM debian:bookworm-slim\nRUN apt-get install -y python3-tk\n",
        encoding="utf-8",
    )
    called = False

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    report = build_seat_images(seat="blender", seats_dir=tmp_path, runner=fake_runner)
    assert report["ok"] is False
    assert called is False


def test_health_gate_all_offline_and_live_mocked() -> None:
    offline = health_gate_all(seat="all", seats_dir=REPO_SEATS_DIR, prefer_gpu=False)
    assert offline["ok"] is True
    assert offline["verification_level"] == "unit_verified"

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "docker" and "run" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="/usr/bin/Xvfb\n", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    live = health_gate_all(
        seat="browser",
        seats_dir=REPO_SEATS_DIR,
        prefer_gpu=True,
        live_docker=True,
        runner=fake_runner,
    )
    assert live["ok"] is True
    assert live["verification_level"] == "live_verified"


def test_cli_dispatch_audit_and_health_gate(capsys) -> None:
    rc_audit = cli.main(["gh-real-images", "--audit", "--json"])
    assert rc_audit == 0
    audit_payload = json.loads(capsys.readouterr().out)
    assert audit_payload["ok"] is True
    assert audit_payload["verification_level"] == "unit_verified"

    rc_gate = cli.main(["gh-real-images", "--health-gate", "--no-gpu", "--json"])
    assert rc_gate == 0
    gate_payload = json.loads(capsys.readouterr().out)
    assert gate_payload["ok"] is True
    assert gate_payload["verification_level"] == "unit_verified"


def test_commands_live_entrypoint_gh_real_images(capsys) -> None:
    spec = commands.get_command_spec("gh-real-images")
    assert spec is not None
    assert spec.name == "gh-real-images"
    assert spec.dispatch is not None

    rc = commands.dispatch_passthrough("gh-real-images", ["--audit", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["verification_level"] == "unit_verified"
    assert payload["violations"] == []
    seats = {entry["seat_type"] for entry in payload["results"]}
    assert {"browser", "blender", "audio"}.issubset(seats)
