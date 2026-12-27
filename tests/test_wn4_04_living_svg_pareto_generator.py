"""Behavioral tests for living SVG architecture and Pareto frontier generator.

Covers:
1. Byte-identical determinism for architecture SVG rendering.
2. Byte-identical determinism and input-order invariance for Pareto SVG rendering.
3. XML well-formedness and escaping of special XML characters across inputs.
4. Live repository discovery of real crates, Python subsystems, and CLI commands.
5. Synthetic repository discovery including additions and directory/file exclusions.
6. Architecture SVG inclusion of the 4-System Yin-Yang stack and Core Live Organs.
7. Pareto 2D vs 3D dominance semantics.
8. Pareto identical-coordinate tie preservation (no mutual dominance).
9. Pareto edge cases: empty input, single point, zero-span X and Y ranges.
10. Pareto numeric validation and percentage accuracy normalization.
11. Pareto visual encoding of 3rd dimension via circle radii and frontier distinction.
12. Privacy rail fail-closed detection across paths, tokens, encodings, and captures.
13. Render functions failing closed on privacy-violating titles and labels.
14. Text sanitization redacting sensitive values, stripping control chars, escaping XML.
15. Drop-in cellular CLI command discovery for ``arch-svg``.
16. CLI ``architecture`` subcommand output, JSON contract, and telemetry emission.
17. CLI ``pareto`` subcommand file/inline inputs, flags, and fail-closed privacy gate.
18. CLI ``verify-privacy`` subcommand exit codes for clean, violated, malformed, missing.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from fractalpus.architect.living_svg_pareto_generator import (
    VALID_DOMINANCE_MODES,
    VALID_X_METRICS,
    ArchitectureSnapshot,
    ParetoFrontierResult,
    ParetoPoint,
    PrivacyAuditResult,
    PrivacyViolationError,
    assert_svg_privacy_safe,
    compute_pareto_frontier,
    discover_architecture_snapshot,
    render_architecture_svg,
    render_pareto_chart_svg,
    sanitize_text_for_svg,
    verify_svg_privacy,
)
from fractalpus.commands import get_command_spec, register_all_commands
from fractalpus.commands.arch_svg_cmd import (
    cmd_arch_svg,
    register_parser,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _local_tag(elem: ET.Element) -> str:
    tag = elem.tag
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _parse_svg(svg_text: str) -> ET.Element:
    root = ET.fromstring(svg_text)
    assert _local_tag(root) == "svg"
    return root


def _collect_text(root: ET.Element) -> str:
    return "\n".join(text for text in root.itertext() if text)


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)
    return parser


def _assert_decision_records(
    contract: dict[str, Any],
    effect: dict[str, Any],
    *,
    expect_changed: bool = True,
) -> None:
    assert isinstance(contract, dict)
    assert contract["schema_version"] == "DecisionContractV1"
    assert isinstance(contract["producer_id"], str) and contract["producer_id"]
    assert isinstance(contract["identified_consumer"], str) and contract["identified_consumer"]
    assert contract["identified_consumer"] != contract["producer_id"]
    assert contract["default_on"] is True
    assert isinstance(contract["activation_mechanism"], str) and contract["activation_mechanism"]

    assert isinstance(effect, dict)
    assert effect["schema_version"] == "DecisionEffectV1"
    assert effect["producer_id"] == contract["producer_id"]
    assert effect["crash_count"] == 0
    delta = effect["behavioral_delta"]
    assert isinstance(delta, dict)
    assert delta["changed"] is expect_changed
    assert isinstance(delta["receipt_id"], str) and delta["receipt_id"]
    assert effect["claimed_state"] == ("EFFECTIVE" if expect_changed else "INVOKED")


def _sample_points() -> list[ParetoPoint]:
    return [
        ParetoPoint(release="v1.0", label="Baseline", accuracy=0.82, cost_usd=0.05, latency_ms=900.0),
        ParetoPoint(release="v1.1", label="Balanced", accuracy=0.90, cost_usd=0.03, latency_ms=600.0),
        ParetoPoint(release="v1.2", label="Flagship", accuracy=0.95, cost_usd=0.08, latency_ms=450.0),
        ParetoPoint(release="v1.3", label="FastLite", accuracy=0.84, cost_usd=0.04, latency_ms=180.0),
        ParetoPoint(release="v1.4", label="Dominated", accuracy=0.80, cost_usd=0.07, latency_ms=1100.0),
    ]


def _privacy_probes() -> list[tuple[str, str]]:
    """Construct synthetic privacy-violating probes dynamically to keep source clean."""
    win_sep = "\\"
    fwd = "/"
    colon = ":"
    sk_prefix = "sk" + "-"
    gh_prefix = "gh"
    pat_prefix = "github" + "_pat_"
    key_name = "api" + "_key"
    priv_hdr = "-----BEGIN " + "PRIVATE KEY-----"
    data_uri = "data" + ":image/png;" + "base64,AAAA"
    ent_slash = "&#x" + "2F;"
    dbl_ent_slash = "&amp;" + "#x2F;"
    url_slash = "%2F"
    capture_ext = ".cul-" + "capture.png"
    ops_cap = ".ops" + fwd + "captures" + fwd + "shot.png"

    return [
        ("win_backslash_path", f"C{colon}{win_sep}Users{win_sep}alice{win_sep}notes.txt"),
        ("win_forward_path", f"D{colon}{fwd}Users{fwd}alice{fwd}project"),
        ("win_abs_non_home_path", f"D{colon}{win_sep}secret{win_sep}notes.txt"),
        ("posix_users_path", f"{fwd}Users{fwd}alice{fwd}repo"),
        ("posix_home_path", f"{fwd}home{fwd}alice{fwd}workspace"),
        ("posix_home_upper", f"{fwd}HOME{fwd}alice{fwd}secret"),
        ("openrouter_token", f"{sk_prefix}or-v1-" + ("a" * 24)),
        ("openrouter_token_upper", "SK-" + "OR-V1-" + ("A" * 20)),
        ("generic_sk_token", sk_prefix + ("b" * 24)),
        ("ghp_token", f"{gh_prefix}p_" + ("x" * 20)),
        ("gho_token", f"{gh_prefix}o_" + ("y" * 20)),
        ("github_pat_token", pat_prefix + ("z" * 24)),
        ("google_key", "AI" + "za" + ("B" * 24)),
        ("aws_key", "AK" + "IA" + ("0" * 16)),
        ("slack_token", "xo" + "xb-12345-67890-abc"),
        ("bearer_token", "Bear" + "er " + ("AbCd1234" * 2)),
        ("private_key", priv_hdr),
        ("inline_api_key", f"{key_name}=" + "secretValue1234"),
        ("entity_encoded_path", f"{ent_slash}home{ent_slash}alice{ent_slash}cfg"),
        ("double_entity_path", f"{dbl_ent_slash}home{dbl_ent_slash}alice{fwd}x"),
        ("url_encoded_path", f"{url_slash}home{url_slash}alice{url_slash}secret"),
        ("image_tag", "<" + "image href='foo.png'/>"),
        ("foreign_object_tag", "<" + "foreignObject><img src='x'/></" + "foreignObject>"),
        ("data_uri_embed", data_uri),
        ("data_uri_spaced", "data" + ": image/png; " + "base64,AAAA"),
        ("data_uri_svg_non_b64", "data" + ":image/svg+xml," + "%3Csvg/%3E"),
        ("cul_capture_ext", f"artifact{capture_ext}"),
        ("ops_captures_dir", ops_cap),
    ]


def test_constants_and_architecture_svg_byte_determinism() -> None:
    """Architecture SVG rendering is byte-identical across repeated calls."""
    assert "cost_usd" in VALID_X_METRICS
    assert "latency_ms" in VALID_X_METRICS
    assert "2d" in VALID_DOMINANCE_MODES
    assert "3d" in VALID_DOMINANCE_MODES

    snap = ArchitectureSnapshot(
        repo_name="FractalpusDemo",
        blood_crates=("alpha", "beta", "gamma"),
        python_subsystems=("architect", "commands", "comms"),
        cli_commands=("arch-svg", "status"),
    )
    svg_a = render_architecture_svg(snap, title="Deterministic Architecture")
    svg_b = render_architecture_svg(snap, title="Deterministic Architecture")
    assert svg_a == svg_b
    assert svg_a.encode("utf-8") == svg_b.encode("utf-8")
    _parse_svg(svg_a)
    assert_svg_privacy_safe(svg_a)


def test_pareto_svg_byte_determinism_and_input_order_invariance() -> None:
    """Pareto SVG rendering is byte-identical regardless of call count or input order."""
    points = _sample_points()
    reversed_points = list(reversed(points))
    permuted_points = [points[3], points[0], points[4], points[2], points[1]]

    svg_1 = render_pareto_chart_svg(points, title="Order Check", x_metric="cost_usd", dominance_mode="3d")
    svg_2 = render_pareto_chart_svg(points, title="Order Check", x_metric="cost_usd", dominance_mode="3d")
    svg_rev = render_pareto_chart_svg(reversed_points, title="Order Check", x_metric="cost_usd", dominance_mode="3d")
    svg_perm = render_pareto_chart_svg(permuted_points, title="Order Check", x_metric="cost_usd", dominance_mode="3d")

    assert svg_1 == svg_2
    assert svg_1 == svg_rev
    assert svg_1 == svg_perm
    _parse_svg(svg_1)
    assert_svg_privacy_safe(svg_1)


def test_xml_well_formedness_and_special_char_escaping() -> None:
    """Special XML characters in titles, snapshot fields, and Pareto labels escape cleanly."""
    tricky_title = "Arch <Alpha> & \"Beta\" 'Gamma'"
    snap = ArchitectureSnapshot(
        repo_name="Repo<1>&\"2\"'3'",
        blood_crates=("crate_a&b", "crate<c>"),
        python_subsystems=("sub\"one",),
        cli_commands=("cmd'two",),
    )
    arch_svg = render_architecture_svg(snap, title=tricky_title)
    assert "&lt;Alpha&gt;" in arch_svg
    assert "&amp;" in arch_svg
    assert "&quot;Beta&quot;" in arch_svg
    assert "&apos;Gamma&apos;" in arch_svg
    arch_root = _parse_svg(arch_svg)
    arch_text = _collect_text(arch_root)
    assert tricky_title in arch_text
    assert "crate_a&b" in arch_text
    assert "crate<c>" in arch_text

    pareto_pts = [
        ParetoPoint(
            release="v<2>&\"0\"",
            label="Run 'A' & <B>",
            accuracy=0.91,
            cost_usd=0.02,
            latency_ms=300.0,
        ),
        ParetoPoint(
            release="v2.1",
            label="Clean",
            accuracy=0.94,
            cost_usd=0.05,
            latency_ms=500.0,
        ),
    ]
    pareto_svg = render_pareto_chart_svg(pareto_pts, title=tricky_title)
    assert "&lt;Alpha&gt;" in pareto_svg
    assert "&amp;" in pareto_svg
    assert "&quot;Beta&quot;" in pareto_svg
    assert "&apos;Gamma&apos;" in pareto_svg
    pareto_root = _parse_svg(pareto_svg)
    pareto_text = _collect_text(pareto_root)
    assert "v<2>&\"0\"" in pareto_text
    assert "Run 'A' & <B>" in pareto_text
    assert_svg_privacy_safe(arch_svg)
    assert_svg_privacy_safe(pareto_svg)


def test_live_repo_discovery_populates_real_crates_in_svg() -> None:
    """Live repo discovery finds real Blood crates, subsystems, and commands dynamically."""
    snap = discover_architecture_snapshot(REPO_ROOT)
    assert isinstance(snap, ArchitectureSnapshot)
    assert snap.repo_name == REPO_ROOT.resolve().name
    for expected_crate in ("architect", "cli", "sys_ffi", "wire_mesh"):
        assert expected_crate in snap.blood_crates
    for expected_sub in ("architect", "commands", "comms"):
        assert expected_sub in snap.python_subsystems
    assert "status_cmd" in snap.cli_commands
    assert "arch_svg_cmd" in snap.cli_commands

    svg = render_architecture_svg(repo_root=REPO_ROOT)
    root = _parse_svg(svg)
    text = _collect_text(root)
    for expected_crate in ("architect", "cli", "sys_ffi", "wire_mesh"):
        assert expected_crate in text
    assert str(len(snap.blood_crates)) in text
    assert str(len(snap.python_subsystems)) in text
    assert str(len(snap.cli_commands)) in text
    assert_svg_privacy_safe(svg)


def test_synthetic_repo_discovery_includes_new_crate_and_excludes_noise(tmp_path: Path) -> None:
    """Discovery picks up newly added crates and excludes target, hidden, cache, and _ files."""
    native = tmp_path / "fractalpus-native"
    (native / "brand_new_crate").mkdir(parents=True)
    (native / "alpha_crate").mkdir(parents=True)
    (native / "target").mkdir(parents=True)
    (native / ".hidden_crate").mkdir(parents=True)
    (native / "__pycache__").mkdir(parents=True)
    (native / "node_modules").mkdir(parents=True)
    (native / "dist").mkdir(parents=True)
    (native / "build").mkdir(parents=True)
    (native / "not_a_dir.rs").write_text("fn main() {}", encoding="utf-8")

    pkg = tmp_path / "fractalpus"
    (pkg / "alpha_sub").mkdir(parents=True)
    (pkg / "commands").mkdir(parents=True)
    (pkg / ".secret_sub").mkdir(parents=True)
    (pkg / "__pycache__").mkdir(parents=True)
    (pkg / "commands" / "hello_cmd.py").write_text("", encoding="utf-8")
    (pkg / "commands" / "_shared.py").write_text("", encoding="utf-8")
    (pkg / "commands" / "__init__.py").write_text("", encoding="utf-8")

    snap = discover_architecture_snapshot(tmp_path)
    assert snap.repo_name == tmp_path.resolve().name
    assert snap.blood_crates == ("alpha_crate", "brand_new_crate")
    assert snap.python_subsystems == ("alpha_sub", "commands")
    assert snap.cli_commands == ("hello_cmd",)

    svg = render_architecture_svg(snap)
    assert "brand_new_crate" in svg
    assert ".hidden_crate" not in svg
    assert "__pycache__" not in svg

    empty_root = tmp_path / "empty_repo"
    empty_root.mkdir()
    empty_snap = discover_architecture_snapshot(empty_root)
    assert empty_snap.blood_crates == ()
    assert empty_snap.python_subsystems == ()
    assert empty_snap.cli_commands == ()

    with pytest.raises(FileNotFoundError):
        discover_architecture_snapshot(tmp_path / "does_not_exist")


def test_architecture_svg_includes_yin_yang_stack_and_core_live_organs() -> None:
    """Architecture SVG renders all 4-System Yin-Yang layers and Core Live Organs."""
    snap = ArchitectureSnapshot(
        repo_name="Fractalpus",
        blood_crates=("architect", "cli"),
        python_subsystems=("architect", "commands"),
        cli_commands=("arch-svg",),
    )
    svg = render_architecture_svg(snap)
    root = _parse_svg(svg)
    text = _collect_text(root)
    for token in (
        "System 0",
        "System 1",
        "jev-1.16.0",
        "deepseek/deepseek-v4.1-flash-1214",
        "L0",
        "L1",
        "L2",
        "L3",
        "/swarm",
        "Ghost Hands",
        "Living MCP",
        "SmartScripts",
        "Octopus Brain",
        "Blood crates",
    ):
        assert token in text, f"Missing expected architecture label: {token}"
    assert "Rust crates" not in text


def test_pareto_dominance_2d_vs_3d() -> None:
    """Lower-latency point dominated in 2D (accuracy, cost) stays on the frontier in 3D."""
    points = _sample_points()
    res_2d = compute_pareto_frontier(points, x_metric="cost_usd", dominance_mode="2d")
    res_3d = compute_pareto_frontier(points, x_metric="cost_usd", dominance_mode="3d")

    assert isinstance(res_2d, ParetoFrontierResult)
    assert res_2d.x_metric == "cost_usd"
    assert res_2d.dominance_mode == "2d"
    assert res_3d.dominance_mode == "3d"

    frontier_2d = {p.release for p in res_2d.frontier}
    dominated_2d = {p.release for p in res_2d.dominated}
    frontier_3d = {p.release for p in res_3d.frontier}
    dominated_3d = {p.release for p in res_3d.dominated}

    assert "v1.3" in dominated_2d
    assert "v1.3" not in frontier_2d
    assert "v1.3" in frontier_3d
    assert "v1.3" not in dominated_3d
    assert "v1.4" in dominated_2d
    assert "v1.4" in dominated_3d

    with pytest.raises(ValueError):
        compute_pareto_frontier(points, x_metric="invalid_metric")
    with pytest.raises(ValueError):
        compute_pareto_frontier(points, dominance_mode="4d")


def test_pareto_identical_coordinate_ties_remain_on_frontier() -> None:
    """Points sharing identical objective coordinates do NOT mutually dominate each other."""
    tie_a = ParetoPoint(release="v2.0-a", label="Tie A", accuracy=0.92, cost_usd=0.04, latency_ms=250.0)
    tie_b = ParetoPoint(release="v2.0-b", label="Tie B", accuracy=0.92, cost_usd=0.04, latency_ms=250.0)
    worse = ParetoPoint(release="v1.9", label="Worse", accuracy=0.88, cost_usd=0.06, latency_ms=400.0)

    res = compute_pareto_frontier([tie_a, tie_b, worse], x_metric="cost_usd", dominance_mode="3d")
    frontier_releases = {p.release for p in res.frontier}
    dominated_releases = {p.release for p in res.dominated}
    assert frontier_releases == {"v2.0-a", "v2.0-b"}
    assert dominated_releases == {"v1.9"}


def test_pareto_edge_cases_empty_single_and_zero_span() -> None:
    """Empty input, single point, and zero-span X/Y ranges render cleanly without math errors."""
    cases = [
        [],
        [ParetoPoint(release="v1", label="Solo", accuracy=0.90, cost_usd=0.02, latency_ms=100.0)],
        [
            ParetoPoint(release="v1", label="SameX1", accuracy=0.80, cost_usd=0.05, latency_ms=200.0),
            ParetoPoint(release="v2", label="SameX2", accuracy=0.95, cost_usd=0.05, latency_ms=150.0),
        ],
        [
            ParetoPoint(release="v1", label="SameY1", accuracy=0.90, cost_usd=0.01, latency_ms=300.0),
            ParetoPoint(release="v2", label="SameY2", accuracy=0.90, cost_usd=0.05, latency_ms=300.0),
        ],
        [
            ParetoPoint(release="v1", label="AllSame1", accuracy=0.90, cost_usd=0.05, latency_ms=300.0),
            ParetoPoint(release="v2", label="AllSame2", accuracy=0.90, cost_usd=0.05, latency_ms=300.0),
        ],
    ]
    for pts in cases:
        svg = render_pareto_chart_svg(pts, title="Edge Case")
        _parse_svg(svg)
        assert_svg_privacy_safe(svg)


def test_pareto_validation_and_percent_normalization() -> None:
    """ParetoPoint rejects invalid numeric inputs and normalizes percentage accuracies."""
    pct = ParetoPoint.from_dict(
        {"release": "v3", "label": "Pct", "accuracy": 92.5, "cost_usd": 0.03, "latency_ms": 210.0}
    )
    assert math.isclose(pct.accuracy, 0.925, rel_tol=1e-9, abs_tol=1e-12)

    with pytest.raises(ValueError):
        ParetoPoint.from_dict(
            {"release": "v3", "label": "NoPct", "accuracy": 92.5, "cost_usd": 0.03, "latency_ms": 210.0},
            allow_percent_accuracy=False,
        )

    invalid_kwargs: list[dict[str, Any]] = [
        {"accuracy": -0.01, "cost_usd": 0.01, "latency_ms": 10.0},
        {"accuracy": 1.01, "cost_usd": 0.01, "latency_ms": 10.0},
        {"accuracy": 0.9, "cost_usd": -0.01, "latency_ms": 10.0},
        {"accuracy": 0.9, "cost_usd": 0.01, "latency_ms": -1.0},
        {"accuracy": float("nan"), "cost_usd": 0.01, "latency_ms": 10.0},
        {"accuracy": 0.9, "cost_usd": float("inf"), "latency_ms": 10.0},
        {"accuracy": 0.9, "cost_usd": 0.01, "latency_ms": float("inf")},
        {"accuracy": True, "cost_usd": 0.01, "latency_ms": 10.0},
        {"accuracy": 0.9, "cost_usd": False, "latency_ms": 10.0},
        {"accuracy": 0.9, "cost_usd": 0.01, "latency_ms": True},
    ]
    for kwargs in invalid_kwargs:
        with pytest.raises(ValueError):
            ParetoPoint(release="bad", label="Bad", **kwargs)

    with pytest.raises(ValueError):
        ParetoPoint.from_dict(
            {"release": "bad", "label": "Over100", "accuracy": 101.0, "cost_usd": 0.01, "latency_ms": 10.0}
        )
    with pytest.raises(ValueError):
        ParetoPoint.from_dict(
            {"release": "bad", "label": "BoolPct", "accuracy": True, "cost_usd": 0.01, "latency_ms": 10.0}
        )
    with pytest.raises(ValueError):
        ParetoPoint(release="bad", label="HugeCost", accuracy=0.9, cost_usd=10**400, latency_ms=10.0)
    with pytest.raises(ValueError):
        ParetoPoint(release="bad", label="HugeLatency", accuracy=0.9, cost_usd=0.01, latency_ms=10**400)


def test_pareto_extreme_finite_range_produces_finite_svg_coords() -> None:
    """Extreme finite ranges like (0.0, 1.79e308) render valid SVG with finite coordinates."""
    pts = [
        ParetoPoint(release="v1", label="Zero", accuracy=0.80, cost_usd=0.0, latency_ms=10.0),
        ParetoPoint(release="v2", label="Huge", accuracy=0.95, cost_usd=1.79e308, latency_ms=20.0),
    ]
    svg = render_pareto_chart_svg(pts, x_metric="cost_usd", dominance_mode="3d")
    root = _parse_svg(svg)
    assert_svg_privacy_safe(svg)
    for elem in root.iter():
        for attr in ("cx", "cy", "r", "x", "y", "x1", "x2", "y1", "y2", "width", "height"):
            if attr in elem.attrib:
                assert math.isfinite(float(elem.attrib[attr])), f"Non-finite {attr}={elem.attrib[attr]}"
        if _local_tag(elem) == "polyline" and "points" in elem.attrib:
            for pair in elem.attrib["points"].split():
                px, py = pair.split(",")
                assert math.isfinite(float(px)) and math.isfinite(float(py))


def test_pareto_chart_encodes_third_dimension_radii_and_frontier_polyline() -> None:
    """Pareto SVG uses distinct circle radii for the 3rd dimension and distinguishes frontier points."""
    pts = [
        ParetoPoint(release="v1", label="Fast", accuracy=0.88, cost_usd=0.02, latency_ms=100.0),
        ParetoPoint(release="v2", label="Mid", accuracy=0.92, cost_usd=0.04, latency_ms=500.0),
        ParetoPoint(release="v3", label="Slow", accuracy=0.96, cost_usd=0.08, latency_ms=1000.0),
        ParetoPoint(release="v4", label="Dom", accuracy=0.80, cost_usd=0.07, latency_ms=950.0),
    ]
    svg = render_pareto_chart_svg(pts, x_metric="cost_usd", dominance_mode="3d")
    root = _parse_svg(svg)

    polylines = [el for el in root.iter() if _local_tag(el) == "polyline"]
    assert len(polylines) >= 1
    assert any(len(pl.attrib.get("points", "").split()) >= 2 for pl in polylines)

    data_circles: list[ET.Element] = []
    for el in root.iter():
        if _local_tag(el) != "circle":
            continue
        title_el = next((c for c in el if _local_tag(c) == "title"), None)
        if title_el is not None:
            data_circles.append(el)

    assert len(data_circles) == 4
    radii = {round(float(c.attrib["r"]), 3) for c in data_circles}
    assert len(radii) >= 3

    frontier_styles: set[tuple[str, ...]] = set()
    dominated_styles: set[tuple[str, ...]] = set()
    for c in data_circles:
        title_text = "".join(next(ch for ch in c if _local_tag(ch) == "title").itertext())
        sig = (
            c.attrib.get("fill", ""),
            c.attrib.get("stroke", ""),
            c.attrib.get("fill-opacity", c.attrib.get("opacity", "")),
            c.attrib.get("stroke-dasharray", ""),
        )
        if "v4" in title_text:
            dominated_styles.add(sig)
        else:
            frontier_styles.add(sig)
    assert frontier_styles and dominated_styles
    assert frontier_styles != dominated_styles


def test_privacy_rail_fails_closed_without_leaking_secrets() -> None:
    """verify_svg_privacy and assert_svg_privacy_safe catch all violations without echoing secrets."""
    for name, payload in _privacy_probes():
        if name in ("image_tag", "foreign_object_tag"):
            svg = f'<svg xmlns="http://www.w3.org/2000/svg">{payload}</svg>'
        else:
            svg = (
                '<svg xmlns="http://www.w3.org/2000/svg">'
                f"<title>{payload}</title>"
                f"<text x='10' y='20'>{payload}</text>"
                "</svg>"
            )
        audit = verify_svg_privacy(svg)
        assert isinstance(audit, PrivacyAuditResult)
        assert audit.safe is False, f"Expected privacy failure for probe {name}"
        assert len(audit.violations) >= 1

        with pytest.raises(PrivacyViolationError) as exc_info:
            assert_svg_privacy_safe(svg)
        err = exc_info.value
        assert len(err.violations) >= 1
        combined = f"{err} {' '.join(err.violations)}"
        if name not in ("image_tag", "foreign_object_tag", "cul_capture_ext", "ops_captures_dir"):
            assert payload not in combined, f"Raw secret leaked for probe {name}"

    malformed = verify_svg_privacy("<svg><unclosed></svg>")
    assert malformed.safe is False
    assert malformed.xml_well_formed is False

    surrogate = verify_svg_privacy('<svg xmlns="http://www.w3.org/2000/svg"><text>\ud800</text></svg>')
    assert surrogate.safe is False
    assert surrogate.xml_well_formed is False


def test_render_functions_fail_closed_on_privacy_violations() -> None:
    """Render functions raise PrivacyViolationError when callers supply forbidden text."""
    leaked_path = "/" + "home/" + "alice/private"
    leaked_token = "sk-" + "or-v1-" + ("m" * 24)

    snap = ArchitectureSnapshot(
        repo_name="SafeRepo",
        blood_crates=("cli",),
        python_subsystems=("architect",),
        cli_commands=("arch-svg",),
    )
    with pytest.raises(PrivacyViolationError):
        render_architecture_svg(snap, title=f"Leak {leaked_path}")

    bad_pts = [
        ParetoPoint(
            release="v9",
            label=f"Token {leaked_token}",
            accuracy=0.90,
            cost_usd=0.02,
            latency_ms=200.0,
        )
    ]
    with pytest.raises(PrivacyViolationError):
        render_pareto_chart_svg(bad_pts, title="Safe Title")


def test_sanitize_text_for_svg_redacts_strips_and_escapes() -> None:
    """sanitize_text_for_svg redacts secrets/paths, drops XML control chars, and escapes XML."""
    secret = "gh" + "p_" + ("q" * 20)
    local_path = "C:" + "\\Users\\" + "alice\\doc"
    raw = f"Note\x00\x08 <tag> & \"q\" 's' {secret} {local_path}"
    cleaned = sanitize_text_for_svg(raw)
    assert secret not in cleaned
    assert local_path not in cleaned
    assert "\x00" not in cleaned
    assert "\x08" not in cleaned
    assert "&lt;tag&gt;" in cleaned
    assert "&amp;" in cleaned
    assert "&quot;q&quot;" in cleaned
    assert "&apos;s&apos;" in cleaned

    svg = f'<svg xmlns="http://www.w3.org/2000/svg"><text x="1" y="10">{cleaned}</text></svg>'
    audit = verify_svg_privacy(svg)
    assert audit.safe is True
    assert audit.xml_well_formed is True


def test_cli_cellular_discovery_registers_arch_svg() -> None:
    """Drop-in CLI discovery finds the arch-svg command cell."""
    parser = argparse.ArgumentParser()
    register_all_commands(parser.add_subparsers(dest="cmd"))
    spec = get_command_spec("arch-svg")
    assert spec is not None
    assert spec.name == "arch-svg"
    assert spec.group == "architect"
    assert callable(spec.handler)
    assert callable(spec.register_parser)


def test_cli_architecture_output_json_and_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI architecture writes valid SVG, emits decision records, and calls record_organ_activation."""
    recorded: list[dict[str, Any]] = []
    import fractalpus.octopus_ledger.emitter as emitter_mod

    def _fake_record(organ_id: str, **kwargs: Any) -> None:
        recorded.append({"organ_id": organ_id, **kwargs})

    monkeypatch.setattr(emitter_mod, "record_organ_activation", _fake_record)

    out_path = tmp_path / "nested" / "architecture.svg"
    parser = _build_cli_parser()
    args = parser.parse_args(
        [
            "arch-svg",
            "architecture",
            "--repo-root",
            str(REPO_ROOT),
            "--output",
            str(out_path),
            "--json",
        ]
    )
    rc = cmd_arch_svg(args)
    assert rc == 0
    assert out_path.is_file()
    raw_bytes = out_path.read_bytes()
    assert b"\r\n" not in raw_bytes
    svg_text = raw_bytes.decode("utf-8")
    _parse_svg(svg_text)
    assert_svg_privacy_safe(svg_text)

    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "architecture"
    assert payload["svg_bytes"] == len(raw_bytes)
    assert payload["privacy_audit"]["safe"] is True
    _assert_decision_records(payload["decision_contract"], payload["decision_effect"])
    assert len(recorded) == 1
    assert recorded[0]["organ_id"] == "fractalpus.commands.arch_svg_cmd"
    assert recorded[0]["invoked"] is True


