"""Behavioral E2E tests for deterministic, privacy-safe living architecture & Pareto SVG generator (#2125)."""

from __future__ import annotations

import argparse
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.showcase_svg_cmd import COMMAND_SPEC, register_parser
from fractalpus.svg_showcase import (
    PrivacyViolationError,
    load_release_pareto_metrics,
    render_architecture_svg,
    render_pareto_svg,
    scan_repo_architecture,
    verify_svg_privacy_and_xml,
)


def _make_synthetic_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "demo_repo"
    (repo / "demo_pkg" / "commands").mkdir(parents=True)
    (repo / "demo_pkg" / "guards").mkdir(parents=True)
    (repo / "demo_pkg" / "__init__.py").write_text('"""Demo pkg."""\n', encoding="utf-8")
    (repo / "demo_pkg" / "commands" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "demo_pkg" / "commands" / "hello_cmd.py").write_text("def run():\n    return 0\n", encoding="utf-8")
    (repo / "demo_pkg" / "guards" / "safety.py").write_text("def check():\n    return True\n", encoding="utf-8")
    return repo


# ---------------------------------------------------------------------------
# 1. Living Architecture SVG E2E (synthetic + real repo, determinism, dynamic discovery)
# ---------------------------------------------------------------------------


def test_architecture_svg_synthetic_and_dynamic_addition(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path)
    model_before = scan_repo_architecture(repo)
    svg_1 = render_architecture_svg(model_before)
    svg_2 = render_architecture_svg(model_before)

    # Byte-for-byte determinism
    assert svg_1 == svg_2
    # Valid XML & privacy-safe
    root = ET.fromstring(svg_1)
    assert root.tag.endswith("svg")
    assert verify_svg_privacy_and_xml(svg_1).ok
    assert "commands" in svg_1
    assert "guards" in svg_1
    assert "quantum_bridge" not in svg_1

    # Dynamically add a new package/organ -> appears automatically with zero code changes
    (repo / "demo_pkg" / "quantum_bridge").mkdir(parents=True)
    (repo / "demo_pkg" / "quantum_bridge" / "adapter.py").write_text("X = 1\n", encoding="utf-8")
    model_after = scan_repo_architecture(repo)
    svg_after = render_architecture_svg(model_after)
    assert "quantum_bridge" in svg_after
    assert ET.fromstring(svg_after).tag.endswith("svg")
    assert verify_svg_privacy_and_xml(svg_after).ok


def test_architecture_svg_real_fractalpus_repo() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    model = scan_repo_architecture(repo_root)
    assert model.total_modules > 0
    assert model.total_loc > 0
    assert len(model.tiers) > 0
    assert "showcase-svg" in model.command_cells or "showcase_svg" in model.command_cells

    svg_a = render_architecture_svg(model)
    svg_b = render_architecture_svg(model)
    assert svg_a == svg_b
    assert ET.fromstring(svg_a).tag.endswith("svg")
    assert verify_svg_privacy_and_xml(svg_a).ok


# ---------------------------------------------------------------------------
# 2. Release Pareto SVG E2E (JSON, JSONL, frontier math, empty & single-point)
# ---------------------------------------------------------------------------


def test_pareto_frontier_and_svg_json_and_jsonl(tmp_path: Path) -> None:
    rows = [
        {"version": "v1.0", "quality": 0.70, "cost_usd": 1.00},
        {"version": "v1.1", "quality": 0.65, "cost_usd": 1.20},  # dominated by v1.0
        {"version": "v2.0", "quality": 0.85, "cost_usd": 1.10},  # Pareto-optimal
        {"version": "v2.1", "quality": 0.80, "cost_usd": 1.50},  # dominated by v2.0
        {"version": "v3.0", "quality": 0.94, "cost_usd": 0.90},  # dominates v1.0, v1.1, v2.0, v2.1!
    ]
    json_path = tmp_path / "metrics.json"
    json_path.write_text(json.dumps(rows), encoding="utf-8")

    jsonl_path = tmp_path / "metrics.jsonl"
    jsonl_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    pts_json = load_release_pareto_metrics(json_path)
    pts_jsonl = load_release_pareto_metrics(jsonl_path)
    assert pts_json == pts_jsonl

    pareto_versions = {p.version for p in pts_json if p.is_pareto}
    assert pareto_versions == {"v3.0"}

    # Now add a cheaper point that is also Pareto-optimal
    rows.append({"version": "v3.1-lite", "quality": 0.82, "cost_usd": 0.40})
    pts_two = load_release_pareto_metrics(rows)
    assert {p.version for p in pts_two if p.is_pareto} == {"v3.0", "v3.1-lite"}

    svg_1 = render_pareto_svg(pts_two)
    svg_2 = render_pareto_svg(pts_two)
    assert svg_1 == svg_2
    assert ET.fromstring(svg_1).tag.endswith("svg")
    assert verify_svg_privacy_and_xml(svg_1).ok
    assert "v3.0" in svg_1
    assert "v3.1-lite" in svg_1
    assert "<polyline" in svg_1


