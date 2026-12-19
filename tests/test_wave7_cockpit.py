"""Comprehensive tests for Wave 7 RSI Swarm Cockpit (Epic #102 / Issue #103)."""
from __future__ import annotations

import io
import json
import pathlib
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import Any

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import rsi_metrics  # noqa: E402


def _write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _make_record(
    cid: str,
    *,
    slot: str = "",
    wave: str = "wave1",
    level: str = "L2",
    role: str = "builder",
    model: str = "gemini-helium-high",
    status: str = "completed",
    parent: str = "",
    has_done: bool = True,
    has_handoff: bool = False,
    launch_utc: str = "2026-12-18T10:00:00Z",
    completed_utc: str = "2026-12-18T10:10:00Z",
) -> dict[str, Any]:
    rec = rsi_metrics._new_record(cid)
    rec.update({
        "slot": slot or cid,
        "wave": wave,
        "wave_explicit": wave != "root",
        "level": level,
        "role": role,
        "model": model,
        "model_source": "effective_model_arg" if model else "none",
        "status": status,
        "parent_conversation_id": parent,
        "has_done": has_done,
        "has_handoff": has_handoff,
        "launch_utc": launch_utc,
        "completed_utc": completed_utc,
    })
    return rec


def _populate_sample_ops_dir(ops_dir: pathlib.Path) -> None:
    """Create a realistic multi-wave L0 -> L1 -> L2 -> L3 ops tree with anomalies."""
    # Root L0 shift (external parent label "founder" must NOT trigger anomaly).
    _write_json(
        ops_dir / "shifts" / "cid-l0-root.json",
        {
            "conversation_id": "cid-l0-root",
            "slot": "l0_exec",
            "pcp_level": "L0",
            "pcp_role": "coordinator",
            "effective_model_arg": "gemini-4-neon-high",
            "parent_conversation_id": "founder",
            "created_utc": "2026-12-18T09:00:00Z",
        },
    )

    # wave2: L1 -> L2 (no L3 yet)
    _write_json(
        ops_dir / "wave2" / "l1_w2" / "DONE.json",
        {
            "conversation_id": "cid-w2-l1",
            "slot": "l1_w2",
            "level": "L1",
            "role": "coordinator",
            "model": "gemini-4-neon-medium",
            "parent_conversation_id": "cid-l0-root",
            "status": "completed",
            "launch_utc": "2026-12-18T09:05:00Z",
            "completed_utc": "2026-12-18T09:20:00Z",
        },
    )
    _write_json(
        ops_dir / "wave2" / "l1_w2" / "l2_w2_a" / "DONE.json",
        {
            "conversation_id": "cid-w2-l2a",
            "slot": "l2_w2_a",
            "level": "L2",
            "role": "builder",
            "model": "gemini-helium-high",
            "parent_conversation_id": "cid-w2-l1",
            "status": "completed",
            "launch_utc": "2026-12-18T09:06:00Z",
            "completed_utc": "2026-12-18T09:16:00Z",
        },
    )

    # wave10: L1 -> L2 -> L3 + verifier + near-miss typo parent anomaly
    _write_json(
        ops_dir / "wave10" / "l1_w10" / "DONE.json",
        {
            "conversation_id": "cid-w10-l1",
            "slot": "l1_w10",
            "level": "L1",
            "role": "coordinator",
            "model": "gemini-4-neon-medium",
            "parent_conversation_id": "cid-l0-root",
            "status": "completed",
            "launch_utc": "2026-12-18T10:00:00Z",
            "completed_utc": "2026-12-18T10:30:00Z",
        },
    )
    _write_json(
        ops_dir / "wave10" / "l1_w10" / "l2_w10_a" / "DONE.json",
        {
            "conversation_id": "cid-w10-l2a",
            "slot": "l2_w10_a",
            "level": "L2",
            "role": "builder",
            "model": "gemini-helium-high",
            "parent_conversation_id": "cid-w10-l1",
            "status": "completed",
            "independent_verifier_used": True,
            "l3_subagents_count": 2,
            "delegation_mode": "mode_a",
            "launch_utc": "2026-12-18T10:02:00Z",
            "completed_utc": "2026-12-18T10:20:00Z",
        },
    )
    _write_json(
        ops_dir / "wave10" / "l1_w10" / "l2_w10_a" / "l3_w10_impl" / "DONE.json",
        {
            "conversation_id": "cid-w10-l3a",
            "slot": "l3_w10_impl",
            "level": "L3",
            "role": "builder",
            "model": "gemini-helium-medium",
            "parent_conversation_id": "cid-w10-l2a",
            "status": "completed",
            "independent_verifier_used": True,
            "launch_utc": "2026-12-18T10:04:00Z",
            "completed_utc": "2026-12-18T10:15:00Z",
        },
    )
    _write_json(
        ops_dir / "wave10" / "l1_w10" / "l2_w10_a" / "l3_w10_ver" / "DONE.json",
        {
            "conversation_id": "cid-w10-l3v",
            "slot": "l3_w10_ver",
            "level": "L3",
            "role": "verifier",
            "model": "gemini-helium-medium",
            "parent_conversation_id": "cid-w10-l2x",  # edit distance 1 typo of cid-w10-l2a
            "status": "completed",
            "launch_utc": "2026-12-18T10:16:00Z",
            "completed_utc": "2026-12-18T10:22:00Z",
        },
    )


