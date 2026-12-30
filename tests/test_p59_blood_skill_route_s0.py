"""Behavioral & parity tests for Pure-Blood S0 skill_route_s0 bridge and Python fallback."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.skill_prefs.nl_parser import (
    SKILL_ROUTE_S0_ENV_VAR,
    find_skill_route_s0_binary,
    parse_nl_overrides,
)
from fractalpus.skill_prefs.store import (
    GLOBAL_ENV_VAR,
    SecretValueError,
    resolve_skill_config,
    save_skill_config,
    validate_no_secrets,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _require_native_binary() -> Path:
    binary = find_skill_route_s0_binary()
    if binary is None:
        pytest.skip("Pure-Blood skill_route_s0 binary is not built in this checkout")
    return binary


def _run_parse_in_mode(
    monkeypatch: pytest.MonkeyPatch,
    *,
    native: bool,
    skill: str,
    prompt: str,
) -> dict[str, Any]:
    if native:
        monkeypatch.delenv(SKILL_ROUTE_S0_ENV_VAR, raising=False)
        _require_native_binary()
    else:
        monkeypatch.setenv(SKILL_ROUTE_S0_ENV_VAR, "")
    return parse_nl_overrides(skill, prompt)


class TestBinaryDiscoveryAndFallbackControl:
    def test_empty_env_var_forces_python_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(SKILL_ROUTE_S0_ENV_VAR, "")
        assert find_skill_route_s0_binary() is None

        res = parse_nl_overrides("podcast", "duo banter 10-15 min script only")
        assert res["backend"] == "python_fallback"
        assert res["overrides"]["host_count"] == 2
        assert res["overrides"]["tts_provider"] == "script_only"

    def test_missing_env_binary_path_falls_back_cleanly(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        missing_bin = tmp_path / "does_not_exist_skill_route_s0.exe"
        monkeypatch.setenv(SKILL_ROUTE_S0_ENV_VAR, str(missing_bin))
        assert find_skill_route_s0_binary() is None

        res = parse_nl_overrides("status", "reconfigure my preferences to JSON only for this repo")
        assert res["backend"] == "python_fallback"
        assert res["reconfigure_requested"] is True
        assert res["overrides"]["detail_level"] == "json_only"
        assert res["persist_scope"] == "repo"

    def test_native_binary_self_test_and_version(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(SKILL_ROUTE_S0_ENV_VAR, raising=False)
        binary = _require_native_binary()

        ver_proc = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=5.0,
            **windows_silent_subprocess_kwargs(),
        )
        assert ver_proc.returncode == 0
        assert "skill_route_s0" in ver_proc.stdout

        health_proc = subprocess.run(
            [str(binary), "self-test"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=5.0,
            **windows_silent_subprocess_kwargs(),
        )
        assert health_proc.returncode == 0
        health = json.loads(health_proc.stdout)
        assert health["ok"] is True
        assert health["crate"] == "skill_route_s0"


class TestNLParserFallbackAndParity:
    @pytest.mark.parametrize(
        ("skill", "prompt", "expected_overrides", "expected_persist", "expected_scope", "expected_reconf"),
        [
            (
                "podcast",
                (
                    "Make a solo voice memo about the auth middleware, 5 min, calm late-night walk, "
                    "using local kokoro, save as my default globally"
                ),
                {
                    "host_count": 1,
                    "hosts": ["Maya"],
                    "min_minutes": 4,
                    "max_minutes": 6,
                    "length_preset": "quick_memo",
                    "tone": "calm_walk",
                    "tts_provider": "kokoro_local",
                    "scope": "specific_topic",
                },
                True,
                "global",
                False,
            ),
            (
                "podcast",
                (
                    "3-host panel with hosts Maya, Leo, and Nova covering recent commits, "
                    "15-25 min, brutal honesty roast, deep systems internals, gemini tts, pit crew metaphors"
                ),
                {
                    "host_count": 3,
                    "hosts": ["Maya", "Leo", "Nova"],
                    "scope": "recent_git",
                    "min_minutes": 15,
                    "max_minutes": 25,
                    "length_preset": "custom",
                    "tone": "brutal_honesty",
                    "technical_level": "deep_systems",
                    "tts_provider": "gemini_tts",
                    "metaphor_pack": "pit_crew",
                },
                False,
                None,
                False,
            ),
            (
                "init-org",
                "Use ultra-aggro autonomy and remember this for this repo",
                {"autonomy_profile": "ultra-aggro"},
                True,
                "repo",
                False,
            ),
            (
                "status",
                "reconfigure my preferences to JSON only for this repo",
                {"detail_level": "json_only"},
                False,
                "repo",
                True,
            ),
            (
                "upgrade",
                "Switch to local main and save as my default",
                {"upgrade_source": "local_main"},
                True,
                "repo",
                False,
            ),
            (
                "cul",
                "Run browser-only mode globally",
                {"desktop_isolation": "browser_only"},
                True,
                "global",
                False,
            ),
        ],
    )
    def test_python_fallback_nl_parsing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        skill: str,
        prompt: str,
        expected_overrides: dict[str, Any],
        expected_persist: bool,
        expected_scope: str | None,
        expected_reconf: bool,
    ) -> None:
        res = _run_parse_in_mode(monkeypatch, native=False, skill=skill, prompt=prompt)
        assert res["backend"] == "python_fallback"
        assert res["skill"] == skill
        assert res["parser_tier"] == "S0"
        assert res["persist_requested"] is expected_persist
        assert res["persist_scope"] == expected_scope
        assert res["reconfigure_requested"] is expected_reconf
        for key, val in expected_overrides.items():
            assert res["overrides"][key] == val

    @pytest.mark.parametrize(
        ("skill", "prompt"),
        [
            (
                "podcast",
                (
                    "Make a solo voice memo about the auth middleware, 5 min, calm late-night walk, "
                    "using local kokoro, save as my default globally"
                ),
            ),
            (
                "podcast",
                (
                    "3-host panel with hosts Maya, Leo, and Nova covering recent commits, "
                    "15-25 min, brutal honesty roast, deep systems internals, gemini tts, pit crew metaphors"
                ),
            ),
            ("init-org", "Use ultra-aggro autonomy and remember this for this repo"),
            ("status", "reconfigure my preferences to JSON only for this repo"),
            ("upgrade", "Switch to track main and save as my default"),
            ("cul", "Run browser-only mode globally"),
        ],
    )
    def test_native_and_python_nl_parity(
        self,
        monkeypatch: pytest.MonkeyPatch,
        skill: str,
        prompt: str,
    ) -> None:
        py_res = _run_parse_in_mode(monkeypatch, native=False, skill=skill, prompt=prompt)
        native_res = _run_parse_in_mode(monkeypatch, native=True, skill=skill, prompt=prompt)

        assert py_res["backend"] == "python_fallback"
        assert native_res["backend"] == "blood_native"
        assert native_res["skill"] == py_res["skill"]
        assert native_res["persist_requested"] == py_res["persist_requested"]
        assert native_res["persist_scope"] == py_res["persist_scope"]
        assert native_res["reconfigure_requested"] == py_res["reconfigure_requested"]
        assert native_res["parser_tier"] == py_res["parser_tier"] == "S0"

        for key, py_val in py_res["overrides"].items():
            if key == "topic":
                assert key in native_res["overrides"]
                assert py_val.lower() in str(native_res["overrides"][key]).lower()
            else:
                assert native_res["overrides"].get(key) == py_val, (
                    f"Mismatch for {skill}.{key}: native={native_res['overrides'].get(key)!r} "
                    f"vs python={py_val!r}"
                )


class TestResolvePolicyFallbackAndParity:
    def _exercise_precedence(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        native: bool,
    ) -> list[dict[str, Any]]:
        if native:
            monkeypatch.delenv(SKILL_ROUTE_S0_ENV_VAR, raising=False)
            _require_native_binary()
            expected_backend = "blood_native"
        else:
            monkeypatch.setenv(SKILL_ROUTE_S0_ENV_VAR, "")
            expected_backend = "python_fallback"

        global_file = tmp_path / "global" / "skill_prefs.json"
        repo_dir = tmp_path / "repo"
        (repo_dir / ".git" / "info").mkdir(parents=True)
        monkeypatch.setenv(GLOBAL_ENV_VAR, str(global_file))

        # 1. Defaults only -> onboarding_required
        r0 = resolve_skill_config("podcast", repo_root=repo_dir)
        assert r0["backend"] == expected_backend
        assert r0["onboarded"] is False
        assert r0["route_policy"] == "onboarding_required"
        assert r0["sources"]["host_count"] == "default"
        assert "host_count" in r0["missing_onboarding_keys"]

        # 2. Global overrides defaults
        save_skill_config("podcast", {"host_count": 3, "tone": "executive_brief"}, scope="global")
        r1 = resolve_skill_config("podcast", repo_root=repo_dir)
        assert r1["backend"] == expected_backend
        assert r1["sources"]["host_count"] == "global"
        assert r1["sources"]["tone"] == "global"
        assert r1["route_policy"] == "onboarding_required"

        # 3. Repo overrides global and marks onboarded -> ready
        save_skill_config(
            "podcast",
            {"tone": "brutal_honesty"},
            scope="repo",
            repo_root=repo_dir,
            mark_onboarded=True,
        )
        r2 = resolve_skill_config("podcast", repo_root=repo_dir)
        assert r2["backend"] == expected_backend
        assert r2["onboarded"] is True
        assert r2["missing_onboarding_keys"] == []
        assert r2["route_policy"] == "ready"
        assert r2["sources"]["host_count"] == "global"
        assert r2["sources"]["tone"] == "repo"

        # 4. Explicit overrides repo
        r3 = resolve_skill_config(
            "podcast",
            repo_root=repo_dir,
            explicit_overrides={"tone": "calm_walk", "scope": None},
        )
        assert r3["backend"] == expected_backend
        assert r3["effective_config"]["tone"] == "calm_walk"
        assert r3["sources"]["tone"] == "explicit"
        assert r3["sources"]["scope"] == "default"
        assert r3["route_policy"] == "ready"

        return [r0, r1, r2, r3]

    def test_resolve_policy_python_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._exercise_precedence(tmp_path / "py", monkeypatch, native=False)

    def test_resolve_policy_native_and_python_parity(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        py_results = self._exercise_precedence(tmp_path / "py", monkeypatch, native=False)
        native_results = self._exercise_precedence(tmp_path / "native", monkeypatch, native=True)

        for idx, (py_r, nat_r) in enumerate(zip(py_results, native_results, strict=True)):
            assert nat_r["onboarded"] == py_r["onboarded"], f"step {idx} onboarded mismatch"
            assert nat_r["route_policy"] == py_r["route_policy"], f"step {idx} route_policy mismatch"
            assert nat_r["sources"] == py_r["sources"], f"step {idx} sources mismatch"
            assert (
                nat_r["missing_onboarding_keys"] == py_r["missing_onboarding_keys"]
            ), f"step {idx} missing_onboarding_keys mismatch"
            assert (
                nat_r["effective_config"] == py_r["effective_config"]
            ), f"step {idx} effective_config mismatch"


class TestSecretHygieneFallbackAndNative:
    @pytest.mark.parametrize(
        ("prefix", "suffix"),
        [
            ("sk-", "example0123456789abcdef"),
            ("ghp_", "example0123456789abcdef"),
            ("github_pat_", "example0123456789abcdef"),
            ("AIza", "ExampleValue0123456789"),
            ("Bearer ", "exampleTokenValue0123456789"),
            ("xoxb-", "example-0123456789"),
            ("AKIA", "EXAMPLE012345678"),
            ("-----BEGIN ", "RSA PRIVATE KEY-----\nexample"),
        ],
    )
    def test_secret_rejection_python_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        prefix: str,
        suffix: str,
    ) -> None:
        monkeypatch.setenv(SKILL_ROUTE_S0_ENV_VAR, "")
        candidate = prefix + suffix
        with pytest.raises(SecretValueError):
            validate_no_secrets({"nested": [candidate]})
        with pytest.raises(SecretValueError):
            save_skill_config("podcast", {"topic": candidate}, scope="repo", repo_root=tmp_path)

    @pytest.mark.parametrize(
        ("prefix", "suffix"),
        [
            ("sk-", "example0123456789abcdef"),
            ("ghp_", "example0123456789abcdef"),
            ("AIza", "ExampleValue0123456789"),
            ("Bearer ", "exampleTokenValue0123456789"),
            ("-----BEGIN ", "PRIVATE KEY-----\nexample"),
        ],
    )
    def test_secret_rejection_native_backend(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        prefix: str,
        suffix: str,
    ) -> None:
        monkeypatch.delenv(SKILL_ROUTE_S0_ENV_VAR, raising=False)
        _require_native_binary()
        candidate = prefix + suffix
        with pytest.raises(SecretValueError):
            validate_no_secrets({"nested": [candidate]})
        with pytest.raises(SecretValueError):
            save_skill_config("podcast", {"topic": candidate}, scope="repo", repo_root=tmp_path)

    def test_clean_values_pass_in_both_modes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        payload = {"topic": "auth middleware refactor", "hosts": ["Maya", "Leo"], "count": 2}

        monkeypatch.setenv(SKILL_ROUTE_S0_ENV_VAR, "")
        validate_no_secrets(payload)

        monkeypatch.delenv(SKILL_ROUTE_S0_ENV_VAR, raising=False)
        if find_skill_route_s0_binary() is not None:
            validate_no_secrets(payload)
