"""Behavioral & regression tests for the Amdahl-aware epic wave partitioner,
disjoint glob math, squad blueprint disjointness validation, and speciation engine.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.architect import (
    format_partition_summary,
    partition_epic_wave,
)
from fractalpus.specialization import (
    SpecializationStore,
    SquadBlueprintV1,
    SquadMemberV1,
    evolve_and_select_squad,
    evolve_store_live,
)
from fractalpus.specialization._helpers import (
    _globs_overlap,
    _verify_disjoint_globs,
    partition_files_into_disjoint_globs,
    validate_all_registered_squads,
    validate_squad_blueprint_disjointness,
)
from fractalpus.squads.speciation_engine import SpeciationEngine


def _write_file(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _init_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init"],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@fractalpus.local"],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Fractalpus Test"],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
    )


def _git_commit_all(root: Path, message: str) -> None:
    subprocess.run(
        ["git", "add", "-A"],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", message],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
    )


def _extract_lanes(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("lanes", "conversations"):
        val = manifest.get(key)
        if isinstance(val, list) and val:
            return val
    return []


def _extract_all_lane_globs(lane: dict[str, Any]) -> list[str]:
    globs = lane.get("owned_globs") or lane.get("globs") or ()
    return [str(g) for g in globs if str(g).strip()]


def _assert_manifest_strictly_disjoint(
    manifest: dict[str, Any],
    expected_files: set[str] | None = None,
) -> list[dict[str, Any]]:
    assert manifest.get("disjoint_verified") is True
    assert manifest.get("overlap_count") == 0

    lanes = _extract_lanes(manifest)
    assert lanes, "Expected at least one partitioned lane in manifest"

    # Verify pairwise glob disjointness across 100% of cross-lane glob pairs
    for i, lane_a in enumerate(lanes):
        globs_a = _extract_all_lane_globs(lane_a)
        for j in range(i + 1, len(lanes)):
            globs_b = _extract_all_lane_globs(lanes[j])
            for ga in globs_a:
                for gb in globs_b:
                    assert _globs_overlap(ga, gb) is False, (
                        f"Cross-lane glob overlap between lane {i} ({ga!r}) and lane {j} ({gb!r})"
                    )

    if expected_files is not None:
        covered: set[str] = set()
        for lane in lanes:
            for f in lane.get("files") or ():
                covered.add(str(f).replace("\\", "/").lstrip("./"))
        norm_expected = {f.replace("\\", "/").lstrip("./") for f in expected_files}
        assert norm_expected.issubset(covered), (
            f"Missing target files from lane union: {sorted(norm_expected - covered)}"
        )

    return lanes


def _make_member(slot_suffix: str, base_role: str, globs: tuple[str, ...]) -> SquadMemberV1:
    return SquadMemberV1(
        slot_suffix=slot_suffix,
        base_role=base_role,
        overlay_id=f"ov_{slot_suffix}",
        domain_focus=slot_suffix,
        owned_globs=globs,
        level="worker",
        instructions_delta="Follow strict disjoint file ownership and run targeted verification.",
    )


def _make_blueprint(
    squad_id: str,
    members: tuple[SquadMemberV1, ...],
) -> SquadBlueprintV1:
    return SquadBlueprintV1(
        squad_id=squad_id,
        version="1.0",
        domain_signature=squad_id,
        task_families=("general",),
        state="SHADOW_EVAL",
        topology_mode="horizontal_vertical",
        members=members,
    )


# ---------------------------------------------------------------------------
# 1. Multi-subsystem >15-file epic wave partitioning
# ---------------------------------------------------------------------------


def test_partition_epic_wave_multi_subsystem_over_15_files(tmp_path: Path) -> None:
    repo = tmp_path / "multi_epic"
    files = [
        # Mixed-depth docs & scripts
        "docs/guide.md",
        "docs/archive/old.md",
        "scripts/cli.py",
        "scripts/sub/helper.py",
        # Independent Python subsystems
        "auth/tokens.py",
        "auth/sessions.py",
        "billing/invoices.py",
        "billing/ledger.py",
        # TypeScript web subsystem
        "web/components/App.ts",
        "web/components/Button.ts",
        # Rust crate subsystem
        "crates/engine/Cargo.toml",
        "crates/engine/src/lib.rs",
        "crates/engine/src/math.rs",
        # Go router subsystem
        "pkg/router/go.mod",
        "pkg/router/routes.go",
        "pkg/router/handler.go",
        # Additional subsystem
        "analytics/events.py",
        "analytics/exporter.py",
    ]
    for rel in files:
        if rel.endswith(".py"):
            _write_file(repo, rel, "def run():\n    return True\n")
        elif rel.endswith(".rs"):
            _write_file(repo, rel, "pub fn compute() -> i32 { 42 }\n")
        elif rel.endswith(".go"):
            _write_file(repo, rel, "package router\nfunc Handle() {}\n")
        elif rel.endswith(".ts"):
            _write_file(repo, rel, "export const value = 1;\n")
        else:
            _write_file(repo, rel, f"# {rel}\n")

    manifest = partition_epic_wave(repo, target_files=files, epic_issue=42)

    assert manifest["is_epic_wave"] is True
    assert manifest["file_count"] >= 15
    assert manifest["overlap_count"] == 0
    assert manifest["disjoint_verified"] is True

    lanes = _assert_manifest_strictly_disjoint(manifest, expected_files=set(files))
    assert len(lanes) >= 4

    summary = format_partition_summary(manifest)
    assert isinstance(summary, str) and summary.strip()


# ---------------------------------------------------------------------------
# 2. Scalability: 100+ files across 25+ independent subsystems (#unlimited)
# ---------------------------------------------------------------------------


def test_partition_epic_wave_scalability_100_plus_files(tmp_path: Path) -> None:
    repo = tmp_path / "scale_repo"
    files: list[str] = []
    for i in range(25):
        base = f"services/svc_{i:02d}"
        for j in range(4):
            rel = f"{base}/part_{j}.py"
            _write_file(repo, rel, f"def svc_{i}_{j}():\n    return {i * 10 + j}\n")
            files.append(rel)

    # Mixed-depth extras to reach 105 files
    extras = [
        "docs/overview.md",
        "docs/archive/legacy.md",
        "scripts/deploy.py",
        "scripts/sub/check.py",
        "README.md",
    ]
    for rel in extras:
        _write_file(repo, rel, f"# {rel}\n")
        files.append(rel)

    assert len(files) >= 105
    manifest = partition_epic_wave(repo, target_files=files)

    assert manifest["is_epic_wave"] is True
    assert manifest["file_count"] == len(files)
    lane_count = manifest.get("lane_count") or len(_extract_lanes(manifest))
    assert lane_count >= 20, f"Expected >=20 disjoint lanes for 25 subsystems, got {lane_count}"

    _assert_manifest_strictly_disjoint(manifest, expected_files=set(files))


# ---------------------------------------------------------------------------
# 3. Monolith hub detection & Strangler-Fig pre-split recommendations
# ---------------------------------------------------------------------------


def test_partition_epic_wave_monolith_hub_strangler_recommendations(tmp_path: Path) -> None:
    repo = tmp_path / "hub_repo"
    funcs = "\n".join(
        f"def handler_{i}(x):\n    return x + {i}\n" for i in range(28)
    )
    branches = "\n".join(
        f"    {'if' if i == 0 else 'elif'} cmd == 'cmd_{i}':\n        return handler_{i}(payload)"
        for i in range(28)
    )
    table_entries = "\n".join(
        f"    'cmd_{i}': handler_{i}," for i in range(28)
    )
    hub_code = (
        f"{funcs}\n\n"
        f"DISPATCH = {{\n{table_entries}\n}}\n\n"
        f"def dispatch(cmd, payload):\n{branches}\n    return None\n"
    )
    _write_file(repo, "core/hub.py", hub_code)

    subsystems = [
        "sub_alpha",
        "sub_beta",
        "sub_gamma",
        "sub_delta",
        "sub_epsilon",
        "sub_zeta",
    ]
    all_files = ["core/hub.py"]
    for sub in subsystems:
        caller = f"{sub}/caller.py"
        _write_file(
            repo,
            caller,
            "from core.hub import dispatch\n\ndef run(payload):\n    return dispatch('cmd_0', payload)\n",
        )
        all_files.append(caller)
        extra = f"{sub}/util.py"
        _write_file(repo, extra, "def helper(v):\n    return v\n")
        all_files.append(extra)

    manifest = partition_epic_wave(repo, target_files=all_files, min_epic_files=5)
    recs = manifest.get("strangler_recommendations") or []
    assert recs, "Expected strangler_recommendations to flag the monolith hub"

    hub_rec = next(
        (r for r in recs if "hub.py" in str(r.get("file", "") or r.get("path", "") or r)),
        recs[0],
    )
    assert hub_rec.get("proposed_cells"), f"Expected non-empty proposed_cells in {hub_rec}"
    assert hub_rec.get("plan"), f"Expected non-empty plan in {hub_rec}"

    lanes = _assert_manifest_strictly_disjoint(manifest, expected_files=set(all_files))
    assert len(lanes) >= 3


# ---------------------------------------------------------------------------
# 4. Coupling cohesion (AST imports + git co-modification)
# ---------------------------------------------------------------------------


def test_partition_epic_wave_coupling_cohesion_ast_and_git(tmp_path: Path) -> None:
    repo = tmp_path / "coupling_repo"
    _init_git_repo(repo)

    _write_file(
        repo,
        "alpha/engine.py",
        "from beta import adapter\n\ndef compute(x):\n    return adapter.adapt(x) + 1\n",
    )
    _write_file(
        repo,
        "beta/adapter.py",
        "from alpha import engine\n\ndef adapt(x):\n    return x * 2\n\ndef roundtrip(x):\n    return engine.compute(x)\n",
    )
    _write_file(repo, "gamma/service.py", "def serve():\n    return 'gamma'\n")
    _write_file(repo, "delta/worker.py", "def work():\n    return 'delta'\n")
    _git_commit_all(repo, "initial commit")

    # Co-modify alpha/engine.py and beta/adapter.py across 3 additional commits
    for idx in range(2, 5):
        _write_file(
            repo,
            "alpha/engine.py",
            f"from beta import adapter\n\ndef compute(x):\n    return adapter.adapt(x) + {idx}\n",
        )
        _write_file(
            repo,
            "beta/adapter.py",
            f"from alpha import engine\n\ndef adapt(x):\n    return x * {idx + 1}\n\n"
            f"def roundtrip(x):\n    return engine.compute(x)\n",
        )
        _git_commit_all(repo, f"co-modify alpha and beta #{idx}")

    target_files = [
        "alpha/engine.py",
        "beta/adapter.py",
        "gamma/service.py",
        "delta/worker.py",
    ]
    manifest = partition_epic_wave(repo, target_files=target_files, min_epic_files=3)
    lanes = _assert_manifest_strictly_disjoint(manifest, expected_files=set(target_files))

    file_to_lane: dict[str, int] = {}
    for idx, lane in enumerate(lanes):
        for f in lane.get("files") or ():
            file_to_lane[str(f).replace("\\", "/").lstrip("./")] = idx

    assert file_to_lane["alpha/engine.py"] == file_to_lane["beta/adapter.py"], (
        "Tightly coupled AST + co-modified files should cluster into the same lane"
    )
    assert file_to_lane["gamma/service.py"] != file_to_lane["delta/worker.py"], (
        "Uncoupled subsystems should separate into distinct lanes"
    )
    assert file_to_lane["gamma/service.py"] != file_to_lane["alpha/engine.py"]
    assert file_to_lane["delta/worker.py"] != file_to_lane["alpha/engine.py"]


# ---------------------------------------------------------------------------
# 5. partition_files_into_disjoint_globs & _globs_overlap matrix
# ---------------------------------------------------------------------------


def test_partition_files_into_disjoint_globs_rust_win32_cul_pattern() -> None:
    cul_files = [
        "docs/CUL_GUIDE.md",
        "docs/archive/cul_v1.md",
        "crates/fractalpus-ghost-hands/src/lib.rs",
        "scripts/cul_cli.py",
        "scripts/sub/helper.py",
    ]
    buckets = partition_files_into_disjoint_globs(cul_files)
    assert buckets, "Expected non-empty disjoint buckets"

    ok, msg = _verify_disjoint_globs(buckets)
    assert ok is True, f"Expected strictly disjoint buckets, got error: {msg}"

    for i, (_, globs_a) in enumerate(buckets):
        for j in range(i + 1, len(buckets)):
            _, globs_b = buckets[j]
            for ga in globs_a:
                for gb in globs_b:
                    assert _globs_overlap(ga, gb) is False, (
                        f"Bucket {i} glob {ga!r} overlaps bucket {j} glob {gb!r}"
                    )


@pytest.mark.parametrize(
    ("glob_a", "glob_b", "expected"),
    [
        ("docs/**", "docs/archive/**", True),
        ("src/**", "src/main.rs", True),
        ("fractalpus/*.py", "fractalpus/foo.py", True),
        ("docs/*.md", "docs/archive/**", False),
        ("docs/cul.md", "docs/archive/**", False),
    ],
)
def test_globs_overlap_matrix(glob_a: str, glob_b: str, expected: bool) -> None:
    assert _globs_overlap(glob_a, glob_b) is expected
    assert _globs_overlap(glob_b, glob_a) is expected


# ---------------------------------------------------------------------------
# 6. validate_squad_blueprint_disjointness & validate_all_registered_squads
# ---------------------------------------------------------------------------


def test_validate_squad_blueprint_disjointness_and_registry(tmp_path: Path) -> None:
    bad_squad = _make_blueprint(
        "overlapping-squad",
        (
            _make_member("docs_root", "builder", ("docs/**",)),
            _make_member("docs_archive", "builder", ("docs/archive/**",)),
        ),
    )
    ok_bad, errs_bad = validate_squad_blueprint_disjointness(bad_squad)
    assert ok_bad is False
    assert errs_bad, "Expected non-empty error list for overlapping members"

    clean_squad = _make_blueprint(
        "clean-squad",
        (
            _make_member("docs_root", "builder", ("docs/*.md",)),
            _make_member("docs_archive", "builder", ("docs/archive/**",)),
            _make_member("crates_cul", "builder", ("crates/cul/**",)),
        ),
    )
    ok_clean, errs_clean = validate_squad_blueprint_disjointness(clean_squad)
    assert ok_clean is True
    assert errs_clean == []

    report = validate_all_registered_squads([bad_squad, clean_squad])
    assert isinstance(report, dict)
    # Registry must flag bad_squad as invalid
    serialized = json.dumps(report, sort_keys=True).lower()
    assert "overlapping-squad" in serialized
    assert report.get("all_valid") is False or report.get("valid") is False or report.get("invalid_count", 0) >= 1

    # Evolved squad via evolve_and_select_squad must be disjoint
    store_dir = tmp_path / "spec_store"
    evo_result = evolve_and_select_squad(
        task_title="Update CUL docs and scripts",
        brief_text="Refactor mixed-depth docs and scripts for rust-win32-cul",
        owned_globs=(
            "docs/CUL_GUIDE.md",
            "docs/archive/cul_v1.md",
            "crates/fractalpus-ghost-hands/src/lib.rs",
            "scripts/cul_cli.py",
            "scripts/sub/helper.py",
        ),
        repo_stack=("rust", "python"),
        store_dir=store_dir,
        persist=True,
    )
    squad = evo_result.get("squad")
    assert squad is not None
    ok_evo, errs_evo = validate_squad_blueprint_disjointness(squad)
    assert ok_evo is True, f"Evolved squad failed disjointness: {errs_evo}"
    assert errs_evo == []

    # evolve_store_live must also keep all squads disjoint
    mixed_repo = tmp_path / "mixed_repo"
    for rel in (
        "docs/guide.md",
        "docs/archive/old.md",
        "scripts/cli.py",
        "scripts/sub/helper.py",
        "crates/cul/Cargo.toml",
        "crates/cul/src/lib.rs",
    ):
        _write_file(mixed_repo, rel, f"# {rel}\n")

    store = SpecializationStore(store_dir, resolve_worktree=False, auto_evolve=False, repo_root=mixed_repo)
    evolve_store_live(store, repo_root=mixed_repo)
    for persisted_squad in store.load_squads_jsonl():
        ok_s, errs_s = validate_squad_blueprint_disjointness(persisted_squad)
        assert ok_s is True, f"Squad {persisted_squad.squad_id} failed disjointness: {errs_s}"
        assert errs_s == []


# ---------------------------------------------------------------------------
# 7. SpeciationEngine().run_speciation_cycle (temp repo & live repo)
# ---------------------------------------------------------------------------


def test_speciation_engine_temp_and_live_repo() -> None:
    # Live repo check (read-only: persist=False)
    live_root = Path(__file__).resolve().parents[1]
    live_report = SpeciationEngine().run_speciation_cycle(
        live_root,
        use_jev=False,
        persist=False,
    )
    assert live_report.squads, "Expected non-empty squads from live repo speciation"
    for squad in live_report.squads:
        ok, errs = validate_squad_blueprint_disjointness(squad)
        assert ok is True, f"Live repo squad {squad.squad_id} failed disjointness: {errs}"
        assert errs == []


def test_speciation_engine_temp_cul_repo(tmp_path: Path) -> None:
    repo = tmp_path / "cul_repo"
    for rel in (
        "crates/cul/src/lib.rs",
        "crates/cul/Cargo.toml",
        "docs/CUL_GUIDE.md",
        "docs/archive/cul_old.md",
        "scripts/cul_cli.py",
        "scripts/sub/helper.py",
        "tests/test_cul.py",
        "tests/sub/test_win32.py",
    ):
        _write_file(repo, rel, f"// {rel}\n" if rel.endswith(".rs") else f"# {rel}\n")

    report = SpeciationEngine().run_speciation_cycle(
        repo,
        use_jev=False,
        persist=False,
    )
    assert report.squads, "Expected birthed squads from temp CUL repo"
    squad_ids = {s.squad_id for s in report.squads}
    assert "rust-win32-cul-squad" in squad_ids, f"Expected rust-win32-cul-squad in {sorted(squad_ids)}"

    for squad in report.squads:
        ok, errs = validate_squad_blueprint_disjointness(squad)
        assert ok is True, f"Temp repo squad {squad.squad_id} failed disjointness: {errs}"
        assert errs == []


# ---------------------------------------------------------------------------
# 8. Real CLI subprocess test
# ---------------------------------------------------------------------------


def test_architect_partition_cli_subprocess(tmp_path: Path) -> None:
    repo = tmp_path / "cli_repo"
    files = [
        "docs/guide.md",
        "docs/archive/old.md",
        "scripts/cli.py",
        "scripts/sub/helper.py",
        "auth/login.py",
        "billing/charge.py",
        "crates/core/src/lib.rs",
    ]
    for rel in files:
        _write_file(repo, rel, f"# {rel}\n")

    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    repo_root = Path(__file__).resolve().parents[1]

    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.architect", "partition", str(repo), "--json"],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed (rc={proc.returncode}): stderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload.get("disjoint_verified") is True
    assert payload.get("overlap_count") == 0
    assert payload.get("conversations"), f"Expected non-empty conversations in CLI JSON: {payload}"
