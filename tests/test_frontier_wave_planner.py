"""Unit, integration, and live-repo benchmark tests for fractalpus.frontier.wave_planner."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.frontier import wave_planner as wp

REPO_ROOT = Path(__file__).resolve().parent.parent

ALLOWED_TOP_LEVEL_MANIFEST_KEYS = frozenset(
    {
        "schema_version",
        "run_id",
        "project_id",
        "epic_issue",
        "parent_conversation_id",
        "auto_role_layer",
        "metadata",
        "conversations",
    }
)

ALLOWED_CONVERSATION_KEYS = frozenset(
    {
        "slot",
        "title",
        "level",
        "role",
        "sniper",
        "sniper_files",
        "brief_file",
        "output_dir",
        "owned_globs",
        "epic_issue",
        "ticket_issue",
        "parent_conversation_id",
        "tags",
        "notes",
    }
)

EXPECTED_LANE_DIAGNOSTIC_KEYS = frozenset(
    {
        "topology_route",
        "topology_reason",
        "predicted_ci_path",
        "predicted_ci_reason",
        "predicted_shards",
        "predicted_pytest_targets",
        "file_count",
        "subsystem_count",
        "internal_coupling_weight",
    }
)


def _load_org_bus() -> Any:
    """Safely load scripts/org_bus.py without mutating sys.path."""
    mod_name = "test_frontier_wave_planner_org_bus"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    module_path = REPO_ROOT / "scripts" / "org_bus.py"
    spec = importlib.util.spec_from_file_location(mod_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load org_bus from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "test@example.invalid")


def _commit_files(repo: Path, files: dict[str, str], message: str) -> None:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "--", *sorted(files.keys()))
    _git(repo, "commit", "-m", message)


def _make_task(
    task_id: str,
    files: tuple[str, ...],
    *,
    title: str = "",
    issue_number: int | None = None,
    role: str = "builder",
    priority: str = "P1",
    tags: tuple[str, ...] = (),
) -> wp.CandidateTask:
    return wp.CandidateTask(
        task_id=task_id,
        title=title or task_id,
        files=files,
        issue_number=issue_number,
        role=role,
        priority=priority,
        tags=tags,
    )


def _make_edge(
    source: str,
    target: str,
    total_weight: float,
    *,
    hard_conflict: bool = False,
    direct_overlap_files: tuple[str, ...] = (),
    ast_weight: float = 0.0,
    cochange_weight: float = 0.0,
) -> wp.CouplingEdge:
    return wp.CouplingEdge(
        source_task=source,
        target_task=target,
        total_weight=total_weight,
        hard_conflict=hard_conflict,
        direct_overlap_files=direct_overlap_files,
        ast_weight=ast_weight,
        ast_shared_files=(),
        cochange_weight=cochange_weight,
        cochange_pairs=(),
    )


# ---------------------------------------------------------------------------
# 1. normalize_repo_glob
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (r"fractalpus\frontier\wave_planner.py", "fractalpus/frontier/wave_planner.py"),
        ("./fractalpus/frontier/wave_planner.py", "fractalpus/frontier/wave_planner.py"),
        ("././scripts//ci_router.py", "scripts/ci_router.py"),
        ("/tests//test_frontier_wave_planner.py", "tests/test_frontier_wave_planner.py"),
        ("  docs///README.md/  ", "docs/README.md"),
        ("fractalpus/**", "fractalpus/**"),
        ("*.py", "*.py"),
    ],
)
def test_normalize_repo_glob_valid(raw: str, expected: str) -> None:
    assert wp.normalize_repo_glob(raw) == expected


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "   ",
        "\t\n",
        "/",
        "./",
        "../secret.py",
        "fractalpus/../scripts/ci_router.py",
        r"fractalpus\..\secret.py",
        "a/b/..",
        "C:/foo.py",
        r"D:\repo\foo.py",
        "z:relative.py",
    ],
)
def test_normalize_repo_glob_rejects_invalid(invalid: str) -> None:
    with pytest.raises(ValueError):
        wp.normalize_repo_glob(invalid)


# ---------------------------------------------------------------------------
# 2. globs_intersect
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("glob_a", "glob_b", "expected"),
    [
        ("fractalpus/frontier/wave_planner.py", "fractalpus/frontier/wave_planner.py", True),
        (r"fractalpus\a.py", "./fractalpus/a.py", True),
        ("fractalpus/**", "fractalpus/frontier/wave_planner.py", True),
        ("fractalpus/frontier/**", "fractalpus/frontier/sub/mod.py", True),
        ("**", "docs/README.md", True),
        ("**", "scripts/*.py", True),
        ("*.py", "*.md", False),
        ("scripts/*.py", "scripts/*.md", False),
        ("fractalpus/a/*.py", "fractalpus/b/*.py", False),
        ("scripts/*_router.py", "scripts/ci_*.py", True),
        ("tests/test_*.py", "tests/*_planner.py", True),
        ("docs/**", "tests/**", False),
    ],
)
def test_globs_intersect_symbolic(glob_a: str, glob_b: str, expected: bool) -> None:
    assert wp.globs_intersect(glob_a, glob_b) is expected
    assert wp.globs_intersect(glob_b, glob_a) is expected


def test_globs_intersect_with_repo_files_and_uncreated_paths() -> None:
    repo_files = [
        "fractalpus/a/one.py",
        "fractalpus/a/two.py",
        "fractalpus/b/three.py",
        "scripts/ci_router.py",
        "scripts/org_bus.py",
        "docs/README.md",
    ]
    # Concrete overlap in repo_files.
    assert wp.globs_intersect("fractalpus/a/*.py", "fractalpus/**/one.py", repo_files=repo_files) is True
    assert wp.globs_intersect("scripts/*_router.py", "scripts/ci_*.py", repo_files=repo_files) is True
    # Concrete disjointness in repo_files.
    assert wp.globs_intersect("fractalpus/a/*.py", "fractalpus/b/*.py", repo_files=repo_files) is False
    assert wp.globs_intersect("scripts/*.py", "docs/*.md", repo_files=repo_files) is False
    # Not-yet-created file matched against broad prefix glob.
    assert (
        wp.globs_intersect(
            "fractalpus/frontier/**",
            "fractalpus/frontier/new_module.py",
            repo_files=repo_files,
        )
        is True
    )
    assert (
        wp.globs_intersect(
            "scripts/**",
            "fractalpus/frontier/new_module.py",
            repo_files=repo_files,
        )
        is False
    )


# ---------------------------------------------------------------------------
# 3. parse_candidate_tasks
# ---------------------------------------------------------------------------


def test_parse_candidate_tasks_dict_list_and_passthrough() -> None:
    existing = _make_task("existing-1", ("docs/guide.md",), title="Existing task")
    dict_payload = {
        "tasks": [
            {
                "task_id": "t-alpha",
                "title": "Alpha builder",
                "owned_globs": [r".\fractalpus\alpha.py", "fractalpus/alpha.py", "tests/test_alpha.py"],
                "issue_number": 101,
                "epic_number": 100,
                "role": "architect",
                "priority": "P0",
                "tags": ["frontier", "core"],
                "brief_file": ".ops/briefs/alpha.md",
                "metadata": {"source": "unit"},
            }
        ]
    }
    parsed_dict = wp.parse_candidate_tasks(dict_payload)
    assert len(parsed_dict) == 1
    alpha = parsed_dict[0]
    assert alpha.task_id == "t-alpha"
    assert alpha.title == "Alpha builder"
    assert alpha.files == ("fractalpus/alpha.py", "tests/test_alpha.py")
    assert alpha.issue_number == 101
    assert alpha.epic_number == 100
    assert alpha.role == "architect"
    assert alpha.priority == "P0"
    assert alpha.tags == ("frontier", "core")
    assert alpha.brief_file == ".ops/briefs/alpha.md"
    assert alpha.metadata == {"source": "unit"}

    list_payload = [
        existing,
        {
            "id": "t-beta",
            "name": "Beta task",
            "paths": ["scripts/beta.py"],
            "issue": 102,
            "epic": 100,
        },
    ]
    parsed_list = wp.parse_candidate_tasks(list_payload)
    assert len(parsed_list) == len(list_payload)
    assert parsed_list[0] == existing
    assert parsed_list[1].task_id == "t-beta"
    assert parsed_list[1].title == "Beta task"
    assert parsed_list[1].files == ("scripts/beta.py",)
    assert parsed_list[1].issue_number == 102
    assert parsed_list[1].epic_number == 100


def test_parse_candidate_tasks_gh_issue_json_extracts_paths_and_labels() -> None:
    gh_issues = [
        {
            "number": 42,
            "title": "Implement wave planner",
            "body": (
                "Update `fractalpus/frontier/wave_planner.py` and see https://example.com/fractalpus/nope.py.\n"
                "Contact maintainer@example.com for questions.\n"
                "Ignore traversal `../outside.py` and `fractalpus/../escape.py`.\n"
                "- tests/test_frontier_wave_planner.py\n"
                "- `docs/wave_planner.md`\n"
                "Also check bare path scripts/ci_router.py and duplicate `fractalpus/frontier/wave_planner.py`.\n"
            ),
            "labels": [
                {"name": "role:architect"},
                {"name": "priority:P0"},
                {"name": "level:L2"},
                "wave:6",
            ],
        },
        {
            "number": 43,
            "title": "Docs polish",
            "body": "Refresh `docs/README.md`.",
            "labels": ["P2", "docs"],
        },
    ]

    tasks = wp.parse_candidate_tasks(gh_issues)
    assert len(tasks) == len(gh_issues)

    t42 = tasks[0]
    assert t42.issue_number == 42
    assert "42" in t42.task_id
    assert t42.role == "architect"
    assert t42.priority == "P0"
    assert "level:L2" in t42.tags
    assert "wave:6" in t42.tags
    assert "fractalpus/frontier/wave_planner.py" in t42.files
    assert "tests/test_frontier_wave_planner.py" in t42.files
    assert "docs/wave_planner.md" in t42.files
    assert "scripts/ci_router.py" in t42.files
    # Deduplicated preserving order.
    assert len(t42.files) == len(set(t42.files))
    # URLs, emails, and traversal paths skipped.
    assert all("example.com" not in f for f in t42.files)
    assert all("http" not in f for f in t42.files)
    assert all(".." not in f for f in t42.files)

    t43 = tasks[1]
    assert t43.issue_number == 43
    assert t43.files == ("docs/README.md",)
    assert t43.priority == "P2"
    assert "docs" in t43.tags


# ---------------------------------------------------------------------------
# 4. mine_git_cochange
# ---------------------------------------------------------------------------


def test_mine_git_cochange_scores_pairs_and_filters_noisy_commits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    # Three commits co-changing a.py and b.py.
    for i in range(3):
        _commit_files(
            repo,
            {
                "pkg/a.py": f"VAL = {i}\n",
                "pkg/b.py": f"OTHER = {i}\n",
            },
            f"cochange {i}",
        )

    # Two commits touching unrelated single/pair files so lift is meaningful.
    _commit_files(repo, {"pkg/c.py": "C = 1\n", "pkg/d.py": "D = 1\n"}, "cd 1")
    _commit_files(repo, {"pkg/c.py": "C = 2\n", "pkg/d.py": "D = 2\n"}, "cd 2")

    # Noisy commit exceeding max_files_per_commit=6 (touching 8 distinct noisy files).
    noisy_files = {f"noisy/f{i}.py": f"N = {i}\n" for i in range(8)}
    _commit_files(repo, noisy_files, "noisy bulk commit")

    # Repeat noisy files once more in another >max commit to ensure filtering is by commit size.
    noisy_files_v2 = {f"noisy/f{i}.py": f"N = {i + 10}\n" for i in range(8)}
    _commit_files(repo, noisy_files_v2, "noisy bulk commit 2")

    res = wp.mine_git_cochange(
        repo,
        max_commits=50,
        max_files_per_commit=6,
        min_cochange_count=2,
    )
    assert res["cochange_mode"] == "git_history"
    assert res["commits_analyzed"] == 5

    pair_scores = res["pair_scores"]
    ab_key = ("pkg/a.py", "pkg/b.py")
    assert ab_key in pair_scores
    assert 0.0 < pair_scores[ab_key] <= 1.0
    assert ("pkg/c.py", "pkg/d.py") in pair_scores
    # Unrelated pairs never co-changed.
    assert ("pkg/a.py", "pkg/c.py") not in pair_scores
    # Noisy commit files must be completely excluded.
    assert all(not f.startswith("noisy/") for pair in pair_scores for f in pair)
    assert all(not f.startswith("noisy/") for f in res["file_counts"])


def test_mine_git_cochange_degrades_for_nongit_and_shallow_repo(tmp_path: Path) -> None:
    non_git = tmp_path / "not_a_repo"
    non_git.mkdir()
    res_non_git = wp.mine_git_cochange(non_git)
    assert res_non_git["cochange_mode"] == "ast_only_fallback"
    assert res_non_git["pair_scores"] == {}

    shallow = tmp_path / "shallow_repo"
    _init_git_repo(shallow)
    _commit_files(shallow, {"pkg/a.py": "A = 1\n", "pkg/b.py": "B = 1\n"}, "only commit")
    res_shallow = wp.mine_git_cochange(shallow, min_cochange_count=2)
    assert res_shallow["cochange_mode"] == "ast_only_fallback"
    assert res_shallow["pair_scores"] == {}


# ---------------------------------------------------------------------------
# 5. extract_ast_coupling
# ---------------------------------------------------------------------------


def test_extract_ast_coupling_direct_shared_helper_tests_and_unrelated(tmp_path: Path) -> None:
    repo = tmp_path / "ast_repo"
    files = {
        "pkg/__init__.py": "",
        "pkg/helper.py": "def shared_fn(x: int) -> int:\n    return x + 1\n",
        "pkg/beta.py": "def beta_op(x: int) -> int:\n    return x * 2\n",
        "pkg/alpha.py": (
            "from pkg.beta import beta_op\n"
            "from pkg.helper import shared_fn\n\n"
            "def alpha_run(x: int) -> int:\n"
            "    return beta_op(shared_fn(x))\n"
        ),
        "pkg/gamma.py": (
            "from pkg.helper import shared_fn\n\n"
            "def gamma_run(x: int) -> int:\n"
            "    return shared_fn(x) - 1\n"
        ),
        "pkg/delta.py": "def independent(x: int) -> int:\n    return x\n",
        "tests/test_shared.py": (
            "from pkg.alpha import alpha_run\n"
            "from pkg.gamma import gamma_run\n\n"
            "def test_both() -> None:\n"
            "    assert alpha_run(1) > 0\n"
            "    assert gamma_run(1) >= 0\n"
        ),
    }
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    task_files = {
        "task-a": {"pkg/alpha.py"},
        "task-b": {"pkg/beta.py"},
        "task-c": {"pkg/gamma.py"},
        "task-d": {"pkg/delta.py"},
    }
    res = wp.extract_ast_coupling(repo, task_files)
    assert res["repo_graph_nodes"] > 0

    pw = res["pair_weights"]
    ps = res["pair_shared_files"]

    # Direct import/call coupling between A and B.
    assert pw.get(("task-a", "task-b"), 0.0) > 0.0
    assert len(ps.get(("task-a", "task-b"), ())) > 0

    # Shared helper + shared test coupling between A and C.
    assert pw.get(("task-a", "task-c"), 0.0) > 0.0
    shared_ac = ps.get(("task-a", "task-c"), ())
    assert "pkg/helper.py" in shared_ac or "tests/test_shared.py" in shared_ac

    # Direct edge A<->B is stronger than indirect A<->C.
    assert pw[("task-a", "task-b")] >= pw[("task-a", "task-c")]

    # Unrelated task D has zero AST coupling with every other task.
    for other in ("task-a", "task-b", "task-c"):
        key = tuple(sorted((other, "task-d")))
        assert pw.get(key, 0.0) == 0.0

    # Impacted test lookup captures test_shared.py for alpha/gamma.
    impacted = res["impacted_tests_by_file"]
    assert "tests/test_shared.py" in impacted.get("pkg/alpha.py", ())
    assert "tests/test_shared.py" in impacted.get("pkg/gamma.py", ())


# ---------------------------------------------------------------------------
# 6. partition_disjoint_lanes
# ---------------------------------------------------------------------------


def test_partition_disjoint_lanes_hard_soft_max_lanes_and_transitive_globs() -> None:
    t1 = _make_task("t1", ("fractalpus/a.py",))
    t2 = _make_task("t2", ("fractalpus/b.py",))
    t3 = _make_task("t3", ("scripts/c.py",))
    t4 = _make_task("t4", ("docs/d.md",))

    # Hard conflict merges even with low total_weight; soft >= threshold merges; soft < threshold stays separate.
    edges = [
        _make_edge("t1", "t2", 0.20, hard_conflict=True, direct_overlap_files=("fractalpus/a.py",)),
        _make_edge("t2", "t3", 0.55),
        _make_edge("t3", "t4", 0.40),
    ]
    comps = wp.partition_disjoint_lanes([t1, t2, t3, t4], edges, merge_threshold=0.55)
    comp_ids = [tuple(t.task_id for t in c) for c in comps]
    assert comp_ids == [("t1", "t2", "t3"), ("t4",)]

    # max_lanes cap greedily merges highest cross-component coupling pair.
    u1 = _make_task("u1", ("fractalpus/u1.py",))
    u2 = _make_task("u2", ("scripts/u2.py",))
    u3 = _make_task("u3", ("docs/u3.md",))
    u_edges = [
        _make_edge("u1", "u2", 0.10),
        _make_edge("u2", "u3", 0.45),
        _make_edge("u1", "u3", 0.20),
    ]
    capped = wp.partition_disjoint_lanes([u1, u2, u3], u_edges, merge_threshold=0.55, max_lanes=2)
    assert 1 <= len(capped) <= 2
    assert [tuple(t.task_id for t in c) for c in capped] == [("u1",), ("u2", "u3")]

    # Mechanical zero-overlap guarantee across transitive globs even without edges.
    g1 = _make_task("g1", ("fractalpus/**",))
    g2 = _make_task("g2", ("fractalpus/frontier/wave_planner.py",))
    g3 = _make_task("g3", ("docs/notes.md",))
    transitive = wp.partition_disjoint_lanes([g1, g2, g3], [], merge_threshold=0.99)
    transitive_ids = [tuple(t.task_id for t in c) for c in transitive]
    assert transitive_ids == [("g1", "g2"), ("g3",)]


# ---------------------------------------------------------------------------
# 7. classify_lane_topology
# ---------------------------------------------------------------------------


def test_classify_lane_topology_routes() -> None:
    # <= 10 files and <= 2 subsystems -> 1-hop_sniper.
    route, reason, subsystems = wp.classify_lane_topology(
        ["fractalpus/frontier/wave_planner.py", "tests/test_frontier_wave_planner.py"],
        sniper_max_files=10,
    )
    assert route == "1-hop_sniper"
    assert subsystems == 2
    assert isinstance(reason, str) and reason

    # Exact boundary: 10 files in 2 subsystems stays 1-hop_sniper.
    ten_files = [f"fractalpus/m{i}.py" for i in range(9)] + ["tests/test_m.py"]
    route_10, _, subs_10 = wp.classify_lane_topology(ten_files, sniper_max_files=10)
    assert route_10 == "1-hop_sniper"
    assert subs_10 == 2

    # > 10 files -> strict_4_tier.
    eleven_files = [f"fractalpus/m{i}.py" for i in range(11)]
    route_11, _, _ = wp.classify_lane_topology(eleven_files, sniper_max_files=10)
    assert route_11 == "strict_4_tier"

    # >= 3 subsystems -> strict_4_tier.
    three_subs = ["fractalpus/a.py", "scripts/b.py", "docs/c.md"]
    route_3s, _, subs_3s = wp.classify_lane_topology(three_subs, sniper_max_files=10)
    assert route_3s == "strict_4_tier"
    assert subs_3s == 3

    # Broad globs -> strict_4_tier.
    for broad in ("**", "**/*.py", "*/foo.py"):
        route_b, _, _ = wp.classify_lane_topology([broad], sniper_max_files=10)
        assert route_b == "strict_4_tier", f"Expected strict_4_tier for {broad}"

    # Glob expansion against repo_files triggers strict_4_tier when > sniper_max_files.
    many_repo_files = [f"fractalpus/pkg/f{i}.py" for i in range(12)]
    route_exp, _, _ = wp.classify_lane_topology(
        ["fractalpus/pkg/*.py"],
        sniper_max_files=10,
        repo_files=many_repo_files,
    )
    assert route_exp == "strict_4_tier"


# ---------------------------------------------------------------------------
# 8. predict_lane_ci_path
# ---------------------------------------------------------------------------


def test_predict_lane_ci_path_docs_scoped_and_high_risk() -> None:
    docs_res = wp.predict_lane_ci_path(REPO_ROOT, ["docs/README.md"])
    assert docs_res["ci_path"] == "docs_release_fast"
    assert docs_res["shard_count"] == 1

    empty_res = wp.predict_lane_ci_path(REPO_ROOT, [])
    assert empty_res["ci_path"] == "docs_release_fast"
    assert empty_res["shard_count"] == 1
    assert tuple(empty_res["pytest_targets"]) == ()

    scoped_res = wp.predict_lane_ci_path(
        REPO_ROOT,
        ["fractalpus/frontier/wave_planner.py", "tests/test_frontier_wave_planner.py"],
        precomputed_impacted_tests={
            "fractalpus/frontier/wave_planner.py": ("tests/test_frontier_wave_planner.py",)
        },
    )
    assert scoped_res["ci_path"] == "ast_scoped"
    assert scoped_res["shard_count"] >= 1
    assert "tests/test_frontier_wave_planner.py" in scoped_res["pytest_targets"]

    conftest_res = wp.predict_lane_ci_path(REPO_ROOT, ["tests/conftest.py"])
    assert conftest_res["ci_path"] == "full_matrix"
    assert conftest_res["shard_count"] == 4

    rail_res = wp.predict_lane_ci_path(REPO_ROOT, ["fractalpus/rsi/immutable_rails.py"])
    assert rail_res["ci_path"] == "full_matrix"
    assert rail_res["shard_count"] == 4


# ---------------------------------------------------------------------------
# 9. build_bus_manifest + org_bus._validate_launch_manifest_schema
# ---------------------------------------------------------------------------


def test_build_bus_manifest_schema_and_org_bus_validation() -> None:
    org_bus = _load_org_bus()

    sniper_lane = wp.PlannedLane(
        slot="lane_01_sniper",
        title="Sniper fix",
        task_ids=("t-sniper",),
        issue_numbers=(201,),
        owned_globs=("fractalpus/frontier/wave_planner.py", "tests/test_frontier_wave_planner.py"),
        resolved_files=("fractalpus/frontier/wave_planner.py", "tests/test_frontier_wave_planner.py"),
        file_count=2,
        subsystem_count=2,
        topology_route="1-hop_sniper",
        topology_reason="2 files across 2 subsystems",
        predicted_ci_path="ast_scoped",
        predicted_ci_reason="scoped python changes",
        predicted_shards=1,
        predicted_pytest_targets=("tests/test_frontier_wave_planner.py",),
        internal_coupling_weight=0.0,
        role="builder",
        brief_file=".ops/briefs/sniper.md",
    )
    four_tier_lane = wp.PlannedLane(
        slot="lane_02_four_tier",
        title="Multi-subsystem feature",
        task_ids=("t-a", "t-b"),
        issue_numbers=(202, 203),
        owned_globs=("fractalpus/a.py", "scripts/b.py", "docs/c.md"),
        resolved_files=("fractalpus/a.py", "scripts/b.py", "docs/c.md"),
        file_count=3,
        subsystem_count=3,
        topology_route="strict_4_tier",
        topology_reason="3 subsystems exceed sniper cap",
        predicted_ci_path="full_matrix",
        predicted_ci_reason="multi-subsystem fallback",
        predicted_shards=4,
        predicted_pytest_targets=(),
        internal_coupling_weight=0.65,
        role="architect",
        brief_file=".ops/briefs/four_tier.md",
    )

    manifest = wp.build_bus_manifest(
        [sniper_lane, four_tier_lane],
        epic_issue="#200",
        parent_cid="parent-cid-123",
        output_root=".ops/waves/planned",
        project_id="Fractalpus",
    )

    # Integrated validation against org_bus.
    assert org_bus._validate_launch_manifest_schema(manifest) is None

    # Strict key allowlists.
    assert set(manifest.keys()) <= ALLOWED_TOP_LEVEL_MANIFEST_KEYS
    assert len(manifest["conversations"]) >= 2
    by_slot = {conv["slot"]: conv for conv in manifest["conversations"]}
    for conv in manifest["conversations"]:
        assert set(conv.keys()) <= ALLOWED_CONVERSATION_KEYS

    # Sniper lane mapping.
    c_sniper = by_slot["lane_01_sniper"]
    assert c_sniper["level"] == "L3"
    assert c_sniper["sniper"] is True
    assert c_sniper["sniper_files"] == list(sniper_lane.resolved_files)
    assert c_sniper["ticket_issue"] == "#201"
    assert c_sniper["output_dir"] == ".ops/waves/planned/lane_01_sniper"

    # 4-tier lane mapping.
    c_four = by_slot["lane_02_four_tier"]
    assert c_four["level"] == "L2"
    assert c_four["sniper"] is False
    assert c_four["sniper_files"] == []
    assert c_four["ticket_issue"] == "#202"
    assert c_four["output_dir"] == ".ops/waves/planned/lane_02_four_tier"

    # Diagnostics stored under metadata["lanes"].
    lanes_meta = manifest["metadata"]["lanes"]
    assert set(lanes_meta.keys()) == {"lane_01_sniper", "lane_02_four_tier"}
    for lane_slot in ("lane_01_sniper", "lane_02_four_tier"):
        assert EXPECTED_LANE_DIAGNOSTIC_KEYS <= set(lanes_meta[lane_slot].keys())
    assert lanes_meta["lane_01_sniper"]["topology_route"] == "1-hop_sniper"
    assert lanes_meta["lane_02_four_tier"]["predicted_ci_path"] == "full_matrix"
    assert lanes_meta["lane_02_four_tier"]["predicted_shards"] == 4

    # Empty lanes produce schema-clean manifest structure.
    empty_manifest = wp.build_bus_manifest([], epic_issue="#200")
    assert set(empty_manifest.keys()) <= ALLOWED_TOP_LEVEL_MANIFEST_KEYS
    assert empty_manifest["conversations"] == []


# ---------------------------------------------------------------------------
# 10. End-to-end plan_wave + Live Repo <500ms Benchmark
# ---------------------------------------------------------------------------


def test_plan_wave_live_repo_eight_tasks_benchmark_and_determinism() -> None:
    org_bus = _load_org_bus()

    payload = {
        "tasks": [
            {
                "task_id": "t1-docs-readme",
                "title": "Update README overview",
                "files": ["docs/README.md"],
                "issue_number": 301,
            },
            {
                "task_id": "t2-frontier-planner",
                "title": "Wave planner module",
                "files": ["fractalpus/frontier/wave_planner.py", "tests/test_frontier_wave_planner.py"],
                "issue_number": 302,
            },
            {
                "task_id": "t3-holdout-pack",
                "title": "Holdout pack test updates",
                "files": ["tests/test_frontier_holdout_pack.py"],
                "issue_number": 303,
            },
            {
                "task_id": "t4-ci-router",
                "title": "CI router refinement",
                "files": ["scripts/ci_router.py", "tests/test_ci_router.py"],
                "issue_number": 304,
            },
            {
                "task_id": "t5-ci-router-overlap",
                "title": "CI router fastpath tweak",
                "files": ["scripts/ci_router.py", "tests/test_ci_router_fastpath.py"],
                "issue_number": 305,
            },
            {
                "task_id": "t6-conftest-rail",
                "title": "Shared test fixture guard",
                "files": ["tests/conftest.py"],
                "issue_number": 306,
            },
            {
                "task_id": "t7-config-validation",
                "title": "Config schema tests",
                "files": ["tests/test_config_validation.py"],
                "issue_number": 307,
            },
            {
                "task_id": "t8-doctor-check",
                "title": "Doctor diagnostic tests",
                "files": ["tests/test_doctor.py"],
                "issue_number": 308,
            },
        ]
    }

    t0 = time.perf_counter()
    report = wp.plan_wave(REPO_ROOT, payload, epic_issue="#300", parent_cid="cid-bench")
    wall_ms = (time.perf_counter() - t0) * 1000.0

    assert report.schema_version == "fractalpus.frontier.wave_plan.v1"
    assert report.task_count == 8
    assert report.lane_count >= 1
    assert report.glob_overlap_count == 0
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert report.elapsed_ms < 500.0, f"report.elapsed_ms too slow: {report.elapsed_ms:.2f}ms"
        assert wall_ms < 500.0, f"wall clock too slow: {wall_ms:.2f}ms"
    assert org_bus._validate_launch_manifest_schema(report.bus_manifest) is None
    assert report.usl_summary["predicted_speedup"] > 0

    # Overlapping tasks t4 and t5 on scripts/ci_router.py must share a lane.
    lane_for_task = {tid: lane.slot for lane in report.lanes for tid in lane.task_ids}
    assert lane_for_task["t4-ci-router"] == lane_for_task["t5-ci-router-overlap"]

    # JSON serialization succeeds cleanly.
    serialized = json.dumps(report.to_dict())
    roundtrip = json.loads(serialized)
    assert roundtrip["schema_version"] == "fractalpus.frontier.wave_plan.v1"
    assert roundtrip["glob_overlap_count"] == 0

    # Determinism across repeated runs.
    report_2 = wp.plan_wave(REPO_ROOT, payload, epic_issue="#300", parent_cid="cid-bench")
    assert report_2.plan_sha256 == report.plan_sha256


def test_plan_wave_reads_sniper_max_files_from_repo_config(tmp_path: Path) -> None:
    repo = tmp_path / "cfg_repo"
    (repo / "fractalpus").mkdir(parents=True)
    for i in range(3):
        (repo / "fractalpus" / f"m{i}.py").write_text(f"X = {i}\n", encoding="utf-8")
    (repo / "fractalpus.config.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 2}}),
        encoding="utf-8",
    )

    report = wp.plan_wave(
        repo,
        [{"task_id": "three-files", "files": [f"fractalpus/m{i}.py" for i in range(3)]}],
    )
    assert report.lane_count == 1
    assert report.glob_overlap_count == 0
    assert report.lanes[0].topology_route == "strict_4_tier"
    assert report.cochange_mode == "ast_only_fallback"
