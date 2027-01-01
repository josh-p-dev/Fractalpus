"""Behavioral parity tests for FA-3 #8886 strangler-fig extraction.

Covers:
- Direct helper behavior in ``fractalpus.strangler_cells.release_and_composer_helpers``
- Delegated public entrypoints in ``fractalpus.release_train.compat_shim`` and
  ``fractalpus.smartscripts.auto_composer``
- Zero circular imports regardless of import order
- Measurable LOC shrinkage of both monoliths relative to ``origin/main``
"""

from __future__ import annotations

import graphlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.release_train import compat_shim
from fractalpus.smartscripts import auto_composer
from fractalpus.strangler_cells import release_and_composer_helpers as rc_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_resolve_native_blood_asset_name_parity() -> None:
    cases = [
        ("windows", "AMD64", "fractalpus-native-windows-x86_64.exe"),
        ("win32", "x86_64", "fractalpus-native-windows-x86_64.exe"),
        ("darwin", "arm64", "fractalpus-native-macos-arm64"),
        ("linux", "x86_64", "fractalpus-native-linux-x86_64"),
        ("linux", "aarch64", "fractalpus-native-linux-arm64"),
        ("linux", "riscv64", None),
        ("freebsd", "amd64", None),
    ]
    for system, machine, expected in cases:
        direct = rc_helpers.resolve_native_blood_asset_name(system, machine)
        delegated = compat_shim.resolve_native_blood_asset_name(system, machine)
        assert direct == expected
        assert delegated == direct


def test_check_markdown_fences_parity(tmp_path: Path) -> None:
    missing = tmp_path / "missing.md"
    assert compat_shim._check_markdown_fences(missing) == rc_helpers.check_markdown_fences(missing)
    assert compat_shim._check_markdown_fences(missing)["balanced"] is True

    balanced = tmp_path / "balanced.md"
    balanced.write_text("# title\n```py\nprint(1)\n```\n", encoding="utf-8")
    res_bal = compat_shim._check_markdown_fences(balanced)
    assert res_bal == rc_helpers.check_markdown_fences(balanced)
    assert res_bal["balanced"] is True
    assert res_bal["fence_count"] == 2

    unbalanced = tmp_path / "unbalanced.md"
    unbalanced.write_text("# title\n```py\nprint(1)\n", encoding="utf-8")
    res_unbal = compat_shim._check_markdown_fences(unbalanced)
    assert res_unbal["balanced"] is False
    assert res_unbal["fence_count"] == 1


def test_parse_commits_and_age_helpers_parity() -> None:
    log_output = (
        "aaa111\x1f1000\x1f2026-01-01T00:00:00Z\x1ffix(core): handle edge case\n"
        "bbb222\x1f2000\x1f2026-01-01T00:16:40Z\x1ffeat(ui): add panel\n"
        "ccc333\x1f3000\x1f2026-01-01T00:33:20Z\x1fchore: bump deps\n"
        "malformed_line\n"
        "ddd444\x1fnotanint\x1f2026-01-01T00:00:00Z\x1ffix: bad epoch"
    )
    direct_commits = rc_helpers.parse_commits(log_output)
    delegated_commits = compat_shim.parse_commits(log_output)
    assert delegated_commits == direct_commits
    assert len(delegated_commits) == 3

    fix_direct = rc_helpers.compute_oldest_verified_fix_missing(direct_commits, now_epoch=4600.0)
    fix_delegated = compat_shim.compute_oldest_verified_fix_missing(delegated_commits, now_epoch=4600.0)
    assert fix_delegated == fix_direct
    assert fix_delegated is not None
    assert fix_delegated["sha"] == "aaa111"
    assert fix_delegated["age_hours"] == 1.0

    uf_direct = rc_helpers.compute_unreleased_user_facing_age(direct_commits, now_epoch=4600.0)
    uf_delegated = compat_shim.compute_unreleased_user_facing_age(delegated_commits, now_epoch=4600.0)
    assert uf_delegated == uf_direct
    assert uf_delegated["count"] == 2
    assert uf_delegated["oldest_sha"] == "aaa111"

    assert compat_shim.compute_oldest_verified_fix_missing([]) is None
    assert compat_shim.compute_unreleased_user_facing_age([])["count"] == 0


def test_compute_readiness_and_blockers_and_summary_parity() -> None:
    kwargs = {
        "is_dirty": False,
        "pyproject_version": "1.2.3",
        "latest_tag": "v1.2.3",
        "ahead_by": 0,
        "oldest_fix_missing": None,
    }
    direct = rc_helpers.compute_readiness_and_blockers(**kwargs)
    delegated = compat_shim.compute_readiness_and_blockers(**kwargs)
    assert delegated == direct
    assert delegated["ready"] is True
    assert delegated["verdict"] == "ready"

    blocked_kwargs = {
        "is_dirty": True,
        "pyproject_version": "1.2.4",
        "latest_tag": "v1.2.3",
        "ahead_by": 2,
        "behind_by": 1,
        "oldest_fix_missing": {"sha": "abc", "subject": "fix: bug"},
        "target_version": "1.2.4",
    }
    blocked = compat_shim.compute_readiness_and_blockers(**blocked_kwargs)
    assert blocked == rc_helpers.compute_readiness_and_blockers(**blocked_kwargs)
    assert blocked["ready"] is False
    assert blocked["verdict"] == "blocked"
    assert blocked["blockers"] == [
        "Working tree has uncommitted changes.",
        "Version mismatch: pyproject.toml is 1.2.4 but latest tag is v1.2.3.",
        "Current ref is ahead of latest tag by 2 commit(s).",
        "Current ref is behind latest tag by 1 commit(s).",
        "Unreleased fix commit present: abc (fix: bug).",
    ]

    report = {
        "repo_root": "/repo",
        "base_ref": "origin/main",
        "latest_tag": "v1.2.3",
        "commits_since_tag_count": 2,
        "readiness_and_blockers": blocked,
        "artifact_identity": {"aligned": False, "ahead_by": 2, "wheel": {"matches_public": True}},
        "unreleased_user_facing_age": {"count": 1, "age_days": 0.5},
        "target_version": "1.2.4",
    }
    summary = compat_shim._format_summary(report)
    assert summary == rc_helpers.format_release_status_summary(report)
    assert "verdict: blocked" in summary
    assert "wheel_matches_public: True" in summary


