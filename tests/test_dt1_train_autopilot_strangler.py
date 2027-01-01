"""Behavioral parity and DAG tests for the train_autopilot Strangler-Fig decomposition."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus import train_autopilot
from fractalpus.autopilot import train_dispatch_cell, train_recovery_cell

REPO_ROOT = Path(__file__).resolve().parent.parent
RECOVERY_PATH = REPO_ROOT / "fractalpus" / "autopilot" / "train_recovery_cell.py"
DISPATCH_PATH = REPO_ROOT / "fractalpus" / "autopilot" / "train_dispatch_cell.py"
FACADE_PATH = REPO_ROOT / "fractalpus" / "train_autopilot.py"


def _imported_targets(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod:
                targets.add(mod)
            for alias in node.names:
                if mod:
                    targets.add(f"{mod}.{alias.name}")
                else:
                    targets.add(alias.name)
    return targets


class TestDagAndImports:
    def test_recovery_cell_does_not_import_facade_or_dispatch(self) -> None:
        targets = _imported_targets(RECOVERY_PATH)
        for t in targets:
            assert "train_autopilot" not in t, f"Forbidden import in recovery cell: {t}"
            assert "train_dispatch_cell" not in t, f"Forbidden import in recovery cell: {t}"

    def test_dispatch_cell_does_not_import_facade(self) -> None:
        targets = _imported_targets(DISPATCH_PATH)
        for t in targets:
            assert "train_autopilot" not in t, f"Forbidden import in dispatch cell: {t}"

    @pytest.mark.parametrize(
        "module_name",
        [
            "fractalpus.autopilot.train_recovery_cell",
            "fractalpus.autopilot.train_dispatch_cell",
            "fractalpus.train_autopilot",
        ],
    )
    def test_standalone_import_in_clean_interpreter(self, module_name: str) -> None:
        proc = subprocess.run(
            [sys.executable, "-c", f"import {module_name}"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Failed importing {module_name}: {proc.stderr}"


class TestFacadeReexportIdentity:
    @pytest.mark.parametrize(
        "symbol",
        [
            "RateLimitExceededError",
            "CommandResult",
            "_is_rate_limit_response",
            "_compute_backoff_delay",
            "_invoke_gh_cmd_with_backoff",
            "_invoke_drain_runner_with_backoff",
            "_atomic_write_text",
            "diagnose_failed_pr",
            "evaluate_pr_friction_signals",
            "HeartbeatStallMonitor",
            "_load_org_vitals",
            "_load_prs_json",
            "_count_friction_alerts",
        ],
    )
    def test_recovery_symbols_identical(self, symbol: str) -> None:
        assert getattr(train_autopilot, symbol) is getattr(train_recovery_cell, symbol)

    @pytest.mark.parametrize(
        "symbol",
        [
            "TrainGraph",
            "bisect_coupled_batch",
            "update_branch_cas",
            "drain_prs",
            "build_speculative_stack",
            "PREvaluation",
            "AutopilotEngine",
            "parse_pr_list",
        ],
    )
    def test_dispatch_symbols_identical(self, symbol: str) -> None:
        assert getattr(train_autopilot, symbol) is getattr(train_dispatch_cell, symbol)


class TestRecoveryCellBehavior:
    def test_is_rate_limit_response_detection(self) -> None:
        fn = train_recovery_cell._is_rate_limit_response
        assert fn(1, "", "HTTP 429 Too Many Requests") is True
        assert fn(1, "", "HTTP 403 Forbidden") is True
        assert fn(1, "You have exceeded a secondary rate limit", "") is True
        assert fn(1, "", "API rate limit exceeded for user") is True
        assert fn(0, "HTTP 429", "") is False
        assert fn(1, "", "syntax error in file") is False

    def test_compute_backoff_delay_grows_and_caps(self) -> None:
        fn = train_recovery_cell._compute_backoff_delay
        no_jitter = lambda _base: 0.0
        d0 = fn(0, jitter_fn=no_jitter)
        d1 = fn(1, jitter_fn=no_jitter)
        d2 = fn(2, jitter_fn=no_jitter)
        d_high = fn(10, jitter_fn=no_jitter)
        assert d0 < d1 < d2
        assert d_high == train_recovery_cell.RATE_LIMIT_MAX_BACKOFF_SECONDS

    def test_sanitize_diagnostic_text_redacts_secrets_and_paths(self) -> None:
        gh_tok = "ghp_" + "A1b2C3d4E5f6G7h8"
        sk_tok = "sk-" + "9876543210abcdef"
        bearer_tok = "Bearer " + "eyJhbGciOiJIUzI1NiJ9.payload.sig"
        win_home = "C:" + "\\Users\\" + "alice" + "\\project\\file.py"
        posix_home = "/" + "home/" + "alice" + "/repo/file.py"

        raw = f"tok={gh_tok} key={sk_tok} auth={bearer_tok} win={win_home} nix={posix_home}"
        sanitized = train_recovery_cell._sanitize_diagnostic_text(raw)

        assert gh_tok not in sanitized
        assert sk_tok not in sanitized
        assert "eyJhbGciOiJIUzI1NiJ9" not in sanitized
        assert "alice" not in sanitized
        assert "[REDACTED_TOKEN]" in sanitized
        assert "<USER_HOME>" in sanitized

    def test_count_friction_alerts_variants(self) -> None:
        fn = train_recovery_cell._count_friction_alerts
        assert fn({"alerts": [{"id": 1}, {"id": 2}]}) == 2
        assert fn({"alarms": [{"id": 1}]}) == 1
        assert (
            fn(
                {
                    "counts": {
                        "red_pr_stalled": 2,
                        "green_pr_starved": 1,
                        "emitted_alerts": 99,
                        "suppressed_alerts": 50,
                        "total": 149,
                        "alerts_emitted": 10,
                        "flag": True,
                    }
                }
            )
            == 3
        )
        assert fn({"red_pr_stalled": [1], "green_pr_starved": [2, 3]}) == 3

    def test_heartbeat_stall_monitor_stalled_vs_fresh(self) -> None:
        now = 1000.0
        monitor = train_recovery_cell.HeartbeatStallMonitor(
            stall_seconds=60.0,
            now_fn=lambda: now,
        )
        children = [
            {"name": "stalled-worker", "status": "ACTIVE", "last_activity_ts": 900.0},
            {"name": "fresh-worker", "status": "ACTIVE", "last_activity_ts": 980.0},
            {"name": "done-worker", "status": "DONE", "last_activity_ts": 100.0},
        ]
        alerts = monitor.check_stalls(children)
        assert len(alerts) == 1
        assert alerts[0]["child"] == "stalled-worker"
        assert alerts[0]["type"] == "STALL_HEARTBEAT"


class TestDispatchCellBehavior:
    def test_train_graph_disjoint_overlap_and_depends_on(self) -> None:
        prs = [
            {"number": 1, "files": ["a.py"], "body": ""},
            {"number": 2, "files": ["b.py"], "body": ""},
            {"number": 3, "files": ["A.py"], "body": ""},
            {"number": 4, "files": ["d.py"], "body": "Depends-on: #2"},
        ]
        graph = train_dispatch_cell.TrainGraph.from_prs(prs)
        comps = graph.components()
        assert comps == [[1, 3], [2, 4]]
        assert graph.singletons() == []
        assert graph.coupled_batches() == [[1, 3], [2, 4]]

    def test_bisect_coupled_batch_isolates_failing_pr(self) -> None:
        bad_pr = 30
        res = train_dispatch_cell.bisect_coupled_batch(
            [10, 20, 30, 40],
            evaluator=lambda chunk: bad_pr not in chunk,
        )
        assert res["failing"] == [bad_pr]
        assert sorted(res["passing"]) == [10, 20, 40]
        assert res["overflow"] == []

    def test_parse_pr_list_valid_and_malformed(self) -> None:
        fn = train_dispatch_cell.parse_pr_list
        assert fn(["1, 2", "2", "3,4", ""]) == [1, 2, 3, 4]
        with pytest.raises(ValueError):
            fn(["not-a-number"])


class TestSizeInvariant:
    def test_facade_strictly_under_1600_loc(self) -> None:
        lines = FACADE_PATH.read_text(encoding="utf-8").splitlines()
        assert len(lines) < 1600, f"train_autopilot.py is {len(lines)} LOC (must be < 1600)"