def test_pareto_svg_edge_cases_empty_and_single_point() -> None:
    empty_svg = render_pareto_svg([])
    assert "No verified metrics yet" in empty_svg
    assert ET.fromstring(empty_svg).tag.endswith("svg")
    assert verify_svg_privacy_and_xml(empty_svg).ok

    single_pts = load_release_pareto_metrics([{"version": "v0.1", "score": 0.91, "latency_ms": 250}])
    assert len(single_pts) == 1
    assert single_pts[0].is_pareto is True
    single_svg = render_pareto_svg(single_pts)
    assert "v0.1" in single_svg
    assert ET.fromstring(single_svg).tag.endswith("svg")
    assert verify_svg_privacy_and_xml(single_svg).ok


# ---------------------------------------------------------------------------
# 3. Hard Privacy Rail Fail-Closed Verifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_svg",
    [
        '<svg xmlns="http://www.w3.org/2000/svg"><image href="x.png"/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><text>data:image/png;base64,AAAA</text></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><div/></foreignObject></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><text>' + "C:\\" + "Users\\" + "alice\\secret\\repo" + "</text></svg>",
        '<svg xmlns="http://www.w3.org/2000/svg"><text>' + "/ho" + "me/bob/private" + "</text></svg>",
        '<svg xmlns="http://www.w3.org/2000/svg"><text>token ' + "ghp_" + "1234567890abcdef" + "</text></svg>",
        '<svg xmlns="http://www.w3.org/2000/svg"><text>unclosed',
    ],
)
def test_privacy_verifier_fail_closed_rejects_hazards(bad_svg: str) -> None:
    audit = verify_svg_privacy_and_xml(bad_svg)
    assert not audit.ok
    assert len(audit.violations) > 0


def test_renderer_raises_on_privacy_violation_in_title(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path)
    model = scan_repo_architecture(repo)
    with pytest.raises(PrivacyViolationError):
        render_architecture_svg(model, title="Leaked " + "C:\\" + "Users\\" + "alice\\project")


# ---------------------------------------------------------------------------
# 4. Cellular CLI Command E2E + Unkeyed JEV_API_KEY="" Parity
# ---------------------------------------------------------------------------


def test_cli_showcase_svg_e2e_unkeyed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")

    # Verify cellular self-registration
    registry = discover_commands(reload=True)
    assert "showcase-svg" in registry
    assert COMMAND_SPEC.name == "showcase-svg"

    repo = _make_synthetic_repo(tmp_path)
    metrics_file = tmp_path / "releases.json"
    metrics_file.write_text(
        json.dumps(
            [
                {"version": "v1.0", "quality": 0.8, "cost_usd": 0.5},
                {"version": "v2.0", "quality": 0.95, "cost_usd": 0.4},
            ]
        ),
        encoding="utf-8",
    )

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="cmd")
    register_parser(subparsers)

    # architecture subcommand
    arch_out = tmp_path / "arch.svg"
    args_arch = parser.parse_args(["showcase-svg", "architecture", "--repo-root", str(repo), "--out", str(arch_out), "--json"])
    assert args_arch.func(args_arch) == 0
    arch_payload = json.loads(capsys.readouterr().out)
    assert arch_payload["ok"] is True
    assert arch_out.is_file()
    assert verify_svg_privacy_and_xml(arch_out.read_text(encoding="utf-8")).ok

    # pareto subcommand
    pareto_out = tmp_path / "pareto.svg"
    args_pareto = parser.parse_args(["showcase-svg", "pareto", "--metrics", str(metrics_file), "--out", str(pareto_out), "--json"])
    assert args_pareto.func(args_pareto) == 0
    pareto_payload = json.loads(capsys.readouterr().out)
    assert pareto_payload["ok"] is True
    assert pareto_payload["pareto_optimal"] == 1
    assert pareto_out.is_file()
    assert verify_svg_privacy_and_xml(pareto_out.read_text(encoding="utf-8")).ok

    # all subcommand
    all_dir = tmp_path / "bundle"
    args_all = parser.parse_args(["showcase-svg", "all", "--repo-root", str(repo), "--metrics", str(metrics_file), "--out-dir", str(all_dir), "--json"])
    assert args_all.func(args_all) == 0
    all_payload = json.loads(capsys.readouterr().out)
    assert all_payload["ok"] is True
    assert (all_dir / "architecture.svg").is_file()
    assert (all_dir / "release-pareto.svg").is_file()
