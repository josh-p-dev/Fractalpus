"""Regression tests for Astra Round-2 P1 findings on issue #4506.

Covers:
- B1-01: Omitted / negative / unknown / deferred answers never grant capabilities or auto-upgrade.
- B1-02: ``unlock-all`` and SessionStart notices preserve already-decided auto-upgrade denial.
- B1-03: ``deferred`` round-trips cleanly across schema, parser, day-0 consent, SessionStart, and CLI.
- B1-04: Locked strict read-modify-write aborts on OSError / malformed / non-object JSON without wiping config.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.consent_onboarding_cmd import (
    cmd_consent_onboarding,
    register_parser,
)
from fractalpus.onboarding.consent_discovery import (
    CONSENT_STATES,
    ORGAN_IDS,
    _parse_decisions_from_config,
    evaluate_session_start_consent,
    load_consent_decisions,
    run_day0_consent_discovery,
)
from fractalpus.onboarding_cells.auto_consent_flow import (
    get_auto_upgrade_status,
    record_auto_upgrade_decision,
    record_deferred_decisions,
    run_interactive_consent_switchboard,
    unlock_all_organs,
    write_pending_consent_marker,
)
from hooks import session_start, session_start_consent_and_memory


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    return repo


def _make_user_cfg(tmp_path: Path) -> Path:
    cfg = tmp_path / "user_home" / "config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    return cfg


def _make_input_fn(answers: list[str]):
    it = iter(answers)

    def _input(_prompt: str) -> str:
        return next(it)

    return _input


def _parse_cli(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)
    return parser.parse_args(argv)


# ---------------------------------------------------------------------------
# B1-01: Omitted / negative / unknown / deferred answers never grant
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("top_answer", "au_answer", "expected_state", "expected_au_decided"),
    [
        ("", "", "deferred", False),
        ("no", "decline", "declined", True),
        ("maybe", "later", "deferred", False),
        ("skip", "", "deferred", False),
    ],
    ids=["enter-enter", "no-decline", "maybe-later", "skip-enter"],
)
def test_b1_01_non_affirmative_answers_never_grant(
    tmp_path: Path,
    top_answer: str,
    au_answer: str,
    expected_state: str,
    expected_au_decided: bool,
) -> None:
    repo = _make_repo(tmp_path)
    user_cfg = _make_user_cfg(tmp_path)

    res = run_interactive_consent_switchboard(
        repo,
        user_config_path=user_cfg,
        input_fn=_make_input_fn([top_answer, au_answer]),
        print_fn=lambda _msg: None,
        env={},
    )

    assert res["prompted"] is True
    assert res["interrupted"] is False
    assert "granted" not in res["decided_organs"].values()

    decisions = load_consent_decisions(user_cfg)
    assert set(decisions.keys()) == set(ORGAN_IDS)
    assert all(dec.state == expected_state for dec in decisions.values())

    au = get_auto_upgrade_status(repo, user_config_path=user_cfg)
    assert au["enabled"] is False
    assert au["decided"] is expected_au_decided


def test_b1_01_explicit_affirmative_grants_all_and_enables_auto_upgrade(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    user_cfg = _make_user_cfg(tmp_path)

    res = run_interactive_consent_switchboard(
        repo,
        user_config_path=user_cfg,
        input_fn=_make_input_fn(["all", "yes"]),
        print_fn=lambda _msg: None,
        env={},
    )

    assert res["prompted"] is True
    assert res["auto_upgrade_set"] is True
    decisions = load_consent_decisions(user_cfg)
    assert set(decisions.keys()) == set(ORGAN_IDS)
    assert all(dec.state == "granted" for dec in decisions.values())

    au = get_auto_upgrade_status(repo, user_config_path=user_cfg)
    assert au["enabled"] is True
    assert au["decided"] is True


# ---------------------------------------------------------------------------
# B1-02: unlock-all preserves already-decided auto-upgrade denial
# ---------------------------------------------------------------------------


def test_b1_02_unlock_all_and_notices_preserve_auto_upgrade_denial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_repo(tmp_path)
    user_cfg = _make_user_cfg(tmp_path)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))

    record_auto_upgrade_decision(
        False,
        repo,
        user_config_path=user_cfg,
        apply_to_repo=True,
    )
    marker = write_pending_consent_marker(
        repo,
        reason="test_b1_02",
        user_config_path=user_cfg,
        env={},
    )
    assert marker["written"] is True
    assert marker["auto_upgrade_unasked"] is False

    notice_main = session_start._read_pending_consent_onboarding_notice(
        repo, repo / ".ops"
    )
    notice_cm = session_start_consent_and_memory._read_pending_consent_onboarding_notice(
        repo
    )
    for notice in (notice_main, notice_cm):
        assert "[CONSENT_ONBOARDING_DUE]" in notice
        assert "[auto_upgrade]" not in notice
        assert "--no-auto-upgrade" in notice
        assert "preserv" in notice.lower()

    res = unlock_all_organs(repo, user_config_path=user_cfg, env={})
    assert res["ok"] is True
    assert set(res["granted"]) == set(ORGAN_IDS)
    assert res["auto_upgrade"]["enabled"] is False
    assert res["auto_upgrade"]["decided"] is True
    assert res["auto_upgrade"].get("preserved") is True

    au_after = get_auto_upgrade_status(repo, user_config_path=user_cfg)
    assert au_after["enabled"] is False
    assert au_after["decided"] is True


def test_b1_02_cli_unlock_all_preserves_and_explicit_flags_override(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _make_repo(tmp_path)
    user_cfg = _make_user_cfg(tmp_path)

    record_auto_upgrade_decision(
        False,
        repo,
        user_config_path=user_cfg,
        apply_to_repo=True,
    )

    # Default CLI unlock-all preserves decided False.
    args_default = _parse_cli(
        [
            "consent-onboarding",
            "unlock-all",
            "--repo-root",
            str(repo),
            "--user-config",
            str(user_cfg),
        ]
    )
    assert cmd_consent_onboarding(args_default) == 0
    payload_default = json.loads(capsys.readouterr().out)
    assert payload_default["ok"] is True
    assert payload_default["auto_upgrade"]["enabled"] is False
    assert payload_default["auto_upgrade"]["decided"] is True

    # Explicit --enable-auto-upgrade overrides to True.
    args_enable = _parse_cli(
        [
            "consent-onboarding",
            "unlock-all",
            "--repo-root",
            str(repo),
            "--user-config",
            str(user_cfg),
            "--enable-auto-upgrade",
        ]
    )
    assert cmd_consent_onboarding(args_enable) == 0
    payload_enable = json.loads(capsys.readouterr().out)
    assert payload_enable["auto_upgrade"]["enabled"] is True
    assert get_auto_upgrade_status(repo, user_config_path=user_cfg)["enabled"] is True

    # Explicit --no-auto-upgrade sets False.
    args_disable = _parse_cli(
        [
            "consent-onboarding",
            "unlock-all",
            "--repo-root",
            str(repo),
            "--user-config",
            str(user_cfg),
            "--no-auto-upgrade",
        ]
    )
    assert cmd_consent_onboarding(args_disable) == 0
    payload_disable = json.loads(capsys.readouterr().out)
    assert payload_disable["auto_upgrade"]["enabled"] is False
    assert get_auto_upgrade_status(repo, user_config_path=user_cfg)["enabled"] is False


# ---------------------------------------------------------------------------
# B1-03: deferred round-trips cleanly across schema, parser, day-0, and CLI
# ---------------------------------------------------------------------------


def test_b1_03_deferred_round_trips_across_all_consent_layers(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert "deferred" in CONSENT_STATES

    repo = _make_repo(tmp_path)
    user_cfg = _make_user_cfg(tmp_path)

    # Custom: grant 1st, defer 2nd, decline 3rd, defer remaining, decline auto-upgrade.
    answers = ["custom", "g", "d", "n"] + ["d"] * (len(ORGAN_IDS) - 3) + ["n"]
    res = run_interactive_consent_switchboard(
        repo,
        user_config_path=user_cfg,
        input_fn=_make_input_fn(answers),
        print_fn=lambda _msg: None,
        env={},
    )
    assert res["prompted"] is True
    assert res["auto_upgrade_set"] is False

    granted_id = ORGAN_IDS[0]
    deferred_id = ORGAN_IDS[1]
    declined_id = ORGAN_IDS[2]
    other_deferred = ORGAN_IDS[3:]

    decisions = load_consent_decisions(user_cfg)
    assert set(decisions.keys()) == set(ORGAN_IDS)
    assert decisions[granted_id].state == "granted"
    assert decisions[deferred_id].state == "deferred"
    assert decisions[declined_id].state == "declined"
    for oid in other_deferred:
        assert decisions[oid].state == "deferred"

    raw_cfg: dict[str, Any] = json.loads(user_cfg.read_text(encoding="utf-8"))
    parsed, is_valid = _parse_decisions_from_config(raw_cfg)
    assert is_valid is True
    assert parsed[deferred_id].state == "deferred"

    day0 = run_day0_consent_discovery(
        repo,
        user_config_path=user_cfg,
        non_interactive=True,
        env={},
    )
    assert day0.fail_closed_reason is None
    assert granted_id in day0.activated_capabilities
    assert deferred_id in day0.denied_capabilities
    assert deferred_id not in day0.activated_capabilities
    assert declined_id in day0.denied_capabilities
    assert declined_id not in day0.activated_capabilities

    ss = evaluate_session_start_consent(repo, user_config_path=user_cfg, env={})
    pending_ids = {o.organ_id for o in ss.pending_organs}
    assert deferred_id not in pending_ids
    assert deferred_id in ss.already_decided_organs

    # CLI record --state deferred succeeds.
    args_rec = _parse_cli(
        [
            "consent-onboarding",
            "record",
            "--organ",
            granted_id,
            "--state",
            "deferred",
            "--repo-root",
            str(repo),
            "--user-config",
            str(user_cfg),
        ]
    )
    assert cmd_consent_onboarding(args_rec) == 0
    rec_out = json.loads(capsys.readouterr().out)
    assert rec_out["organ_id"] == granted_id
    assert rec_out["state"] == "deferred"
    assert load_consent_decisions(user_cfg)[granted_id].state == "deferred"


# ---------------------------------------------------------------------------
# B1-04: Locked strict read-modify-write aborts instead of wiping config
# ---------------------------------------------------------------------------


def test_b1_04_permission_error_aborts_without_wiping_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_repo(tmp_path)
    user_cfg = _make_user_cfg(tmp_path)
    seed_bytes = json.dumps({"unrelated_setting": {"keep": True}}, indent=2).encode("utf-8")
    user_cfg.write_bytes(seed_bytes)

    orig_read_text = Path.read_text
    target_resolved = user_cfg.resolve()

    def _failing_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.resolve() == target_resolved:
            raise PermissionError("simulated read failure")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _failing_read_text)

    with pytest.raises(PermissionError, match="simulated read failure"):
        record_auto_upgrade_decision(
            False,
            repo,
            user_config_path=user_cfg,
            apply_to_repo=False,
        )
    assert user_cfg.read_bytes() == seed_bytes

    with pytest.raises(PermissionError, match="simulated read failure"):
        record_deferred_decisions([ORGAN_IDS[0]], user_config_path=user_cfg)
    assert user_cfg.read_bytes() == seed_bytes


@pytest.mark.parametrize(
    "bad_payload",
    [b"{not valid json", b"[1, 2, 3]"],
    ids=["malformed-json", "non-object-json"],
)
def test_b1_04_corrupt_or_non_object_json_aborts_without_wiping_config(
    tmp_path: Path,
    bad_payload: bytes,
) -> None:
    repo = _make_repo(tmp_path)
    user_cfg = _make_user_cfg(tmp_path)
    user_cfg.write_bytes(bad_payload)

    with pytest.raises(ValueError):
        record_auto_upgrade_decision(
            False,
            repo,
            user_config_path=user_cfg,
            apply_to_repo=False,
        )
    assert user_cfg.read_bytes() == bad_payload

    with pytest.raises(ValueError):
        record_deferred_decisions([ORGAN_IDS[0]], user_config_path=user_cfg)
    assert user_cfg.read_bytes() == bad_payload


def test_b1_04_missing_config_file_still_creates_cleanly(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    user_cfg = tmp_path / "fresh_dir" / "config.json"
    assert not user_cfg.exists()

    record_deferred_decisions([ORGAN_IDS[0]], user_config_path=user_cfg)
    assert user_cfg.is_file()
    assert load_consent_decisions(user_cfg)[ORGAN_IDS[0]].state == "deferred"

    user_cfg_au = tmp_path / "fresh_dir_au" / "config.json"
    assert not user_cfg_au.exists()
    res = record_auto_upgrade_decision(
        False,
        repo,
        user_config_path=user_cfg_au,
        apply_to_repo=False,
    )
    assert res["enabled"] is False
    assert res["decided"] is True
    assert user_cfg_au.is_file()
