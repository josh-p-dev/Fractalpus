"""Unit tests for HD-3 (#9257): monotonic version and epoch-replay downgrade verifier."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from fractalpus.upgrade_cells.monotonic_guard import (
    verify_monotonic_version_and_epoch,
)
from fractalpus.upgrade_cells.monotonic_version_downgrade_verifier import (
    compare_strict_semver,
    parse_strict_semver,
    validate_epoch,
    verify_upgrade_monotonicity,
    verify_version_epoch_transition,
)

_HEX_96_RE = re.compile(r"^[0-9a-f]{96}$")


@pytest.mark.parametrize(
    ("current_ver", "target_ver", "cur_epoch", "tgt_epoch"),
    [
        ("1.0.0", "2.0.0", 1, 1),
        ("1.2.3", "1.3.0", 5, 6),
        ("1.2.3", "1.2.4", 0, 1),
        ("v1.2.3-rc1", "v1.2.3", 10, 10),
        ("1.2.3-alpha.1", "1.2.3-beta.2", 3, 4),
        ("1.2.3-alpha.2", "1.2.3-alpha.10", 1, 1),
    ],
)
def test_forward_semver_and_epoch_upgrades_allowed(
    current_ver: str,
    target_ver: str,
    cur_epoch: int,
    tgt_epoch: int,
) -> None:
    result = verify_version_epoch_transition(
        current_ver,
        target_ver,
        current_epoch=cur_epoch,
        target_epoch=tgt_epoch,
    )
    assert result.allow is True
    assert result.decision == "allow_upgrade"
    assert result.is_downgrade is False
    assert result.is_prerelease_skew is False
    assert result.is_epoch_replay is False
    assert _HEX_96_RE.match(result.receipt_sha384)


def test_equal_version_idempotency() -> None:
    same = verify_version_epoch_transition(
        "2.1.0",
        "2.1.0",
        current_epoch=7,
        target_epoch=7,
    )
    assert same.allow is True
    assert same.decision == "no_op_same_version"

    adv = verify_version_epoch_transition(
        "2.1.0",
        "2.1.0",
        current_epoch=7,
        target_epoch=8,
    )
    assert adv.allow is True
    assert adv.decision == "idempotent_epoch_advance"


@pytest.mark.parametrize(
    ("current_ver", "target_ver", "expected_decision", "expect_skew"),
    [
        ("2.0.0", "1.9.9", "reject_downgrade", False),
        ("1.3.0", "1.2.9", "reject_downgrade", False),
        ("1.2.4", "1.2.3", "reject_downgrade", False),
        ("1.2.3", "1.2.3-rc1", "reject_prerelease_skew", True),
        ("1.2.3-beta.2", "1.2.3-alpha.1", "reject_prerelease_skew", True),
        ("1.2.3-alpha.10", "1.2.3-alpha.2", "reject_prerelease_skew", True),
    ],
)
def test_semver_downgrade_and_prerelease_skew_rejected(
    current_ver: str,
    target_ver: str,
    expected_decision: str,
    expect_skew: bool,
) -> None:
    blocked = verify_version_epoch_transition(
        current_ver,
        target_ver,
        current_epoch=5,
        target_epoch=5,
    )
    assert blocked.allow is False
    assert blocked.decision == expected_decision
    assert blocked.is_downgrade is True
    assert blocked.is_prerelease_skew is expect_skew

    overridden = verify_version_epoch_transition(
        current_ver,
        target_ver,
        current_epoch=5,
        target_epoch=5,
        exact_tag=True,
    )
    assert overridden.allow is True
    assert overridden.decision == "exact_tag_override"
    assert overridden.is_downgrade is True


def test_epoch_replay_rejected_and_exact_tag_override() -> None:
    same_ver_stale = verify_version_epoch_transition(
        "1.2.3",
        "1.2.3",
        current_epoch=10,
        target_epoch=9,
    )
    assert same_ver_stale.allow is False
    assert same_ver_stale.decision == "reject_epoch_replay"
    assert same_ver_stale.is_epoch_replay is True

    newer_ver_stale = verify_version_epoch_transition(
        "1.2.3",
        "1.3.0",
        current_epoch=10,
        target_epoch=9,
    )
    assert newer_ver_stale.allow is False
    assert newer_ver_stale.decision == "reject_epoch_replay"
    assert newer_ver_stale.is_epoch_replay is True

    overridden = verify_version_epoch_transition(
        "1.2.3",
        "1.3.0",
        current_epoch=10,
        target_epoch=9,
        exact_tag=True,
    )
    assert overridden.allow is True
    assert overridden.decision == "exact_tag_override"
    assert overridden.is_epoch_replay is True


@pytest.mark.parametrize("bad_epoch", [-1, True, False, 1.5, "1", None])
def test_invalid_epochs_fail_closed(bad_epoch: object) -> None:
    ok, val, err = validate_epoch(bad_epoch)
    assert ok is False
    assert val is None
    assert err

    res = verify_version_epoch_transition(
        "1.0.0",
        "1.1.0",
        current_epoch=bad_epoch,
        target_epoch=2,
    )
    assert res.allow is False
    assert res.decision == "reject_invalid_epoch"

    res_override = verify_version_epoch_transition(
        "1.0.0",
        "1.1.0",
        current_epoch=1,
        target_epoch=bad_epoch,
        exact_tag=True,
    )
    assert res_override.allow is False
    assert res_override.decision == "reject_invalid_epoch"


@pytest.mark.parametrize("bad_ver", ["", "   ", "1.2", "abc", "1.2.3-01", "01.2.3"])
def test_malformed_semver_fail_closed(bad_ver: str) -> None:
    assert parse_strict_semver(bad_ver) is None
    res = verify_version_epoch_transition(
        "1.0.0",
        bad_ver,
        current_epoch=1,
        target_epoch=2,
    )
    assert res.allow is False
    assert res.decision == "block_unparseable_version"


def test_deterministic_sha384_receipt_and_change_sensitivity() -> None:
    first = verify_version_epoch_transition(
        "1.0.0",
        "1.1.0",
        current_epoch=2,
        target_epoch=3,
    )
    second = verify_version_epoch_transition(
        "1.0.0",
        "1.1.0",
        current_epoch=2,
        target_epoch=3,
    )
    changed = verify_version_epoch_transition(
        "1.0.0",
        "1.1.1",
        current_epoch=2,
        target_epoch=3,
    )
    assert _HEX_96_RE.match(first.receipt_sha384)
    assert first.receipt_sha384 == second.receipt_sha384
    assert first.receipt_sha384 != changed.receipt_sha384


def test_strict_semver_comparison_ignores_build_metadata() -> None:
    a = parse_strict_semver("1.2.3+build.1")
    b = parse_strict_semver("1.2.3+build.2")
    assert a is not None and b is not None
    assert compare_strict_semver(a, b) == 0


def test_upgrade_monotonicity_with_fake_git_runner(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    marker_dir = plugins_dir / "fractalpus"
    marker_dir.mkdir(parents=True)
    active_sha = "aaaaaaa111111111111111111111111111111111"
    older_sha = "bbbbbbb222222222222222222222222222222222"
    (marker_dir / ".fractalpus-managed").write_text(
        json.dumps({"commit_sha": active_sha}),
        encoding="utf-8",
    )

    def _fake_git(_repo: Path, *args: str) -> object:
        class _Res:
            def __init__(self, rc: int, out: str = "") -> None:
                self.returncode = rc
                self.stdout = out
                self.stderr = ""

        if args == ("merge-base", "--is-ancestor", older_sha, active_sha):
            return _Res(0)
        if args == ("rev-parse", "HEAD"):
            return _Res(0, active_sha + "\n")
        return _Res(1)

    receipt = verify_upgrade_monotonicity(
        "1.0.0",
        "1.1.0",
        current_epoch=1,
        target_epoch=2,
        repo_root=tmp_path,
        plugins_dir=plugins_dir,
        target_commit_sha=older_sha,
        target_ref="v1.1.0",
        git_runner=_fake_git,
    )
    assert receipt.allow is False
    assert receipt.strict_ancestor_downgrade is True
    assert receipt.decision == "chain_local_main"
    assert _HEX_96_RE.match(receipt.receipt_sha384)


def test_monotonic_guard_thin_delegation_helper() -> None:
    payload = verify_monotonic_version_and_epoch(
        "1.0.0",
        "1.0.1",
        current_epoch=4,
        target_epoch=4,
    )
    assert payload["allow"] is True
    assert payload["decision"] == "allow_upgrade"
    assert _HEX_96_RE.match(payload["receipt_sha384"])
