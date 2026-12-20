from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus_cli  # noqa: E402


# ---------------------------------------------------------------------------
# 1. fractalpus cul find & visual-qa --vision-mode jev-pyramid
# ---------------------------------------------------------------------------


def test_cul_find_parser_and_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = fractalpus_cli.build_parser()
    args = parser.parse_args(["cul", "find", "--image", "screen.png", "--query", "Submit"])
    assert callable(args.func)
    assert args.image == "screen.png"
    assert args.query == "Submit"

    img_path = tmp_path / "screen.png"
    img_path.write_bytes(b"fake-png")

    class _FakePyramid:
        def find_target(self, image: str, query: str) -> SimpleNamespace:
            return SimpleNamespace(found=True, image=image, query=query, bbox=[10, 20, 50, 40])

    monkeypatch.setitem(
        sys.modules,
        "fractalpus.cul.jev_vision_pyramid",
        SimpleNamespace(JevVisualPyramid=lambda: _FakePyramid()),
    )

    rc = fractalpus_cli.main(["cul", "find", "--image", str(img_path), "--query", "Submit", "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["found"] is True
    assert payload["query"] == "Submit"


def test_cul_visual_qa_jev_pyramid_mode(capsys: pytest.CaptureFixture[str]) -> None:
    parser = fractalpus_cli.build_parser()
    args = parser.parse_args(["cul", "visual-qa", "--target", "index.html", "--vision-mode", "jev-pyramid"])
    assert callable(args.func)
    assert args.target == "index.html"
    assert args.vision_mode == "jev-pyramid"

    with pytest.raises(SystemExit) as exc:
        fractalpus_cli.main(["cul", "visual-qa", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "jev-pyramid" in out


# ---------------------------------------------------------------------------
# 2. fractalpus script subcommands
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "subcmd",
    ["record", "compile", "run", "list", "inspect", "heal", "rollback", "stats"],
)
def test_script_subcommands_mounted(subcmd: str) -> None:
    parser = fractalpus_cli.build_parser()
    args, rest = parser.parse_known_args(["script", subcmd, "--help"])
    assert callable(args.func)
    assert rest == ["--help"]


def test_script_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        fractalpus_cli.main(["script", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out.lower()
    assert "usage:" in out


# ---------------------------------------------------------------------------
# 3. fractalpus profile, jit, blackboard, tablets, wire
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cmd", ["profile", "jit", "blackboard", "tablets"])
def test_compounding_commands_help(cmd: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        fractalpus_cli.main([cmd, "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out.lower()
    assert "usage:" in out


@pytest.mark.parametrize("wire_sub", ["protocol", "bridge"])
def test_wire_subcommands_mounted(wire_sub: str) -> None:
    parser = fractalpus_cli.build_parser()
    args, rest = parser.parse_known_args(["wire", wire_sub, "--help"])
    assert callable(args.func)
    assert rest == ["--help"]


# ---------------------------------------------------------------------------
# 4. fractalpus.config.json Hydrogen-4 models & eco gear
# ---------------------------------------------------------------------------


def test_config_hydrogen4_models_and_eco_gear() -> None:
    cfg_path = REPO_ROOT / "fractalpus.config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    models = cfg["models"]
    h4_models = {"gemini-4-hydrogen-high", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-low"}
    assert h4_models.issubset(set(models["allowed_l0_models"]))
    assert h4_models.issubset(set(models["allowed_child_models"]))

    assert cfg["gear_state"]["min_gear"] == "eco"
    eco = cfg["gears"]["eco"]
    assert "gemini-4-hydrogen-medium" in eco["models"]["l1"]
    assert "gemini-4-hydrogen-medium" in eco["models"]["l2"]
    assert "gemini-4-hydrogen-low" in eco["models"]["l3"]
    assert "gemini-4-hydrogen-low" in eco["models"]["worker"]