class TestWave7CockpitCLIAndFormats(unittest.TestCase):
    """Multi-format CLI flags, --out atomic write, backward compatibility, conflicts."""

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = rsi_metrics.main(argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_cli_formats_and_backward_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ops_dir = pathlib.Path(td) / "ops"
            _populate_sample_ops_dir(ops_dir)

            rc_txt, out_txt, err_txt = self._run_cli(["--ops-dir", str(ops_dir), "--format", "text"])
            self.assertEqual(rc_txt, 0, err_txt)
            self.assertIn("KPIs: max_tree_depth=", out_txt)
            self.assertIn("Wave Deltas:", out_txt)
            self.assertIn("Parent-CID Anomalies (1):", out_txt)
            self.assertIn("Recommendations:", out_txt)
            self.assertIn("Hierarchy Tree:", out_txt)

            rc_json, out_json, err_json = self._run_cli(["--ops-dir", str(ops_dir), "--format", "json"])
            self.assertEqual(rc_json, 0, err_json)
            parsed = json.loads(out_json)
            self.assertIn("wave_deltas", parsed)
            self.assertIn("parent_cid_anomalies", parsed)
            self.assertEqual([d["from_wave"] for d in parsed["wave_deltas"]], ["wave2"])
            self.assertEqual([d["to_wave"] for d in parsed["wave_deltas"]], ["wave10"])

            rc_compat_json, out_compat_json, err_cj = self._run_cli(["--ops-dir", str(ops_dir), "--json"])
            self.assertEqual(rc_compat_json, 0, err_cj)
            self.assertEqual(json.loads(out_compat_json)["overall"], parsed["overall"])

            rc_md, out_md, err_md = self._run_cli(["--ops-dir", str(ops_dir), "--format", "md"])
            self.assertEqual(rc_md, 0, err_md)
            self.assertIn("# Fractalpus RSI Telemetry Report", out_md)
            self.assertIn("## Wave-over-Wave Delta", out_md)

            rc_compat_md, out_compat_md, err_cm = self._run_cli(["--ops-dir", str(ops_dir), "--markdown"])
            self.assertEqual(rc_compat_md, 0, err_cm)
            self.assertIn("## 4-Tier Hierarchy Tree", out_compat_md)

            rc_default, out_default, err_def = self._run_cli(["--ops-dir", str(ops_dir)])
            self.assertEqual(rc_default, 0, err_def)
            self.assertIn("# Fractalpus RSI Telemetry Report", out_default)

            rc_html, out_html, err_html = self._run_cli(["--ops-dir", str(ops_dir), "--format", "html"])
            self.assertEqual(rc_html, 0, err_html)
            self.assertTrue(out_html.startswith("<!DOCTYPE html>"))
            self.assertIn("<svg", out_html)

    def test_cli_out_creates_nested_parent_dirs_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ops_dir = root / "ops"
            _populate_sample_ops_dir(ops_dir)
            out_file = root / "nested" / "deep" / "cockpit.html"

            rc, stdout, stderr = self._run_cli([
                "--ops-dir", str(ops_dir),
                "--format", "html",
                "--out", str(out_file),
            ])
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(stdout, "")
            self.assertTrue(out_file.is_file())
            content = out_file.read_text(encoding="utf-8")
            self.assertIn("Fractalpus Swarm RSI Cockpit", content)
            self.assertIn("max_tree_depth", content)

    def test_cli_conflicting_flags_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ops_dir = pathlib.Path(td) / "ops"
            _populate_sample_ops_dir(ops_dir)

            for bad_args in (
                ["--json", "--format", "html"],
                ["--json", "--format", "text"],
                ["--json", "--format", "md"],
                ["--markdown", "--format", "text"],
                ["--markdown", "--format", "json"],
                ["--markdown", "--format", "html"],
            ):
                rc, _, stderr = self._run_cli(["--ops-dir", str(ops_dir), *bad_args])
                self.assertEqual(rc, 2, f"Expected exit 2 for {bad_args}, got {rc}")
                self.assertIn("conflicting flags", stderr.lower())

            # Matching explicit pairs must succeed.
            rc_j, out_j, _ = self._run_cli(["--ops-dir", str(ops_dir), "--json", "--format", "json"])
            self.assertEqual(rc_j, 0)
            self.assertIsInstance(json.loads(out_j), dict)

            rc_m, out_m, _ = self._run_cli(["--ops-dir", str(ops_dir), "--markdown", "--format", "md"])
            self.assertEqual(rc_m, 0)
            self.assertIn("## Wave-over-Wave Delta", out_m)


class TestWave7HTMLAndMarkdownCockpit(unittest.TestCase):
    """HTML zero-CDN, KPIs, SVG, details tree, badges, XSS escaping, and Markdown sections."""

    def test_html_zero_cdn_kpis_svg_details_and_badges(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ops_dir = pathlib.Path(td) / "ops"
            _populate_sample_ops_dir(ops_dir)
            report = rsi_metrics.build_report(ops_dir)
            html = rsi_metrics.render_html(report)

            # Strictly zero external URLs (no CDN scripts, fonts, stylesheets, or links).
            self.assertIsNone(re.search(r"https?://", html, re.IGNORECASE))

            for label in (
                "max_tree_depth",
                "l3_utilization_pct",
                "verifier_separation_rate",
                "cost_per_verified_slice",
            ):
                self.assertIn(label, html)

            self.assertIn("<svg", html)
            self.assertIn("<polyline", html)
            self.assertIn("<details", html)
            self.assertIn("near_miss_typo", html)
            self.assertIn("dist=1", html)
            self.assertIn("rec-card", html)
            self.assertIn("Wave-over-Wave Delta", html)
            self.assertIn("Show plain ASCII tree", html)

    def test_html_empty_waves_and_zero_anomalies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ops_dir = pathlib.Path(td) / "empty_ops"
            ops_dir.mkdir()
            report = rsi_metrics.build_report(ops_dir)
            html = rsi_metrics.render_html(report)

            self.assertIsNone(re.search(r"https?://", html, re.IGNORECASE))
            self.assertIn("No wave directories detected yet.", html)
            self.assertIn("Zero parent-CID anomalies detected.", html)
            self.assertIn("Fewer than 2 waves available", html)

    def test_html_xss_escaping_in_all_user_fields(self) -> None:
        payload_script = "<script>alert(1)</script>"
        payload_img = '<img src="x" onerror="alert(2)">'

        with tempfile.TemporaryDirectory() as td:
            ops_dir = pathlib.Path(td) / "xss_ops"
            _write_json(
                ops_dir / "wave1" / "slot_a" / "DONE.json",
                {
                    "conversation_id": "cid-xss-1",
                    "slot": payload_script,
                    "level": "L2",
                    "role": "builder",
                    "model": payload_img,
                    "parent_conversation_id": payload_script,
                    "status": "completed",
                },
            )
            report = rsi_metrics.build_report(ops_dir)
            # Inject XSS payloads into wave key, ops_dir_name, and recommendations as well.
            report["ops_dir_name"] = payload_script
            report["waves"][payload_script] = report["waves"].pop("wave1")
            report["wave_deltas"] = [{
                "from_wave": payload_script,
                "to_wave": payload_img,
                "delta_l3_utilization_pct": 10.0,
                "delta_verifier_separation_rate": -5.0,
                "delta_cost_per_verified_slice": -0.25,
                "delta_conversations_total": 1,
                "delta_max_tree_depth": 1,
            }]
            report["recommendations"] = [{
                "priority": "P0",
                "category": payload_script,
                "finding": payload_img,
                "action": payload_script,
            }]

            html = rsi_metrics.render_html(report)
            self.assertNotIn(payload_script, html)
            self.assertNotIn(payload_img, html)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
            self.assertIn("&lt;img src=&quot;x&quot; onerror=&quot;alert(2)&quot;&gt;", html)

    def test_markdown_cockpit_sections_and_fenced_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ops_dir = pathlib.Path(td) / "ops"
            _populate_sample_ops_dir(ops_dir)
            report = rsi_metrics.build_report(ops_dir)
            md = rsi_metrics.render_markdown(report)

            self.assertIn("## Wave-over-Wave Delta", md)
            self.assertIn("`wave2 -> wave10`", md)
            self.assertIn("## Parent-CID Integrity Alerts", md)
            self.assertIn("`near_miss_typo`", md)
            self.assertIn("`cid-w10-l2a`", md)
            self.assertIn("## Model-Tier Cost Mix (Overall)", md)
            self.assertIn("## Top RSI Bottleneck Recommendations", md)
            self.assertIn("## 4-Tier Hierarchy Tree", md)

            fence = re.search(r"```text\n(.*?)\n```", md, re.DOTALL)
            self.assertIsNotNone(fence, "Expected fenced ```text ASCII hierarchy tree block")
            tree_block = fence.group(1) if fence else ""
            self.assertIn("l0_exec [L0/coordinator | gemini-4-neon-high | in_progress]", tree_block)
            self.assertIn("l3_w10_impl [L3/builder | gemini-helium-medium | completed]", tree_block)
            self.assertTrue(all(ord(ch) < 128 for ch in tree_block))

    def test_markdown_empty_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ops_dir = pathlib.Path(td) / "empty_ops"
            ops_dir.mkdir()
            md = rsi_metrics.render_markdown(rsi_metrics.build_report(ops_dir))
            self.assertIn("*(fewer than 2 waves)*", md)
            self.assertIn("None detected (all non-L0 parent references resolve).", md)
            self.assertIn("(no conversations)", md)

    def test_render_text_summary_and_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ops_dir = pathlib.Path(td) / "ops"
            _populate_sample_ops_dir(ops_dir)
            txt = rsi_metrics.render_text(rsi_metrics.build_report(ops_dir))

            self.assertIn("KPIs: max_tree_depth=3", txt)
            self.assertIn("wave2 -> wave10:", txt)
            self.assertIn("[near_miss_typo] l3_w10_ver", txt)
            self.assertIn("-> suggest cid-w10-l2a (dist=1)", txt)
            self.assertIn("Recommendations:", txt)
            self.assertIn("Hierarchy Tree:", txt)
            self.assertIn("l0_exec [L0/coordinator", txt)


class TestWave7WaveDeltas(unittest.TestCase):
    """Natural wave sorting, exact delta math, None handling, 0/1 wave cases."""

    def _wave_stub(
        self,
        *,
        l3_util: float,
        ver_sep: float,
        cost_per_slice: float | None,
        convs: int,
        max_depth: int,
    ) -> dict[str, Any]:
        return {
            "conversations_total": convs,
            "depth_telemetry": {
                "l3_utilization_pct": l3_util,
                "verifier_separation_rate": ver_sep,
                "cost_per_verified_slice": cost_per_slice,
                "max_tree_depth": max_depth,
            },
        }

    def test_natural_sort_and_exact_numeric_deltas(self) -> None:
        waves = {
            "wave10": self._wave_stub(l3_util=75.0, ver_sep=80.0, cost_per_slice=1.25, convs=12, max_depth=3),
            "wave2": self._wave_stub(l3_util=0.0, ver_sep=10.0, cost_per_slice=3.50, convs=4, max_depth=2),
            "wave5": self._wave_stub(l3_util=25.5, ver_sep=50.0, cost_per_slice=2.10, convs=8, max_depth=3),
        }
        deltas = rsi_metrics.compute_wave_deltas(waves)
        self.assertEqual(len(deltas), 2)

        expected_keys = {
            "from_wave",
            "to_wave",
            "delta_l3_utilization_pct",
            "delta_verifier_separation_rate",
            "delta_cost_per_verified_slice",
            "delta_conversations_total",
            "delta_max_tree_depth",
        }
        for row in deltas:
            self.assertEqual(set(row.keys()), expected_keys)

        self.assertEqual(deltas[0], {
            "from_wave": "wave2",
            "to_wave": "wave5",
            "delta_l3_utilization_pct": 25.5,
            "delta_verifier_separation_rate": 40.0,
            "delta_cost_per_verified_slice": -1.4,
            "delta_conversations_total": 4,
            "delta_max_tree_depth": 1,
        })
        self.assertEqual(deltas[1], {
            "from_wave": "wave5",
            "to_wave": "wave10",
            "delta_l3_utilization_pct": 49.5,
            "delta_verifier_separation_rate": 30.0,
            "delta_cost_per_verified_slice": -0.85,
            "delta_conversations_total": 4,
            "delta_max_tree_depth": 0,
        })

    def test_none_cost_per_verified_slice_handled_gracefully(self) -> None:
        waves = {
            "wave1": self._wave_stub(l3_util=0.0, ver_sep=0.0, cost_per_slice=None, convs=2, max_depth=1),
            "wave2": self._wave_stub(l3_util=50.0, ver_sep=50.0, cost_per_slice=2.0, convs=4, max_depth=2),
            "wave3": self._wave_stub(l3_util=50.0, ver_sep=50.0, cost_per_slice=None, convs=4, max_depth=2),
        }
        deltas = rsi_metrics.compute_wave_deltas(waves)
        self.assertIsNone(deltas[0]["delta_cost_per_verified_slice"])
        self.assertIsNone(deltas[1]["delta_cost_per_verified_slice"])
        self.assertEqual(deltas[0]["delta_l3_utilization_pct"], 50.0)

    def test_zero_and_single_wave_return_empty_list(self) -> None:
        self.assertEqual(rsi_metrics.compute_wave_deltas({}), [])
        self.assertEqual(
            rsi_metrics.compute_wave_deltas({
                "wave1": self._wave_stub(l3_util=10.0, ver_sep=20.0, cost_per_slice=1.5, convs=3, max_depth=2),
            }),
            [],
        )


class TestWave7ParentCIDAnomaliesAndLevenshtein(unittest.TestCase):
    """Levenshtein distance edge cases and parent_conversation_id integrity detector."""

    def test_levenshtein_edge_cases(self) -> None:
        self.assertEqual(rsi_metrics.levenshtein_distance("", ""), 0)
        self.assertEqual(rsi_metrics.levenshtein_distance("abc", ""), 3)
        self.assertEqual(rsi_metrics.levenshtein_distance("", "abcd"), 4)
        self.assertEqual(rsi_metrics.levenshtein_distance("same", "same"), 0)

        # Symmetry.
        self.assertEqual(
            rsi_metrics.levenshtein_distance("kitten", "sitting"),
            rsi_metrics.levenshtein_distance("sitting", "kitten"),
        )
        self.assertEqual(rsi_metrics.levenshtein_distance("kitten", "sitting"), 3)

        # max_dist early exit behavior.
        self.assertEqual(rsi_metrics.levenshtein_distance("abcdef", "abcxyz", max_dist=3), 3)
        self.assertEqual(rsi_metrics.levenshtein_distance("abcdef", "abcxyz", max_dist=2), 3)
        self.assertEqual(rsi_metrics.levenshtein_distance("a", "abcdef", max_dist=2), 3)
        self.assertEqual(rsi_metrics.levenshtein_distance("abc", "abc", max_dist=0), 0)
        self.assertEqual(rsi_metrics.levenshtein_distance("abc", "abd", max_dist=0), 1)

    def test_near_miss_typo_distances_1_2_3_and_unknown_4_plus(self) -> None:
        target = "11111111-2222-3333-4444-555555555555"
        records = {
            target: _make_record(target, level="L1", parent="root-l0"),
            "root-l0": _make_record("root-l0", level="L0", parent="founder"),
            "d1": _make_record("d1", level="L2", parent="11111111-2222-3333-4444-55555555555x"),
            "d2": _make_record("d2", level="L2", parent="11111111-2222-3333-4444-5555555555xx"),
            "d3": _make_record("d3", level="L2", parent="11111111-2222-3333-4444-555555555xxx"),
            "d4": _make_record("d4", level="L2", parent="11111111-2222-3333-4444-55555555xxxx"),
            "ok": _make_record("ok", level="L2", parent=target),
            "l0_empty": _make_record("l0_empty", level="L0", parent=""),
            "l0_null": _make_record("l0_null", level="L0", parent=""),
        }
        records["l0_null"]["parent_conversation_id"] = None

        anomalies = {an["conversation_id"]: an for an in rsi_metrics.detect_parent_cid_anomalies(records)}
        self.assertEqual(set(anomalies.keys()), {"d1", "d2", "d3", "d4"})

        for key, dist in (("d1", 1), ("d2", 2), ("d3", 3)):
            an = anomalies[key]
            self.assertEqual(an["kind"], "near_miss_typo")
            self.assertEqual(an["suggested_parent_cid"], target)
            self.assertEqual(an["edit_distance"], dist)

        an_d4 = anomalies["d4"]
        self.assertEqual(an_d4["kind"], "unknown_parent")
        self.assertIsNone(an_d4["suggested_parent_cid"])
        self.assertIsNone(an_d4["edit_distance"])

    def test_unlinked_cids_excluded_from_suggestions(self) -> None:
        records = {
            "unlinked:wave1:parent_a": _make_record("unlinked:wave1:parent_a", level="L1", parent=""),
            "child": _make_record("child", level="L2", parent="unlinked:wave1:parent_b"),
        }
        anomalies = rsi_metrics.detect_parent_cid_anomalies(records)
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0]["kind"], "unknown_parent")
        self.assertIsNone(anomalies[0]["suggested_parent_cid"])


