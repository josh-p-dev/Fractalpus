"""Behavioral tests for governance SSOT contracts, peer-review blast-radius gating, and config invariants."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.planner_council import contract  # noqa: E402
from scripts import config_loader, peer_reviewer  # noqa: E402


# ---------------------------------------------------------------------------
# 1. fractalpus/planner_council/contract.py
# ---------------------------------------------------------------------------


def test_contract_loads_cleanly_under_isolated_stdlib() -> None:
    """contract.py must load under `python -I -S -B` with zero fractalpus.* or third-party imports."""
    contract_path = REPO_ROOT / "fractalpus" / "planner_council" / "contract.py"
    code = (
        "import importlib.util, sys; "
        f"spec = importlib.util.spec_from_file_location('plan_contract', {str(contract_path)!r}); "
        "mod = importlib.util.module_from_spec(spec); "
        "sys.modules['plan_contract'] = mod; "
        "spec.loader.exec_module(mod); "
        "bad = [k for k in sys.modules if k == 'fractalpus' or k.startswith('fractalpus.')]; "
        "assert not bad, f'Unexpected fractalpus imports: {bad}'; "
        "assert mod.FAST_PATH_MAX_CUMULATIVE_FILES == 20; "
        "assert callable(mod.resolve_fast_path_max_files)"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Isolated stdlib import failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"


def test_requires_plan_contract_allows_routine_10_file_single_module_fast_path() -> None:
    """A routine 10-file edit inside a single existing module stays on the fast path."""
    files = [f"fractalpus/intel/mod_{i}.py" for i in range(10)]
    assert contract.requires_plan_contract(files, repo_root=REPO_ROOT) is False


def test_resolve_fast_path_max_files_and_overlay(tmp_path: Path) -> None:
    """requires_plan_contract dynamically respects topology.sniper_max_files and .ops overlay."""
    (tmp_path / "fractalpus" / "intel").mkdir(parents=True)
    (tmp_path / "fractalpus.config.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 3}}),
        encoding="utf-8",
    )

    assert contract.resolve_fast_path_max_files(tmp_path) == 3

    three_files = [f"fractalpus/intel/f{i}.py" for i in range(3)]
    four_files = [f"fractalpus/intel/f{i}.py" for i in range(4)]

    assert contract.requires_plan_contract(three_files, repo_root=tmp_path) is False
    assert contract.requires_plan_contract(four_files, repo_root=tmp_path) is True

    # .ops/fractalpus.json overlay overrides base fractalpus.config.json
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 5}}),
        encoding="utf-8",
    )

    assert contract.resolve_fast_path_max_files(tmp_path) == 5
    five_files = [f"fractalpus/intel/f{i}.py" for i in range(5)]
    six_files = [f"fractalpus/intel/f{i}.py" for i in range(6)]
    assert contract.requires_plan_contract(five_files, repo_root=tmp_path) is False
    assert contract.requires_plan_contract(six_files, repo_root=tmp_path) is True


@pytest.mark.parametrize(
    ("label", "files", "kwargs"),
    [
        ("hooks_edit", ["hooks/guards/new_gate.py"], {"repo_root": REPO_ROOT}),
        (
            "native_hooks_edit",
            ["fractalpus-native/hooks/guards_extended.blood"],
            {"repo_root": REPO_ROOT},
        ),
        (
            "multi_module_edit",
            ["fractalpus/intel/a.py", "fractalpus/commands/b.py"],
            {"repo_root": REPO_ROOT},
        ),
        ("multi_lane_wave", ["fractalpus/intel/a.py"], {"repo_root": REPO_ROOT, "is_multi_lane": True}),
    ],
)
def test_requires_plan_contract_forces_contract_on_protected_and_coupled_scopes(
    label: str,
    files: list[str],
    kwargs: dict[str, Any],
) -> None:
    assert contract.requires_plan_contract(files, **kwargs) is True, f"Expected contract required for {label}"


def test_requires_plan_contract_forces_contract_on_new_organ(tmp_path: Path) -> None:
    """Introducing a new organ under fractalpus/ always requires a PlanContractV1."""
    assert contract.requires_plan_contract(["fractalpus/new_organ/__init__.py"], repo_root=tmp_path) is True


def test_requires_plan_contract_covers_all_github_workflows() -> None:
    """All CI workflows under .github/workflows/ (not just ci.yml) require a PlanContractV1."""
    assert contract.requires_plan_contract([".github/workflows/blood-ci.yml"], repo_root=REPO_ROOT) is True


def test_resolve_fast_path_max_files_reads_utf8_bom_configs(tmp_path: Path) -> None:
    """resolve_fast_path_max_files reads UTF-8 BOM fractalpus.config.json and .ops/fractalpus.json overlay."""
    (tmp_path / "fractalpus.config.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 4}}),
        encoding="utf-8-sig",
    )
    assert contract.resolve_fast_path_max_files(tmp_path) == 4

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 7}}),
        encoding="utf-8-sig",
    )
    assert contract.resolve_fast_path_max_files(tmp_path) == 7


# ---------------------------------------------------------------------------
# 2. scripts/peer_reviewer.py
# ---------------------------------------------------------------------------


def _fake_enabled_detection() -> dict[str, Any]:
    return {
        "max_passes_per_pr": 1,
        "skip_trivial_under_files": 4,
        "auto_leverage_when_enabled": True,
        "preferred_provider": "codex",
        "any_enabled": True,
        "any_available": True,
        "providers": {
            "codex": {
                "enabled": True,
                "cli": "codex",
                "cli_available": True,
                "available": True,
                "default_model": "test-codex-model",
                "effort": "auto",
            },
            "claude_code": {
                "enabled": False,
                "cli": "claude",
                "cli_available": False,
                "available": False,
                "default_model": None,
                "effort": "auto",
            },
        },
    }


def test_classify_diff_blast_radius_marks_docs_only() -> None:
    result = peer_reviewer.classify_diff_blast_radius(["README.md", "docs/guide.md"])
    assert result["is_doc_only"] is True
    assert result["is_high_blast_radius"] is False


def test_run_peer_review_skips_pure_docs_only_diff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(peer_reviewer, "detect_peer_reviewers", lambda cwd=None: _fake_enabled_detection())
    res = peer_reviewer.run_peer_review(
        tmp_path,
        diff_files=["README.md", "docs/guide.md"],
        force=False,
        dry_run=True,
    )
    assert res["status"] == "skipped_trivial_diff"
    assert res["skipped"] is True


@pytest.mark.parametrize(
    "path",
    [
        "hooks/guard_universal_safety.py",
        "fractalpus-native/hooks/guards_extended.blood",
        "fractalpus/bus/launch.py",
        "scripts/org_bus.py",
    ],
)
def test_run_peer_review_always_triggers_on_high_blast_radius_single_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    monkeypatch.setattr(peer_reviewer, "detect_peer_reviewers", lambda cwd=None: _fake_enabled_detection())
    res = peer_reviewer.run_peer_review(
        tmp_path,
        diff_files=[path],
        force=False,
        dry_run=True,
    )
    assert res["status"] == "dry_run"
    assert res["status"] != "skipped_trivial_diff"


def test_peer_reviewer_has_no_duplicate_raw_model_slug_literals() -> None:
    src = (REPO_ROOT / "scripts" / "peer_reviewer.py").read_text(encoding="utf-8")
    assert '"claude-opus-4-6"' not in src
    assert "'claude-opus-4-6'" not in src
    assert '"gpt-5.3-codex"' not in src
    assert "'gpt-5.3-codex'" not in src


def test_classify_diff_blast_radius_and_run_peer_review_for_toolchain_sha256sums(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SHA256SUMS.txt under fractalpus-native/toolchain/ is high blast radius, not doc-only, and never skipped."""
    target = "fractalpus-native/toolchain/SHA256SUMS.txt"
    blast = peer_reviewer.classify_diff_blast_radius([target])
    assert blast["is_high_blast_radius"] is True
    assert blast["is_doc_only"] is False

    monkeypatch.setattr(peer_reviewer, "detect_peer_reviewers", lambda cwd=None: _fake_enabled_detection())
    res = peer_reviewer.run_peer_review(
        tmp_path,
        diff_files=[target],
        force=False,
        dry_run=True,
    )
    assert res["status"] == "dry_run"
    assert res["skipped"] is False