def test_cli_pareto_file_inline_and_privacy_fail_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI pareto supports --input and --points-json, flags, and fails closed without writing output."""
    pts_data = [
        {"release": "v1", "label": "Alpha", "accuracy": 90.0, "cost_usd": 0.03, "latency_ms": 220.0},
        {"release": "v2", "label": "Beta", "accuracy": 95.0, "cost_usd": 0.06, "latency_ms": 480.0},
    ]
    input_file = tmp_path / "points.json"
    input_file.write_text(json.dumps({"points": pts_data}), encoding="utf-8")
    out_file = tmp_path / "pareto_file.svg"

    parser = _build_cli_parser()
    args_file = parser.parse_args(
        ["arch-svg", "pareto", "--input", str(input_file), "--output", str(out_file), "--json"]
    )
    assert cmd_arch_svg(args_file) == 0
    assert out_file.is_file()
    _parse_svg(out_file.read_text(encoding="utf-8"))
    payload_file = json.loads(capsys.readouterr().out)
    assert payload_file["command"] == "pareto"
    _assert_decision_records(payload_file["decision_contract"], payload_file["decision_effect"])

    out_inline = tmp_path / "pareto_inline.svg"
    args_inline = parser.parse_args(
        [
            "arch-svg",
            "pareto",
            "--points-json",
            json.dumps(pts_data),
            "--x-metric",
            "latency_ms",
            "--dominance-mode",
            "2d",
            "--output",
            str(out_inline),
            "--json",
        ]
    )
    assert cmd_arch_svg(args_inline) == 0
    assert out_inline.is_file()
    inline_svg = out_inline.read_text(encoding="utf-8")
    _parse_svg(inline_svg)
    assert "Latency" in inline_svg
    payload_inline = json.loads(capsys.readouterr().out)
    assert payload_inline["pareto"]["x_metric"] == "latency_ms"
    assert payload_inline["pareto"]["dominance_mode"] == "2d"
    _assert_decision_records(payload_inline["decision_contract"], payload_inline["decision_effect"])

    bad_label = "Bad " + ("/" + "home/" + "alice/secret")
    bad_out = tmp_path / "must_not_exist.svg"
    bad_pts = [{"release": "v9", "label": bad_label, "accuracy": 0.9, "cost_usd": 0.02, "latency_ms": 100.0}]
    args_bad = parser.parse_args(
        [
            "arch-svg",
            "pareto",
            "--points-json",
            json.dumps(bad_pts),
            "--output",
            str(bad_out),
            "--json",
        ]
    )
    assert cmd_arch_svg(args_bad) == 1
    assert not bad_out.exists()
    capsys.readouterr()

    args_bad_json = parser.parse_args(
        ["arch-svg", "pareto", "--points-json", "{not-valid-json", "--json"]
    )
    assert cmd_arch_svg(args_bad_json) == 2
    capsys.readouterr()

    # Private path nested inside metadata must fail closed without clobbering existing output or echoing path.
    meta_secret = "/" + "home/" + "alice/private_meta"
    existing_out = tmp_path / "existing.svg"
    sentinel_svg = '<svg xmlns="http://www.w3.org/2000/svg"><text x="1" y="10">Keep</text></svg>'
    existing_out.write_bytes(sentinel_svg.encode("utf-8"))
    meta_pts = [
        {
            "release": "v10",
            "label": "CleanLabel",
            "accuracy": 0.9,
            "cost_usd": 0.02,
            "latency_ms": 100.0,
            "metadata": {"note": f"origin={meta_secret}"},
        }
    ]
    args_meta = parser.parse_args(
        [
            "arch-svg",
            "pareto",
            "--points-json",
            json.dumps(meta_pts),
            "--output",
            str(existing_out),
            "--json",
        ]
    )
    assert cmd_arch_svg(args_meta) == 1
    assert existing_out.read_bytes() == sentinel_svg.encode("utf-8")
    captured_meta = capsys.readouterr()
    assert meta_secret not in captured_meta.out
    assert meta_secret not in captured_meta.err


def test_cli_verify_privacy_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI verify-privacy returns 0 for clean, 1 for violated/invalid XML, and 2 for missing file."""
    parser = _build_cli_parser()

    clean_file = tmp_path / "clean.svg"
    clean_file.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><text x="10" y="20">Safe Vector</text></svg>',
        encoding="utf-8",
    )
    assert cmd_arch_svg(parser.parse_args(["arch-svg", "verify-privacy", "--file", str(clean_file), "--json"])) == 0
    clean_payload = json.loads(capsys.readouterr().out)
    assert clean_payload["privacy_audit"]["safe"] is True
    _assert_decision_records(clean_payload["decision_contract"], clean_payload["decision_effect"], expect_changed=False)

    bad_file = tmp_path / "bad.svg"
    bad_token = "sk-" + "or-v1-" + ("z" * 24)
    bad_file.write_text(
        f'<svg xmlns="http://www.w3.org/2000/svg"><text x="10" y="20">{bad_token}</text></svg>',
        encoding="utf-8",
    )
    assert cmd_arch_svg(parser.parse_args(["arch-svg", "verify-privacy", "--file", str(bad_file), "--json"])) == 1
    bad_out = capsys.readouterr().out
    assert bad_token not in bad_out

    monkeypatch.setattr(sys, "stdin", io.StringIO("<svg><broken></svg>"))
    assert cmd_arch_svg(parser.parse_args(["arch-svg", "verify-privacy", "--stdin", "--json"])) == 1
    capsys.readouterr()

    missing_file = tmp_path / "missing.svg"
    assert cmd_arch_svg(parser.parse_args(["arch-svg", "verify-privacy", "--file", str(missing_file), "--json"])) == 2
    capsys.readouterr()

    synthetic_home_parent = "C:" + "\\Users\\" + "alice_missing_probe"
    missing_private = synthetic_home_parent + "\\absent.svg"
    assert cmd_arch_svg(parser.parse_args(["arch-svg", "verify-privacy", "--file", missing_private, "--json"])) == 2
    missing_cap = capsys.readouterr()
    assert synthetic_home_parent not in missing_cap.out
    assert synthetic_home_parent not in missing_cap.err


def test_cli_subprocess_end_to_end_dispatch(tmp_path: Path) -> None:
    """End-to-end subprocess invocation dispatches arch-svg and writes LF-only verified SVG."""
    out_svg = tmp_path / "subproc_arch.svg"
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) if not existing_pp else f"{REPO_ROOT}{os.pathsep}{existing_pp}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "arch-svg",
            "architecture",
            "--repo-root",
            str(REPO_ROOT),
            "--output",
            str(out_svg),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    raw_bytes = out_svg.read_bytes()
    assert b"\r\n" not in raw_bytes
    assert payload["svg_bytes"] == len(raw_bytes)
    assert payload["privacy_audit"]["safe"] is True
    _assert_decision_records(payload["decision_contract"], payload["decision_effect"])
