"""Tests for Jev System-1 Proportional Astra Effort Router (#276)."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import invoke_astra_portable  # noqa: E402
import jev_gates  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _make_jev_transport(
    *,
    needs_astra: float = 0.20,
    has_secret: float = 0.05,
    slop_score: float = 0.0,
    matches_contract: float = 0.90,
):
    def _transport(req, timeout=5.0):
        return _FakeHTTPResponse(
            {
                "model": "jev-1.16.0",
                "answers": {
                    "has_secret_or_leak": {"type": "noul", "noul": has_secret},
                    "matches_issue_contract": {"type": "noul", "noul": matches_contract},
                    "slop_or_bloat_score": {"type": "score", "score": slop_score},
                    "needs_astra_sniper": {"type": "noul", "noul": needs_astra},
                },
                "usage": {"input_tokens": 100, "output_tokens": 20},
            }
        )

    return _transport


class TestJevProportionalEffortRouter(unittest.TestCase):
    def _route(self, **kwargs):
        with mock.patch.dict("os.environ", {"JEV_API_KEY": "test-placeholder-key"}, clear=False):
            return jev_gates.resolve_proportional_sniper_effort(**kwargs)

    def test_pass1_all_five_effort_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "routing_ledger.jsonl"

            # skip: mechanical-only + low risk
            r_skip = self._route(
                files=["docs/guide.md", "assets/diagram.svg", "README.md"],
                diff_text="+ updated doc\n",
                active_gear="cruise",
                transport=_make_jev_transport(needs_astra=0.10, has_secret=0.02),
                ledger_path=ledger,
            )
            self.assertEqual(r_skip["effort"], "skip")
            self.assertFalse(r_skip["should_invoke"])
            self.assertTrue(r_skip["mechanical_only"])
            self.assertFalse(r_skip["risk_hit"])

            # low: non-mechanical, non-core, small diff, low risk
            r_low = self._route(
                files=["src/helper.py"],
                diff_text="+ return 1\n",
                active_gear="cruise",
                transport=_make_jev_transport(needs_astra=0.20, has_secret=0.05),
                ledger_path=ledger,
            )
            self.assertEqual(r_low["effort"], "low")
            self.assertTrue(r_low["should_invoke"])

            # core code floor: scripts/** escalates to at least medium even with low needs_astra
            r_core_med = self._route(
                files=["scripts/helper.py"],
                diff_text="+ return 1\n",
                active_gear="cruise",
                transport=_make_jev_transport(needs_astra=0.20, has_secret=0.05),
                ledger_path=ledger,
            )
            self.assertEqual(r_core_med["effort"], "medium")
            self.assertTrue(r_core_med["should_invoke"])

            # medium: 0.50 <= needs_astra < 0.75
            r_med = self._route(
                files=["scripts/helper.py"],
                diff_text="+ return 1\n",
                active_gear="cruise",
                transport=_make_jev_transport(needs_astra=0.60, has_secret=0.05),
                ledger_path=ledger,
            )
            self.assertEqual(r_med["effort"], "medium")
            self.assertTrue(r_med["should_invoke"])

            # high: 0.75 <= needs_astra < 0.90
            r_high = self._route(
                files=["scripts/helper.py"],
                diff_text="+ return 1\n",
                active_gear="cruise",
                transport=_make_jev_transport(needs_astra=0.80, has_secret=0.05),
                ledger_path=ledger,
            )
            self.assertEqual(r_high["effort"], "high")
            self.assertTrue(r_high["should_invoke"])

            # xhigh: needs_astra >= 0.90 on high/overdrive gear
            r_xhigh = self._route(
                files=["scripts/helper.py"],
                diff_text="+ return 1\n",
                active_gear="high",
                transport=_make_jev_transport(needs_astra=0.95, has_secret=0.05),
                ledger_path=ledger,
            )
            self.assertEqual(r_xhigh["effort"], "xhigh")
            self.assertTrue(r_xhigh["should_invoke"])

            # xhigh via has_secret_or_leak >= 0.70 on overdrive
            r_secret = self._route(
                files=["scripts/helper.py"],
                diff_text="+ token = 'placeholder-value'\n",
                active_gear="overdrive",
                transport=_make_jev_transport(needs_astra=0.40, has_secret=0.85),
                ledger_path=ledger,
            )
            self.assertEqual(r_secret["effort"], "xhigh")
            self.assertTrue(r_secret["should_invoke"])

    def test_uncertainty_band_and_blast_radius(self) -> None:
        # Uncertainty band + slop_score >= 2.0 -> medium
        r_slop = self._route(
            files=["scripts/a.py"],
            diff_text="+ x = 1\n",
            active_gear="cruise",
            transport=_make_jev_transport(needs_astra=0.40, slop_score=2.5),
            ledger_path=None,
        )
        self.assertTrue(r_slop["uncertain_band"])
        self.assertEqual(r_slop["effort"], "medium")

        # Uncertainty band + file_count > 3 -> medium
        r_files = self._route(
            files=["a.py", "b.py", "c.py", "d.py"],
            diff_text="+ x = 1\n",
            active_gear="cruise",
            transport=_make_jev_transport(needs_astra=0.40, slop_score=0.5),
            ledger_path=None,
        )
        self.assertTrue(r_files["uncertain_band"])
        self.assertEqual(r_files["file_count"], 4)
        self.assertEqual(r_files["effort"], "medium")

        # Blast radius: diff_loc > 80 even with low needs_astra -> medium
        big_diff = "\n".join(["+++ b/scripts/a.py", "--- a/scripts/a.py"] + [f"+ line_{i}" for i in range(85)])
        r_big = self._route(
            files=["scripts/a.py"],
            diff_text=big_diff,
            active_gear="cruise",
            transport=_make_jev_transport(needs_astra=0.20, slop_score=0.0),
            ledger_path=None,
        )
        self.assertEqual(r_big["diff_loc"], 85)
        self.assertEqual(r_big["effort"], "medium")

    def test_glob_matching_risk_and_mechanical(self) -> None:
        self.assertTrue(jev_gates.match_glob("crates/foo/arbiter.rs", "crates/**/arbiter.rs"))
        self.assertTrue(jev_gates.match_glob("crates/arbiter.rs", "crates/**/arbiter.rs"))
        self.assertTrue(jev_gates.match_glob("scripts/secret_check.py", "*secret*"))
        self.assertTrue(jev_gates.match_glob("secret.txt", "*secret*"))
        self.assertTrue(jev_gates.match_glob("hooks/pre_commit.py", "hooks/**"))
        self.assertTrue(jev_gates.match_glob("scripts/org_bus_v2.py", "scripts/org_bus*.py"))
        self.assertTrue(jev_gates.match_glob("assets/logo.svg", "assets/*.svg"))
        self.assertFalse(jev_gates.match_glob("scripts/helper.py", "hooks/**"))

        # Risk glob overrides mechanical path
        r_risk = self._route(
            files=["docs/auth_notes.md"],
            diff_text="+ note\n",
            active_gear="cruise",
            transport=_make_jev_transport(needs_astra=0.10, has_secret=0.05),
            ledger_path=None,
        )
        self.assertTrue(r_risk["risk_hit"])
        self.assertFalse(r_risk["mechanical_only"])
        self.assertEqual(r_risk["effort"], "high")

    def test_gear_clamps(self) -> None:
        # eco clamps xhigh/high down to medium
        r_eco = self._route(
            files=["scripts/helper.py"],
            diff_text="+ x\n",
            active_gear="eco",
            transport=_make_jev_transport(needs_astra=0.95, has_secret=0.90),
            ledger_path=None,
        )
        self.assertEqual(r_eco["base_effort"], "xhigh")
        self.assertEqual(r_eco["effort"], "medium")
        self.assertTrue(r_eco["clamped_by_gear"])

        # cruise clamps xhigh (via secret) down to high
        r_cruise = self._route(
            files=["scripts/helper.py"],
            diff_text="+ x\n",
            active_gear="cruise",
            transport=_make_jev_transport(needs_astra=0.95, has_secret=0.90),
            ledger_path=None,
        )
        self.assertEqual(r_cruise["base_effort"], "xhigh")
        self.assertEqual(r_cruise["effort"], "high")
        self.assertTrue(r_cruise["clamped_by_gear"])

        # high allows xhigh
        r_high = self._route(
            files=["scripts/helper.py"],
            diff_text="+ x\n",
            active_gear="high",
            transport=_make_jev_transport(needs_astra=0.95, has_secret=0.05),
            ledger_path=None,
        )
        self.assertEqual(r_high["effort"], "xhigh")
        self.assertFalse(r_high["clamped_by_gear"])

        # overdrive allows xhigh
        r_od = self._route(
            files=["scripts/helper.py"],
            diff_text="+ x\n",
            active_gear="overdrive",
            transport=_make_jev_transport(needs_astra=0.95, has_secret=0.05),
            ledger_path=None,
        )
        self.assertEqual(r_od["effort"], "xhigh")
        self.assertFalse(r_od["clamped_by_gear"])

        # unknown gear defaults to high cap (cruise)
        r_unk = self._route(
            files=["scripts/helper.py"],
            diff_text="+ x\n",
            active_gear="mystery_gear",
            transport=_make_jev_transport(needs_astra=0.95, has_secret=0.90),
            ledger_path=None,
        )
        self.assertEqual(r_unk["effort"], "high")
        self.assertTrue(r_unk["clamped_by_gear"])

    def test_pass_decay_and_p0_rewrite(self) -> None:
        r_skip = self._route(
            files=["hooks/guard.py"],
            diff_text="+ fix\n",
            pass_index=2,
            deterministic_green=True,
            p0_rewrite=False,
            active_gear="overdrive",
            transport=_make_jev_transport(needs_astra=0.95, has_secret=0.90),
            ledger_path=None,
        )
        self.assertEqual(r_skip["effort"], "skip")
        self.assertFalse(r_skip["should_invoke"])
        self.assertEqual(r_skip["reason"], "pass_decay_deterministic_green")

        # p0_rewrite without high secret -> capped at low
        r_p0 = self._route(
            files=["hooks/guard.py"],
            diff_text="+ fix\n",
            pass_index=2,
            deterministic_green=True,
            p0_rewrite=True,
            active_gear="overdrive",
            transport=_make_jev_transport(needs_astra=0.95, has_secret=0.10),
            ledger_path=None,
        )
        self.assertEqual(r_p0["effort"], "low")
        self.assertTrue(r_p0["should_invoke"])
        self.assertEqual(r_p0["reason"], "pass_decay_p0_rewrite_cap")

        # p0_rewrite with high secret -> capped at medium
        r_p0_sec = self._route(
            files=["hooks/guard.py"],
            diff_text="+ fix\n",
            pass_index=2,
            deterministic_green=True,
            p0_rewrite=True,
            active_gear="overdrive",
            transport=_make_jev_transport(needs_astra=0.95, has_secret=0.80),
            ledger_path=None,
        )
        self.assertEqual(r_p0_sec["effort"], "medium")
        self.assertTrue(r_p0_sec["should_invoke"])
        self.assertEqual(r_p0_sec["reason"], "pass_decay_p0_rewrite_cap")

    def test_force_effort_override_and_validation(self) -> None:
        r_force = self._route(
            files=["docs/README.md"],
            diff_text="+ typo\n",
            pass_index=3,
            deterministic_green=True,
            active_gear="eco",
            force_effort="max",
            transport=_make_jev_transport(needs_astra=0.05, has_secret=0.01),
            ledger_path=None,
        )
        self.assertEqual(r_force["effort"], "max")
        self.assertEqual(r_force["base_effort"], "max")
        self.assertTrue(r_force["forced"])
        self.assertTrue(r_force["should_invoke"])
        self.assertFalse(r_force["clamped_by_gear"])
        self.assertEqual(r_force["reason"], "force_effort_override")

        with self.assertRaises(ValueError):
            self._route(files=["a.py"], force_effort="auto", ledger_path=None)

    def test_routing_ledger_receipt_and_oserror_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / ".ops" / "routing_ledger.jsonl"
            res = self._route(
                files=["scripts/helper.py"],
                diff_text="+ ok\n",
                active_gear="cruise",
                transport=_make_jev_transport(needs_astra=0.20, has_secret=0.05),
                ledger_path=ledger,
            )
            self.assertTrue(res["ledger_written"])
            lines = ledger.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            entry = json.loads(lines[0])
            self.assertEqual(entry["record_type"], "astra_effort_route")
            self.assertEqual(entry["effort"], "medium")
            self.assertEqual(entry["active_gear"], "cruise")

            # OSError must be a safe no-op returning ledger_written=False
            with mock.patch.object(Path, "open", side_effect=OSError("disk full")):
                res_err = self._route(
                    files=["scripts/helper.py"],
                    diff_text="+ ok\n",
                    active_gear="cruise",
                    transport=_make_jev_transport(needs_astra=0.20, has_secret=0.05),
                    ledger_path=ledger,
                )
            self.assertFalse(res_err["ledger_written"])

    def test_evaluate_pr_gate_regression_preserved(self) -> None:
        res = jev_gates.evaluate_pr_gate(
            files=["hooks/guard.py"],
            diff_text="+ api_key = '1234567890abcdef'\n",
            live=False,
        )
        self.assertEqual(res["gate"], "pr_gate")
        self.assertFalse(res["jev_invoked"])
        self.assertTrue(res["has_secret_or_leak"])
        self.assertTrue(res["needs_astra_sniper"])


class TestInvokeAstraPortableEffortRouting(unittest.TestCase):
    def test_build_codex_argv_rejects_auto_and_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for bad in ("auto", "skip"):
                with self.assertRaises(ValueError):
                    invoke_astra_portable.build_codex_argv(
                        codex_exe=Path("codex"),
                        mode="audit",
                        cwd=root,
                        model="gpt-6.3-astra",
                        effort=bad,
                        output_path=None,
                        images=[],
                        strict_config=True,
                        ephemeral=False,
                        review_base=None,
                        review_commit=None,
                        review_uncommitted=False,
                        review_title=None,
                        has_prompt=True,
                    )

    def test_cli_pass_decay_skip_never_spawns_codex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_md = root / "sniper.md"
            meta_json = root / "sniper.meta.json"
            buf = io.StringIO()
            with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("Popen must not be called")):
                with redirect_stdout(buf):
                    rc = invoke_astra_portable.main(
                        [
                            "--codex-exe",
                            str(root / "does_not_exist_codex.exe"),
                            "--cwd",
                            str(root),
                            "--effort",
                            "auto",
                            "--pass-index",
                            "2",
                            "--deterministic-green",
                            "--prompt",
                            "re-check",
                            "--output",
                            str(out_md),
                            "--meta-json",
                            str(meta_json),
                        ]
                    )
            self.assertEqual(rc, 0)
            meta = json.loads(meta_json.read_text(encoding="utf-8"))
            self.assertEqual(meta["effort"], "skip")
            self.assertTrue(meta["skipped"])
            self.assertEqual(meta["effort_reason"], "pass_decay_deterministic_green")
            self.assertEqual(meta["codex_exe"], "")
            self.assertEqual(meta["argv"], [])
            text = out_md.read_text(encoding="utf-8")
            self.assertIn("[SKIPPED BY JEV PROPORTIONAL EFFORT GATE]", text)

    def test_cli_auto_effort_mechanical_git_repo_skips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
            readme = repo / "README.md"
            readme.write_text("# Hello\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
            readme.write_text("# Hello World\n", encoding="utf-8")

            out_md = repo / "audit.md"
            meta_json = repo / "audit.meta.json"
            buf = io.StringIO()
            real_popen = subprocess.Popen
            spawned_cmds: list[list[str]] = []

            def _guard_popen(cmd, *args, **kwargs):
                cmd_list = [str(c) for c in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
                spawned_cmds.append(cmd_list)
                if cmd_list and "codex" in Path(cmd_list[0]).name.lower():
                    raise AssertionError(f"codex must not be spawned: {cmd_list}")
                return real_popen(cmd, *args, **kwargs)

            with mock.patch.object(subprocess, "Popen", side_effect=_guard_popen):
                with redirect_stdout(buf):
                    rc = invoke_astra_portable.main(
                        [
                            "--codex-exe",
                            str(repo / "no_codex.exe"),
                            "--cwd",
                            str(repo),
                            "--effort",
                            "auto",
                            "--prompt",
                            "audit diff",
                            "--output",
                            str(out_md),
                            "--meta-json",
                            str(meta_json),
                        ]
                    )
            self.assertEqual(rc, 0)
            self.assertTrue(all("codex" not in Path(c[0]).name.lower() for c in spawned_cmds if c))
            meta = json.loads(meta_json.read_text(encoding="utf-8"))
            self.assertEqual(meta["effort"], "skip")
            self.assertTrue(meta["skipped"])
            self.assertEqual(meta["effort_reason"], "mechanical_only_low_risk")
            self.assertTrue((repo / ".ops" / "routing_ledger.jsonl").exists())
            self.assertIn("[SKIPPED BY JEV PROPORTIONAL EFFORT GATE]", out_md.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