class TestWave7ASCIITreeRenderer(unittest.TestCase):
    """Pure ASCII 4-tier hierarchy tree, dict/list support, empty input, cycle safety."""

    def test_four_tier_ascii_connectors_dict_and_list(self) -> None:
        recs_list = [
            _make_record("c0", slot="exec", level="L0", role="coordinator", model="neon-high", parent="founder", status="in_progress"),
            _make_record("c1a", slot="dom_a", level="L1", role="coordinator", model="neon-medium", parent="c0", status="completed"),
            _make_record("c1b", slot="dom_b", level="L1", role="chief_of_staff", model="neon-low", parent="c0", status="completed"),
            _make_record("c2a", slot="feat_a", level="L2", role="builder", model="helium-high", parent="c1a", status="completed"),
            _make_record("c3a", slot="slice_a", level="L3", role="builder", model="helium-medium", parent="c2a", status="completed"),
            _make_record("c3v", slot="ver_a", level="L3", role="verifier", model="helium-medium", parent="c2a", status="completed"),
        ]
        recs_dict = {r["conversation_id"]: r for r in recs_list}

        tree_from_list = rsi_metrics.render_ascii_tree(recs_list)
        tree_from_dict = rsi_metrics.render_ascii_tree(recs_dict)
        self.assertEqual(tree_from_list, tree_from_dict)

        # Strictly pure ASCII characters only.
        self.assertTrue(all(ord(ch) < 128 for ch in tree_from_list))

        lines = tree_from_list.splitlines()
        self.assertEqual(lines[0], "exec [L0/coordinator | neon-high | in_progress]")
        self.assertEqual(lines[1], "|-- dom_a [L1/coordinator | neon-medium | completed]")
        self.assertEqual(lines[2], "|   \\-- feat_a [L2/builder | helium-high | completed]")
        self.assertEqual(lines[3], "|       |-- slice_a [L3/builder | helium-medium | completed]")
        self.assertEqual(lines[4], "|       \\-- ver_a [L3/verifier | helium-medium | completed]")
        self.assertEqual(lines[5], "\\-- dom_b [L1/chief_of_staff | neon-low | completed]")

    def test_empty_input_returns_placeholder(self) -> None:
        self.assertEqual(rsi_metrics.render_ascii_tree({}), "(no conversations)")
        self.assertEqual(rsi_metrics.render_ascii_tree([]), "(no conversations)")

    def test_cycle_safety_pure_cycle_and_self_loop(self) -> None:
        # Pure 2-node cycle with no external root.
        pure_cycle = [
            _make_record("a", slot="node_a", level="L1", parent="b"),
            _make_record("b", slot="node_b", level="L2", parent="a"),
        ]
        out_cycle = rsi_metrics.render_ascii_tree(pure_cycle)
        self.assertIn("node_a", out_cycle)
        self.assertIn("node_b", out_cycle)
        self.assertIn("[CYCLE]", out_cycle)

        # Self-loop should be treated as a root without infinite recursion.
        self_loop = [_make_record("s", slot="self_node", level="L1", parent="s")]
        out_self = rsi_metrics.render_ascii_tree(self_loop)
        self.assertIn("self_node [L1/builder | gemini-helium-high | completed]", out_self)
        self.assertEqual(len(out_self.splitlines()), 1)

        # 2-node cycle attached under an external root.
        rooted_cycle = [
            _make_record("r", slot="root_node", level="L0", parent=""),
            _make_record("x", slot="cyc_x", level="L1", parent="r"),
            _make_record("y", slot="cyc_y", level="L2", parent="x"),
        ]
        # Introduce back-edge r -> y (purely cyclic subgraph inside rooted tree).
        rooted_cycle[0]["parent_conversation_id"] = "y"
        out_rooted = rsi_metrics.render_ascii_tree(rooted_cycle)
        self.assertIn("[CYCLE]", out_rooted)
        self.assertIn("root_node", out_rooted)
        self.assertIn("cyc_x", out_rooted)
        self.assertIn("cyc_y", out_rooted)


if __name__ == "__main__":
    unittest.main()
