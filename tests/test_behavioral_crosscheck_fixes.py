"""Offline regression tests for behavioral_crosscheck confirmation-pass handling (Issue #266 / B1)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import behavioral_crosscheck as bc  # noqa: E402

_SHA_MAP = {
    "base": "1" * 40,
    "a": "2" * 40,
    "b": "3" * 40,
}


def _fake_resolve(_repo_root: Path, ref: str) -> str:
    return _SHA_MAP[ref]


def _fake_materialize(
    _repo_root: Path,
    _base_sha: str,
    _a_sha: str,
    _b_sha: str,
    *,
    merge_order: str = "a_then_b",
    worktree_root: Path | None = None,
) -> tuple[Path, bool, dict[str, dict[str, Any]]]:
    del merge_order
    root = Path(worktree_root) if worktree_root is not None else Path("/fake-xcheck-root")
    variants: dict[str, dict[str, Any]] = {}
    for name in ("base", "a", "b", "ab"):
        variants[name] = {
            "path": root / name,
            "tree": f"tree_{name}",
            "conflict": False,
            "error": "",
            "created": True,
        }
    return root, False, variants


def _probe_result(rc: int, *, stderr: str = "", timed_out: bool = False) -> dict[str, Any]:
    return {
        "rc": rc,
        "pass": rc == 0 and not timed_out,
        "stderr": stderr,
        "timed_out": timed_out,
    }


def _run_with_sequence(sequence: list[dict[str, Any]]) -> dict[str, Any]:
    probe = bc.ProbeSpec(
        probe_id="p_interact",
        contract="contract_a_b",
        cmd="fake-probe",
        timeout_s=5,
        required=True,
    )
    run_mock = mock.Mock(side_effect=sequence)
    with (
        mock.patch.object(bc, "_resolve_commit_sha", side_effect=_fake_resolve),
        mock.patch.object(bc, "_materialize_variants", side_effect=_fake_materialize),
        mock.patch.object(bc, "_run_probe_cmd", run_mock),
        mock.patch.object(bc, "_cleanup_worktrees", return_value=None),
        mock.patch.object(bc, "_count_leaks", return_value=(0, 0)),
    ):
        result = bc.run_crosscheck(
            base="base",
            branch_a="a",
            branch_b="b",
            probes=[probe],
            repo_root=Path("/fake-repo"),
        )
    assert run_mock.call_count == len(sequence), (
        f"Expected {len(sequence)} _run_probe_cmd calls, got {run_mock.call_count}"
    )
    return result


class TestBehavioralCrosscheckConfirmationFixes(unittest.TestCase):
    def test_confirmation_ab_timeout_rc124_never_interaction_found(self) -> None:
        result = _run_with_sequence(
            [
                _probe_result(0),  # initial base
                _probe_result(0),  # initial a
                _probe_result(0),  # initial b
                _probe_result(1, stderr="assertion failed"),  # initial ab
                _probe_result(0),  # recheck base
                _probe_result(124, stderr="timed out", timed_out=True),  # recheck ab
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive_env_error")
        self.assertEqual(result["inconclusive_reason"], "inconclusive_timeout")
        self.assertNotEqual(result["verdict"], "interaction_found")
        self.assertEqual(result["witnesses"], [])
        self.assertIs(result["probes"][0]["interaction_only"], False)
        self.assertEqual(len(result["env_errors"]), 1)
        self.assertIn("ab(recheck)", result["env_errors"][0])

    def test_confirmation_base_timeout_rc124_never_interaction_found(self) -> None:
        result = _run_with_sequence(
            [
                _probe_result(0),  # initial base
                _probe_result(0),  # initial a
                _probe_result(0),  # initial b
                _probe_result(1, stderr="assertion failed"),  # initial ab
                _probe_result(124, stderr="timed out", timed_out=True),  # recheck base
                _probe_result(1, stderr="assertion failed"),  # recheck ab
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive_env_error")
        self.assertEqual(result["inconclusive_reason"], "inconclusive_timeout")
        self.assertNotEqual(result["verdict"], "interaction_found")
        self.assertEqual(result["witnesses"], [])
        self.assertIs(result["probes"][0]["interaction_only"], False)
        self.assertEqual(len(result["env_errors"]), 1)
        self.assertIn("base(recheck)", result["env_errors"][0])

    def test_confirmation_ab_timeout_marker_with_non124_rc(self) -> None:
        result = _run_with_sequence(
            [
                _probe_result(0),  # initial base
                _probe_result(0),  # initial a
                _probe_result(0),  # initial b
                _probe_result(1, stderr="assertion failed"),  # initial ab
                _probe_result(0),  # recheck base
                _probe_result(1, stderr="timed out", timed_out=True),  # recheck ab
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive_env_error")
        self.assertEqual(result["inconclusive_reason"], "inconclusive_timeout")
        self.assertEqual(result["witnesses"], [])

    def test_confirmation_ab_tooling_error_rc127_and_rc2(self) -> None:
        for rc in (127, 2):
            with self.subTest(rc=rc):
                result = _run_with_sequence(
                    [
                        _probe_result(0),  # initial base
                        _probe_result(0),  # initial a
                        _probe_result(0),  # initial b
                        _probe_result(1, stderr="assertion failed"),  # initial ab
                        _probe_result(0),  # recheck base
                        _probe_result(rc, stderr=f"tool exit {rc}"),  # recheck ab
                    ]
                )
                self.assertEqual(result["verdict"], "inconclusive_env_error")
                self.assertEqual(result["inconclusive_reason"], "probe_env_error")
                self.assertEqual(result["witnesses"], [])
                self.assertIs(result["probes"][0]["interaction_only"], False)

    def test_real_reproduced_interaction_preserved(self) -> None:
        result = _run_with_sequence(
            [
                _probe_result(0),  # initial base
                _probe_result(0),  # initial a
                _probe_result(0),  # initial b
                _probe_result(1, stderr="assertion failed"),  # initial ab
                _probe_result(0),  # recheck base
                _probe_result(1, stderr="assertion failed"),  # recheck ab
            ]
        )
        self.assertEqual(result["verdict"], "interaction_found")
        self.assertIsNone(result["inconclusive_reason"])
        self.assertEqual(len(result["witnesses"]), 1)
        self.assertIs(result["probes"][0]["interaction_only"], True)
        self.assertEqual(result["env_errors"], [])

    def test_confirmation_flaky_ab_pass_still_flaky(self) -> None:
        result = _run_with_sequence(
            [
                _probe_result(0),  # initial base
                _probe_result(0),  # initial a
                _probe_result(0),  # initial b
                _probe_result(1, stderr="assertion failed"),  # initial ab
                _probe_result(0),  # recheck base
                _probe_result(0),  # recheck ab (flaky pass)
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive_env_error")
        self.assertEqual(result["inconclusive_reason"], "flaky_probe")
        self.assertEqual(result["witnesses"], [])

    def test_initial_ab_timeout_never_leaks_witness(self) -> None:
        result = _run_with_sequence(
            [
                _probe_result(0),  # initial base
                _probe_result(0),  # initial a
                _probe_result(0),  # initial b
                _probe_result(124, stderr="timed out", timed_out=True),  # initial ab
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive_env_error")
        self.assertEqual(result["inconclusive_reason"], "inconclusive_timeout")
        self.assertEqual(result["witnesses"], [])
        self.assertIs(result["probes"][0]["interaction_only"], False)
        self.assertEqual(len(result["env_errors"]), 1)
        self.assertIn("ab:", result["env_errors"][0])

    def test_initial_ab_rc124_without_timeout_flag_never_leaks_witness(self) -> None:
        result = _run_with_sequence(
            [
                _probe_result(0),  # initial base
                _probe_result(0),  # initial a
                _probe_result(0),  # initial b
                _probe_result(124, stderr="exit 124", timed_out=False),  # initial ab
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive_env_error")
        self.assertEqual(result["inconclusive_reason"], "inconclusive_timeout")
        self.assertEqual(result["witnesses"], [])
        self.assertIs(result["probes"][0]["interaction_only"], False)

    def test_confirmation_ab_rc124_without_timeout_flag_never_leaks_witness(self) -> None:
        result = _run_with_sequence(
            [
                _probe_result(0),  # initial base
                _probe_result(0),  # initial a
                _probe_result(0),  # initial b
                _probe_result(1, stderr="assertion failed"),  # initial ab
                _probe_result(0),  # recheck base
                _probe_result(124, stderr="exit 124", timed_out=False),  # recheck ab
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive_env_error")
        self.assertEqual(result["inconclusive_reason"], "inconclusive_timeout")
        self.assertEqual(result["witnesses"], [])
        self.assertIs(result["probes"][0]["interaction_only"], False)

    def test_confirmation_ab_tooling_error_rc126_never_interaction_found(self) -> None:
        result = _run_with_sequence(
            [
                _probe_result(0),  # initial base
                _probe_result(0),  # initial a
                _probe_result(0),  # initial b
                _probe_result(1, stderr="assertion failed"),  # initial ab
                _probe_result(0),  # recheck base
                _probe_result(126, stderr="permission denied"),  # recheck ab
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive_env_error")
        self.assertEqual(result["inconclusive_reason"], "probe_env_error")
        self.assertEqual(result["witnesses"], [])
        self.assertIs(result["probes"][0]["interaction_only"], False)
        self.assertEqual(len(result["env_errors"]), 1)
        self.assertIn("ab(recheck)", result["env_errors"][0])

    def test_initial_ab_tooling_error_rc126_never_leaks_witness(self) -> None:
        result = _run_with_sequence(
            [
                _probe_result(0),  # initial base
                _probe_result(0),  # initial a
                _probe_result(0),  # initial b
                _probe_result(126, stderr="permission denied"),  # initial ab
            ]
        )
        self.assertEqual(result["verdict"], "inconclusive_env_error")
        self.assertEqual(result["inconclusive_reason"], "probe_env_error")
        self.assertEqual(result["witnesses"], [])
        self.assertIs(result["probes"][0]["interaction_only"], False)
        self.assertEqual(len(result["env_errors"]), 1)
        self.assertIn("ab:", result["env_errors"][0])


if __name__ == "__main__":
    unittest.main()
