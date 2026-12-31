"""Behavioral tests for intent_archaeology airgap and plan_compiler hardening."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.intent_archaeology.airgap import (
    AirgapViolationError,
    assert_public_plan_airgap,
    ensure_airgap_exclude,
    scrub_secrets_and_paths,
    verify_public_plan_airgap,
)
from fractalpus.intent_archaeology.plan_compiler import compile_intent_action_plan


def _win_home(user: str = "alice", suffix: str = "project/secret.txt") -> str:
    return "C:" + "\\" + "Users" + "\\" + user + "\\" + suffix.replace("/", "\\")


def _mac_home(user: str = "alice", suffix: str = "repo/notes.md") -> str:
    return "/" + "Users" + "/" + user + "/" + suffix


def _linux_home(user: str = "alice", suffix: str = "repo/notes.md") -> str:
    return "/" + "home" + "/" + user + "/" + suffix


def _tilde_home(suffix: str = ".ssh/id_rsa") -> str:
    return "~" + "/" + suffix


class TestScrubSecretsAndPaths:
    def test_redacts_api_keys_tokens_pem_url_creds_and_assignments(self) -> None:
        raw = "\n".join(
            [
                "or_key=" + "sk-or-v1-" + "a1b2c3d4e5f6g7h8",
                "auth: Bearer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
                "Basic " + "dXNlcjpwYXNzd29yZDEyMw==",
                "db=" + "postgres://admin:supersecret@db.internal/app",
                "PASSWORD=" + '"s3cr3tP4ssword!"',
                "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----",
            ]
        )
        cleaned, count = scrub_secrets_and_paths(raw)
        assert count >= 6
        assert "a1b2c3d4e5f6g7h8" not in cleaned
        assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in cleaned
        assert "dXNlcjpwYXNzd29yZDEyMw==" not in cleaned
        assert "supersecret" not in cleaned
        assert "s3cr3tP4ssword!" not in cleaned
        assert "MIIE" not in cleaned

    def test_redacts_windows_mac_linux_and_tilde_home_paths(self) -> None:
        win = _win_home()
        mac = _mac_home()
        lin = _linux_home()
        til = _tilde_home()
        raw = f"win={win} mac={mac} linux={lin} tilde={til}"
        cleaned, count = scrub_secrets_and_paths(raw)
        assert count >= 4
        assert win not in cleaned
        assert mac not in cleaned
        assert lin not in cleaned
        assert til not in cleaned
        assert "<USER_HOME>" in cleaned

    def test_non_str_input_returns_empty_safely(self) -> None:
        cleaned, count = scrub_secrets_and_paths(None)  # type: ignore[arg-type]
        assert cleaned == ""
        assert count == 0


class TestVerifyPublicPlanAirgap:
    def test_clean_blueprint_passes(self) -> None:
        blueprint = {
            "title": "Improve cache invalidation for worker state",
            "summary": "Add targeted regression checks and deterministic ordering.",
            "files": ["fractalpus/intent_archaeology/plan_compiler.py"],
        }
        verdict = verify_public_plan_airgap(
            blueprint,
            raw_prompts=["Please refactor the billing dashboard layout tomorrow morning."],
        )
        assert verdict.ok is True
        assert verdict.violations == ()
        assert assert_public_plan_airgap(blueprint).ok is True

    def test_rejects_secret_without_leaking_value_in_detail(self) -> None:
        secret = "sk-or-v1-" + "z9y8x7w6v5u4t3s2"
        verdict = verify_public_plan_airgap({"note": f"key={secret}"})
        assert verdict.ok is False
        assert any(v.code == "SECRET_LEAK" for v in verdict.violations)
        for v in verdict.violations:
            assert secret not in v.detail
            assert v.evidence_sha256

    def test_rejects_local_home_paths(self) -> None:
        for path_sample in (_win_home(), _mac_home(), _linux_home(), _tilde_home()):
            verdict = verify_public_plan_airgap({"path": path_sample})
            assert verdict.ok is False, path_sample
            assert any(v.code == "LOCAL_HOME_PATH_LEAK" for v in verdict.violations)

    def test_rejects_raw_prompt_ngram_and_verbatim_quote(self) -> None:
        raw_prompt = (
            "Please fix the broken deployment pipeline right now because every single push keeps failing"
        )
        ngram_verdict = verify_public_plan_airgap(
            {"body": "We should fix the broken deployment pipeline right now in stage two."},
            raw_prompts=[raw_prompt],
            min_ngram_words=6,
        )
        assert ngram_verdict.ok is False
        assert any(v.code == "RAW_PROMPT_NGRAM_LEAK" for v in ngram_verdict.violations)

        quote_verdict = verify_public_plan_airgap(
            {"body": f'User said: "{raw_prompt[:40]}"'},
            raw_prompts=[raw_prompt],
            min_verbatim_chars=24,
        )
        assert quote_verdict.ok is False
        assert any(v.code == "VERBATIM_QUOTE_LEAK" for v in quote_verdict.violations)

    def test_assert_public_plan_airgap_raises_on_violation(self) -> None:
        with pytest.raises(AirgapViolationError):
            assert_public_plan_airgap({"path": _mac_home()})

    @pytest.mark.parametrize("bad_ngram", [0, -2, True, "6"])
    def test_invalid_min_ngram_words_raises_value_error(self, bad_ngram: Any) -> None:
        with pytest.raises(ValueError, match="min_ngram_words"):
            verify_public_plan_airgap({"ok": "clean"}, min_ngram_words=bad_ngram)

    @pytest.mark.parametrize("bad_chars", [0, -5, False, "24"])
    def test_invalid_min_verbatim_chars_raises_value_error(self, bad_chars: Any) -> None:
        with pytest.raises(ValueError, match="min_verbatim_chars"):
            verify_public_plan_airgap({"ok": "clean"}, min_verbatim_chars=bad_chars)


class TestEnsureAirgapExclude:
    @pytest.mark.parametrize("bad_name", ["../escape.json", "a/b.json", "a\\b.json", "", "   "])
    def test_rejects_invalid_probe_filename(self, tmp_path: Path, bad_name: str) -> None:
        with pytest.raises(AirgapViolationError, match="Invalid probe_filename"):
            ensure_airgap_exclude(tmp_path, probe_filename=bad_name)


class TestCompileIntentActionPlan:
    def test_fails_closed_on_non_mapping_audit_payload(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="audit_payload must be a Mapping"):
            compile_intent_action_plan(tmp_path, audit_payload=["not", "a", "mapping"], dry_run=True)  # type: ignore[arg-type]

    def test_fails_closed_on_non_sequence_requirements(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="requirements"):
            compile_intent_action_plan(
                tmp_path,
                audit_payload={"ok": True, "requirements": "not-a-sequence"},
                dry_run=True,
            )

    def test_fails_closed_on_failed_audit(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="failed audit"):
            compile_intent_action_plan(
                tmp_path,
                audit_payload={"ok": False, "error": "boom"},
                dry_run=True,
            )

    def test_fails_closed_on_missing_or_mismatched_corpus(self, tmp_path: Path) -> None:
        with pytest.raises(AirgapViolationError, match="without raw prompt corpus"):
            compile_intent_action_plan(
                tmp_path,
                audit_payload={"ok": True, "coverage": {"total_records": 3}, "requirements": []},
                raw_prompts=[],
                dry_run=True,
            )

        with pytest.raises(AirgapViolationError, match="Corpus mismatch"):
            compile_intent_action_plan(
                tmp_path,
                audit_payload={"ok": True, "coverage": {"total_records": 3}, "requirements": []},
                raw_prompts=["only one"],
                dry_run=True,
            )

    def test_fails_closed_on_missing_target_files(self, tmp_path: Path) -> None:
        payload = {
            "ok": True,
            "requirements": [
                {
                    "req_id": "req-1",
                    "title": "Missing targets",
                    "summary": "No target files provided.",
                    "verdict": "DROPPED",
                    "priority": "P1",
                    "target_files": [],
                    "receipts": [],
                }
            ],
        }
        with pytest.raises(ValueError, match="missing explicit target_files"):
            compile_intent_action_plan(tmp_path, audit_payload=payload, raw_prompts=[], dry_run=True)

    def test_fails_closed_on_path_traversal_target_file(self, tmp_path: Path) -> None:
        payload = {
            "ok": True,
            "requirements": [
                {
                    "req_id": "req-escape",
                    "title": "Escape repo",
                    "summary": "Should be rejected.",
                    "verdict": "DROPPED",
                    "priority": "P1",
                    "target_files": ["../outside.py"],
                    "receipts": [],
                }
            ],
        }
        with pytest.raises(ValueError, match="Path traversal not permitted|escapes repo_root"):
            compile_intent_action_plan(tmp_path, audit_payload=payload, raw_prompts=[], dry_run=True)

    def test_deterministic_ordering_across_repeated_runs(self, tmp_path: Path) -> None:
        payload = {
            "ok": True,
            "rejected_paths": ["zeta-approach", "alpha-approach"],
            "requirements": [
                {
                    "req_id": "req-b",
                    "title": "Beta feature",
                    "summary": "Net new beta module.",
                    "verdict": "DROPPED",
                    "priority": "P2",
                    "target_files": ["pkg_b/new_beta.py"],
                    "receipts": [],
                },
                {
                    "req_id": "req-a",
                    "title": "Alpha feature",
                    "summary": "Net new alpha module.",
                    "verdict": "DROPPED",
                    "priority": "P1",
                    "target_files": ["pkg_a/new_alpha.py"],
                    "receipts": [],
                },
            ],
        }
        res1 = compile_intent_action_plan(tmp_path, audit_payload=payload, raw_prompts=[], dry_run=True)
        res2 = compile_intent_action_plan(tmp_path, audit_payload=payload, raw_prompts=[], dry_run=True)

        assert res1["action_plan"]["rejected_paths"] == ["alpha-approach", "zeta-approach"]
        assert res1["action_plan"]["rejected_paths"] == res2["action_plan"]["rejected_paths"]

        req_ids_1 = [r["req_id"] for r in res1["action_plan"]["actionable_requirements"]]
        req_ids_2 = [r["req_id"] for r in res2["action_plan"]["actionable_requirements"]]
        assert req_ids_1 == ["req-a", "req-b"]
        assert req_ids_1 == req_ids_2

        slots_1 = [ln["slot"] for ln in res1["action_plan"]["lanes"]]
        slots_2 = [ln["slot"] for ln in res2["action_plan"]["lanes"]]
        assert slots_1 == slots_2

        conv_slots_1 = [c["slot"] for c in res1["execution_manifest"]["conversations"]]
        conv_slots_2 = [c["slot"] for c in res2["execution_manifest"]["conversations"]]
        assert conv_slots_1 == conv_slots_2