def test_run_peer_review_propagates_astra_skip_meta_and_skips_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When invoke_astra_portable writes skipped meta_json and returns 0, run_peer_review propagates skip and writes no ledger entry."""

    from scripts import _sibling_loader

    astra_mod = _sibling_loader.load_sibling_module("invoke_astra_portable")

    def _fake_main(argv: list[str]) -> int:
        meta_idx = argv.index("--meta-json")
        meta_path = Path(argv[meta_idx + 1])
        meta_path.write_text(
            json.dumps({"skipped": True, "status": "skipped", "reason": "effort_router_skip"}),
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(peer_reviewer, "detect_peer_reviewers", lambda cwd=None: _fake_enabled_detection())
    monkeypatch.setattr(astra_mod, "main", _fake_main)

    res = peer_reviewer.run_peer_review(
        tmp_path,
        provider="codex",
        diff_files=["hooks/guard_universal_safety.py"],
        force=False,
        dry_run=False,
    )
    assert res["skipped"] is True
    assert res["status"] == "skipped"
    ledger_path = tmp_path / ".ops" / "peer_review_ledger.jsonl"
    assert not ledger_path.exists()


# ---------------------------------------------------------------------------
# 3. fractalpus.config.json
# ---------------------------------------------------------------------------


def test_fractalpus_config_json_invariants_and_parity() -> None:
    cfg_path = REPO_ROOT / "fractalpus.config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    assert isinstance(cfg, dict)
    assert cfg["planning"].get("speculative_fork_k") is None
    assert cfg["topology"]["sniper_max_files"] == 20
    assert cfg["cul"]["max_lease_ttl_sec"] == 3600

    parity = config_loader.check_config_defaults_parity(cfg)
    assert parity.get("ok") is True, f"check_config_defaults_parity failed: {parity}"

    validation = config_loader.validate_effective_config(cfg)
    assert validation.get("ok") is True, f"validate_effective_config failed: {validation}"


def test_shift10_founder_mandates_codified_and_zero_file_count_rot() -> None:
    """Verify the 3-Pillar Law, Standing Self-Ops Authority, Zero Verification Theater, and no file-count org caps."""
    for rel in ("rules/AGENTS.md", "pcp/base.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "3-Pillar Fractalpus Law" in text, f"Missing 3-Pillar Fractalpus Law in {rel}"
        assert "Programs (System-0)" in text and "Experience" in text, f"Incomplete 3-Pillar Law in {rel}"
        assert "sniper_max_files" not in text, f"File-count threshold leaked into {rel}"
        assert "<= 20 files" not in text and "<= 5 files" not in text, f"Numeric file-count cap in {rel}"

    for rel in ("rules/AGENTS.md", "skills/l0/SKILL.md", "skills/chief-of-staff/SKILL.md", "pcp/roles/chief_of_staff.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "Standing Self-Ops Authority" in text, f"Missing Standing Self-Ops Authority in {rel}"
        assert "Zero Verification Theater" in text, f"Missing Zero Verification Theater in {rel}"

    research_plan = (REPO_ROOT / "skills/research-plan/SKILL.md").read_text(encoding="utf-8")
    assert "3-Pillar Fractalpus Law" in research_plan
    assert "sniper_max_files" not in research_plan

