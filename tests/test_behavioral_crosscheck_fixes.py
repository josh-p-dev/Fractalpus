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


class TestBehavioralCrosscheckJeverageHardening(unittest.TestCase):
    def test_load_jev_adapter_sibling_fallback_when_scripts_import_fails(self) -> None:
        import builtins

        sentinel = object()
        fake_loader = mock.Mock()
        fake_loader.try_load_sibling_module.return_value = sentinel
        real_import = builtins.__import__

        def _block_jev(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "jev_adapter" or name == "scripts.jev_adapter":
                raise ImportError(f"blocked {name}")
            if name == "scripts" and args and len(args) >= 3 and args[2] and "jev_adapter" in args[2]:
                raise ImportError("blocked from scripts import jev_adapter")
            return real_import(name, *args, **kwargs)

        with (
            mock.patch.object(builtins, "__import__", side_effect=_block_jev),
            mock.patch.object(bc, "_load_sibling_loader", return_value=fake_loader),
        ):
            mod = bc._load_jev_adapter()
        self.assertIs(mod, sentinel)
        fake_loader.try_load_sibling_module.assert_called_once_with(
            "jev_adapter",
            base_dir=Path(bc.__file__).resolve().parent,
        )

    def test_load_jev_adapter_returns_scripts_jev_adapter(self) -> None:
        from scripts import jev_adapter

        mod = bc._load_jev_adapter()
        self.assertIs(mod, jev_adapter)

    def test_is_jev_configured_uses_repo_root_local_config(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            local_cfg = repo / ".ops" / "fractalpus.local.json"
            local_cfg.parent.mkdir(parents=True, exist_ok=True)
            local_cfg.write_text('{"jev_key_file": "dummy"}', encoding="utf-8")

            # Case 1: is_configured accepts local_config_path directly
            mod_with_arg = mock.Mock()
            seen_paths: list[Path] = []

            def _is_cfg_with_path(*, local_config_path: Path | None = None) -> bool:
                if local_config_path is not None:
                    seen_paths.append(Path(local_config_path))
                return True

            mod_with_arg.is_configured = _is_cfg_with_path
            self.assertTrue(bc._is_jev_configured(mod_with_arg, repo))
            self.assertEqual(seen_paths, [local_cfg])

            # Case 2: legacy no-arg is_configured returns False, falls back to repo-local resolve_api_key
            mod_legacy = mock.Mock()
            mod_legacy.is_configured = lambda: False
            mod_legacy.resolve_api_key = mock.Mock(return_value=("dummy-key", "local_config"))
            self.assertTrue(bc._is_jev_configured(mod_legacy, repo))
            mod_legacy.resolve_api_key.assert_called_once_with(local_config_path=local_cfg)

        # Case 3: no repo-local config file -> does not bypass monkeypatched is_configured() == False
        with tempfile.TemporaryDirectory() as empty_tmp:
            mod_stub = mock.Mock()
            mod_stub.is_configured = lambda: False
            mod_stub.resolve_api_key = mock.Mock(return_value=("should-not-use", "winreg"))
            self.assertFalse(bc._is_jev_configured(mod_stub, Path(empty_tmp)))
            mod_stub.resolve_api_key.assert_not_called()

    def test_extract_estimated_cost_usd_explicit_and_input_tokens_fallback(self) -> None:
        from types import SimpleNamespace

        # Explicit cost wins
        dec_explicit = SimpleNamespace(
            answer={"usage": {"estimated_usd_cost": 0.0025, "input_tokens": 1000}},
            input_tokens=1000,
        )
        self.assertAlmostEqual(bc._extract_estimated_cost_usd(dec_explicit), 0.0025)

        # Fallback to raw_decision.input_tokens
        dec_attr = SimpleNamespace(answer={"answers": {}}, input_tokens=250_000)
        self.assertAlmostEqual(bc._extract_estimated_cost_usd(dec_attr), 0.01)

        # Fallback to answer.usage.input_tokens when attribute is None
        dec_usage = SimpleNamespace(answer={"usage": {"input_tokens": 100_000}}, input_tokens=None)
        self.assertAlmostEqual(bc._extract_estimated_cost_usd(dec_usage), 0.004)

        # Fallback to answer.usage.prompt_tokens
        dec_prompt = SimpleNamespace(answer={"usage": {"prompt_tokens": 50_000}}, input_tokens=None)
        self.assertAlmostEqual(bc._extract_estimated_cost_usd(dec_prompt), 0.002)

        # Zero tokens -> 0.0
        dec_zero = SimpleNamespace(answer={}, input_tokens=0)
        self.assertEqual(bc._extract_estimated_cost_usd(dec_zero), 0.0)

        # Absent -> None
        dec_none = SimpleNamespace(answer={}, input_tokens=None)
        self.assertIsNone(bc._extract_estimated_cost_usd(dec_none))

    def test_build_jev_transport_forwards_caller_scope_and_tolerates_legacy_fake(self) -> None:
        probes = [
            bc.ProbeSpec(probe_id="p1", contract="c1", cmd="true"),
            bc.ProbeSpec(probe_id="p2", contract="c2", cmd="true"),
        ]

        # Fake accepting caller_scope explicitly
        seen_explicit: dict[str, Any] = {}

        def _fake_explicit(state: Any, questions: Any, *, timeout_s: float = 5.0, caller_scope: str | None = None) -> dict[str, Any]:
            seen_explicit["caller_scope"] = caller_scope
            seen_explicit["timeout_s"] = timeout_s
            return {"scores": {"p1": 0.9, "p2": 0.1}}

        mod_explicit = mock.Mock(ask_pack=_fake_explicit)
        t_explicit = bc._build_jev_transport(
            mod_explicit, base_sha="1" * 40, a_sha="2" * 40, b_sha="3" * 40, merge_order="a_then_b"
        )
        t_explicit(probes)
        self.assertEqual(seen_explicit["caller_scope"], "merge_train.crosscheck")

        # Fake accepting **kwargs
        seen_kwargs: dict[str, Any] = {}

        def _fake_kwargs(state: Any, questions: Any, **kwargs: Any) -> dict[str, Any]:
            seen_kwargs.update(kwargs)
            return {"scores": {"p1": 0.9, "p2": 0.1}}

        mod_kwargs = mock.Mock(ask_pack=_fake_kwargs)
        t_kwargs = bc._build_jev_transport(
            mod_kwargs, base_sha="1" * 40, a_sha="2" * 40, b_sha="3" * 40, merge_order="a_then_b"
        )
        t_kwargs(probes)
        self.assertEqual(seen_kwargs["caller_scope"], "merge_train.crosscheck")

        # Legacy fake without caller_scope does not raise TypeError
        called_legacy: list[float] = []

        def _fake_legacy(state: Any, questions: Any, timeout_s: float = 5.0) -> dict[str, Any]:
            called_legacy.append(timeout_s)
            return {"scores": {"p1": 0.9, "p2": 0.1}}

        mod_legacy = mock.Mock(ask_pack=_fake_legacy)
        t_legacy = bc._build_jev_transport(
            mod_legacy, base_sha="1" * 40, a_sha="2" * 40, b_sha="3" * 40, merge_order="a_then_b"
        )
        t_legacy(probes)
        self.assertEqual(called_legacy, [5.0])

    def test_single_and_zero_probe_skip_jev_ranking(self) -> None:
        transport_mock = mock.Mock()
        probe = bc.ProbeSpec(probe_id="only_one", contract="c1", cmd="fake-probe", timeout_s=5)
        with (
            mock.patch.object(bc, "_resolve_commit_sha", side_effect=_fake_resolve),
            mock.patch.object(bc, "_materialize_variants", side_effect=_fake_materialize),
            mock.patch.object(bc, "_run_probe_cmd", return_value=_probe_result(0)),
            mock.patch.object(bc, "_cleanup_worktrees", return_value=None),
            mock.patch.object(bc, "_count_leaks", return_value=(0, 0)),
            mock.patch.object(bc, "_append_routing_ledger", return_value=None),
        ):
            res_one = bc.run_crosscheck(
                base="base",
                branch_a="a",
                branch_b="b",
                probes=[probe],
                repo_root=Path("/fake-repo"),
                jev_rank=True,
                transport=transport_mock,
            )
            res_zero = bc.run_crosscheck(
                base="base",
                branch_a="a",
                branch_b="b",
                probes=[],
                repo_root=Path("/fake-repo"),
                jev_rank=True,
                transport=transport_mock,
            )
        transport_mock.assert_not_called()
        self.assertEqual(res_one["ranking_source"], "fixture")
        self.assertEqual(res_one["ranking_fallback_reason"], "single_probe_skipped")
        self.assertEqual(res_zero["ranking_source"], "fixture")
        self.assertEqual(res_zero["ranking_fallback_reason"], "no_probes")

    def test_fast_fail_stops_after_first_confirmed_interaction(self) -> None:
        p1 = bc.ProbeSpec(probe_id="p_first", contract="c1", cmd="fake-1", timeout_s=5)
        p2 = bc.ProbeSpec(probe_id="p_second", contract="c2", cmd="fake-2", timeout_s=5)
        sequence_p1_interact = [
            _probe_result(0),  # p1 base
            _probe_result(0),  # p1 a
            _probe_result(0),  # p1 b
            _probe_result(1, stderr="boom"),  # p1 ab
            _probe_result(0),  # p1 recheck base
            _probe_result(1, stderr="boom"),  # p1 recheck ab
        ]
        run_mock = mock.Mock(side_effect=sequence_p1_interact)
        with (
            mock.patch.object(bc, "_resolve_commit_sha", side_effect=_fake_resolve),
            mock.patch.object(bc, "_materialize_variants", side_effect=_fake_materialize),
            mock.patch.object(bc, "_run_probe_cmd", run_mock),
            mock.patch.object(bc, "_cleanup_worktrees", return_value=None),
            mock.patch.object(bc, "_count_leaks", return_value=(0, 0)),
        ):
            res = bc.run_crosscheck(
                base="base",
                branch_a="a",
                branch_b="b",
                probes=[p1, p2],
                repo_root=Path("/fake-repo"),
                fast_fail=True,
            )
        self.assertEqual(res["verdict"], "interaction_found")
        self.assertEqual(res["probes_coverage"], {"total": 2, "executed": 1, "skipped": 1})
        self.assertEqual(len(res["witnesses"]), 1)
        self.assertEqual(res["witnesses"][0]["probe_id"], "p_first")
        self.assertEqual(run_mock.call_count, 6)


if __name__ == "__main__":
    unittest.main()
