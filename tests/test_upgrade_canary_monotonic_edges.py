"""Behavioral edge tests for upgrade canary rollback and monotonic guard fail-closed rules."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.upgrade_cells import canary_rollback, monotonic_guard


class TestCanaryRollbackFailClosedEdges:
    """Fail-closed validation edges in ``canary_rollback``."""

    @pytest.mark.parametrize(
        "bad_timeout",
        [math.nan, math.inf, -math.inf, 0, 0.0, -1.5, True, False, "5"],
    )
    def test_run_live_contract_canary_probe_rejects_non_finite_or_invalid_timeout(
        self,
        bad_timeout: object,
    ) -> None:
        result = canary_rollback.run_live_contract_canary_probe(
            timeout_seconds=bad_timeout,  # type: ignore[arg-type]
        )
        assert result["ok"] is False
        assert result["timed_out"] is False
        assert str(result["error"]).startswith("invalid_timeout_seconds:")

    @pytest.mark.parametrize(
        "bad_timeout",
        [math.nan, math.inf, -math.inf, 0, -2.0, True, "10"],
    )
    def test_subprocess_probe_rejects_non_finite_or_invalid_timeout(
        self,
        bad_timeout: object,
    ) -> None:
        result = canary_rollback._run_subprocess_probe(
            ["python", "--version"],
            timeout=bad_timeout,  # type: ignore[arg-type]
        )
        assert result["ok"] is False
        assert result["returncode"] == -1
        assert str(result["error"]).startswith("invalid_timeout:")

    @pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
    def test_write_upgrade_receipt_rejects_non_finite_floats(
        self,
        tmp_path: Path,
        bad_value: float,
    ) -> None:
        receipt_path = tmp_path / "receipt.json"
        with pytest.raises(ValueError):
            canary_rollback.write_upgrade_receipt(
                receipt_path,
                {"ok": True, "score": bad_value},
            )
        assert not receipt_path.exists()

    @pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
    def test_verify_receipt_chain_rejects_non_finite_json_constants(
        self,
        tmp_path: Path,
        token: str,
    ) -> None:
        receipt_path = tmp_path / "receipts.jsonl"
        receipt_path.write_text(
            f'{{"receipt_seq": 1, "score": {token}}}\n',
            encoding="utf-8",
        )
        result = canary_rollback.verify_receipt_chain(receipt_path)
        assert result["ok"] is False
        assert any("non_finite_json_constant" in err for err in result["errors"])

    def test_apply_upgrade_rejects_string_failed_probes_and_rolls_back(
        self,
        tmp_path: Path,
    ) -> None:
        live_dir = tmp_path / "live"
        live_dir.mkdir()
        (live_dir / "state.txt").write_text("v1", encoding="utf-8")

        def _apply() -> dict[str, object]:
            (live_dir / "state.txt").write_text("v2", encoding="utf-8")
            return {"ok": True}

        def _canary() -> dict[str, object]:
            return {
                "ok": False,
                "passed_count": 4,
                "total_count": 5,
                "failed_probes": "doctor",
            }

        receipt = canary_rollback.apply_upgrade_with_canary_rollback(
            live_dir=live_dir,
            apply_fn=_apply,
            canary_fn=_canary,
            prior_version="1.0.0",
            target_version="2.0.0",
        )
        assert receipt["ok"] is False
        assert receipt["rolled_back"] is True
        assert "canary_invalid_result:invalid_failed_probes" in receipt["error"]
        assert (live_dir / "state.txt").read_text(encoding="utf-8") == "v1"

    def test_recycle_stale_mcp_ignores_bool_pids(self) -> None:
        killed: list[int] = []

        def _lister() -> list[dict[str, object]]:
            return [
                {"pid": True, "cmd": "fractalpus mcp serve"},
                {"pid": False, "cmd": "fractalpus mcp serve"},
                {"pid": -5, "cmd": "fractalpus mcp serve"},
                {"pid": 0, "cmd": "fractalpus mcp serve"},
            ]

        result = canary_rollback.recycle_stale_mcp_before_swap(
            process_lister=_lister,
            process_killer=lambda pid: (killed.append(pid) or True),
        )
        assert result["candidate_pids"] == []
        assert killed == []

    def test_write_and_verify_valid_receipt_chain_roundtrip(self, tmp_path: Path) -> None:
        receipt_path = tmp_path / "upgrade.jsonl"
        r1 = canary_rollback.write_upgrade_receipt(receipt_path, {"ok": True, "status": "upgraded"})
        r2 = canary_rollback.write_upgrade_receipt(receipt_path, {"ok": False, "status": "rolled_back"})
        assert r1["receipt_seq"] == 1
        assert r2["receipt_seq"] == 2
        verified = canary_rollback.verify_receipt_chain(receipt_path)
        assert verified["ok"] is True
        assert verified["count"] == 2
        assert verified["last_seq"] == 2


class TestMonotonicGuardFailClosedEdges:
    """Fail-closed validation edges in ``monotonic_guard``."""

    @pytest.mark.parametrize(
        "bad_timeout",
        [math.nan, math.inf, -math.inf, 0, -1.0, True, "15"],
    )
    def test_run_git_rejects_non_finite_or_invalid_timeout(
        self,
        tmp_path: Path,
        bad_timeout: object,
    ) -> None:
        with pytest.raises((TypeError, ValueError), match="timeout"):
            monotonic_guard._run_git(
                tmp_path,
                "status",
                timeout=bad_timeout,  # type: ignore[arg-type]
            )

    def test_run_git_rejects_bool_returncode_object(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="returncode"):
            monotonic_guard._run_git(
                tmp_path,
                "merge-base",
                "--is-ancestor",
                "aaaaaaa",
                "bbbbbbb",
                git_runner=lambda *_args: SimpleNamespace(returncode=True, stdout="", stderr=""),
            )

    def test_check_ancestor_status_returns_error_on_bool_returncode(
        self,
        tmp_path: Path,
    ) -> None:
        status = monotonic_guard._check_ancestor_status(
            tmp_path,
            "1111111",
            "2222222",
            git_runner=lambda *_args: SimpleNamespace(returncode=False, stdout="", stderr=""),
        )
        assert status == "error"

    def test_evaluate_monotonic_guard_rejects_non_bool_exact_tag(
        self,
        tmp_path: Path,
    ) -> None:
        with pytest.raises(TypeError, match="exact_tag"):
            monotonic_guard.evaluate_monotonic_guard(
                repo_root=tmp_path,
                plugins_dir=tmp_path,
                target_commit_sha="1111111",
                target_ref="v1.0.0",
                exact_tag="false",  # type: ignore[arg-type]
            )

    def test_evaluate_monotonic_guard_blocks_on_invalid_git_runner_returncode(
        self,
        tmp_path: Path,
    ) -> None:
        marker_dir = tmp_path / "fractalpus"
        marker_dir.mkdir(parents=True)
        (marker_dir / ".fractalpus-managed").write_text(
            json.dumps({"commit_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}),
            encoding="utf-8",
        )
        result = monotonic_guard.evaluate_monotonic_guard(
            repo_root=tmp_path,
            plugins_dir=tmp_path,
            target_commit_sha="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            target_ref="v1.0.0",
            exact_tag=False,
            git_runner=lambda *_args: SimpleNamespace(returncode=True, stdout="", stderr=""),
        )
        assert result["allow_github_overwrite"] is False
        assert result["recommended_action"] == "block_unverified"
