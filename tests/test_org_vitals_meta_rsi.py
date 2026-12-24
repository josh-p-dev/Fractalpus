"""Unit and CLI tests for Meta-RSI org_vitals, session_start budget, and PCP L0 budget.

Uses unittest.TestCase so it runs cleanly under both `python -m unittest` and
`python -m pytest`. Isolates HOME / USERPROFILE / XDG_CONFIG_HOME in every test
so developer-machine configs never pollute assertions.
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"
ORG_VITALS_SCRIPT = SCRIPTS_DIR / "org_vitals.py"

for _p in (str(REPO_ROOT), str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pcp_engine  # noqa: E402
import session_start  # noqa: E402


def _make_isolated_env(home_dir: Path, *, strip_jev_key: bool = True) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(home_dir / ".config")
    if strip_jev_key:
        env.pop("JEV_API_KEY", None)
    return env


def _write_repo_config(repo_root: Path, cfg: dict) -> Path:
    cfg_path = repo_root / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return cfg_path


def _import_org_vitals():
    import org_vitals  # noqa: PLC0415

    return org_vitals


class TestOrgVitalsMetaRsi(unittest.TestCase):
    def _setup_sandbox(self) -> tuple[tempfile.TemporaryDirectory[str], Path, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home_dir = root / "home"
        repo_dir = root / "user_repo"
        home_dir.mkdir(parents=True, exist_ok=True)
        repo_dir.mkdir(parents=True, exist_ok=True)
        return tmp, home_dir, repo_dir

    def test_downstream_portability_clean_cruise_repo(self) -> None:
        """Mutant #1: clean synthetic user repo (cruise gear, no keys) is green."""
        _tmp, home_dir, repo_dir = self._setup_sandbox()
        _write_repo_config(repo_dir, {"gear_state": {"active_gear": "cruise"}})

        proc = subprocess.run(
            [
                sys.executable,
                str(ORG_VITALS_SCRIPT),
                "--repo-root",
                str(repo_dir),
                "--assert-live",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=_make_isolated_env(home_dir, strip_jev_key=True),
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        data = json.loads(proc.stdout)
        self.assertEqual(data.get("status"), "ok")
        self.assertEqual(data.get("alarms"), [])

    def test_config_key_alias_vs_typo_alarm(self) -> None:
        """Mutant #2: post_tool_use_filter emits zero typo alarm; post_tool_flter alarms."""
        _tmp, home_dir, repo_dir = self._setup_sandbox()
        org_vitals = _import_org_vitals()

        # Alias key accepted with ZERO CONFIG_KEY_TYPO alarm.
        _write_repo_config(
            repo_dir,
            {
                "gear_state": {"active_gear": "cruise"},
                "jev": {
                    "enabled": True,
                    "live_hooks": {"post_tool_use_filter": True},
                },
            },
        )
        with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
            rep_alias = org_vitals.run_vitals(repo_root=repo_dir, fast_local_only=True)
        alias_typo_alarms = [
            a for a in rep_alias.get("alarms", []) if a.get("code") == "CONFIG_KEY_TYPO"
        ]
        self.assertEqual(alias_typo_alarms, [])

        # Unknown typo key emits loud CONFIG_KEY_TYPO alarm and --assert-live exits 1.
        _write_repo_config(
            repo_dir,
            {
                "gear_state": {"active_gear": "cruise"},
                "jev": {
                    "enabled": True,
                    "live_hooks": {"post_tool_flter": True},
                },
            },
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(ORG_VITALS_SCRIPT),
                "--repo-root",
                str(repo_dir),
                "--assert-live",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=_make_isolated_env(home_dir),
        )
        self.assertEqual(proc.returncode, 1, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
        data = json.loads(proc.stdout)
        self.assertEqual(data.get("status"), "alarm")
        typo_codes = [a.get("code") for a in data.get("alarms", [])]
        self.assertIn("CONFIG_KEY_TYPO", typo_codes)

    def test_gear_gated_dormancy(self) -> None:
        """Mutant #3: eco/cruise quiet; high/overdrive/full-effort with 0 traffic alarm."""
        _tmp, home_dir, repo_dir = self._setup_sandbox()
        org_vitals = _import_org_vitals()

        for quiet_gear in ("eco", "cruise"):
            _write_repo_config(repo_dir, {"gear_state": {"active_gear": quiet_gear}})
            with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
                rep = org_vitals.run_vitals(repo_root=repo_dir, fast_local_only=True)
            self.assertEqual(rep.get("status"), "ok", msg=f"gear={quiet_gear} rep={rep}")
            self.assertEqual(rep.get("alarms"), [], msg=f"gear={quiet_gear} rep={rep}")

        for loud_gear in ("high", "overdrive", "full-effort"):
            _write_repo_config(repo_dir, {"gear_state": {"active_gear": loud_gear}})
            with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
                rep = org_vitals.run_vitals(repo_root=repo_dir, fast_local_only=True)
            self.assertEqual(rep.get("status"), "alarm", msg=f"gear={loud_gear} rep={rep}")
            codes = [a.get("code") for a in rep.get("alarms", [])]
            self.assertIn("SUBSYSTEM_DORMANT", codes, msg=f"gear={loud_gear} rep={rep}")

        proc = subprocess.run(
            [
                sys.executable,
                str(ORG_VITALS_SCRIPT),
                "--repo-root",
                str(repo_dir),
                "--assert-live",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=_make_isolated_env(home_dir),
        )
        self.assertEqual(proc.returncode, 1)

    def test_session_start_fast_local_only_budget_and_banner(self) -> None:
        """Mutant #4: fast_local_only <300ms, 0 subprocess/network, banner only on alarm."""
        import urllib.request

        _tmp, home_dir, repo_dir = self._setup_sandbox()
        org_vitals = _import_org_vitals()

        _write_repo_config(repo_dir, {"gear_state": {"active_gear": "cruise"}})

        def _forbid(*_args, **_kwargs):
            raise AssertionError("subprocess/network forbidden in fast_local_only=True")

        with (
            mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True),
            mock.patch.object(subprocess, "run", side_effect=_forbid),
            mock.patch.object(subprocess, "Popen", side_effect=_forbid),
            mock.patch.object(urllib.request, "urlopen", side_effect=_forbid),
        ):
            t0 = time.perf_counter()
            rep_ok = org_vitals.run_vitals(repo_root=repo_dir, fast_local_only=True)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 300.0, msg=f"elapsed_ms={elapsed_ms:.2f}")
            self.assertEqual(rep_ok.get("status"), "ok")
            self.assertEqual(org_vitals.format_vitals_banner(rep_ok), "")

            payload_ok = {"workspacePaths": [str(repo_dir)], "cwd": str(repo_dir)}
            inj_ok = session_start.build_session_injection(payload_ok)
            self.assertNotIn("[META-RSI VITALS]", json.dumps(inj_ok))

            # Now inject an alarm config and confirm banner appears.
            _write_repo_config(
                repo_dir,
                {
                    "gear_state": {"active_gear": "high"},
                    "jev": {"live_hooks": {"post_tool_flter": True}},
                },
            )
            inj_alarm = session_start.build_session_injection(payload_ok)
            self.assertIn("[META-RSI VITALS]", json.dumps(inj_alarm))

            # session_start.main() stays fail-open (returns None or 0, i.e., exit 0).
            with mock.patch.object(sys, "stdin", io.StringIO("{not-json")), mock.patch.object(
                sys, "stdout", io.StringIO()
            ):
                rc = session_start.main()
            self.assertIn(rc, (None, 0))

    def test_pcp_l0_all_roles_under_budget(self) -> None:
        """Mutant #7: rendered L0 x all 9 roles <= 8192 chars and truncated == False."""
        self.assertEqual(len(pcp_engine.VALID_ROLES), 9)
        for role in pcp_engine.VALID_ROLES:
            with self.subTest(role=role):
                rendered = pcp_engine.render_pcp(
                    card={
                        "level": "L0",
                        "role": role,
                        "slot": f"test_{role}",
                    },
                    plugin_root=REPO_ROOT,
                    workspace_root=None,
                )
                self.assertLessEqual(rendered["chars"], 8192, msg=f"role={role} chars={rendered['chars']}")
                self.assertFalse(rendered["truncated"], msg=f"role={role} was truncated")

    def test_p0b_observer_mid_shift_silence_and_expiry(self) -> None:
        """P0-B: mid-shift hook silence -> degraded; stale observer -> telemetry_unknown."""
        _tmp, _home_dir, repo_dir = self._setup_sandbox()
        org_vitals = _import_org_vitals()
        ops_dir = repo_dir / ".ops"
        t0 = 1_700_000_000.0

        exp = org_vitals.record_eligible_event(
            "evt-silence-1",
            revision=1,
            deadline_s=30.0,
            ops_dir=ops_dir,
            source="organic",
            now_ts=t0,
        )
        self.assertEqual(exp["event_id"], "evt-silence-1")
        self.assertEqual(exp["source"], "organic")

        # Past event deadline (t0 + 40 > t0 + 30), but observer heartbeat is fresh -> degraded.
        rec_degraded = org_vitals.reconcile_observer_events(
            ops_dir=ops_dir,
            now_ts=t0 + 40.0,
            observer_heartbeat_ts=t0 + 35.0,
            max_observer_staleness_s=300.0,
        )
        self.assertEqual(rec_degraded["health_state"], "degraded")
        self.assertEqual(rec_degraded["missed_count"], 1)
        self.assertEqual(rec_degraded["causal_chain"]["eligible"], 1)
        self.assertEqual(rec_degraded["causal_chain"]["independently_witnessed_effect"], 0)

        # Observer heartbeat stale (> max_observer_staleness_s) -> telemetry_unknown.
        rec_stale = org_vitals.reconcile_observer_events(
            ops_dir=ops_dir,
            now_ts=t0 + 1000.0,
            observer_heartbeat_ts=t0,
            max_observer_staleness_s=300.0,
        )
        self.assertEqual(rec_stale["health_state"], "telemetry_unknown")
        self.assertTrue(rec_stale["observer_stale"])

    def test_p0b_all_five_health_states_and_traffic_separation(self) -> None:
        """P0-B: verifies disabled, no_opportunity, telemetry_unknown, degraded, healthy + traffic buckets."""
        _tmp, home_dir, repo_dir = self._setup_sandbox()
        org_vitals = _import_org_vitals()
        self.assertEqual(
            org_vitals.HEALTH_STATES,
            frozenset({"disabled", "no_opportunity", "telemetry_unknown", "degraded", "healthy"}),
        )

        # 1. disabled (jev.enabled == False in cruise gear)
        _write_repo_config(
            repo_dir,
            {"gear_state": {"active_gear": "cruise"}, "jev": {"enabled": False}},
        )
        with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
            rep_disabled = org_vitals.run_vitals(repo_root=repo_dir, fast_local_only=True)
        self.assertEqual(rep_disabled["health_state"], "disabled")

        # 2. no_opportunity (no expected observer events, cruise gear)
        _write_repo_config(repo_dir, {"gear_state": {"active_gear": "cruise"}})
        with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
            rep_no_opp = org_vitals.run_vitals(repo_root=repo_dir, fast_local_only=True)
        self.assertEqual(rep_no_opp["health_state"], "no_opportunity")

        # 3. healthy + separated traffic counts (synthetic_canary, cache_hit, organic)
        ops_dir = repo_dir / ".ops"
        now = time.time()
        e_org = org_vitals.record_eligible_event(
            "e-org", revision=1, deadline_s=60.0, ops_dir=ops_dir, source="organic", now_ts=now
        )
        e_can = org_vitals.record_eligible_event(
            "e-can", revision=1, deadline_s=60.0, ops_dir=ops_dir, source="synthetic_canary", now_ts=now
        )
        e_hit = org_vitals.record_eligible_event(
            "e-hit", revision=1, deadline_s=60.0, ops_dir=ops_dir, source="cache_hit", now_ts=now
        )
        witnessed = [
            {"event_id": "e-org", "revision": 1, "deadline": e_org["deadline"], "stage": "independently_witnessed_effect"},
            {"event_id": "e-can", "revision": 1, "deadline": e_can["deadline"], "stage": "independently_witnessed_effect"},
            {"event_id": "e-hit", "revision": 1, "deadline": e_hit["deadline"], "stage": "independently_witnessed_effect"},
        ]
        (ops_dir / "observer_witnessed.jsonl").write_text(
            "\n".join(json.dumps(w) for w in witnessed) + "\n",
            encoding="utf-8",
        )
        rec_healthy = org_vitals.reconcile_observer_events(
            ops_dir=ops_dir,
            now_ts=now + 5.0,
            observer_heartbeat_ts=now + 4.0,
        )
        self.assertEqual(rec_healthy["health_state"], "healthy")
        self.assertEqual(rec_healthy["traffic_counts"]["organic"], 1)
        self.assertEqual(rec_healthy["traffic_counts"]["synthetic_canary"], 1)
        self.assertEqual(rec_healthy["traffic_counts"]["cache_hit"], 1)
        self.assertEqual(rec_healthy["causal_chain"]["eligible"], 3)
        self.assertEqual(rec_healthy["causal_chain"]["independently_witnessed_effect"], 3)

        # 4. degraded (missed deadline, fresh observer)
        org_vitals.record_eligible_event(
            "e-miss", revision=1, deadline_s=1.0, ops_dir=ops_dir, source="organic", now_ts=now - 20.0
        )
        rec_deg = org_vitals.reconcile_observer_events(
            ops_dir=ops_dir,
            now_ts=now + 5.0,
            observer_heartbeat_ts=now + 4.0,
        )
        self.assertEqual(rec_deg["health_state"], "degraded")

        # 5. telemetry_unknown (stale observer heartbeat)
        rec_unk = org_vitals.reconcile_observer_events(
            ops_dir=ops_dir,
            now_ts=now + 5000.0,
            observer_heartbeat_ts=now,
            max_observer_staleness_s=300.0,
        )
        self.assertEqual(rec_unk["health_state"], "telemetry_unknown")

    def test_p0b_dedup_done_audit_receipts_and_post_tool_use_dedup(self) -> None:
        """P0-B: dedup by (logical_completion, scope, rubric) in org_vitals and post_tool_use."""
        import post_tool_use  # noqa: PLC0415
        import types

        _tmp, home_dir, repo_dir = self._setup_sandbox()
        org_vitals = _import_org_vitals()

        records = [
            {"logical_completion": "issue-269", "scope": "L3", "rubric": "v1", "id": 1},
            {"logical_completion": "issue-269", "scope": "L3", "rubric": "v1", "id": 2},
            {"logical_completion": "issue-269", "scope": "L3", "rubric": "v2", "id": 3},
            {"logical_completion": "issue-270", "scope": "L3", "rubric": "v1", "id": 4},
        ]
        deduped = org_vitals.dedup_done_audit_receipts(records)
        self.assertEqual([r["id"] for r in deduped], [1, 3, 4])

        # Verify post_tool_use.py persists dedup key and skips second audit call.
        _write_repo_config(
            repo_dir,
            {"jev": {"enabled": True, "live_hooks": {"done_audit": True}}},
        )
        done = repo_dir / "DONE.json"
        done.write_text(
            json.dumps({
                "logical_completion": "issue-269",
                "scope": "L3",
                "rubric": "v1",
                "slot": "l3_dedup_check",
                "conversation_id": "c-1",
                "parent_conversation_id": "p-1",
            }),
            encoding="utf-8",
        )
        audit_calls: list[dict] = []
        fake_gates = types.ModuleType("jev_gates")
        fake_gates.audit_done_receipt = lambda d, *, live=False: (audit_calls.append(dict(d)) or {"status": "pass"})  # type: ignore[attr-defined]
        notify_msgs: list[str] = []

        with (
            mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True),
            mock.patch.dict(sys.modules, {"jev_gates": fake_gates}),
        ):
            ok1 = post_tool_use.handle_post_tool_use(
                {"tool_name": "write_file", "tool_input": {"Path": str(done)}},
                notify_fn=lambda _cid, msg: notify_msgs.append(msg),
            )
            ok2 = post_tool_use.handle_post_tool_use(
                {"tool_name": "write_file", "tool_input": {"Path": str(done)}},
                notify_fn=lambda _cid, msg: notify_msgs.append(msg),
            )
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertEqual(len(audit_calls), 1)
        dedup_path = repo_dir / ".ops" / "done_audit_dedup.jsonl"
        self.assertTrue(dedup_path.is_file(), msg="expected done_audit_dedup.jsonl to be written")
        dedup_rows = [json.loads(line) for line in dedup_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(dedup_rows), 1)
        self.assertEqual(dedup_rows[0].get("status"), "pass")
        wit_path = repo_dir / ".ops" / "observer_witnessed.jsonl"
        self.assertTrue(wit_path.is_file(), msg="expected observer_witnessed.jsonl to be written")
        wit_rows = [json.loads(line) for line in wit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(wit_rows), 1)
        self.assertEqual(wit_rows[0].get("stage"), "witnessed_effect")
        self.assertTrue(wit_rows[0].get("effect_witnessed"))

    def test_p0b_human_intervention_ledger_complete(self) -> None:
        """P0-B / #33: all 4 HUMAN_INTERVENTION_LEDGER entries reference real files and tests."""
        org_vitals = _import_org_vitals()
        ledger = org_vitals.HUMAN_INTERVENTION_LEDGER
        self.assertEqual(len(ledger), 5)
        required = {"id", "human_evidence", "org_observable_source", "detector_test"}
        for entry in ledger:
            self.assertTrue(required.issubset(entry.keys()), msg=f"entry={entry}")
            for key in required:
                self.assertTrue(str(entry[key]).strip(), msg=f"empty {key} in {entry}")
            detector = entry["detector_test"]
            self.assertIn("::", detector, msg=f"missing '::' in {detector}")
            rel_path, func_name = detector.split("::", 1)
            test_file = REPO_ROOT / rel_path
            self.assertTrue(test_file.is_file(), msg=f"missing detector file: {test_file}")
            text = test_file.read_text(encoding="utf-8")
            self.assertIsNotNone(
                re.search(rf"def\s+{re.escape(func_name)}\b", text),
                msg=f"missing detector function {func_name} in {rel_path}",
            )

    def test_issue_13_strict_receipt_counting_rejects_noise_and_skips(self) -> None:
        """#13: manual gear_shift, raw spool files, skipped/dry-run Astra do NOT clear dormancy."""
        _tmp, home_dir, repo_dir = self._setup_sandbox()
        org_vitals = _import_org_vitals()
        ops_dir = repo_dir / ".ops"
        now = time.time()

        _write_repo_config(
            repo_dir,
            {
                "gear_state": {"active_gear": "high"},
                "jev": {"enabled": True, "live_hooks": {"tool_output_filter": True}},
            },
        )
        # Non-live noise that previously fooled _count_jev_live_receipts.
        (ops_dir / "routing_ledger.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"event": "gear_shift", "to": "high", "ts": now}),
                    json.dumps({"event": "config_change", "source": "manual", "ts": now}),
                    json.dumps({"event": "spool_filter_prediction", "source": "offline_deterministic", "ts": now}),
                    json.dumps({"event": "spool_filter_prediction", "source": "jev", "dry_run": True, "ts": now}),
                    json.dumps({"event": "spool_filter_prediction", "source": "jev", "ts": now - 100000.0}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        spool_dir = ops_dir / "tool_spools"
        spool_dir.mkdir(parents=True, exist_ok=True)
        (spool_dir / "raw_output.txt").write_text("not a live jev receipt\n", encoding="utf-8")

        # Non-executed Astra receipts that previously fooled _count_astra_receipts.
        (ops_dir / "astra_audit.json").write_text(
            json.dumps({"verdict": "skipped", "passes_used": 0, "ts": now}),
            encoding="utf-8",
        )
        (ops_dir / "astra_audit_dry.json").write_text(
            json.dumps({"status": "ok", "dry_run": True, "passes_used": 1, "ts": now}),
            encoding="utf-8",
        )
        (ops_dir / "merge_train.json").write_text(
            json.dumps({"astra_audit_result": {"verdict": "skipped", "passes_used": 0, "ts": now}}),
            encoding="utf-8",
        )

        with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
            rep_bad = org_vitals.run_vitals(repo_root=repo_dir, fast_local_only=True)
        self.assertEqual(rep_bad["status"], "alarm")
        self.assertEqual(rep_bad["health_state"], "degraded")
        self.assertEqual(rep_bad["checks"]["jev_live"]["receipt_count"], 0)
        self.assertEqual(rep_bad["checks"]["astra_coverage"]["status"], "disabled")
        self.assertIs(rep_bad["checks"]["astra_coverage"]["required"], False)
        self.assertIs(rep_bad["checks"]["astra_coverage"]["retired"], True)
        codes = [a["code"] for a in rep_bad["alarms"]]
        self.assertEqual(codes.count("SUBSYSTEM_DORMANT"), 1)
        self.assertNotIn("ASTRA_COVERAGE_ADVISORY", codes)

        # Positive case: real live Jev row -> healthy, 0 alarms (v3.0.0 disabled astra_coverage tombstone in run_vitals).
        (ops_dir / "routing_ledger.jsonl").write_text(
            json.dumps({"event": "spool_filter_prediction", "source": "jev", "status": "ok", "ts": now}) + "\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
            rep_good = org_vitals.run_vitals(repo_root=repo_dir, fast_local_only=True)
        self.assertEqual(rep_good["status"], "ok")
        self.assertEqual(rep_good["health_state"], "healthy")
        self.assertEqual(rep_good["alarms"], [])
        self.assertEqual(rep_good["checks"]["jev_live"]["receipt_count"], 1)
        self.assertEqual(rep_good["checks"]["astra_coverage"]["status"], "disabled")
        self.assertIs(rep_good["checks"]["astra_coverage"]["required"], False)
        self.assertIs(rep_good["checks"]["astra_coverage"]["retired"], True)

    def test_issue_26_done_audit_dedup_watch_key_and_overlay_precedence(self) -> None:
        """#26: done_audit_dedup status filtering, 'watch' key accepted, env/local precedence."""
        _tmp, home_dir, repo_dir = self._setup_sandbox()
        org_vitals = _import_org_vitals()
        ops_dir = repo_dir / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()

        # Only pass/ok/completed/success count in done_audit_dedup.jsonl.
        (ops_dir / "done_audit_dedup.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"status": "unavailable", "ts": now}),
                    json.dumps({"status": "dedup_skipped", "ts": now}),
                    json.dumps({"status": "error", "ts": now}),
                    json.dumps({"status": "pass", "ts": now - 100000.0}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertEqual(org_vitals._count_jev_live_receipts(ops_dir, now_ts=now), 0)

        (ops_dir / "done_audit_dedup.jsonl").write_text(
            json.dumps({"status": "pass", "ts": now}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(org_vitals._count_jev_live_receipts(ops_dir, now_ts=now), 1)

        # 'watch' key under jev.live_hooks emits zero CONFIG_KEY_TYPO alarm.
        _write_repo_config(
            repo_dir,
            {
                "gear_state": {"active_gear": "cruise"},
                "jev": {"enabled": True, "live_hooks": {"watch": True}},
            },
        )
        with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
            rep_watch = org_vitals.run_vitals(repo_root=repo_dir, fast_local_only=True)
        typo_alarms = [a for a in rep_watch["alarms"] if a["code"] == "CONFIG_KEY_TYPO"]
        self.assertEqual(typo_alarms, [])

        # _config_candidate_paths honors FRACTALPUS_USER_CONFIG, .ops/fractalpus.local.json, FRACTALPUS_CONFIG.
        user_cfg = home_dir / "custom_user.json"
        local_cfg = ops_dir / "fractalpus.local.json"
        env_cfg = home_dir / "override.json"
        user_cfg.write_text(json.dumps({"gear_state": {"active_gear": "eco"}}), encoding="utf-8")
        local_cfg.write_text(json.dumps({"gear_state": {"active_gear": "cruise"}}), encoding="utf-8")
        env_cfg.write_text(json.dumps({"gear_state": {"active_gear": "high"}}), encoding="utf-8")

        env = _make_isolated_env(home_dir)
        env["FRACTALPUS_USER_CONFIG"] = str(user_cfg)
        env["FRACTALPUS_CONFIG"] = str(env_cfg)
        with mock.patch.dict(os.environ, env, clear=True):
            paths = org_vitals._config_candidate_paths(repo_root=repo_dir)
            overlay = org_vitals.load_raw_jev_overlay(repo_root=repo_dir)
        self.assertEqual(paths[0], user_cfg)
        self.assertIn(local_cfg, paths)
        self.assertEqual(paths[-1], env_cfg)
        self.assertEqual(overlay["gear_state"]["active_gear"], "high")

    def test_issue_14_15_observer_strict_terminal_witness(self) -> None:
        """#14/#15: attempt/failure/effect_witnessed=False never clear obligations or shadow terminal."""
        _tmp, _home_dir, repo_dir = self._setup_sandbox()
        org_vitals = _import_org_vitals()
        ops_dir = repo_dir / ".ops"
        t0 = 1_700_000_000.0

        exp = org_vitals.record_eligible_event(
            "evt-strict-1",
            revision=1,
            deadline_s=30.0,
            ops_dir=ops_dir,
            source="organic",
            now_ts=t0,
        )
        org_vitals.record_witnessed_event(
            "evt-strict-1",
            revision=1,
            stage="attempt",
            deadline=exp["deadline"],
            ops_dir=ops_dir,
            now_ts=t0 + 2.0,
        )
        org_vitals.record_witnessed_event(
            "evt-strict-1",
            revision=1,
            stage="failure",
            deadline=exp["deadline"],
            ops_dir=ops_dir,
            now_ts=t0 + 3.0,
        )
        org_vitals.record_witnessed_event(
            "evt-strict-1",
            revision=1,
            stage="independently_witnessed_effect",
            effect_witnessed=False,
            deadline=exp["deadline"],
            ops_dir=ops_dir,
            now_ts=t0 + 4.0,
        )

        # Before deadline: pending (NOT healthy, NOT witnessed).
        rec_pending = org_vitals.reconcile_observer_events(
            ops_dir=ops_dir,
            now_ts=t0 + 10.0,
            observer_heartbeat_ts=t0 + 9.0,
        )
        self.assertEqual(rec_pending["health_state"], "no_opportunity")
        self.assertEqual(rec_pending["witnessed_count"], 0)
        self.assertEqual(rec_pending["pending_count"], 1)
        self.assertEqual(rec_pending["missed_count"], 0)
        self.assertEqual(rec_pending["causal_chain"]["attempt_or_valid_cache_hit"], 1)
        self.assertEqual(rec_pending["causal_chain"]["valid_response"], 0)
        self.assertEqual(rec_pending["causal_chain"]["consumer_decision"], 0)
        self.assertEqual(rec_pending["causal_chain"]["independently_witnessed_effect"], 0)

        # Past deadline: degraded & in missed_events.
        rec_missed = org_vitals.reconcile_observer_events(
            ops_dir=ops_dir,
            now_ts=t0 + 40.0,
            observer_heartbeat_ts=t0 + 39.0,
        )
        self.assertEqual(rec_missed["health_state"], "degraded")
        self.assertEqual(rec_missed["missed_count"], 1)
        self.assertEqual(rec_missed["witnessed_count"], 0)

        # Terminal witness clears obligation even if a later non-terminal row follows.
        org_vitals.record_witnessed_event(
            "evt-strict-1",
            revision=1,
            stage="independently_witnessed_effect",
            deadline=exp["deadline"],
            ops_dir=ops_dir,
            now_ts=t0 + 15.0,
        )
        org_vitals.record_witnessed_event(
            "evt-strict-1",
            revision=1,
            stage="attempt",
            deadline=exp["deadline"],
            ops_dir=ops_dir,
            now_ts=t0 + 20.0,
        )
        rec_cleared = org_vitals.reconcile_observer_events(
            ops_dir=ops_dir,
            now_ts=t0 + 40.0,
            observer_heartbeat_ts=t0 + 39.0,
        )
        self.assertEqual(rec_cleared["health_state"], "healthy")
        self.assertEqual(rec_cleared["witnessed_count"], 1)
        self.assertEqual(rec_cleared["missed_count"], 0)
        self.assertEqual(rec_cleared["causal_chain"]["independently_witnessed_effect"], 1)

    def test_p0b_advisory_separation_assert_live_vs_strict_advisory(self) -> None:
        """P0-B: backlog_queue advisory alarm does NOT fail --assert-live unless --strict-advisory."""
        _tmp, home_dir, repo_dir = self._setup_sandbox()
        _write_repo_config(
            repo_dir,
            {
                "gear_state": {"active_gear": "cruise"},
                "github": {"repo": "example/demo"},
            },
        )
        ops_dir = repo_dir / ".ops"
        (ops_dir / "board_cache.json").write_text(
            json.dumps({"ready_count": 0, "min_ready": 3}),
            encoding="utf-8",
        )

        # --assert-live alone exits 0 because BACKLOG_STARVED is severity="advisory".
        proc_norm = subprocess.run(
            [
                sys.executable,
                str(ORG_VITALS_SCRIPT),
                "--repo-root",
                str(repo_dir),
                "--assert-live",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=_make_isolated_env(home_dir),
        )
        self.assertEqual(proc_norm.returncode, 0, msg=f"stdout={proc_norm.stdout}\nstderr={proc_norm.stderr}")
        data = json.loads(proc_norm.stdout)
        backlog_alarms = [a for a in data.get("alarms", []) if a.get("code") == "BACKLOG_STARVED"]
        self.assertEqual(len(backlog_alarms), 1)
        self.assertEqual(backlog_alarms[0].get("severity"), "advisory")

        # --assert-live --strict-advisory exits 1 on advisory alarms.
        proc_strict = subprocess.run(
            [
                sys.executable,
                str(ORG_VITALS_SCRIPT),
                "--repo-root",
                str(repo_dir),
                "--assert-live",
                "--strict-advisory",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=_make_isolated_env(home_dir),
        )
        self.assertEqual(proc_strict.returncode, 1, msg=f"stdout={proc_strict.stdout}\nstderr={proc_strict.stderr}")

    def test_issue_451_retired_nodes_suppressed_active_chain_still_alarms(self) -> None:
        """#451: retired/archived/inactive nodes do not trigger HOLLOW_TELEPHONE_CHAIN; active chains do."""
        _tmp, _home_dir, repo_dir = self._setup_sandbox()
        org_vitals = _import_org_vitals()

        # Unit check for _is_retired_record helper.
        self.assertTrue(org_vitals._is_retired_record({"retired": True}))
        self.assertTrue(org_vitals._is_retired_record({"archived": True}))
        self.assertTrue(org_vitals._is_retired_record({"active": False}))
        self.assertTrue(org_vitals._is_retired_record({"status": "retired"}))
        self.assertTrue(org_vitals._is_retired_record({"status": "RETIRED"}))
        self.assertFalse(org_vitals._is_retired_record({"status": "completed"}))
        self.assertFalse(org_vitals._is_retired_record({"status": "launched", "active": True}))

        # 1. Retired Wave 11 chain (including a paired DONE.json scanned alongside retired pcp_card.json).
        retired_shifts = repo_dir / ".ops" / "retired_shifts"
        for rel, payload in (
            (
                "l1_old/DONE.json",
                {
                    "slot": "l1_old",
                    "level": "L1",
                    "conversation_id": "3132bf2f",
                    "status": "completed",
                },
            ),
            (
                "l1_old/pcp_card.json",
                {
                    "slot": "l1_old",
                    "level": "L1",
                    "conversation_id": "3132bf2f",
                    "status": "retired",
                    "retired": True,
                    "active": False,
                    "archived": True,
                },
            ),
            (
                "l2_old/pcp_card.json",
                {
                    "slot": "l2_old",
                    "level": "L2",
                    "conversation_id": "02ef0a60",
                    "parent_conversation_id": "3132bf2f",
                    "archived": True,
                },
            ),
            (
                "l3_old/pcp_card.json",
                {
                    "slot": "l3_old",
                    "level": "L3",
                    "conversation_id": "0ca5dc15",
                    "parent_conversation_id": "02ef0a60",
                    "active": False,
                },
            ),
        ):
            p = retired_shifts / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(payload), encoding="utf-8")

        res_retired, alarms_retired = org_vitals._check_topology_parallelism(
            repo_root=repo_dir,
            shifts_dir=retired_shifts,
        )
        self.assertEqual(res_retired["alarm_counts"]["HOLLOW_TELEPHONE_CHAIN"], 0)
        self.assertNotIn("HOLLOW_TELEPHONE_CHAIN", [a["code"] for a in alarms_retired])

        # 2. Active unretired 1x1x1 chain MUST still fire HOLLOW_TELEPHONE_CHAIN.
        active_shifts = repo_dir / ".ops" / "active_shifts"
        for rel, payload in (
            (
                "l1_live/pcp_card.json",
                {
                    "slot": "l1_live",
                    "level": "L1",
                    "conversation_id": "live-l1",
                    "status": "launched",
                },
            ),
            (
                "l2_live/pcp_card.json",
                {
                    "slot": "l2_live",
                    "level": "L2",
                    "conversation_id": "live-l2",
                    "parent_conversation_id": "live-l1",
                    "status": "completed",
                },
            ),
            (
                "l3_live/pcp_card.json",
                {
                    "slot": "l3_live",
                    "level": "L3",
                    "conversation_id": "live-l3",
                    "parent_conversation_id": "live-l2",
                    "status": "completed",
                },
            ),
        ):
            p = active_shifts / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(payload), encoding="utf-8")

        res_active, alarms_active = org_vitals._check_topology_parallelism(
            repo_root=repo_dir,
            shifts_dir=active_shifts,
        )
        self.assertEqual(res_active["alarm_counts"]["HOLLOW_TELEPHONE_CHAIN"], 1)
        self.assertIn("HOLLOW_TELEPHONE_CHAIN", [a["code"] for a in alarms_active])

    def test_issue_451_astra_newest_first_over_200_dirs_and_zero_receipt_alarm(self) -> None:
        """#451: discovers newest-first PortableAstraReceipt past 200 older dirs; preserves 0-receipt alarm."""
        _tmp, home_dir, repo_dir = self._setup_sandbox()
        org_vitals = _import_org_vitals()
        ops_dir = repo_dir / ".ops"
        runtime_dir = Path(_tmp.name) / "repo-ops"
        runs_dir = runtime_dir / "runs"
        worktrees_dir = runtime_dir / "worktrees"
        runs_dir.mkdir(parents=True, exist_ok=True)
        worktrees_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()

        # _resolve_extra_astra_dirs prioritizes runs/ ahead of runtime root (avoids worktrees/ starvation).
        extras = org_vitals._resolve_extra_astra_dirs({"paths": {"ops_runtime_dir": str(runtime_dir)}})
        self.assertEqual(extras[0], runs_dir)

        # Create 220 older run directories (exceeding _ASTRA_SCAN_MAX_DIRS = 200).
        for idx in range(220):
            (runs_dir / f"20250101T000000Z_old_{idx:03d}").mkdir()

        # Create newest directory with genuine PortableAstraReceipt + invalid/noise files.
        newest = runs_dir / "20261220T100900Z_newest_run"
        newest.mkdir()
        valid_receipt = newest / "astra_pass1_audit.meta.json"
        valid_receipt.write_text(
            json.dumps(
                {
                    "mode": "audit",
                    "model": "gpt-6.3-astra",
                    "effort": "low",
                    "exit_code": 0,
                    "output_bytes": 1234,
                    "output_sha256": "abc123",
                    "error": None,
                    "skipped": False,
                }
            ),
            encoding="utf-8",
        )
        os.utime(valid_receipt, (now, now))

        # Stale PortableAstraReceipt (older than max_age_s) must NOT count.
        stale_receipt = newest / "astra_stale.meta.json"
        stale_receipt.write_text(
            json.dumps(
                {
                    "mode": "audit",
                    "model": "gpt-6.3-astra",
                    "exit_code": 0,
                    "output_bytes": 512,
                    "output_sha256": "oldhash",
                    "error": None,
                    "skipped": False,
                }
            ),
            encoding="utf-8",
        )
        os.utime(stale_receipt, (now - 100000.0, now - 100000.0))

        # Skipped, failed, empty, and unrelated astra-named JSON must NOT count.
        (newest / "astra_skipped.meta.json").write_text(
            json.dumps(
                {
                    "mode": "audit",
                    "model": "gpt-6.3-astra",
                    "exit_code": 0,
                    "output_bytes": 128,
                    "output_sha256": "skiphash",
                    "error": None,
                    "skipped": True,
                }
            ),
            encoding="utf-8",
        )
        (newest / "astra_failed.meta.json").write_text(
            json.dumps(
                {
                    "mode": "audit",
                    "model": "gpt-6.3-astra",
                    "exit_code": 1,
                    "output_bytes": 0,
                    "output_sha256": None,
                    "error": "timeout",
                    "skipped": False,
                }
            ),
            encoding="utf-8",
        )
        (newest / "l3_astra_manifest.json").write_text(
            json.dumps(
                {
                    "mode": "audit",
                    "model": "gpt-6.3-astra",
                    "exit_code": 0,
                    "output_bytes": 512,
                    "output_sha256": "noise",
                    "error": None,
                    "skipped": False,
                }
            ),
            encoding="utf-8",
        )

        # Must find exactly the 1 fresh valid PortableAstraReceipt past 220 older dirs.
        count = org_vitals._count_astra_receipts(ops_dir, now_ts=now, max_age_s=86400.0, extra_dirs=extras)
        self.assertEqual(count, 1)

        # v3.0.0: astra_coverage is a static disabled tombstone (zero ASTRA_COVERAGE_ADVISORY alarms).
        empty_repo = Path(_tmp.name) / "empty_repo"
        empty_ops = empty_repo / ".ops"
        _write_repo_config(empty_repo, {"gear_state": {"active_gear": "full-effort"}})
        with mock.patch.dict(os.environ, _make_isolated_env(home_dir), clear=True):
            rep = org_vitals.run_vitals(repo_root=empty_repo, fast_local_only=True)
        self.assertEqual(rep["checks"]["astra_coverage"]["status"], "disabled")
        self.assertIs(rep["checks"]["astra_coverage"]["required"], False)
        self.assertIs(rep["checks"]["astra_coverage"]["retired"], True)
        self.assertNotIn("ASTRA_COVERAGE_ADVISORY", [a["code"] for a in rep["alarms"]])
        self.assertIn("SUBSYSTEM_DORMANT", [a["code"] for a in rep["alarms"]])
        self.assertTrue(empty_ops.is_dir())


if __name__ == "__main__":
    unittest.main()