def test_parse_sha256sums_and_safe_filename_parity(tmp_path: Path) -> None:
    assert compat_shim._is_safe_artifact_filename("wheel.whl") is True
    assert compat_shim._is_safe_artifact_filename("../evil") is False
    assert compat_shim._is_safe_artifact_filename("sub/file") is False

    digest = "a" * 64
    sha_file = tmp_path / "SHA256SUMS.txt"
    sha_file.write_text(f"{digest}  *artifact.bin\n", encoding="utf-8")
    assert compat_shim._parse_sha256sums(sha_file) == rc_helpers.parse_sha256sums(sha_file)
    entries, err = compat_shim._parse_sha256sums(sha_file)
    assert err is None
    assert entries == {"artifact.bin": digest}


def test_auto_composer_pure_helpers_parity() -> None:
    toks = auto_composer._tokenize("Run code-review and Git diff!")
    assert toks == rc_helpers.tokenize_goal_text(
        "Run code-review and Git diff!",
        token_re=auto_composer._TOKEN_RE,
        stopwords=auto_composer._STOPWORDS,
    )
    assert "code-review" in toks
    assert "review" in toks
    assert "git" in toks

    assert auto_composer._require_finite_float(None, "score", default=0.5) == 0.5
    assert auto_composer._require_finite_float(3, "score") == 3.0
    with pytest.raises(ValueError, match="finite"):
        auto_composer._require_finite_float(float("nan"), "score")
    with pytest.raises(ValueError, match="non-negative"):
        auto_composer._require_finite_float(-1.0, "score", allow_negative=False)

    assert auto_composer._validate_save_slug("my-plan_v1") == "my-plan_v1"
    with pytest.raises(ValueError, match="path separators"):
        auto_composer._validate_save_slug("../escape")

    s1_node = {"id": "check", "kind": "jev_s1", "spec": {"wire_type": "noul", "sanitizes_taint": True}}
    assert auto_composer._lower_step_to_depot_expr(s1_node) == rc_helpers.lower_step_to_depot_expr(s1_node)
    call_node = {"id": "fetch", "pack_id": "gh_fetch", "taint": "untrusted_external"}
    assert auto_composer._lower_step_to_depot_expr(call_node)["op"] == "pipe"

    nodes = [
        {"id": "b", "depends_on": ["a"]},
        {"id": "a"},
        {"id": "c", "depends_on": ["a"]},
    ]
    layers = auto_composer._topo_layers_from_nodes(nodes)
    assert layers == rc_helpers.topo_layers_from_nodes(nodes)
    assert [[n["id"] for n in layer] for layer in layers] == [["a"], ["b", "c"]]

    with pytest.raises(graphlib.CycleError):
        auto_composer._topo_layers_from_nodes(
            [{"id": "x", "depends_on": ["y"]}, {"id": "y", "depends_on": ["x"]}]
        )

    redirect = {"smartscript_id": "ci-unblock", "occurrences": 3, "gear_mix": "S0+S1+S2"}
    rendered = auto_composer.format_use_smartscript_redirect(redirect)
    assert rendered == rc_helpers.format_use_smartscript_redirect(redirect)
    assert "[USE-SMARTSCRIPT]" in rendered
    assert "3x" in rendered


@pytest.mark.parametrize(
    "order",
    [
        (
            "fractalpus.strangler_cells.release_and_composer_helpers",
            "fractalpus.release_train.compat_shim",
            "fractalpus.smartscripts.auto_composer",
        ),
        (
            "fractalpus.release_train.compat_shim",
            "fractalpus.smartscripts.auto_composer",
            "fractalpus.strangler_cells.release_and_composer_helpers",
        ),
        (
            "fractalpus.smartscripts.auto_composer",
            "fractalpus.strangler_cells.release_and_composer_helpers",
            "fractalpus.release_train.compat_shim",
        ),
    ],
)
def test_zero_circular_imports_any_order(order: tuple[str, str, str]) -> None:
    code = "; ".join(f"import {mod}" for mod in order)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, f"Import order {order} failed: {proc.stderr}"


def test_monoliths_measurably_shrunk_vs_origin_main() -> None:
    for rel_path in (
        "fractalpus/release_train/compat_shim.py",
        "fractalpus/smartscripts/auto_composer.py",
    ):
        proc = subprocess.run(
            ["git", "show", f"origin/main:{rel_path}"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            pytest.skip(f"origin/main not available for {rel_path}")
        base_loc = len(proc.stdout.splitlines())
        current_loc = len((REPO_ROOT / rel_path).read_text(encoding="utf-8").splitlines())
        assert current_loc < base_loc, f"{rel_path} did not shrink ({current_loc} >= {base_loc})"
        assert re.fullmatch(r"\d+", str(base_loc - current_loc))
